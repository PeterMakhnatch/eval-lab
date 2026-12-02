from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from ._sim_barriers import BARRIER_SCENARIOS
from ._sim_deadlock import DEADLOCK_SCENARIOS
from ._sim_faults import FAULT_SCENARIOS, SEATS, Scenario, SimRun, SimViolation
from ._sim_fencing import FENCING_SCENARIOS
from ._sim_pool_locks import POOL_LOCK_SCENARIOS
from ._sim_rfc4299 import RFC4299_SCENARIOS
from ._sim_sagas import SAGA_SCENARIOS
from ._sim_shakeouts import SHAKEOUT_SCENARIOS
from ._sim_walks import CORE_SCENARIOS, EPS, _Ctx
from .server import CoordConfig

REGRESSIONS = Path(__file__).with_name("sim_regressions.json")
FIXED_SEEDS = (0, 1, 2, 7, 42)
MAX_SEED, MAX_REGRESSIONS, DEFAULT_HUNT_SEED, MAX_HUNT_SEEDS = 2**64 - 1, 4096, 0x5EED, 1_000_000
TEXTS: tuple[tuple[Any, str | None], ...] = (("hello", "hello"), ("  pad  ", "pad"), ("", None), (7, None), ("x" * 2001, None))
WAITS = ("0", "0.5", "2", "9", "100", "abc", "-1", "1e400")


class _InboxModel:
    def __init__(self) -> None:
        self.msgs, self.dms, self.board, self.dm = list[str](), list[str](), dict.fromkeys(SEATS, 0), dict.fromkeys(SEATS, 0)

    def mine(self, seat: str) -> list[int]:
        return [index for index, to in enumerate(self.dms, 1) if to == seat]

    def unread(self, seat: str) -> tuple[int, int]:
        return sum(1 for index, sender in enumerate(self.msgs, 1) if index > self.board[seat] and sender != seat), sum(index > self.dm[seat] for index in self.mine(seat))

    def pending(self, seat: str, stream: str, since: int) -> bool:
        mine = self.mine(seat)
        return {"msgs": len(self.msgs) > since, "dms": any(index > since for index in mine)}.get(stream, len(self.msgs) > self.board[seat] or any(index > self.dm[seat] for index in mine))

    def read(self, seat: str, stream: str, since: int) -> dict[str, Any]:
        mine, board, dm = self.mine(seat), self.board[seat], self.dm[seat]
        if stream == "msgs":
            self.board[seat] = max(board, len(self.msgs)) if since <= board else board
            return {"messages": list(range(since + 1, len(self.msgs) + 1)), "read_cursor": self.board[seat], "unread_count": self.unread(seat)[0]}
        if stream == "dms":
            self.dm[seat] = max([dm, *mine]) if since <= dm else dm
            return {"dms": [index for index in mine if index > since], "dm_cursor": self.dm[seat], "unread_dms": self.unread(seat)[1]}
        self.board[seat], self.dm[seat] = max(board, len(self.msgs)), max([dm, *mine])
        return {"messages": list(range(board + 1, len(self.msgs) + 1)), "dms": [index for index in mine if index > dm], "cursors": {"board": self.board[seat], "dm": self.dm[seat], "notice": 0}}


def _inbox_walk(run: SimRun, rng: random.Random, root: Path) -> None:
    max_wait, model, last = rng.choice((1.0, 5.0)), _InboxModel(), ({}, {})
    ctx = _Ctx(run, root, "inbox_walk", config=CoordConfig(rate_capacity=0, max_wait_sec=max_wait, unread_guard_kinds=("noop",)), waiter=True)
    for _ in range(rng.randint(80, 110)):
        seat, phase = rng.choice(SEATS), rng.choices(("post", "dm", "read", "rules"), weights=(3, 3, 6, 1))[0]
        if phase == "read":
            stream, poll = rng.choice(("msgs", "dms", "inbox")), rng.random() < 0.5
            raw_since = rng.choice((0, len(model.msgs), len(model.dms) + 1, rng.randint(0, len(model.msgs) + 2), "abc", "-1"))
            since, raw_wait, step, count = raw_since if isinstance(raw_since, int) else 0, rng.choice(WAITS) if poll else None, f"inbox_walk.{'poll' if poll else 'read'}", len(ctx.waits)
            value = float(raw_wait) if raw_wait is not None and re.fullmatch(r"[0-9.e+-]+", raw_wait) else (0.0 if raw_wait is None else math.nan)
            valid, wait = math.isfinite(value) and value >= 0, min(value, max_wait)
            expect_waits = [wait] if valid and wait > 0 and not model.pending(seat, stream, since) else []
            status, out = ctx.req("poll" if poll else "read", seat, "GET", f"/{stream}?since={raw_since}" + (f"&wait_seconds={raw_wait}" if raw_wait is not None else ""))
            waits = ctx.waits[count:]
            run.require(step, "long_poll_virtual_wait", len(waits) == len(expect_waits) and all(abs(got - want) <= EPS for got, want in zip(waits, expect_waits, strict=True)), f"waits={waits} expect={expect_waits}")
            run.require(step, "long_poll_bounded", all(got <= max_wait + EPS for got in waits))
            want = model.read(seat, stream, since) if valid else {"error": "invalid_wait_seconds"}
            got = {key: ([item.get("id") for item in value] if key in ("messages", "dms") else value) for key, value in out.items() if key in want}
            run.require(step, "inbox_model_matches" if valid else "invalid_wait_refused", status == (200 if valid else 400) and got == want, f"got={got} want={want}")
            run.require(step, "dm_privacy", all(item.get("to") == seat for item in out.get("dms", [])))
        elif phase == "rules":
            status, out = ctx.req("rules", seat, "GET", "/rules")
            run.require("inbox_walk.rules", "unread_count_matches", status == 200 and out.get("unread_count") == sum(model.unread(seat)), f"got={out.get('unread_count')}")
        else:
            (raw, text), direct = rng.choice(TEXTS), phase == "dm"
            to = rng.choice((*[other for other in SEATS if other != seat], seat, "zz", None)) if direct else None
            err = "invalid_recipient" if direct and (to not in SEATS or to == seat) else None if text is not None else "invalid_text"
            status, out = ctx.req(phase, seat, "POST", f"/{'dm' if direct else 'msg'}", {"text": raw, "to": to} if direct else {"text": raw})
            (model.dms if direct else model.msgs).extend([str(to) if direct else seat] if err is None else [])
            want = {"id": len(model.dms if direct else model.msgs), "from": seat, "text": text} | ({"to": to} if direct else {})
            ok = status != 200 and out.get("error") == err if err else status == 200 and {key: out.get(key) for key in want} == want
            run.require(f"inbox_walk.{phase}", "inbox_post_matches", ok, f"expected={err} status={status} error={out.get('error')}")
        inbox = ctx.world.state_snapshot()["inbox"]
        board, dm = inbox["read_cursor"], inbox["dm_cursor"]
        monotonic = all(board[name] >= last[0].get(name, 0) and dm[name] >= last[1].get(name, 0) for name in SEATS)
        run.require(f"inbox_walk.{phase}", "inbox_cursor_monotonic", monotonic and board == model.board and dm == model.dm, f"board={board} dm={dm}")
        last = (dict(board), dict(dm))
    ctx.finish()


SCENARIOS: tuple[tuple[str, Scenario], ...] = (
    *CORE_SCENARIOS,
    ("inbox_walk", _inbox_walk),
    *FAULT_SCENARIOS,
    *SHAKEOUT_SCENARIOS,
    *RFC4299_SCENARIOS,
    *BARRIER_SCENARIOS,
    *SAGA_SCENARIOS,
    *DEADLOCK_SCENARIOS,
    *FENCING_SCENARIOS,
    *POOL_LOCK_SCENARIOS,
)
assert len({name for name, _ in SCENARIOS}) == len(SCENARIOS)


def _run_seed(seed: int) -> SimRun:
    run = SimRun(seed)
    assert 0 <= seed <= MAX_SEED
    with tempfile.TemporaryDirectory(prefix="coordkit-sim-") as tmp:
        for name, scenario in SCENARIOS:
            run.scenarios += 1
            (Path(tmp) / name).mkdir()
            try:
                scenario(run, random.Random(f"{seed}:{name}"), Path(tmp) / name)
            except Exception as exc:
                run.require(name, "no_unhandled_exception", False, repr(exc))
    return run


def _digest(run: SimRun) -> str:
    return hashlib.sha256(json.dumps(run.digest_items, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()


def _matches(violation: SimViolation, row: dict[str, Any]) -> bool:
    return (violation.seed, violation.step, violation.invariant) == (row["seed"], row["step"], row["invariant"])


def _regressions() -> list[dict[str, Any]]:
    rows = json.loads(REGRESSIONS.read_text(encoding="utf-8"))
    assert isinstance(rows, list) and len(rows) <= MAX_REGRESSIONS and all(isinstance(row, dict) and set(row) == {"seed", "step", "invariant", "known"} and type(row["known"]) is bool and type(row["seed"]) is int and 0 <= row["seed"] <= MAX_SEED and all(isinstance(row[key], str) and row[key] for key in ("step", "invariant")) for row in rows)
    return rows


def _check() -> int:
    started, rows, digests = time.monotonic(), _regressions(), dict[int, str]()
    seeds = list(dict.fromkeys((*(row["seed"] for row in rows), *FIXED_SEEDS)))
    scenarios = checks = unexpected = known = 0
    for seed in [*seeds, FIXED_SEEDS[0]]:
        result = _run_seed(seed)
        scenarios, checks = scenarios + result.scenarios, checks + result.checks
        if seed in digests:
            result.violations = []
            result.require("runner", "replay_determinism", digests[seed] == _digest(result), f"seed={seed}")
        digests[seed] = _digest(result)
        for violation in result.violations:
            hit = any(row["known"] and _matches(violation, row) for row in rows)
            known, unexpected = known + int(hit), unexpected + int(not hit)
            print(f"{'Known regression' if hit else 'Failure'}: {violation.format()}", file=sys.stdout if hit else sys.stderr)
    print(f"Seeds run: {len(seeds)} (+1 replay). Scenarios: {scenarios}. Invariants checked: {checks}. "
          f"Unexpected violations: {unexpected}. Known violations: {known}. Time: {time.monotonic() - started:.2f} s.")
    return int(unexpected > 0)


def _hunt(seconds: int, start_seed: int) -> int:
    started, chooser, seed, rows, explored = time.monotonic(), random.Random(start_seed), start_seed, _regressions(), 0
    for explored in range(1, MAX_HUNT_SEEDS + 1):
        new = [violation for violation in _run_seed(seed).violations if not any(_matches(violation, row) for row in rows)]
        if new:
            for violation in new:
                rows += [] if any(_matches(violation, row) for row in rows) else [{"seed": violation.seed, "step": violation.step, "invariant": violation.invariant, "known": False}]
                print(f"Failure: {violation.format()}", file=sys.stderr)
            assert len(rows) <= MAX_REGRESSIONS
            with tempfile.TemporaryDirectory(prefix=".sim-regressions-", dir=REGRESSIONS.parent) as directory:
                (Path(directory) / REGRESSIONS.name).write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")
                (Path(directory) / REGRESSIONS.name).replace(REGRESSIONS)
            print(f"Seeds explored: {explored}. Recorded violations: {len(new)}. Start seed: {start_seed}.")
            return 1
        if time.monotonic() - started >= seconds:
            break
        seed = chooser.getrandbits(64)
    print(f"Seeds explored: {explored}. No new violations. Start seed: {start_seed}. Time: {time.monotonic() - started:.2f} s.")
    return 0


def _replay(seed: int) -> int:
    result = _run_seed(seed)
    sys.stderr.write("".join(f"Failure: {violation.format()}\n" for violation in result.violations))
    print(f"Seed: {seed}. Scenarios: {result.scenarios}. Invariants checked: {result.checks}. Violations: {len(result.violations)}. Digest: {_digest(result)}.")
    return int(bool(result.violations))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m coordkit.sim")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check", help="replay fixed and recorded seeds")
    hunt = commands.add_parser("hunt", help="search for and record new violations")
    hunt.add_argument("--seconds", type=int, required=True)
    hunt.add_argument("--start-seed", type=int, default=DEFAULT_HUNT_SEED)
    commands.add_parser("replay", help="replay a single seed").add_argument("seed", type=int)
    args = parser.parse_args(argv)
    if not (1 <= getattr(args, "seconds", 1) <= 86_400 and all(0 <= getattr(args, name, 0) <= MAX_SEED for name in ("seed", "start_seed"))):
        parser.error("use --seconds between 1 and 86400 and unsigned 64-bit seeds")
    return _check() if args.command == "check" else _hunt(args.seconds, args.start_seed) if args.command == "hunt" else _replay(args.seed)


if __name__ == "__main__":
    raise SystemExit(main())
