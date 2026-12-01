from __future__ import annotations

import contextlib
import itertools
import json
import random
from collections.abc import Callable, Mapping
from functools import partial
from pathlib import Path
from typing import Any, Protocol

from .codec import (
    ADMIN_CLOSE_RESERVE,
    MAX_WORLD_LOG_BYTES,
    OVERFLOW_RESERVE,
    canonical_json,
    parse_events_jsonl,
)
from .server import CoordWorld
from .tasks import TTL_MAX_SEC, TTL_MIN_SEC

Op = tuple[float, int, str, str, dict[str, Any] | None, str | None]
Answer = tuple[int, dict[str, Any]]
STEP_SEC, IDEM_HEADER, BYTE_FLIPS = 0.25, "X-Idempotency-Key", 8
MAX_WORLDS_PER_CHECK, MAX_SCRIPT_STEPS, MAX_BURST, MAX_PROBE_SEATS = 4, 64, 4096, 16
LOG_LIMIT, DTS = MAX_WORLD_LOG_BYTES + ADMIN_CLOSE_RESERVE + OVERFLOW_RESERVE, (0.25, 0.25, 0.5, 1.0, 2.0, 12.0)
WORDS = ("amber", "birch", "cedar", "delta", "ember", "fjord", "grove", "heron")
READS = ("/inbox", "/tasks", "/msgs?since=0", "/notices", "/dms", "/claims", "/tasks?state=ready")
OPS = ("task", "task", "claim", "complete", "msg", "dm", "path", "read", "read", "idem")
FROZEN_KEYS = ("tasks", "claims", "inbox", "idempotency")
LATE: tuple[tuple[str, str, dict[str, Any] | None], ...] = (("POST", "/msg", {"text": "late"}), ("POST", "/tasks", {"title": "late"}), ("POST", "/tasks/claim-next", {}), ("POST", "/claims/acquire", {"prefix": "late/path"}), ("GET", "/inbox", None), ("GET", "/tasks", None))
CHECK_NAMES = ("determinism", "seat_symmetry", "rate_limit_429", "idempotent_retry", "lease_fencing", "from_isolation", "wal_recovery", "freeze_410", "hash_chain")


class Clock(Protocol):
    def __call__(self) -> float: ...

    def advance(self, dt: float) -> None: ...


class _Verdict(Exception):
    def __init__(self, status: str, detail: str) -> None:
        super().__init__(detail)
        self.status, self.detail = status, detail


def _expect(ok: bool, detail: str, status: str = "fail") -> None:
    if not ok:
        raise _Verdict(status, detail)


def _want(answer: Answer, status: int, error: str | None, detail: str) -> dict[str, Any]:
    _expect(answer[0] == status and answer[1].get("error") == error, detail)
    return answer[1]


def _relabel(labels: Mapping[str, str], pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    return {labels.get(key, key): [labels.get(item, item) if isinstance(item, str) else item for item in value] if isinstance(value, list) else labels.get(value, value) if isinstance(value, str) else value for key, value in pairs}


def _first_diff(left: list[str], right: list[str]) -> int | None:
    return next((index for index, (a, b) in enumerate(itertools.zip_longest(left, right)) if a != b), None)


def _log(world: CoordWorld) -> bytes:
    _expect(world.events_path is not None, "the world writes no event log", "unmeasured")
    with Path(str(world.events_path)).open("rb") as stream:
        data = stream.read(LOG_LIMIT + 1)
    _expect(len(data) <= LOG_LIMIT, "the event log exceeds the log bound")
    return data


def _frozen(world: CoordWorld) -> str:
    snapshot = world.state_snapshot()
    return canonical_json({key: snapshot[key] for key in FROZEN_KEYS})


class _Probe:
    def __init__(self, factory: Callable[..., CoordWorld], base: Path, rng: random.Random, new_clock: Callable[[], Clock]) -> None:
        self.factory, self.base, self.rng, self.new_clock, self.built = factory, base, rng, new_clock, 0

    def world(self, steps: int = 0) -> tuple[CoordWorld, Clock, list[str]]:
        assert 0 <= self.built < MAX_WORLDS_PER_CHECK and 0 <= steps <= MAX_SCRIPT_STEPS
        directory, clock = self.base / f"world-{self.built}", self.new_clock()
        directory.mkdir(parents=True, exist_ok=True)
        world, self.built = self.factory(directory / "events.jsonl", clock), self.built + 1
        seats = list(world.seats)
        assert len(seats) >= 1
        if steps:
            self.run(world, clock, self.script(len(seats), steps), seats)
        return world, clock, seats

    def script(self, roles: int, steps: int) -> list[Op]:
        assert roles >= 1 and 1 <= steps <= MAX_SCRIPT_STEPS
        rng, made, ops = self.rng, list[tuple[str, int]](), list[Op]()
        for step in range(steps):
            role, word, dt, kind = rng.randrange(roles), rng.choice(WORDS), rng.choice(DTS), rng.choice(OPS)
            kind = "task" if kind in ("claim", "complete") and not made else kind
            made += [(f"t{step}-{word}", role)] if kind == "task" else []
            target, creator = made[-1] if kind == "task" else (rng.choice(made) if made else ("", role))
            claim = {"ttl_sec": rng.choice((10, 15, 300, 99_999))} | ({"from_actors": [creator]} if rng.random() < 0.7 else {})
            options: dict[str, tuple[int, str, str, dict[str, Any] | None, str | None]] = {
                "task": (role, "POST", "/tasks", {"tasks": [{"id": target, "title": f"{word} job"}]}, None),
                "claim": (role, "POST", "/tasks/claim-next", claim, None),
                "complete": (-1, "POST", "/tasks/complete", {"task_id": target, "lease_id": None, "result": {"note": word}}, None),
                "msg": (role, "POST", "/msg", {"text": f"{word} note {step}"}, None),
                "dm": (role, "POST", "/dm", {"to": (role + 1 + rng.randrange(max(1, roles - 1))) % roles, "text": f"{word} dm {step}"}, None),
                "path": (role, "POST", "/claims/acquire", {"prefix": f"src/{word}", "ttl_sec": rng.choice((10, 60))}, None),
                "idem": (role, "POST", "/msg", {"text": f"idem note {rng.randrange(2)}"}, f"key-{rng.randrange(3)}"),
                "read": (role, "GET", rng.choice(READS), None, None),
            }
            ops.append((dt, *options[kind]))
        assert len(ops) == steps
        return ops

    def run(self, world: CoordWorld, clock: Clock, script: list[Op], names: list[str]) -> list[str]:
        held, out = dict[str, tuple[Any, str]](), list[str]()
        for dt, role, method, path, template, key in script:
            lease, holder = held.get(str((template or {}).get("task_id")), (0, names[0]))
            body = None if template is None else {name: lease if name == "lease_id" else names[value] if name == "to" else [names[index] for index in value] if name == "from_actors" else value for name, value in template.items()}
            status, res = self.send(world, clock, holder if role < 0 else names[role], method, path, body, key, dt)
            if isinstance(task := res.get("task"), dict) and task.get("lease_id") is not None:
                held[str(task.get("id"))] = (task["lease_id"], str(task.get("holder")))
            out.append(canonical_json([status, res]))
        assert len(out) == len(script)
        return out

    def send(self, world: CoordWorld, clock: Clock, seat: str, method: str, path: str, body: dict[str, Any] | None = None, key: str | None = None, dt: float = STEP_SEC) -> Answer:
        clock.advance(dt)
        return world.dispatch(seat, method, path, body, headers={IDEM_HEADER: key} if key is not None else None)

    def determinism(self) -> str:
        (world_a, clock_a, seats), (world_b, clock_b, seats_b) = self.world(), self.world()
        script = self.script(len(seats), self.rng.randint(20, 32))
        _expect(seats == seats_b, "the factory built worlds with different seats")
        first = _first_diff(self.run(world_a, clock_a, script, seats), self.run(world_b, clock_b, script, seats))
        _expect(first is None, f"responses differ at request {first}")
        _expect(world_a.state_digest() == world_b.state_digest(), "state digests differ")
        _expect(_log(world_a) == _log(world_b), "event logs differ")
        return f"{len(script)} requests gave equal responses, state digests and {world_a.seq}-line logs"

    def seat_symmetry(self) -> str:
        (world_a, clock_a, seats), (world_b, clock_b, _) = self.world(), self.world()
        _expect(len(seats) >= 2, "seat symmetry needs at least 2 seats", "unmeasured")
        rotated, script = seats[1:] + seats[:1], self.script(len(seats), self.rng.randint(20, 32))
        out_a, out_b = self.run(world_a, clock_a, script, seats), self.run(world_b, clock_b, script, rotated)
        _expect([json.loads(item)[0] for item in out_a] == [json.loads(item)[0] for item in out_b], "status sequences differ under seat rotation")
        hook_a, hook_b = (partial(_relabel, {seat: f"<role {index}>" for index, seat in enumerate(names)}) for names in (seats, rotated))
        first = _first_diff([canonical_json(json.loads(item, object_pairs_hook=hook_a)) for item in out_a], [canonical_json(json.loads(item, object_pairs_hook=hook_b)) for item in out_b])
        _expect(first is None, f"responses differ under seat rotation at request {first}")
        return f"{len(script)} requests gave equal answers with {len(seats)} seat roles rotated"

    def rate_limit_429(self) -> str:
        world, clock, seats = self.world()
        capacity, window, hot, extra = world.config.rate_capacity, world.config.rate_window_sec, self.rng.choice(seats), self.rng.randint(2, 6)
        _expect(world.bucket is not None, "the world has no token bucket", "unmeasured")
        _expect(capacity <= MAX_BURST, f"rate capacity {capacity} exceeds the burst bound {MAX_BURST}", "unmeasured")
        burst = [world.dispatch(hot, "GET", "/tasks") for _ in range(capacity + extra)]
        _expect(all(status == 200 for status, _ in burst[:capacity]), "a request within capacity was refused")
        retries = [res.get("retry_after_sec") for status, res in burst[capacity:] if status == 429 and res.get("error") == "rate_limited"]
        _expect(len(retries) == extra and all(isinstance(retry, float) and retry > 0 for retry in retries), "a request beyond capacity was not refused with 429 rate_limited and a positive retry_after_sec")
        _expect(all(world.dispatch(seat, "GET", "/tasks")[0] == 200 for seat in seats if seat != hot), "a seat outside the burst was throttled")
        clock.advance(retry := float(retries[-1] or 0.0))
        _expect(world.dispatch(hot, "GET", "/tasks")[0] == 200, "the seat was not served after retry_after_sec")
        _expect(retry >= window or world.dispatch(hot, "GET", "/tasks")[0] == 429, "the seat was served twice after 1 retry_after_sec")
        lines = sum(1 for event in parse_events_jsonl(_log(world)) if event.get("seat") == hot and event.get("status") == 429)
        _expect(lines == 1, f"{lines} rate_limited log lines in 1 window, expected 1")
        return f"{capacity} served, {extra} refused with 1 log line, served again after {retry} s"

    def idempotent_retry(self) -> str:
        world, clock, seats = self.world()
        seat, key, text = self.rng.choice(seats), f"retry-{self.rng.randrange(10**6)}", f"{self.rng.choice(WORDS)} note {self.rng.randrange(1000)}"
        requests = (("/msg", {"text": text}, "/msgs?since=0", "messages"), ("/tasks", {"id": f"idem-{self.rng.randrange(1000)}"}, "/tasks", "tasks"))
        for path, body, listing, field in requests:
            first, again = (self.send(world, clock, seat, "POST", path, dict(body), f"{key}-{field}") for _ in range(2))
            _expect(first[0] == 200 and first == again, f"a retried POST {path} did not replay the first response")
            _expect(len(self.send(world, clock, seat, "GET", listing)[1].get(field, ())) == 1, f"a retried POST {path} took effect twice")
        _want(self.send(world, clock, seat, "POST", "/msg", {"text": f"{text} edited"}, f"{key}-messages"), 409, "idempotency_key_conflict", "a reused key with a new body was not refused with 409")
        return "retries replayed the first response with 1 effect and a changed body got 409"

    def lease_fencing(self) -> str:
        world, clock, seats = self.world()
        _expect(len(seats) >= 2, "lease fencing needs at least 2 seats", "unmeasured")
        (first, second), tid, ttl = self.rng.sample(seats, 2), f"lease-{self.rng.randrange(10**4)}", TTL_MIN_SEC + self.rng.randint(0, 50)
        _want(self.send(world, clock, first, "POST", "/tasks", {"id": tid}), 200, None, "task creation failed")
        old = _want(self.send(world, clock, first, "POST", "/tasks/claim", {"task_id": tid, "ttl_sec": TTL_MAX_SEC + self.rng.randint(1, 10**5)}), 200, None, "the first claim failed")["task"]
        _expect(isinstance(old["lease_id"], int) and old["expires_at"] == round(clock() + TTL_MAX_SEC, 6), "a TTL above the cap was not clamped")
        renewed = _want(self.send(world, clock, first, "POST", "/tasks/renew", {"task_id": tid, "lease_id": old["lease_id"], "ttl_sec": ttl}), 200, None, "renew failed")["task"]
        _expect(renewed["expires_at"] == round(clock() + ttl, 6), "renew did not set the requested TTL")
        clock.advance(ttl + self.rng.randint(0, 30))
        new = _want(self.send(world, clock, second, "POST", "/tasks/claim", {"task_id": tid, "from_actors": [first]}), 200, None, "the takeover claim failed")["task"]["lease_id"]
        _expect(isinstance(new, int) and new > old["lease_id"], "the takeover lease id is not strictly larger")
        for route in self.rng.sample(["/tasks/complete", "/tasks/renew"], 2):
            _want(self.send(world, clock, first, "POST", route, {"task_id": tid, "lease_id": old["lease_id"]}), 409, "stale_lease_fence", f"{route} with the expired lease was not fenced")
        _want(self.send(world, clock, second, "POST", "/tasks/complete", {"task_id": tid, "lease_id": new}), 200, None, "the new holder could not complete")
        return f"TTL clamped to {TTL_MAX_SEC} s, lease {old['lease_id']} fenced after takeover by lease {new}"

    def from_isolation(self) -> str:
        world, clock, seats = self.world()
        _expect(len(seats) >= 2, "from_actors isolation needs at least 2 seats", "unmeasured")
        (owner, other), ids = self.rng.sample(seats, 2), [f"iso{index}-{self.rng.choice(WORDS)}" for index in range(2)]
        _want(self.send(world, clock, owner, "POST", "/tasks", {"tasks": [{"id": tid} for tid in ids]}), 200, None, "task creation failed")
        idle = _want(self.send(world, clock, other, "POST", "/tasks/claim-next", {}), 200, None, "claim-next without from_actors failed")
        _expect(idle.get("task") is None, "claim-next handed another seat's task over without from_actors")
        _want(self.send(world, clock, other, "POST", "/tasks/claim", {"task_id": ids[1]}), 403, "untrusted_creator", "a direct claim of another seat's task was not refused with untrusted_creator")
        handed = _want(self.send(world, clock, other, "POST", "/tasks/claim-next", {"from_actors": [owner]}), 200, None, "claim-next with from_actors failed")
        _expect((handed.get("task") or {}).get("id") == ids[0], "claim-next with from_actors did not hand over the trusted task")
        _want(self.send(world, clock, other, "POST", "/tasks/claim", {"task_id": ids[1], "from_actors": [owner]}), 200, None, "a direct claim with from_actors was refused")
        return "tasks crossed seats only when from_actors named the creator"

    def wal_recovery(self) -> str:
        world, clock, seats = self.world(self.rng.randint(12, 24))
        live, replay_clock = _log(world), self.new_clock()
        tail, copy = live[:-1].rsplit(b"\n", 1)[-1], Path(f"{world.events_path}.recovered")
        copy.write_bytes(live + tail[: self.rng.randint(1, len(tail) - 1)])
        replay_clock.advance(clock() - replay_clock())
        recovered = type(world).recover_from_log(copy, tokens=world.tokens, config=world.config, clock=replay_clock)
        _expect(recovered.state_digest() == world.state_digest(), "the recovered state digest differs from the live world")
        _expect(_log(recovered) == live, "the recovered log is not byte-equal to the live log")
        probe = self.script(len(seats), 3)
        _expect(self.run(world, clock, probe, seats) == self.run(recovered, replay_clock, probe, seats), "the next requests diverged after recovery")
        _expect(_log(recovered) == _log(world) and recovered.state_digest() == world.state_digest(), "the worlds diverged after recovery")
        return f"a torn tail was dropped and {world.seq} log lines replayed byte for byte"

    def freeze_410(self) -> str:
        world, clock, seats = self.world(self.rng.randint(6, 12))
        before, probes = _frozen(world), self.rng.sample(LATE, len(LATE))
        _expect(_want(world.close(), 200, None, "close failed").get("closed") is True, "close did not report closed")
        for seat, (method, path, body) in itertools.product(seats[:MAX_PROBE_SEATS], probes):
            _want(self.send(world, clock, seat, method, path, body), 410, "world_closed", "a seat request after close was not refused with 410 world_closed")
        _expect(world.handle("POST", "/admin/close", None, {}, "10.0.0.2")[0] == 403, "a non-loopback admin close was not refused with 403")
        _expect(_frozen(world) == before, "task, claim, inbox or idempotency state changed after close")
        return f"{len(probes) * len(seats[:MAX_PROBE_SEATS])} late requests got 410 and remote close got 403"

    def hash_chain(self) -> str:
        world, _, _ = self.world(self.rng.randint(8, 16))
        data = _log(world)
        _expect(len(parse_events_jsonl(data)) == world.seq, "the verified log length differs from world.seq")
        for _ in range(BYTE_FLIPS):
            tampered = bytearray(data)
            tampered[self.rng.randrange(len(data))] ^= 1 << self.rng.randrange(8)
            with contextlib.suppress(ValueError):
                parse_events_jsonl(bytes(tampered))
                raise _Verdict("fail", "a 1-byte flip passed chain verification")
        return f"{world.seq} events verify and {BYTE_FLIPS} 1-byte flips were rejected"


def _measure(name: str, factory: Callable[..., CoordWorld], base: Path, rng: random.Random, new_clock: Callable[[], Clock]) -> tuple[str, str]:
    assert name in CHECK_NAMES
    try:
        detail = getattr(_Probe(factory, base, rng, new_clock), name)()
    except _Verdict as verdict:
        return verdict.status, verdict.detail
    assert isinstance(detail, str)
    return "pass", detail


PROTOCOL_CHECKS: tuple[tuple[str, Callable[[Callable[..., CoordWorld], Path, random.Random, Callable[[], Clock]], tuple[str, str]]], ...] = tuple((name, partial(_measure, name)) for name in CHECK_NAMES)
