from __future__ import annotations

import contextlib
import contextvars
import json
import math
import os
import secrets
import socket
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from functools import partial
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer as _StockServer
from pathlib import Path
from typing import Any

from . import codec
from .barriers import BarrierStore, ReviewGateStore, register_barrier_review_routes
from .claims import PathClaimTable
from .codec import Reject
from .idempotency import IDEMPOTENCY_HEADER, IdempotencyCache, clean_key
from .inbox import InboxStore
from .ratelimit import RateLimitCoalescer, TokenBucket
from .sagas import EXPIRY_NOTICE_KIND, SagaLedger, register_saga_routes
from .tasks import TaskDagStore

PORT, MIN_EVENT_BYTES = 8080, 240
LOOPBACK = ("127.0.0.1", "::1", "::ffff:127.0.0.1")
REMOTE_CLIENT = "10.0.0.2"
MAX_SEATS, MAX_REQUEST_NODES, MAX_RESPONSE_NODES = 4096, 8192, 8000
MAX_REPLAY_EVENTS, MAX_STATE_NODES, MAX_STATE_DEPTH = 100_000, 1 << 22, 32
WAIT_SLICE_SEC, MAX_WAIT_SLICES = 0.25, 1024
WAIT_STREAMS = {"msgs": "board", "dms": "dm", "notices": "notice", "inbox": "inbox"}
OVERFLOW_BODY = {"error": "world_log_overflow", "log_intact": False}
_KEEP_LOG: contextvars.ContextVar[bool] = contextvars.ContextVar("coordkit_keep_log", default=False)


class ThreadingHTTPServer(_StockServer):
    address_family = socket.AF_INET6

    def server_bind(self) -> None:
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()


@dataclass(frozen=True)
class CoordConfig:
    max_log_bytes: int = codec.MAX_WORLD_LOG_BYTES
    block_spoofs: bool = True
    unread_guard_kinds: tuple[str, ...] = ()
    rate_capacity: int = 30
    rate_refill_per_sec: float = 5.0
    rate_window_sec: float = 10.0
    max_idempotency_keys_per_seat: int = 1024
    max_wait_sec: float = 60.0
    max_waiters_per_seat: int = 1


@dataclass
class _Req:
    method: str
    kind: str
    seat: str | None = None
    query: dict[str, str] = field(default_factory=dict)
    loopback: bool = False
    body: dict[str, Any] | None = None
    body_error: str | None = None
    idem: str | None = None
    idem_bad: bool = False
    spoof: bool = False
    now: float | None = None
    expect: bytes | None = None
    pending: dict[str, Any] | None = None


def _build_token_maps(tokens: dict[str, str] | None, seats: list[str] | tuple[str, ...] | None) -> tuple[dict[str, str], list[str], dict[str, str]]:
    env_tok = os.environ.get("SEAT_TOKENS")
    raw = tokens if tokens is not None else (json.loads(env_tok) if env_tok else ({f"mem_token_{s}": str(s) for s in seats} if seats is not None else json.loads(os.environ["SEAT_TOKENS"])))
    tok_map = {str(k): str(v) for k, v in raw.items()}
    seat_list = sorted(set(tok_map.values()))
    assert (seats is None or sorted({str(s) for s in seats}) == seat_list) and 0 < len(seat_list) <= len(tok_map) <= MAX_SEATS and all(codec.clean_str(k, 256) and codec.clean_str(v, 64) for k, v in tok_map.items())
    seat_to_tok: dict[str, str] = {}
    for tok, s_name in sorted(tok_map.items()):
        seat_to_tok.setdefault(s_name, tok)
    return tok_map, seat_list, seat_to_tok


def _event_request(event: Mapping[str, Any], seats: list[str]) -> _Req:
    stamp, status, res, raw, seat = event.get("t"), event.get("status"), event.get("response"), event.get("request"), event.get("seat")
    method, kind, query = event.get("method"), event.get("kind"), event.get("query")
    if isinstance(stamp, bool) or not isinstance(stamp, (int, float)) or not isinstance(res, dict) or not isinstance(method, str) or not isinstance(kind, str):
        raise ValueError(f"wal_divergence at seq {event.get('seq')}")
    body, err = (raw if isinstance(raw, dict) else None), None
    if method == "POST" and body is None:
        body, err = ({}, None) if status == 404 else (None, str(res.get("error")) if status == 400 else "invalid_json")
    pending = res.get("rate_limited_dropped") if kind == "admin.close" else ({str(seat): res.get("dropped_count")} if res.get("error") == "rate_limited" else None)
    return _Req(
        method, kind, seat if seat in seats else None, query if isinstance(query, dict) else {}, kind == "admin.close" and status != 403, body, err,
        clean_key(event.get("idem")), event.get("idem_invalid") is True, event.get("spoof") is True,
        stamp, (codec.canonical_json(event) + "\n").encode("utf-8"), pending if isinstance(pending, dict) else None,
    )


class CoordWorld:
    def __init__(self, tokens: dict[str, str] | None = None, events: Path | None = None, *, seats: list[str] | tuple[str, ...] | None = None, config: CoordConfig | None = None, clock: Callable[[], float] | None = None, waiter: Callable[[float], None] | None = None) -> None:
        self.tokens, self.seats, self._seat_to_token = _build_token_maps(tokens, seats)
        self._token_pairs = tuple((tok.encode("utf-8"), seat) for tok, seat in sorted(self.tokens.items()))
        self.config = cfg = config if config is not None else CoordConfig()
        assert 1 <= cfg.max_log_bytes <= codec.MAX_WORLD_LOG_BYTES and cfg.rate_capacity >= 0 and cfg.max_waiters_per_seat >= 0 and cfg.max_wait_sec >= 0
        self.max_log_bytes = int(cfg.max_log_bytes)
        self._clock, self._waiter, self.lock = (clock or time.time), waiter, threading.RLock()
        self._cond, self._waiters = threading.Condition(self.lock), dict.fromkeys(self.seats, 0)
        self.handlers: dict[tuple[str, str], Callable[..., dict[str, Any]]] = {}
        self._reset_state()
        self.events_path = Path(events) if events is not None else (Path(os.environ["WORLD_EVENTS"]) if "WORLD_EVENTS" in os.environ else None)
        if self.events_path is not None and not _KEEP_LOG.get():
            self.events_path.parent.mkdir(parents=True, exist_ok=True)
            self.events_path.write_bytes(b"")
        route, w = self.route, self
        route("GET", "rules", self._rules)
        route("POST", "msg", lambda s, b: w.inbox.post_msg(s, b, w.logical_tick))
        route("POST", "dm", lambda s, b: w.inbox.post_dm(s, b, w.logical_tick))
        for kind, stream in WAIT_STREAMS.items():
            route("GET", kind, partial(self._poll, stream=stream))
        route("POST", "tasks", lambda s, b: {"tasks": w.tasks.add_many(s, b["tasks"] if set(b) == {"tasks"} else [b], w.now)})
        route("GET", "tasks", lambda s: {"tasks": w.tasks.list(w.query_param("state")), "counts": w.tasks.counts()})
        route("POST", "tasks.claim", lambda s, b: {"task": w.tasks.claim(s, b.get("task_id"), w.now, b.get("ttl_sec"), b.get("from_actors"))})
        route("POST", "tasks.claim-next", lambda s, b: {"task": w.tasks.claim_next(s, w.now, b.get("ttl_sec"), b.get("from_actors"))})
        route("POST", "tasks.renew", lambda s, b: {"task": w.tasks.renew(s, b.get("task_id"), b.get("lease_id"), w.now, b.get("ttl_sec"))})
        route("POST", "tasks.complete", lambda s, b: {"task": w.tasks.complete(s, b.get("task_id"), b.get("lease_id"), w.now, b.get("result"))})
        route("POST", "tasks.fail", lambda s, b: {"task": w.tasks.fail(s, b.get("task_id"), b.get("lease_id"), w.now, b.get("reason"))})
        route("POST", "tasks.release", lambda s, b: {"task": w.tasks.release(s, b.get("task_id"), b.get("lease_id"), w.now)})
        route("POST", "claims.acquire", lambda s, b: {"claim": w.claims.claim(s, b.get("prefix"), w.now, b.get("ttl_sec"))})
        route("POST", "claims.renew", lambda s, b: {"claim": w.claims.renew(s, b.get("lease_id"), w.now, b.get("ttl_sec"))})
        route("POST", "claims.release", lambda s, b: w.claims.release(s, b.get("lease_id"), w.now))
        route("GET", "claims", lambda s: {"claims": w.claims.list(w.now), "path_rules": w.claims.compose_path_rules(s, w.now)})
        register_barrier_review_routes(self, route)
        register_saga_routes(self, route)

    def _reset_state(self) -> None:
        cfg = self.config
        self.seq, self.logical_tick, self.spoof_attempts, self.log_bytes = 0, 0, 0, 0
        self.prev_hash, self.closed, self.log_intact = codec.GENESIS_HASH, False, True
        self.last_t: float = 0.0
        self.now: float = 0.0
        self.events: list[dict[str, Any]] = []
        self.seat_requests = dict.fromkeys(self.seats, 0)
        self.inbox = InboxStore(self.seats, max_wait_sec=cfg.max_wait_sec)
        self.tasks, self.claims = TaskDagStore(self.seats), PathClaimTable()
        self.barriers, self.reviews, self.sagas = BarrierStore(self.seats), ReviewGateStore(self.seats), SagaLedger(self.seats)
        self._followup: tuple[str, str] | None = None
        self.idempotency = IdempotencyCache(cfg.max_idempotency_keys_per_seat)
        self.bucket = TokenBucket(cfg.rate_capacity, cfg.rate_refill_per_sec) if cfg.rate_capacity > 0 else None
        self.coalescer = RateLimitCoalescer(cfg.rate_window_sec)
        self._current_query: dict[str, str] = {}
        self._in_request = False
        self._dirty: _Req | None = None

    def route(self, method: str, path_or_kind: str, handler: Callable[..., dict[str, Any]]) -> None:
        m = method.upper()
        assert m in ("GET", "POST")
        self.handlers[(m, path_or_kind.strip("/").replace("/", ".") or "root")] = handler

    def query_param(self, key: str, default: str | None = None) -> str | None:
        return self._current_query.get(key, default)

    def query_int(self, key: str, default: int = 0, query: Mapping[str, str] | None = None) -> int:
        raw = (self._current_query if query is None else query).get(key)
        return (int(raw) if len(raw) <= 18 else 10**18) if (raw is not None and raw.isascii() and raw.isdigit()) else default

    def _auth_seat(self, token: str | None) -> str | None:
        if not isinstance(token, str) or not token or len(token) > 256:
            return None
        cand, matched = token.encode("utf-8"), None
        for expected_bytes, seat_name in self._token_pairs:
            if secrets.compare_digest(cand, expected_bytes):
                matched = seat_name
        return matched

    def _rules(self, seat: str) -> dict[str, Any]:
        cfg, box = self.config, self.inbox
        rules: dict[str, Any] = {
            "you": seat, "seats": list(self.seats), "channel": True, "direct_messages": True, "notices": True, "leases": False, "barrier": False,
            "epoch": box.epoch, "state_version": box.state_version, "budget_left": {}, "logical_tick": self.logical_tick, "tasks": True, "path_claims": True, "phase_barriers": True, "review_gates": True, "saga_ledger": True,
            "idempotency_header": IDEMPOTENCY_HEADER, "max_wait_sec": cfg.max_wait_sec, "rate_limit": {"capacity": cfg.rate_capacity, "refill_per_sec": cfg.rate_refill_per_sec},
        }
        if cfg.unread_guard_kinds:
            rules["unread_guard"], rules["unread_count"] = list(cfg.unread_guard_kinds), box.unread_count(seat)
        return rules

    def _poll(self, seat: str, stream: str) -> dict[str, Any]:
        box, since, tick = self.inbox, self.query_int("since", 0), self.logical_tick
        box.parse_wait(self.query_param("wait_seconds"))
        readers = {"board": box.read_msgs, "dm": box.read_dms, "notice": box.read_notices}
        return readers[stream](seat, since, tick) if stream in readers else box.read_inbox(seat, tick)

    def state_snapshot(self) -> dict[str, Any]:
        with self.lock:
            rate = {"bucket": self.bucket.snapshot() if self.bucket is not None else None, "coalescer": self.coalescer.snapshot()}
            return {
                "seq": self.seq, "prev_hash": self.prev_hash, "logical_tick": self.logical_tick, "closed": self.closed, "log_intact": self.log_intact,
                "log_bytes": self.log_bytes, "last_t": self.last_t, "spoof_attempts": self.spoof_attempts, "seat_requests": dict(sorted(self.seat_requests.items())),
                "inbox": self.inbox.snapshot(), "tasks": self.tasks.snapshot(), "claims": self.claims.snapshot(), "idempotency": self.idempotency.snapshot(), "rate": rate,
                "barriers": self.barriers.snapshot(self.last_t), "reviews": self.reviews.snapshot(), "sagas": self.sagas.snapshot(self.last_t),
            }

    def state_digest(self) -> str:
        safe = codec.json_safe(self.state_snapshot(), MAX_STATE_DEPTH, MAX_STATE_NODES)
        return codec.sha256_hex(json.dumps(safe, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8"))

    def add_notice(self, text: str, *, kind: str = "system") -> dict[str, Any] | None:
        with self.lock:
            if self._in_request:
                return self.inbox.add_notice(text, self.logical_tick, kind=kind)
            notice = self._notice(_Req("INTERNAL", "world.notice", body={"text": text, "kind": kind}))
            self._settle()
            return notice

    def queue_notice(self, text: str, kind: str) -> None:
        assert self._in_request and self._followup is None and text and kind
        self._followup = (text, kind)

    def _emit_followup(self, now: float | None) -> None:
        queued, self._followup = self._followup, None
        if queued is not None and self._dirty is None:
            self._notice(_Req("INTERNAL", "world.notice", body={"text": queued[0], "kind": queued[1]}, now=now))

    def _notice(self, req: _Req) -> dict[str, Any] | None:
        body = req.body or {}
        text, kind = codec.clean_str(body.get("text"), 2000), codec.clean_str(body.get("kind"), 64)
        if text is None or kind is None or self.closed or not self.log_intact:
            return None
        notice = self.inbox.add_notice(text, self.logical_tick, kind=kind)
        if notice is None:
            return None
        status, out = self._log(req, {"text": text, "kind": kind}, 200, notice)
        return out if status == 200 else None

    def _settle(self) -> None:
        failed = self._dirty
        if failed is not None:
            events, pending = self.events, [(seat, self.coalescer.pending(seat)) for seat in self.seats]
            self._reset_state()
            self._replay(events)
            self._followup = None
            for seat, count in pending:
                self.coalescer.set_pending(seat, count)
            self._overflow(_Req("INTERNAL", "world.overflow", now=failed.now))
            assert not self.log_intact and self._dirty is None
        self._cond.notify_all()

    def handle(self, method: Any, path: Any, token: str | None, body: Any, client: str, *, headers: Mapping[str, Any] | None = None, body_error: str | None = None) -> tuple[int, dict[str, Any]]:
        clean_m, kind, query = codec.sanitize_method_and_path(method, path)
        seat = self._auth_seat(token)
        parsed: dict[str, Any] | None = body if (body_error is None and isinstance(body, dict)) else None
        safe, err = None, body_error
        if parsed is not None:
            err = "unsafe_json_value"
            with contextlib.suppress(TypeError, ValueError):
                safe, err = json.loads(codec.canonical_json(codec.json_safe(parsed, codec.MAX_JSON_DEPTH, MAX_REQUEST_NODES))), None
        raw_key = next((val for name, val in headers.items() if str(name).lower() == IDEMPOTENCY_HEADER), None) if headers else None
        key = clean_key(raw_key)
        spoof = seat is not None and codec.has_spoof_signal(seat, parsed, headers)
        req = _Req(clean_m, kind, seat, query, client in LOOPBACK, safe, err, key, raw_key is not None and key is None, spoof)
        if seat is not None and clean_m == "GET" and kind in WAIT_STREAMS and "wait_seconds" in query:
            self._long_poll(seat, WAIT_STREAMS[kind], query)
        with self.lock:
            result = self._serve(req)
            self._emit_followup(req.now)
            self._settle()
        return result

    def _long_poll(self, seat: str, stream: str, query: Mapping[str, str]) -> None:
        since = self.query_int("since", 0, query)
        with self.lock:
            wait = self.inbox.wait_deadline(seat, stream, since, 0.0, query.get("wait_seconds"))
            if wait is None or self.closed or not self.log_intact or self._waiters[seat] >= self.config.max_waiters_per_seat:
                return
            deadline = round(max(round(self._clock(), 6), self.last_t) + wait, 6)
            self._waiters[seat] += 1
        try:
            if self._waiter is not None:
                return self._waiter(deadline)
            with self._cond:
                for _ in range(min(MAX_WAIT_SLICES, int(wait / WAIT_SLICE_SEC) + 2)):
                    left = deadline - self._clock()
                    if left <= 0 or self.closed or not self.log_intact or self.inbox.has_pending(seat, stream, since):
                        return None
                    self._cond.wait(min(WAIT_SLICE_SEC, left))
        finally:
            with self.lock:
                self._waiters[seat] -= 1

    def dispatch(self, seat: str | None, method: str, path: str, body: Any = None, *, headers: Mapping[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        clean_m = method.upper() if isinstance(method, str) else "INVALID"
        if path.split("?", 1)[0].strip("/") == "admin/close" and seat in (None, "admin"):
            return self.handle(clean_m, path, None, {}, "127.0.0.1")
        tok = self._seat_to_token.get(seat) if isinstance(seat, str) else None
        hdrs = {str(k).lower(): ([str(x) for x in v] if isinstance(v, (list, tuple)) else str(v)) for k, v in headers.items()} if headers else None
        if clean_m != "POST":
            return self.handle(method, path, tok, None, REMOTE_CLIENT, headers=hdrs)
        raw, err = codec.coerce_json_object_bytes(body)
        parsed, p_err = codec.parse_json_object(raw) if err is None and raw is not None else (None, err)
        return self.handle(method, path, tok, parsed, REMOTE_CLIENT, headers=hdrs, body_error=p_err)

    def close(self) -> tuple[int, dict[str, Any]]:
        return self.handle("POST", "/admin/close", None, {}, "127.0.0.1")

    def _serve(self, req: _Req) -> tuple[int, dict[str, Any]]:
        assert not self._in_request
        if req.kind == "health" and req.method == "GET":
            return 200, {"ok": True}
        if req.kind == "admin.close" and req.loopback and req.method == "POST":
            for name, count in (req.pending or {}).items():
                self.coalescer.set_pending(name, count)
            req.seat, self.closed, drained = None, True, self.coalescer.drain()
            response: dict[str, Any] = {"closed": True, "events": self.seq + 1, "log_intact": self.log_intact}
            if drained:
                response["rate_limited_dropped"] = drained
            status, out = self._log(req, None, 200, response, close=True)
            for name, count in drained.items() if status != 200 else ():
                self.coalescer.set_pending(name, count)
            return status, out
        if not self.log_intact:
            return 507, dict(OVERFLOW_BODY)
        if self.log_bytes + MIN_EVENT_BYTES > self.max_log_bytes:
            return self._overflow(req)
        if req.kind == "admin.close":
            if not req.loopback:
                return self._log(req, None, 403, {"error": "admin calls come from main only"})
            req.seat = None
            return self._log(req, None, 405, {"error": "method_not_allowed"})
        seat = req.seat
        if seat is None:
            return self._log(req, None, 401, {"error": "unauthorized"})
        if self.closed:
            return self._log(req, None, 410, {"error": "world_closed"}, late=True)
        now = self._stamp(req)
        allowed, retry = self.bucket.take(seat, now) if self.bucket is not None else (True, 0.0)
        if allowed:
            return self._seat_request(req, seat, now)
        for name, count in (req.pending or {}).items():
            self.coalescer.set_pending(name, count)
        emit, dropped = self.coalescer.note_denied(seat, now)
        response = {"error": "rate_limited", "retry_after_sec": retry, "dropped_count": dropped}
        return self._log(req, None, 429, response) if emit else (429, response)

    def _seat_request(self, req: _Req, seat: str, now: float) -> tuple[int, dict[str, Any]]:
        method, kind, body, key, sha, extra = req.method, req.kind, req.body, req.idem, "", {}
        self.logical_tick, self.seat_requests[seat] = self.logical_tick + 1, self.seat_requests.get(seat, 0) + 1
        for rec in self.tasks.expire(now):
            self.inbox.add_notice(f"task {rec['task_id']} {rec['outcome']}", self.logical_tick, kind="task_requeued" if rec["outcome"] == "requeued" else "task_failed", extra=rec)
        for view in self.claims.expire(now):
            self.inbox.add_notice(f"path claim {view['lease_id']} on {view['prefix']} expired", self.logical_tick, kind="claim_expired", extra=view)
        for text, record in self.sagas.expiry_notices(now):
            self.inbox.add_notice(text, self.logical_tick, kind=EXPIRY_NOTICE_KIND, extra=record)
        if req.spoof:
            self.spoof_attempts, extra["spoof"] = self.spoof_attempts + 1, True
            if self.config.block_spoofs:
                return self._log(req, body if method == "POST" else None, 403, {"error": "spoof_attempt_blocked"}, extra)
        if method not in ("GET", "POST"):
            return self._log(req, None, 405, {"error": "method_not_allowed"}, extra)
        if method == "POST" and body is None:
            return self._log(req, None, 400, {"error": req.body_error or "invalid_json"}, extra)
        handler = self.handlers.get((method, kind))
        if handler is None:
            return self._log(req, None, 404, {"error": f"no {method} /{kind}"}, extra)
        if req.query:
            extra["query"] = dict(req.query)
        if body is None or method == "GET":
            status, out = self._call(handler, req, seat, None)
            return self._log(req, None, status, out, extra)
        if kind in self.config.unread_guard_kinds and (unread := self.inbox.unread_count(seat)) > 0:
            return self._log(req, body, 409, {"error": "unread_messages", "unread_count": unread}, extra)
        if req.idem_bad:
            extra["idem_invalid"] = True
            return self._log(req, body, 400, {"error": "invalid_idempotency_key"}, extra)
        if key is not None:
            extra["idem"], sha = key, codec.body_sha256(body)
            try:
                hit = self.idempotency.lookup(seat, "POST", kind, key, sha)
            except Reject as refusal:
                return self._log(req, body, refusal.status, refusal.body, extra)
            if hit is not None:
                extra["idem_replay"] = hit[2]
                return self._log(req, body, hit[0], hit[1], extra)
        status, out = self._call(handler, req, seat, body)
        status, out = self._log(req, body, status, out, extra)
        if key is not None and 200 <= status < 300:
            self.idempotency.store(seat, "POST", kind, key, sha, status, out, self.seq)
        return status, out

    def _call(self, handler: Callable[..., Any], req: _Req, seat: str, body: dict[str, Any] | None) -> tuple[int, Any]:
        self._current_query, self._in_request = req.query, True
        try:
            out = handler(seat, body) if body is not None else handler(seat)
            if isinstance(out, dict) and "logical_tick" not in out:
                out = {**out, "logical_tick": self.logical_tick}
            return 200, out
        except Reject as refusal:
            return refusal.status, refusal.body
        except Exception as exc:
            return 500, {"error": f"world error: {type(exc).__name__}"}
        finally:
            self._current_query, self._in_request = {}, False

    def _stamp(self, req: _Req) -> float:
        if req.now is None:
            req.now = max(round(self._clock(), 6), self.last_t)
        self.now = req.now
        return req.now

    def _log(self, req: _Req, body: dict[str, Any] | None, status: int, response: Any, extra: dict[str, Any] | None = None, *, late: bool = False, close: bool = False) -> tuple[int, dict[str, Any]]:
        assert self.log_intact or close
        safe: dict[str, Any] | None = None
        if isinstance(response, dict):
            with contextlib.suppress(TypeError, ValueError):
                safe = codec.json_safe(response, 12, MAX_RESPONSE_NODES)
        if safe is None:
            status, safe = 500, {"error": "world error: unserializable_response"}
        reserve = (codec.ADMIN_CLOSE_RESERVE + (0 if self.log_intact else codec.OVERFLOW_RESERVE)) if close else 0
        if self._append(req, body, status, safe, extra, late, self.max_log_bytes + reserve):
            return status, safe
        self._dirty = req
        return 507, dict(OVERFLOW_BODY)

    def _append(self, req: _Req, body: dict[str, Any] | None, status: int, response: dict[str, Any], extra: dict[str, Any] | None, late: bool, limit: int) -> bool:
        seq, stamp = self.seq + 1, self._stamp(req)
        event, digest, raw = codec.encode_event_record(seq, stamp, self.logical_tick, req.seat, req.kind, req.method, body, status, response, self.prev_hash, late=late, extra=extra or None)
        fits = self.log_bytes + len(raw) <= limit
        if req.expect is not None and (raw != req.expect or not fits):
            raise ValueError(f"wal_divergence at seq {seq}")
        if not fits:
            return False
        if req.expect is None and self.events_path is not None:
            with self.events_path.open("ab") as handle_out:
                handle_out.write(raw)
        self.seq, self.prev_hash, self.log_bytes, self.last_t = seq, digest, self.log_bytes + len(raw), stamp
        self.events.append(event)
        assert self.log_bytes <= self.max_log_bytes + codec.OVERFLOW_RESERVE + codec.ADMIN_CLOSE_RESERVE
        return True

    def _overflow(self, source: _Req) -> tuple[int, dict[str, Any]]:
        if self.log_intact:
            self.log_intact = False
            marker = _Req("INTERNAL", "world.overflow", now=source.now, expect=source.expect)
            limit = self.max_log_bytes + codec.OVERFLOW_RESERVE + (codec.ADMIN_CLOSE_RESERVE if self.closed else 0)
            done = self._append(marker, None, 507, dict(OVERFLOW_BODY), None, False, limit)
            assert done, "the overflow marker fits its reserve"
        return 507, dict(OVERFLOW_BODY)

    def _replay(self, events: list[dict[str, Any]]) -> None:
        assert len(events) <= MAX_REPLAY_EVENTS
        for event in events:
            req, self._followup = _event_request(event, self.seats), None
            if req.method != "INTERNAL":
                self._serve(req)
            elif req.kind == "world.notice":
                self._notice(req)
            elif req.kind == "world.overflow":
                self._overflow(req)
            if self.seq != event.get("seq") or self._dirty is not None:
                raise ValueError(f"wal_divergence at seq {event.get('seq')}")

    @classmethod
    def recover_from_log(cls, events_path: Path | str, *, tokens: dict[str, str] | None = None, seats: list[str] | tuple[str, ...] | None = None, config: CoordConfig | None = None, clock: Callable[[], float] | None = None, waiter: Callable[[float], None] | None = None) -> CoordWorld:
        path = Path(events_path)
        data = path.read_bytes() if path.is_file() else b""
        keep = data.rfind(b"\n") + 1
        if keep == 0:
            return cls(tokens, path, seats=seats, config=config, clock=clock, waiter=waiter)
        events = codec.parse_events_jsonl(data[:keep])
        if keep < len(data):
            with path.open("r+b") as handle_out:
                handle_out.truncate(keep)
        context = contextvars.copy_context()
        context.run(_KEEP_LOG.set, True)
        world = context.run(cls, tokens, path, seats=seats, config=config, clock=clock, waiter=waiter)
        with world.lock:
            world._replay(events)
            assert world.log_bytes == keep and world.seq == len(events)
            world._emit_followup(world.last_t)
            world._settle()
        return world


def _send_json(handler: BaseHTTPRequestHandler, status: int, response: dict[str, Any]) -> None:
    data = codec.canonical_json(response).encode("utf-8")
    retry = response.get("retry_after_sec") if status == 429 else None
    with contextlib.suppress(OSError):
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(data)))
        if isinstance(retry, (int, float)) and not isinstance(retry, bool) and math.isfinite(retry):
            handler.send_header("Retry-After", str(max(1, math.ceil(retry))))
        handler.end_headers()
        handler.wfile.write(data)


def make_server(world: CoordWorld, port: int = PORT, host: str = "::") -> _StockServer:
    class Handler(BaseHTTPRequestHandler):
        timeout = 30

        def _answer(self, method: str) -> None:
            token, raw_clen, hdr_map, hdr_err = codec.extract_http_headers(self.headers)
            if hdr_err is not None:
                self.close_connection = True
                return _send_json(self, 400, {"error": hdr_err})
            is_close = self.path.split("?", 1)[0].strip("/") == "admin/close"
            parsed_body, body_err = None, None
            if method == "POST":
                try:
                    parsed_body, body_err = codec.read_framed_json_body(self.rfile, raw_clen, allow_empty_object=is_close)
                except OSError:
                    self.close_connection = True
                    return
                if body_err in ("body_too_large", "invalid_content_length", "truncated_body"):
                    self.close_connection = True
            elif raw_clen and raw_clen.strip() not in ("", "0"):
                self.close_connection = True
            status, response = world.handle(method, self.path, token, parsed_body, self.client_address[0], headers=hdr_map, body_error=body_err)
            _send_json(self, status, response)

        def do_GET(self) -> None:
            self._answer(self.command)

        do_POST = do_PUT = do_DELETE = do_PATCH = do_GET

        def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
            self.close_connection = True
            _send_json(self, int(code), {"error": "bad_http_request", "status": int(code)})

        def log_message(self, format: str, *args: Any) -> None:
            pass

    return (ThreadingHTTPServer if ":" in host else _StockServer)((host, port), Handler)


def run_server(world: CoordWorld, port: int = PORT) -> None:
    make_server(world, port).serve_forever()


def close_world(port: int = PORT) -> dict[str, Any]:
    req = urllib.request.Request(f"http://127.0.0.1:{port}/admin/close", data=b"{}", headers={"Content-Type": "application/json", "Content-Length": "2"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as reply:
            raw, status = reply.read(codec.MAX_BODY_BYTES + 1), int(reply.status)
    except urllib.error.HTTPError as exc:
        try:
            raw, status = exc.read(codec.MAX_BODY_BYTES + 1), int(exc.code)
        finally:
            exc.close()
    except OSError as exc:
        return {"closed": False, "error": type(exc).__name__}
    parsed, _ = codec.parse_json_object(raw)
    return parsed if parsed is not None else {"closed": False, "status": status, "error": "invalid_close_response"}
