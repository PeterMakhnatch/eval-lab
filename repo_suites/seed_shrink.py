from __future__ import annotations

import argparse
import json
import random
import re
import sys
from collections.abc import Callable, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from io import StringIO
from pathlib import Path
from typing import Any

from .rt_common import canon, sha256_text

SCHEMA = 1
POLICIES = ("fresh-key", "no-retry", "budget", "exactly-once")
PHASES = ("before", "after")
FAULT_FIELDS = ("seat", "route", "key", "phase")
DEFAULT_ROUTES = ("/queue/items", "/queue/complete")
DEFAULT_POLICY = "fresh-key"
DEFAULT_SEATS = 2
DEFAULT_STEPS = 64
DEFAULT_PER_MILLE = 300
DEFAULT_BUDGET = 2
DEFAULT_MAX_TESTS = 512
MAX_SEATS = 8
MAX_STEPS = 512
MAX_BUDGET = 16
MAX_ROUTES = 8
MAX_ATTEMPTS = 4
MAX_TESTS = 4096
MAX_FAULTS = MAX_STEPS * MAX_ATTEMPTS
MAX_ROUNDS = MAX_FAULTS * 16
MAX_SCHEDULE_BYTES = 1 << 20
KEY_RE = re.compile(r"[A-Za-z0-9._:-]{1,64}\Z")
ROUTE_RE = re.compile(r"/[A-Za-z0-9._/-]{1,63}\Z")

Fault = tuple[str, str, str, str]
Schedule = tuple[Fault, ...]
Chooser = Callable[[str, str, str], str | None]
Violation = tuple[int, str]


@dataclass(frozen=True)
class Config:
    seed: int
    policy: str = DEFAULT_POLICY
    seats: int = DEFAULT_SEATS
    steps: int = DEFAULT_STEPS
    per_mille: int = DEFAULT_PER_MILLE
    budget: int = DEFAULT_BUDGET
    routes: tuple[str, ...] = DEFAULT_ROUTES

    def __post_init__(self) -> None:
        assert self.seed >= 0 and self.policy in POLICIES
        assert 1 <= self.seats <= MAX_SEATS and 1 <= self.steps <= MAX_STEPS
        assert 0 <= self.per_mille <= 1000 and 0 <= self.budget <= MAX_BUDGET
        assert 0 < len(self.routes) <= MAX_ROUTES
        assert all(ROUTE_RE.fullmatch(route) for route in self.routes)
        if len(set(self.routes)) != len(self.routes):
            raise ValueError("routes must be unique")

    def seat_names(self) -> tuple[str, ...]:
        return tuple(f"s{index}" for index in range(self.seats))

    def as_dict(self) -> dict[str, Any]:
        return {
            "seed": self.seed, "policy": self.policy, "seats": self.seats, "steps": self.steps,
            "per_mille": self.per_mille, "budget": self.budget, "routes": list(self.routes),
        }


@dataclass(frozen=True)
class Outcome:
    faults: Schedule
    violations: tuple[Violation, ...]
    digest: str


@dataclass
class _Hub:
    chooser: Chooser
    effects: list[int]
    idem: dict[tuple[str, str, str], bool] = field(default_factory=dict)
    fired: list[Fault] = field(default_factory=list)


@dataclass
class _Probe:
    cfg: Config
    signature: str
    max_tests: int
    tests: int = 0
    cache_hits: int = 0
    cache: dict[Schedule, bool] = field(default_factory=dict)

    def fails(self, schedule: Schedule) -> bool | None:
        if schedule in self.cache:
            self.cache_hits += 1
            return self.cache[schedule]
        if self.tests >= self.max_tests:
            return None
        self.tests += 1
        outcome = simulate(self.cfg, schedule_chooser(schedule))
        result = any(kind == self.signature for _, kind in outcome.violations)
        self.cache[schedule] = result
        assert len(self.cache) <= self.max_tests + 1
        return result


def seed_phase(seed: int, per_mille: int, seat: str, route: str, key: str) -> str | None:
    digest = sha256_text(f"{seed}|{seat}|{route}|{key}")
    if int(digest[:8], 16) % 1000 >= per_mille:
        return None
    return "after" if int(digest[8:10], 16) % 2 == 0 else "before"


def seed_chooser(cfg: Config) -> Chooser:
    return lambda seat, route, key: seed_phase(cfg.seed, cfg.per_mille, seat, route, key)


def schedule_chooser(schedule: Schedule) -> Chooser:
    table = {(seat, route, key): phase for seat, route, key, phase in schedule}
    assert len(table) == len(schedule) <= MAX_FAULTS
    return lambda seat, route, key: table.get((seat, route, key))


def _post(hub: _Hub, seat: str, route: str, key: str, op: int) -> bool:
    ident = (seat, route, key)
    if hub.idem.get(ident):
        return True
    phase = None if ident in hub.idem else hub.chooser(seat, route, key)
    assert phase is None or phase in PHASES
    hub.idem[ident] = False
    if phase == "before":
        hub.fired.append((seat, route, key, phase))
        return False
    hub.effects[op] += 1
    hub.idem[ident] = True
    if phase == "after":
        hub.fired.append((seat, route, key, phase))
        return False
    return True


def _client(cfg: Config, hub: _Hub, budgets: dict[str, int], op: int, seat: str, route: str) -> bool:
    base = f"op{op:04d}"
    key = base
    for attempt in range(1, MAX_ATTEMPTS + 1):
        if _post(hub, seat, route, key, op):
            return True
        if cfg.policy == "no-retry":
            return False
        if cfg.policy == "budget":
            if budgets[seat] == 0:
                return False
            budgets[seat] -= 1
        if cfg.policy == "fresh-key":
            key = f"{base}.r{attempt}"
    return False


def _violation(op: int, count: int, acked: bool) -> Violation | None:
    assert count >= 0 and (count > 0 or not acked)
    if count > 1:
        return op, "duplicate_effect"
    if count == 0:
        return op, "lost_effect"
    return None if acked else (op, "unacked_effect")


def simulate(cfg: Config, chooser: Chooser) -> Outcome:
    rng = random.Random(cfg.seed)
    hub = _Hub(chooser, [0] * cfg.steps)
    budgets = dict.fromkeys(cfg.seat_names(), cfg.budget)
    acked: list[bool] = []
    for op in range(cfg.steps):
        seat = f"s{rng.randrange(cfg.seats)}"
        route = cfg.routes[rng.randrange(len(cfg.routes))]
        acked.append(_client(cfg, hub, budgets, op, seat, route))
    assert len(hub.fired) <= cfg.steps * MAX_ATTEMPTS
    rows = (_violation(op, hub.effects[op], acked[op]) for op in range(cfg.steps))
    violations = tuple(row for row in rows if row is not None)
    faults = tuple(hub.fired)
    payload = {"faults": faults, "effects": hub.effects, "acked": acked, "violations": violations}
    return Outcome(faults, violations, sha256_text(canon(payload)))


def _chunks(items: Schedule, count: int) -> list[Schedule]:
    assert 0 < count <= len(items)
    size, extra = divmod(len(items), count)
    result: list[Schedule] = []
    start = 0
    for index in range(count):
        end = start + size + (1 if index < extra else 0)
        result.append(items[start:end])
        start = end
    assert start == len(items)
    return result


def _first_failing(probe: _Probe, candidates: Sequence[Schedule]) -> tuple[Schedule | None, bool]:
    for candidate in candidates:
        result = probe.fails(candidate)
        if result is None:
            return None, True
        if result:
            return candidate, False
    return None, False


def ddmin(probe: _Probe, items: Schedule) -> tuple[Schedule, bool]:
    current, count = items, 2
    for _ in range(MAX_ROUNDS):
        if len(current) < 2:
            return current, False
        count = min(count, len(current))
        chunks = _chunks(current, count)
        subset, exhausted = _first_failing(probe, chunks)
        if exhausted:
            return current, True
        if subset is not None:
            current, count = subset, 2
            continue
        complements = [] if count == 2 else [
            tuple(fault for other, chunk in enumerate(chunks) if other != index for fault in chunk)
            for index in range(count)
        ]
        subset, exhausted = _first_failing(probe, complements)
        if exhausted:
            return current, True
        if subset is not None:
            current, count = subset, max(count - 1, 2)
            continue
        if count == len(current):
            return current, False
        count = min(2 * count, len(current))
    raise AssertionError("ddmin round bound exceeded")


def _fault_rows(schedule: Schedule) -> list[dict[str, str]]:
    return [dict(zip(FAULT_FIELDS, fault, strict=True)) for fault in schedule]


def _report(
    cfg: Config, source: str, original: Schedule, baseline: Outcome, probe: _Probe | None,
    minimal: Schedule, exhausted: bool,
) -> dict[str, Any]:
    replay = simulate(cfg, schedule_chooser(minimal))
    signature = None if probe is None else probe.signature
    reproduces = signature is not None and any(kind == signature for _, kind in replay.violations)
    failing = signature is not None
    return {
        "schema": SCHEMA,
        "config": cfg.as_dict(),
        "source": source,
        "failing": failing,
        "signature": signature,
        "original": {
            "faults": len(original), "fired": len(baseline.faults),
            "violations": len(baseline.violations), "digest": baseline.digest,
        },
        "minimal": _fault_rows(minimal),
        "minimal_count": len(minimal),
        "removed": len(original) - len(minimal) if failing else 0,
        "tests": 0 if probe is None else probe.tests,
        "cache_hits": 0 if probe is None else probe.cache_hits,
        "max_tests": 0 if probe is None else probe.max_tests,
        "exhausted": exhausted,
        "one_minimal": failing and not exhausted,
        "replay": {"digest": replay.digest, "violations": [list(row) for row in replay.violations],
                   "reproduces": reproduces},
        "ok": failing and not exhausted and reproduces,
    }


def shrink(cfg: Config, max_tests: int = DEFAULT_MAX_TESTS, schedule: Schedule | None = None) -> dict[str, Any]:
    assert 1 <= max_tests <= MAX_TESTS
    assert simulate(cfg, schedule_chooser(())).violations == ()
    seeded = simulate(cfg, seed_chooser(cfg))
    original = seeded.faults if schedule is None else schedule
    assert len(original) <= MAX_FAULTS
    baseline = simulate(cfg, schedule_chooser(original))
    if schedule is None:
        assert baseline.digest == seeded.digest, "recorded fault schedule does not replay the seed"
    source = "seed" if schedule is None else "schedule"
    if not baseline.violations:
        return _report(cfg, source, original, baseline, None, (), False)
    probe = _Probe(cfg, baseline.violations[0][1], max_tests)
    probe.cache[original] = True
    minimal, exhausted = ddmin(probe, original)
    assert probe.tests <= max_tests and len(minimal) <= len(original)
    return _report(cfg, source, original, baseline, probe, minimal, exhausted)


def _parse_fault(row: Any, cfg: Config) -> Fault:
    if not isinstance(row, dict) or set(row) != set(FAULT_FIELDS):
        raise ValueError(f"schedule: each fault needs exactly {', '.join(FAULT_FIELDS)}")
    values = tuple(row[name] for name in FAULT_FIELDS)
    if not all(isinstance(value, str) for value in values):
        raise ValueError("schedule: fault fields must be strings")
    seat, route, key, phase = values
    if seat not in cfg.seat_names() or route not in cfg.routes:
        raise ValueError(f"schedule: unknown seat or route in fault {seat} {route}")
    if phase not in PHASES or not KEY_RE.fullmatch(key):
        raise ValueError(f"schedule: bad phase or key in fault {key} {phase}")
    return seat, route, key, phase


def load_schedule(path: Path, cfg: Config) -> Schedule:
    raw = path.read_bytes()
    if len(raw) > MAX_SCHEDULE_BYTES:
        raise ValueError(f"schedule: file is larger than {MAX_SCHEDULE_BYTES} bytes")
    data = json.loads(raw.decode("utf-8"))
    if isinstance(data, dict):
        if data.get("config") != cfg.as_dict():
            raise ValueError("schedule: report config differs from the command options")
        data = data.get("minimal")
    if not isinstance(data, list) or len(data) > MAX_FAULTS:
        raise ValueError(f"schedule: expected a list of at most {MAX_FAULTS} faults")
    faults = tuple(_parse_fault(row, cfg) for row in data)
    if len({fault[:3] for fault in faults}) != len(faults):
        raise ValueError("schedule: duplicate fault for one seat, route and key")
    return faults


def _bounded_int(low: int, high: int) -> Callable[[str], int]:
    def parse(raw: str) -> int:
        try:
            value = int(raw)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"must be an integer in [{low}, {high}]") from exc
        if not low <= value <= high:
            raise argparse.ArgumentTypeError(f"must be an integer in [{low}, {high}]")
        return value

    return parse


def _route(raw: str) -> str:
    if not ROUTE_RE.fullmatch(raw):
        raise argparse.ArgumentTypeError("must look like /queue/items")
    return raw


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.seed_shrink",
        description="Shrink a failing DST fault seed to a minimal bounded fault schedule.",
    )
    parser.add_argument("--seed", type=_bounded_int(0, 2**63 - 1), required=True)
    parser.add_argument("--policy", choices=POLICIES, default=DEFAULT_POLICY)
    parser.add_argument("--seats", type=_bounded_int(1, MAX_SEATS), default=DEFAULT_SEATS)
    parser.add_argument("--steps", type=_bounded_int(1, MAX_STEPS), default=DEFAULT_STEPS)
    parser.add_argument("--per-mille", type=_bounded_int(0, 1000), default=DEFAULT_PER_MILLE)
    parser.add_argument("--budget", type=_bounded_int(0, MAX_BUDGET), default=DEFAULT_BUDGET)
    parser.add_argument("--route", type=_route, action="append", help="faultable route (repeatable)")
    parser.add_argument("--max-tests", type=_bounded_int(1, MAX_TESTS), default=DEFAULT_MAX_TESTS)
    parser.add_argument("--schedule", type=Path, help="shrink this fault list or prior report instead")
    parser.add_argument("--strict", action="store_true", help="exit 1 unless a 1-minimal schedule reproduces")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _config(args: argparse.Namespace) -> Config:
    routes = DEFAULT_ROUTES if args.route is None else tuple(args.route)
    if len(routes) > MAX_ROUTES:
        raise ValueError(f"at most {MAX_ROUTES} routes")
    return Config(args.seed, args.policy, args.seats, args.steps, args.per_mille, args.budget, routes)


def format_text(report: dict[str, Any]) -> str:
    cfg, original, replay = report["config"], report["original"], report["replay"]
    lines = [
        f"seed_shrink seed={cfg['seed']} policy={cfg['policy']} source={report['source']} "
        f"failing={report['failing']} signature={report['signature']}",
        f"original faults={original['faults']} fired={original['fired']} violations={original['violations']}",
        f"minimal faults={report['minimal_count']} removed={report['removed']} tests={report['tests']} "
        f"cache_hits={report['cache_hits']} exhausted={report['exhausted']} one_minimal={report['one_minimal']}",
    ]
    lines.extend(
        f"fault seat={row['seat']} route={row['route']} key={row['key']} phase={row['phase']}"
        for row in report["minimal"]
    )
    lines.append(f"replay reproduces={replay['reproduces']} digest={replay['digest']}")
    lines.append(f"ok={report['ok']}")
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        cfg = _config(args)
        schedule = None if args.schedule is None else load_schedule(args.schedule, cfg)
        report = shrink(cfg, args.max_tests, schedule)
        text = canon(report) + "\n" if args.json else format_text(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    sys.stdout.write(text)
    return int(args.strict and not report["ok"])


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _failing_seed(policy: str, budget: int = DEFAULT_BUDGET) -> Config:
    for seed in range(64):
        cfg = Config(seed, policy, budget=budget)
        if simulate(cfg, seed_chooser(cfg)).violations:
            return cfg
    raise AssertionError(f"no failing seed for {policy}")


def _still_fails(cfg: Config, schedule: Schedule, signature: str) -> bool:
    outcome = simulate(cfg, schedule_chooser(schedule))
    return any(kind == signature for _, kind in outcome.violations)


def _dst_model() -> None:
    for policy in POLICIES:
        quiet = Config(5, policy, per_mille=0)
        outcome = simulate(quiet, seed_chooser(quiet))
        assert outcome.faults == () and outcome.violations == ()
        noisy = Config(5, policy, per_mille=1000)
        loud = simulate(noisy, seed_chooser(noisy))
        assert len(loud.faults) >= noisy.steps
        assert all(seed_phase(5, 1000, *fault[:3]) == fault[3] for fault in loud.faults)
        assert simulate(noisy, schedule_chooser(loud.faults)).digest == loud.digest
    safe = Config(5, "exactly-once", per_mille=1000)
    outcome = simulate(safe, seed_chooser(safe))
    assert len(outcome.faults) == safe.steps and outcome.violations == ()
    assert seed_phase(1, 0, "s0", "/queue/items", "op0000") is None
    assert _chunks(tuple(("s0", "/r", f"k{n}", "after") for n in range(5)), 3)[0][-1][2] == "k1"


def _dst_shrink() -> Schedule:
    cfg = _failing_seed("fresh-key")
    report = shrink(cfg)
    assert report["ok"] and report["one_minimal"] and report["replay"]["reproduces"]
    assert canon(shrink(cfg)) == canon(report)
    original = simulate(cfg, seed_chooser(cfg)).faults
    minimal = tuple(tuple(row[name] for name in FAULT_FIELDS) for row in report["minimal"])
    assert 0 < len(minimal) <= len(original) and set(minimal) <= set(original)
    assert [original.index(fault) for fault in minimal] == sorted(original.index(fault) for fault in minimal)
    signature = report["signature"]
    assert _still_fails(cfg, minimal, signature)
    for index in range(len(minimal)):
        assert not _still_fails(cfg, minimal[:index] + minimal[index + 1:], signature)
    again = shrink(cfg, schedule=minimal)
    assert again["minimal"] == report["minimal"] and again["removed"] == 0 and again["ok"]
    dead = ("s0", cfg.routes[0], "op0999", "before")
    padded = shrink(cfg, schedule=(dead, *minimal))
    assert padded["minimal"] == report["minimal"] and padded["removed"] == 1
    for budget in (0, DEFAULT_BUDGET):
        limited = _failing_seed("budget", budget)
        result = shrink(limited)
        assert result["ok"] and result["minimal_count"] == budget + 1
        assert len({row["seat"] for row in result["minimal"]}) == 1
        starved = shrink(limited, max_tests=1)
        assert budget == 0 or (starved["exhausted"] and not starved["ok"] and starved["tests"] == 1)
    single = shrink(_failing_seed("no-retry"))
    assert single["ok"] and single["minimal_count"] == 1
    for seed in range(8):
        clean = shrink(Config(seed, "exactly-once"))
        assert not clean["failing"] and not clean["ok"] and clean["minimal"] == [] and clean["tests"] == 0
    return minimal


def _dst_cli_errors(root: Path, seed: str) -> None:
    bad_args = (
        (), ("--seed", "-1"), ("--seed", seed, "--seats", "0"), ("--seed", seed, "--per-mille", "1001"),
        ("--seed", seed, "--steps", "0"), ("--seed", seed, "--max-tests", "0"),
        ("--seed", seed, "--route", "nope"), ("--seed", seed, "--route", "/a", "--route", "/a"),
    )
    for argv in bad_args:
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv
    malformed = root / "malformed.json"
    for text in ("{", '[{"seat": "s0"}]', '[1]', '{"config": {}, "minimal": []}', "\xff"):
        malformed.write_bytes(text.encode("latin-1"))
        code, output, errors = _capture(lambda: main(("--seed", seed, "--schedule", str(malformed))))
        assert code == 2 and output == "" and "error:" in errors, text
    code, _, errors = _capture(lambda: main(("--seed", seed, "--schedule", str(root / "missing.json"))))
    assert code == 2 and "error:" in errors


def _dst_cli(root: Path, minimal: Schedule) -> None:
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and "--max-tests" in output and "--schedule" in output and errors == ""
    seed = str(_failing_seed("fresh-key").seed)
    target = root / "nested" / "shrink.json"
    argv = ("--seed", seed, "--json", "--strict")
    code, output, errors = _capture(lambda: main((*argv, "--out", str(target))))
    report = json.loads(output)
    assert code == 0 and errors == "" and output == canon(report) + "\n"
    assert target.read_text(encoding="utf-8") == output and report["minimal_count"] == len(minimal)
    code, replayed, _ = _capture(lambda: main((*argv, "--schedule", str(target))))
    assert code == 0 and json.loads(replayed)["minimal"] == report["minimal"]
    assert json.loads(replayed)["source"] == "schedule"
    code, _, errors = _capture(lambda: main(("--seed", str(int(seed) + 1), "--schedule", str(target))))
    assert code == 2 and "config differs" in errors
    clean = ("--seed", "0", "--policy", "exactly-once")
    assert _capture(lambda: main((*clean, "--strict")))[0] == 1
    code, output, _ = _capture(lambda: main(clean))
    assert code == 0 and "ok=False" in output and "failing=False" in output
    code, output, _ = _capture(lambda: main(("--seed", seed, "--policy", "budget", "--max-tests", "1", "--strict")))
    assert code in (0, 1) and output.endswith(f"ok={code == 0}\n")
    code, output, _ = _capture(lambda: main(("--seed", seed)))
    assert code == 0 and "ok=True" in output and output.count("\nfault ") == len(minimal)
    _dst_cli_errors(root, seed)


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_model()
    minimal = _dst_shrink()
    _dst_cli(root, minimal)
    args = build_parser().parse_args(("--seed", "3"))
    assert args.policy == DEFAULT_POLICY and args.route is None and args.schedule is None
    assert args.max_tests == DEFAULT_MAX_TESTS and not args.strict and not args.json and args.out is None


if __name__ == "__main__":
    raise SystemExit(main())
