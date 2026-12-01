from __future__ import annotations

import contextlib
import importlib.util
import json
import random
import socket
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from http.server import HTTPServer
from pathlib import Path
from typing import Any

from seatcore.chain import GENESIS_HASH as CHAIN_GENESIS
from seatcore.chain import verify_event_row_chain

from . import codec
from .server import CoordConfig, CoordWorld, make_server
from .shakeout import VirtualClock

SEATS = ("a1", "a2", "a3", "a4")
MAX_VIOLATIONS = 4096
MAX_DIGEST_ITEMS = 1_000_000


@dataclass(frozen=True)
class SimViolation:
    seed: int
    step: str
    invariant: str
    detail: str

    def format(self) -> str:
        return f"seed={self.seed} step={self.step} invariant={self.invariant} detail={self.detail}"


@dataclass
class SimRun:
    seed: int
    scenarios: int = 0
    checks: int = 0
    violations: list[SimViolation] = field(default_factory=list)
    digest_items: list[Any] = field(default_factory=list)

    def require(self, step: str, invariant: str, ok: bool, detail: str = "") -> bool:
        assert step and invariant
        self.checks += 1
        if not ok and len(self.violations) < MAX_VIOLATIONS:
            self.violations.append(SimViolation(self.seed, step, invariant, detail[:400]))
        return bool(ok)

    def note(self, item: Any) -> None:
        assert len(self.digest_items) < MAX_DIGEST_ITEMS
        self.digest_items.append(item)


def make_world(root: Path, name: str, clock: Callable[[], float], waiter: Callable[[float], None] | None = None, *, seats: Sequence[str] = SEATS, config: CoordConfig | None = None) -> CoordWorld:
    assert name and "/" not in name
    root.mkdir(parents=True, exist_ok=True)
    return CoordWorld(None, root / f"{name}.jsonl", seats=list(seats), config=config, clock=clock, waiter=waiter)


Scenario = Callable[[SimRun, random.Random, Path], None]
WalOp = tuple[float, str, str, int]
Reply = tuple[int, dict[str, str], bytes]

HTTP_ALLOWED: dict[str, frozenset[int] | None] = {"ok": None, "garbage": None, "unauth": frozenset({401}), "spoof": frozenset({403}), "limited": frozenset({429}), "bad": frozenset({400, 404, 405, 501})}
MAX_EXCHANGE_CHUNKS, MAX_REPLIES = 64, 4
WAL_CONFIG = CoordConfig(rate_capacity=4, rate_refill_per_sec=0.5, rate_window_sec=8.0)
VOLATILE_COUNTERS = ("dropped_count", "rate_limited_dropped")
WAL_DTS, WAL_TTLS = (0.002, 0.01, 0.3, 2.0, 25.0), (10, 20, 3600)
WAL_KINDS = ("add", "add", "claim", "finish", "finish", "msg", "path", "notice", "read", "spoof")
OVERFLOW_PROBES: tuple[tuple[str, str, dict[str, Any] | None], ...] = (("GET", "/tasks", None), ("POST", "/tasks", {"title": "late"}), ("POST", "/msg", {"text": "late"}), ("POST", "/claims/acquire", {"prefix": "late/x"}))
JSON_KEYS = ("a", "b", "seq", "text", "caf\u00e9", "bad\x01key")
JSON_SCALARS: tuple[Any, ...] = (0, -7, 10**61, 2**53 + 1, 1.5, -0.0, 1e308, float("nan"), float("inf"), True, None, "", "plain", "caf\u00e9 \u2014", "tab\there", "bell\x07", "line\u2028sep", "\ud800")
BYTE_SAMPLES = (b"{}", b'{"a":1}', b'{"a":1,"a":2}', b'{"n":NaN}', b'{"n":-Infinity}', b"[1]", b"null", b"", b"   ", b"\xff\xfe", b'{"a":' * 7 + b"1" + b"}" * 7, b'{"s":"\\ud800"}', b'{"big":' + b"9" * 70 + b"}", b'{"x":"\x01"}', b'{"k\\u0000":1}')


def _log_check(run: SimRun, step: str, world: CoordWorld) -> list[dict[str, Any]]:
    assert world.events_path is not None
    data, events = world.events_path.read_bytes(), []
    run.require(step, "log_bytes_match_file", world.log_bytes == len(data), f"log_bytes={world.log_bytes} file={len(data)}")
    try:
        events = codec.parse_events_jsonl(data) if data or world.seq else []
    except ValueError as exc:
        run.require(step, "log_chain_verifies", False, str(exc))
        return []
    run.require(step, "log_lines_match_seq", len(events) == world.seq, f"lines={len(events)} seq={world.seq}")
    return events


def _recover(run: SimRun, step: str, path: Path, live: CoordWorld, config: CoordConfig, clock: VirtualClock) -> CoordWorld | None:
    try:
        return CoordWorld.recover_from_log(path, tokens=live.tokens, config=config, clock=clock)
    except ValueError as exc:
        run.require(step, "recover_accepts_valid_log", False, str(exc))
        return None


def _http(method: str, path: str, headers: Sequence[tuple[str, str]] = (), body: bytes | None = None, length: str | None = None) -> bytes:
    rows = [f"{method} {path} HTTP/1.1", "Host: sim", *(f"{name}: {value}" for name, value in headers)]
    if body is not None and length != "omit":
        rows.append(f"Content-Length: {len(body) if length is None else length}")
    return ("\r\n".join(rows) + "\r\n\r\n").encode("latin-1") + (body or b"")


def _http_cases(rng: random.Random, seat: str, other: str) -> list[tuple[str, str, bytes]]:
    auth, text, tid = ("Authorization", f"Bearer mem_token_{seat}"), f"note {rng.randrange(10**6)}", f"t{rng.randrange(10**6)}"
    msg, deep = json.dumps({"text": text}).encode(), codec.MAX_JSON_DEPTH + rng.randrange(1, 5)
    keyed = _http("POST", "/msg", [auth, ("X-Idempotency-Key", f"k-{rng.randrange(10**9)}")], msg)
    return [
        ("get_tasks", "ok", _http("GET", "/tasks", [auth])), ("get_rules_query", "ok", _http("GET", f"/rules?x={rng.randrange(99)}", [auth])), ("own_seat_header", "ok", _http("GET", "/rules", [auth, (rng.choice(codec.SPOOF_HEADERS), seat)])),
        ("add_task", "ok", _http("POST", "/tasks", [auth], json.dumps({"id": tid, "title": text}).encode())), ("claim_next", "ok", _http("POST", "/tasks/claim-next", [auth], b'{"ttl_sec":3600}')),
        ("claim_prefix", "ok", _http("POST", "/claims/acquire", [auth], json.dumps({"prefix": f"src/{tid}", "ttl_sec": 3600}).encode())), ("idem_first", "ok", keyed), ("idem_retry", "ok", keyed),
        ("read_msgs", "ok", _http("GET", "/msgs?since=0", [auth])), ("pipelined", "ok", _http("GET", "/rules", [auth, ("Connection", "keep-alive")]) + _http("GET", "/tasks", [auth])),
        ("no_token", "unauth", _http("GET", "/tasks")), ("wrong_token", "unauth", _http("POST", "/tasks", [("Authorization", "Bearer mem_token_zz")], msg)), ("unauth_bad_body", "unauth", _http("POST", "/msg", [], b"\xff{")),
        ("basic_scheme", "unauth", _http("GET", "/rules", [("Authorization", f"Basic mem_token_{seat}")])), ("unauth_spoof", "unauth", _http("POST", "/msg", [("X-Seat", other)], json.dumps({"text": text, "seat": other}).encode())),
        ("spoof_header", "spoof", _http("GET", "/rules", [auth, (rng.choice(codec.SPOOF_HEADERS), other)])), ("spoof_conflict", "spoof", _http("GET", "/tasks", [auth, ("X-Seat", seat), ("x-seat", other)])),
        ("spoof_body", "spoof", _http("POST", "/msg", [auth], json.dumps({"text": text, rng.choice(("seat", "from", "sender")): other}).encode())), ("dup_auth", "bad", _http("GET", "/tasks", [auth, auth])),
        ("dup_length", "bad", _http("POST", "/msg", [auth, ("Content-Length", "1")], msg)), ("chunked", "bad", _http("POST", "/msg", [auth, ("Transfer-Encoding", "chunked")], b"2\r\n{}\r\n0\r\n\r\n", "omit")),
        ("length_negative", "bad", _http("POST", "/msg", [auth], msg, f"-{len(msg)}")), ("length_alpha", "bad", _http("POST", "/msg", [auth], msg, "0x10")), ("length_missing", "bad", _http("POST", "/msg", [auth], msg, "omit")),
        ("length_huge", "bad", _http("POST", "/msg", [auth], msg, "9" * rng.randrange(10, 30))), ("truncated", "bad", _http("POST", "/msg", [auth], msg[: rng.randrange(1, len(msg))], str(len(msg)))),
        ("over_max_body", "bad", _http("POST", "/msg", [auth], b'{"text":"' + b"a" * (codec.MAX_BODY_BYTES + rng.randrange(1, 30000)) + b'"}')), ("bad_utf8", "bad", _http("POST", "/msg", [auth], b'{"text":"\xff\xfe"}')),
        ("dup_keys", "bad", _http("POST", "/msg", [auth], b'{"text":"a","text":"b"}')), ("non_finite", "bad", _http("POST", "/msg", [auth], b'{"text":"a","n":' + rng.choice((b"NaN", b"Infinity", b"-Infinity")) + b"}")),
        ("too_deep", "bad", _http("POST", "/msg", [auth], b'{"a":' * deep + b"1" + b"}" * deep)), ("non_object", "bad", _http("POST", "/msg", [auth], rng.choice((b"[1,2]", b'"text"', b"3", b"null")))),
        ("bad_idem_key", "bad", _http("POST", "/msg", [auth, ("X-Idempotency-Key", rng.choice(("bad key!", "", "x" * 200, "k\u00e9")))], msg)), ("unknown_path", "bad", _http("GET", "/nope/deeper", [auth])),
        ("unknown_method", "bad", _http(rng.choice(("BREW", "HEAD", "OPTIONS")), "/tasks", [auth])), ("other_method", "bad", _http(rng.choice(("PUT", "DELETE", "PATCH")), "/tasks", [auth], b"{}")),
        ("nul_method", "bad", b"\x00\x01\x02 / HTTP/1.1\r\n\r\n"), ("bad_version", "garbage", b"GET /tasks HTTP/9.9\r\n\r\n"), ("garbage_line", "garbage", rng.randbytes(48) + b"\r\n\r\n"),
    ]


def _drain(sock: socket.socket, sink: list[bytes]) -> None:
    with contextlib.suppress(OSError):
        for _ in range(MAX_EXCHANGE_CHUNKS):
            sink.append(sock.recv(65536))
            if not sink[-1]:
                return


def _http_exchange(server: HTTPServer, raw: bytes) -> tuple[bytes, str]:
    assert len(raw) < 60_000
    error, chunks = "", []
    with socket.create_connection(("127.0.0.1", server.server_port), timeout=5) as client:
        client.sendall(raw)
        client.shutdown(socket.SHUT_WR)
        request, address = server.get_request()
        try:
            server.finish_request(request, address)
        except Exception as exc:
            error = repr(exc)
        finally:
            request.settimeout(5)
            _drain(request, [])
            server.shutdown_request(request)
        _drain(client, chunks)
    return b"".join(chunks), error


def _parse_replies(reply: bytes) -> list[Reply] | None:
    out: list[Reply] = []
    rest = reply
    for _ in range(MAX_REPLIES if reply.startswith(b"HTTP/") else 0):
        head, sep, rest = rest.partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        parts, headers = lines[0].split(" "), {name.strip().lower(): value.strip() for name, _, value in (line.partition(":") for line in lines[1:])}
        size = int(headers["content-length"]) if headers.get("content-length", "").isdigit() else -1
        if not sep or len(parts) < 2 or not parts[1].isdigit() or not 0 <= size <= len(rest):
            return None
        out.append((int(parts[1]), headers, rest[:size]))
        rest = rest[size:]
        if not rest.startswith(b"HTTP/"):
            break
    return out if not rest or not out else None


def _http_case(run: SimRun, server: HTTPServer, world: CoordWorld, case: tuple[str, str, bytes]) -> list[int]:
    (name, kind, raw), spoofs = case, world.spoof_attempts
    step, allowed, before = f"http_fuzz.{name}", HTTP_ALLOWED[kind], (world.tasks.snapshot(), world.claims.snapshot(), world.inbox.snapshot())
    reply, error = _http_exchange(server, raw)
    replies, shown = _parse_replies(reply), reply[:160].decode("latin-1")
    run.require(step, "handler_no_raise", not error, error)
    run.require(step, "reply_framed", replies is not None, shown)
    run.require(step, "raw_reply_json_object", not reply or reply.startswith(b"HTTP/") or codec.parse_json_object(reply)[0] is not None, shown)
    for status, headers, body in replies or []:
        run.require(step, "reply_json_object", codec.parse_json_object(body)[0] is not None, shown)
        run.require(step, "no_status_500", status != 500, shown)
        run.require(step, "retry_after_on_429", status != 429 or headers.get("retry-after", "").isdigit(), str(headers))
        run.require(step, "expected_status", allowed is None or status in allowed, f"status={status} {shown}")
    statuses = [status for status, _, _ in replies or []]
    run.require(step, "reply_present", kind == "garbage" or bool(statuses), shown)
    after = (world.tasks.snapshot(), world.claims.snapshot(), world.inbox.snapshot())
    run.require(step, "rejected_request_keeps_state", kind == "ok" or after == before)
    run.require(step, "spoof_counted", kind != "spoof" or world.spoof_attempts == spoofs + statuses.count(403), f"{spoofs}->{world.spoof_attempts}")
    _log_check(run, step, world)
    return statuses


def _scenario_http_fuzz(run: SimRun, rng: random.Random, root: Path) -> None:
    clock = VirtualClock()
    world, (seat, other) = make_world(root, "http", clock), rng.sample(SEATS, 2)
    server = make_server(world, 0, "127.0.0.1")
    try:
        for case in sorted(_http_cases(rng, seat, other), key=lambda _: rng.random()):
            clock.advance(0.5)
            run.note(["http_fuzz", case[0], _http_case(run, server, world, case)])
        drained = next((index for index in range(64) if world.dispatch(seat, "GET", "/rules")[0] == 429), None)
        run.require("http_fuzz.rate_limited", "bucket_drains", drained is not None)
        limited = ("rate_limited", "limited", _http("GET", "/tasks", [("Authorization", f"Bearer mem_token_{seat}")]))
        run.note(["http_fuzz", "rate_limited", drained, _http_case(run, server, world, limited)])
    finally:
        server.server_close()


def _wal_apply(world: CoordWorld, clock: VirtualClock, op: WalOp) -> tuple[int, Any]:
    dt, seat, kind, arg = op
    clock.advance(dt)
    if kind == "notice":
        return 200, world.add_notice(f"notice {arg}")
    held = [task for task in world.tasks.list("claimed") if task["holder"] == seat] if kind == "finish" else []
    if held:
        task = held[arg % len(held)]
        body = {"task_id": task["id"], "lease_id": task["lease_id"] - (arg % 5 == 0)}
        return world.dispatch(seat, "POST", f"/tasks/{('complete', 'renew', 'release', 'fail')[arg % 4]}", body)
    requests: dict[str, tuple[str, str, dict[str, Any], dict[str, str] | None]] = {
        "add": ("POST", "/tasks", {"id": f"t{arg % 40}", "title": f"task {arg}", "needs": [f"t{arg % 20}"] if arg % 3 == 0 else []}, None), "claim": ("POST", "/tasks/claim-next", {"ttl_sec": WAL_TTLS[arg % 3]}, None),
        "path": ("POST", "/claims/acquire", {"prefix": f"src/p{arg % 3}", "ttl_sec": WAL_TTLS[arg % 3]}, None), "spoof": ("POST", "/msg", {"text": "s", "from": SEATS[(SEATS.index(seat) + 1) % len(SEATS)]}, None),
        "msg": ("POST", "/msg", {"text": f"m{arg % 2}"}, {"X-Idempotency-Key": f"k{arg % 3}"}),
    }
    method, path, body, headers = requests.get(kind, ("GET", "/tasks?state=claimed", None, None))
    return world.dispatch(seat, method, path, body, headers=headers)


def _wal_script(rng: random.Random, count: int) -> list[WalOp]:
    ops = [(rng.choice(WAL_DTS), rng.choice(SEATS), rng.choice(WAL_KINDS), rng.randrange(1000)) for _ in range(count)]
    hot, at = rng.choice(SEATS), rng.randrange(count)
    return [*ops[:at], *((0.002, hot, "read", index) for index in range(WAL_CONFIG.rate_capacity + 6)), *ops[at:]]


def _counters(answer: tuple[int, Any]) -> tuple[tuple[int, Any], dict[str, int]]:
    status, body = answer
    if not isinstance(body, dict):
        return answer, {}
    drained, dropped = body.get("rate_limited_dropped"), body.get("dropped_count")
    counts = {str(seat): count for seat, count in drained.items()} if isinstance(drained, dict) else {}
    counts.update({"dropped_count": dropped} if isinstance(dropped, int) else {})
    return (status, {key: value for key, value in body.items() if key not in VOLATILE_COUNTERS}), counts


def _wal_point(run: SimRun, root: Path, ops: list[WalOp], live: CoordWorld, trace: list[tuple[int, str, float, dict[str, Any]]], answers: list[tuple[int, Any]], final: tuple[str, bytes], mode: str, cut_at: int, cut: int) -> None:
    (size, digest, now, snapshot), step, clock, copy = trace[cut_at], f"wal_crash.{mode}", VirtualClock(), root / f"crash_{mode}.jsonl"
    assert live.events_path is not None and size <= cut
    copy.write_bytes(final[1][:cut])
    clock.set(now)
    recovered, survived = _recover(run, step, copy, live, WAL_CONFIG, clock), copy.read_bytes()
    if recovered is None:
        return
    run.require(step, "recovered_log_is_prefix", survived == final[1][:size], f"cut={cut} kept={len(survived)} want={size}")
    run.require(step, "recovered_digest_equals_live", recovered.state_digest() == digest, str([key for key, value in recovered.state_snapshot().items() if value != snapshot.get(key)]))
    exact = True
    for index in range(cut_at, len(answers)):
        mine = _wal_apply(recovered, clock, ops[index]) if index < len(ops) else recovered.close()
        (masked, counts), (theirs, live_counts) = _counters(mine), _counters(answers[index])
        run.require(step, "continued_responses_equal", masked == theirs, f"{index} {mine} {answers[index]}")
        run.require(step, "recovered_drop_count_not_above_live", all(count <= live_counts.get(key, 0) for key, count in counts.items()), f"{counts} {live_counts}")
        exact = exact and mine == answers[index]
    run.require(step, "continued_digest_equal", not exact or recovered.state_digest() == final[0])
    run.require(step, "continued_log_equal", not exact or copy.read_bytes() == final[1])
    run.note(["wal_crash", mode, cut_at, exact, recovered.state_digest()])


def _scenario_wal_crash(run: SimRun, rng: random.Random, root: Path) -> None:
    clock = VirtualClock()
    world, ops = make_world(root, "live", clock, config=WAL_CONFIG), _wal_script(rng, rng.randrange(24, 36))
    trace, answers, unlogged = [(0, world.state_digest(), clock.now, world.state_snapshot())], [], []
    for index, op in enumerate(ops, start=1):
        answers.append(_wal_apply(world, clock, op))
        trace.append((world.log_bytes, world.state_digest(), clock.now, world.state_snapshot()))
        unlogged.extend([index] if trace[-1][0] == trace[-2][0] else [])
        run.require("wal_crash", "unlogged_429_keeps_digest", trace[-1][0] != trace[-2][0] or (answers[-1][0] == 429 and trace[-1][1] == trace[-2][1]), f"op={op} status={answers[-1][0]} changed={[key for key, value in trace[-1][3].items() if value != trace[-2][3].get(key)]}")
    run.require("wal_crash", "script_has_unlogged_429", bool(unlogged), str([status for status, _ in answers]))
    _log_check(run, "wal_crash", world)
    assert world.events_path is not None
    data = world.events_path.read_bytes()
    answers.append(world.close())
    final = (world.state_digest(), world.events_path.read_bytes())
    clean_at, torn_at = rng.choice(unlogged or [len(ops)]), rng.choice([index for index, row in enumerate(trace) if row[0] < len(data)])
    torn = trace[torn_at][0] + rng.randrange(1, data.find(b"\n", trace[torn_at][0]) - trace[torn_at][0] + 1)
    for mode, cut_at, cut in (("clean", clean_at, trace[clean_at][0]), ("torn", torn_at, torn), ("empty", 0, 0)):
        _wal_point(run, root, ops, world, trace, answers, final, mode, cut_at, cut)
    lines, flipped = data.split(b"\n")[:-1], bytearray(data)
    row = rng.randrange(len(lines) - 1)
    flipped[sum(len(line) + 1 for line in lines[:row]) + rng.randrange(len(lines[row]))] ^= 1 << rng.randrange(8)
    swapped = b"\n".join([*lines[:row], lines[row + 1], lines[row], *lines[row + 2 :]]) + b"\n"
    for name, blob, config in (("flipped_byte", bytes(flipped), WAL_CONFIG), ("reordered_line", swapped, WAL_CONFIG), ("config_changed", data, CoordConfig())):
        path, error = root / f"{name}.jsonl", ""
        path.write_bytes(blob)
        try:
            CoordWorld.recover_from_log(path, tokens=world.tokens, config=config, clock=VirtualClock())
        except ValueError as exc:
            error = str(exc)
        run.require(f"wal_crash.{name}", "bad_log_rejected", "wal_divergence" in error if name == "config_changed" else bool(error), error or "recovered without error")
    run.note(["wal_crash", [status for status, _ in answers], len(unlogged), final[0]])


def _scenario_log_overflow(run: SimRun, rng: random.Random, root: Path) -> None:
    step, cap, clock = "log_overflow", rng.randrange(2400, 6400), VirtualClock()
    config, first = CoordConfig(max_log_bytes=cap), (0, {})
    world = make_world(root, "overflow", clock, config=config)
    assert world.events_path is not None
    for _ in range(256):
        clock.advance(0.5)
        first = world.dispatch(rng.choice(SEATS), "POST", "/msg", {"text": "x" * rng.randrange(1, 700)})
        if first[0] == 507:
            break
    run.require(step, "overflow_returns_507", first == (507, {"error": "world_log_overflow", "log_intact": False}), str(first))
    data, kinds = world.events_path.read_bytes(), [event["kind"] for event in _log_check(run, step, world)]
    run.require(step, "single_overflow_marker_last", kinds.count("world.overflow") == 1 and kinds[-1:] == ["world.overflow"], str(kinds[-3:]))
    run.require(step, "intact_prefix_within_cap", data.rfind(b"\n", 0, len(data) - 1) + 1 <= cap)
    run.require(step, "marker_within_reserve", len(data) <= cap + codec.OVERFLOW_RESERVE, f"{len(data)} cap={cap}")
    digest = world.state_digest()
    for _ in range(rng.randrange(3, 8)):
        clock.advance(1.0)
        method, path, body = rng.choice(OVERFLOW_PROBES)
        status, _ = world.dispatch(rng.choice(SEATS), method, path, body)
        run.require(step, "fail_closed_status", status == 507, f"{path} status={status}")
        run.require(step, "fail_closed_state", world.state_digest() == digest and world.events_path.stat().st_size == len(data))
    status, res = world.close()
    run.require(step, "close_logs_after_overflow", status == 200 and res.get("closed") is True and res.get("log_intact") is False, str(res))
    final, copy = world.events_path.read_bytes(), root / "overflow_copy.jsonl"
    run.require(step, "log_within_total_reserve", len(data) < len(final) <= cap + codec.OVERFLOW_RESERVE + codec.ADMIN_CLOSE_RESERVE, f"{len(final)} cap={cap}")
    run.require(step, "close_is_last_event", [event["kind"] for event in _log_check(run, step, world)][-1:] == ["admin.close"])
    run.require(step, "closed_overflow_fails_closed", world.dispatch(rng.choice(SEATS), "GET", "/tasks")[0] == 507)
    copy.write_bytes(final)
    recovered = _recover(run, step, copy, world, config, clock)
    run.require(step, "recovered_digest_equal", recovered is not None and recovered.state_digest() == world.state_digest())
    run.require(step, "recovered_bytes_equal", copy.read_bytes() == final)
    run.note(["log_overflow", cap, len(kinds), world.state_digest()])


def _outcome(fn: Callable[..., Any], *args: Any) -> tuple[str, Any]:
    try:
        return "ok", fn(*args)
    except (TypeError, ValueError) as exc:
        return "err", type(exc).__name__


def _kit_compare(run: SimRun, rng: random.Random, kit: Any) -> None:
    step, pick = "chain_cross_check.kit", rng.choice
    values = [{1: "x"}, {"t": ("tuple", 1)}, json.loads("[" * 20 + "]" * 20), *({pick(JSON_KEYS): pick(JSON_SCALARS), pick(JSON_KEYS): [pick(JSON_SCALARS), {pick(JSON_KEYS): [[pick(JSON_SCALARS)]] * rng.randrange(3)}]} for _ in range(12))]
    for value in values:
        run.require(step, "kit_canonical_json_equal", _outcome(kit.canonical_json, value) == _outcome(codec.canonical_json, value), repr(value)[:200])
    dumped = [json.dumps(value).encode() for value in values[3:]]
    for raw in [*BYTE_SAMPLES, b'{"t":"' + b"a" * codec.MAX_BODY_BYTES + b'"}', *dumped, *(item[:cut] + bytes([rng.randrange(256)]) + item[cut + 1 :] for item in dumped for cut in (rng.randrange(len(item)),))]:
        run.require(step, "kit_parse_json_object_equal", _outcome(kit.parse_json_object, raw) == _outcome(codec.parse_json_object, raw), raw[:120].hex())
    for index in range(8):
        req, prev = pick((None, {"text": "x"}, {"n": float("nan")}, {"deep": [[[[[[1]]]]]]})), pick((codec.GENESIS_HASH, "f" * 64, "XYZ"))
        args = (index + 1, round(rng.uniform(0, 2000), 6), rng.randrange(50), pick((None, *SEATS)), pick(("msg", "tasks", "admin.close")), pick(("GET", "POST", "INTERNAL")), req, pick((200, 400, 429, 507)), {"ok": index}, prev)
        run.require(step, "kit_encode_event_equal", _outcome(kit.encode_event_record, *args) == _outcome(codec.encode_event_record, *args), repr(args)[:200])


def _scenario_chain_cross_check(run: SimRun, rng: random.Random, root: Path) -> None:
    step, clock, flag = "chain_cross_check", VirtualClock(), sys.dont_write_bytecode
    world = make_world(root, "chain", clock, config=WAL_CONFIG)
    for op in _wal_script(rng, rng.randrange(10, 18)):
        _wal_apply(world, clock, op)
    events, mode, prev, has_mac = _log_check(run, step, world), None, CHAIN_GENESIS, False
    for index, row in enumerate(events, start=1):
        mode, prev, has_mac, error = verify_event_row_chain(row, index, prev, mode, has_mac, True)
        run.require(step, "seatcore_row_verifies", error is None and mode is True and not has_mac, error or "")
    run.require(step, "seatcore_chain_head_matches", prev == world.prev_hash)
    spec = importlib.util.spec_from_file_location("coordkit_sim_kit_codec", Path(__file__).resolve().parents[1] / "muster" / "tasks" / "_kit_v2" / "codec.py")
    assert spec is not None and spec.loader is not None and world.events_path is not None
    kit, data = importlib.util.module_from_spec(spec), world.events_path.read_bytes()
    try:
        spec.loader.exec_module(kit)
    finally:
        sys.dont_write_bytecode = flag
    victim = rng.randrange(max(1, len(events)))
    tampered = [dict(event, status=299 if index == victim else event["status"]) for index, event in enumerate(events)]
    for label, value in (("log", events), ("tampered", tampered), ("empty", [])):
        run.require(step, "kit_verify_chain_equal", kit.verify_chain(value) == codec.verify_chain(value), label)
    run.require(step, "kit_parse_events_equal", _outcome(kit.parse_events_jsonl, data) == _outcome(codec.parse_events_jsonl, data))
    for event, line in zip(events, data.decode("utf-8").split("\n"), strict=False):
        run.require(step, "kit_canonical_matches_log", kit.canonical_json(event) == line == codec.canonical_json(event), line[:200])
    _kit_compare(run, rng, kit)
    run.note(["chain_cross_check", len(events), world.prev_hash])


FAULT_SCENARIOS: tuple[tuple[str, Scenario], ...] = (
    ("http_fuzz", _scenario_http_fuzz),
    ("wal_crash", _scenario_wal_crash),
    ("log_overflow", _scenario_log_overflow),
    ("chain_cross_check", _scenario_chain_cross_check),
)
