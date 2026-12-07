from __future__ import annotations

import argparse
import dataclasses
import json
import random
import sys
import tempfile
from collections.abc import Callable, Iterator, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from io import StringIO
from pathlib import Path
from typing import Any, cast

from . import builder
from .controls import World, run_policies
from .rt_common import canon, sha256_text

SCHEMA = 1
SCHEDULERS = ("pct", "random")
FAULTS = ("none", "stale-handoff", "lost-update", "lock-order")
MODEL = "model"
BLOCKED = "blocked"
MAX_DEPTH = 8
MAX_RUNS = 4096
MAX_STEPS = 4000
MAX_PICKS = MAX_STEPS + 64
MAX_SEATS = 8
MAX_WORK = 64
MAX_SAVED = 64
MAX_SEED_BYTES = 1 << 20
BOUNDS = {
    "seed": (0, 2**63 - 1, "base seed of every schedule"),
    "depth": (1, MAX_DEPTH, "largest bug depth to explore; depth d uses d - 1 priority change points"),
    "runs": (1, MAX_RUNS, "schedules per depth and scheduler"),
    "steps": (1, MAX_STEPS, "step bound of one model schedule"),
    "horizon": (0, MAX_STEPS, "step range of the change points; 0 measures one default run"),
    "seats": (2, MAX_SEATS, "seats of the model task"),
    "work": (0, MAX_WORK, "edit steps of each model peer before its handoff"),
}
SEED_FIELDS = "schema config horizon scheduler depth run schedule schedule_sha256 interleaving violations detail"
SEED_KEYS = frozenset((*SEED_FIELDS.split(), "reproduces"))


@dataclass(frozen=True)
class Config:
    seed: int = 0
    depth: int = 3
    runs: int = 32
    steps: int = 2000
    horizon: int = 0
    seats: int = 2
    work: int = 12
    task: str = MODEL
    fault: str = "none"

    def __post_init__(self) -> None:
        for name, (low, high, _) in BOUNDS.items():
            value = getattr(self, name)
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f"{name} must be an integer in [{low}, {high}]")
        if not isinstance(self.task, str) or not self.task or self.fault not in FAULTS:
            raise ValueError(f"expected a task name and a fault in {', '.join(FAULTS)}")
        if self.task != MODEL and self.fault != "none":
            raise ValueError(f"a fault applies only to the {MODEL} task")
        if 0 < self.horizon < self.depth - 1:
            raise ValueError("horizon must be 0 or at least depth - 1")


class Scheduler(random.Random):
    def __init__(
        self, kind: str, label: str, seats: Sequence[str], depth: int = 1, horizon: int = 1,
        script: Sequence[str] | None = None,
    ) -> None:
        super().__init__(label)
        assert kind in SCHEDULERS and 0 < len(seats) == len(set(seats))
        assert 1 <= depth <= MAX_DEPTH and max(depth - 1, 1) <= horizon <= MAX_STEPS
        self.kind, self.depth, self.script = kind, depth, script
        self.live = sorted(seats)
        self.stalls = dict.fromkeys(self.live, 0)
        self.picks: list[str] = []
        self.steps: list[tuple[str, str]] = []
        self.diverged = False
        plan = random.Random(label + "|plan")
        order = list(self.live)
        plan.shuffle(order)
        self.priority = {seat: depth + rank for rank, seat in enumerate(order)}
        self.changes = sorted(plan.sample(range(1, horizon + 1), depth - 1)) if kind == "pct" else []

    def _choose(self) -> str:
        if self.script is not None:
            index = len(self.picks)
            if index < len(self.script) and self.script[index] in self.live:
                return self.script[index]
            self.diverged = True
            return self.live[0]
        if self.kind == "random":
            return self.live[super().randrange(len(self.live))]
        calm = min(self.stalls[seat] for seat in self.live)
        seat = max((seat for seat in self.live if self.stalls[seat] == calm), key=self.priority.__getitem__)
        step = len(self.picks) + 1
        if step in self.changes:
            self.priority[seat] = self.depth - 1 - self.changes.index(step)
        return seat

    def randrange(self, start: int, stop: int | None = None, step: int = 1) -> int:
        assert stop is None and step == 1 and 0 < start == len(self.live) and len(self.picks) < MAX_PICKS
        seat = self._choose()
        self.picks.append(seat)
        return self.live.index(seat)

    def observe(self, seat: str, policy: Iterator[str]) -> Iterator[str]:
        for label in policy:
            if label == BLOCKED:
                self.stalls[seat] += 1
            else:
                self.stalls = dict.fromkeys(self.stalls, 0)
                self.steps.append((seat, label))
            yield label
        self.live.remove(seat)


Make = Callable[[Sequence[str]], Scheduler]
Target = Callable[[Make, Path], tuple[Scheduler, list[str], str]]


@dataclass
class _Model:
    seats: tuple[str, ...]
    clock: float = 0.0
    main: int = 0
    pushes: int = 0
    notes: set[str] = field(default_factory=set)
    claims: dict[str, str] = field(default_factory=dict)
    violations: list[str] = field(default_factory=list)

    def advance(self, seconds: float) -> None:
        assert seconds > 0
        self.clock += seconds


def _await(ready: Callable[[], bool], bound: int) -> Iterator[str]:
    for _ in range(bound):
        if ready():
            return
        yield BLOCKED
    raise AssertionError("model wait bound exceeded")


def _seat_policy(model: _Model, seat: str, cfg: Config) -> Iterator[str]:
    lead = model.seats[0]
    guarded = not (seat == lead and cfg.fault == "lost-update")
    paths = ("b", "a") if seat != lead and cfg.fault == "lock-order" else ("a", "b")
    if seat == lead:
        model.notes.add(seat)
        yield "note"
    else:
        for _ in range(cfg.work):
            yield "edit"
        if cfg.fault != "stale-handoff":
            yield from _await(lambda: lead in model.notes, cfg.steps)
        if lead not in model.notes:
            model.violations.append("missing_handoff")
        yield "handoff"
    for path in paths if guarded else ():
        yield from _await(lambda path=path: path not in model.claims, cfg.steps)
        model.claims[path] = seat
        yield f"claim-{path}"
    base = model.main
    yield "read"
    model.main = base + 1
    model.pushes += 1
    yield "push"
    if guarded:
        assert all(model.claims.pop(path) == seat for path in paths)
        yield "release"


def _model_target(cfg: Config) -> Target:
    def run(make: Make, _root: Path) -> tuple[Scheduler, list[str], str]:
        model = _Model(tuple(f"s{index}" for index in range(cfg.seats)))
        sched = make(model.seats)
        policies = {seat: sched.observe(seat, _seat_policy(model, seat, cfg)) for seat in model.seats}
        detail = ""
        try:
            run_policies(cast(World, model), policies, sched, max_steps=cfg.steps)
        except RuntimeError as exc:
            detail = str(exc)
            stalled = all(sched.stalls[seat] for seat in sched.live)
            model.violations.append("deadlock" if stalled else "step_limit")
        else:
            assert not sched.live and model.clock == len(sched.picks)
            model.violations.extend(["lost_update"] if model.main != model.pushes else [])
            model.violations.extend(["claim_leak"] if model.claims else [])
        return sched, sorted(set(model.violations)), detail

    return run


def _world_target(cfg: Config, suites: Path) -> Target:
    from . import sim

    if cfg.task not in sim.SCENARIOS:
        known = ", ".join(sorted(sim.SCENARIOS))
        raise ValueError(f"unknown task: {cfg.task}; expected {MODEL} or one of {known}")
    base = sim.SCENARIOS[cfg.task]
    control = "naive" if base.naive else "literal_policy"
    contents = tuple(content for content in builder.all_contents() if content.name == cfg.task)
    assert len(contents) == 1
    builder.generate(suites, modes=("team",), contents=contents)

    def run(make: Make, root: Path) -> tuple[Scheduler, list[str], str]:
        world = World(suites / cfg.task, root, fault_seed=cfg.seed)
        sched = make(world.seats)
        scenario = dataclasses.replace(base, policies=lambda live, gold: {
            seat: sched.observe(seat, policy) for seat, policy in base.policies(live, gold).items()
        })
        try:
            sim._control(world, control, scenario, sched)
        except Exception as exc:
            return sched, [type(exc).__name__], " ".join(str(exc).split())[:300]
        return sched, [], ""

    return run


def _target(cfg: Config, root: Path) -> Target:
    return _model_target(cfg) if cfg.task == MODEL else _world_target(cfg, root / "suites")


def _execute(
    target: Target, cfg: Config, kind: str, depth: int, run: int, horizon: int, root: Path,
    script: Sequence[str] | None = None, tag: str = "",
) -> dict[str, Any]:
    assert kind in SCHEDULERS and 1 <= depth <= MAX_DEPTH and 0 <= run <= MAX_RUNS
    label = f"{cfg.seed}|{cfg.task}|{kind}|{depth}|{run}"
    sched, violations, detail = target(
        lambda seats: Scheduler(kind, label, seats, depth, horizon, script),
        root / "runs" / f"{kind}-d{depth}-r{run}{tag}",
    )
    assert len(sched.picks) <= MAX_PICKS and violations == sorted(set(violations))
    return {
        "scheduler": kind, "depth": depth, "run": run, "schedule": list(sched.picks),
        "schedule_sha256": sha256_text(canon(sched.picks)),
        "interleaving": sha256_text(canon(sched.steps)),
        "violations": violations, "detail": detail, "diverged": sched.diverged,
    }


def _same(result: dict[str, Any], seed: dict[str, Any]) -> bool:
    return (
        not result["diverged"] and result["schedule"] == seed["schedule"]
        and result["violations"] == seed["violations"]
    )


def _summary(runs: Sequence[dict[str, Any]]) -> dict[str, Any]:
    bad = [run for run in runs if run["violations"]]
    kinds: dict[str, int] = {}
    for run in bad:
        for kind in run["violations"]:
            kinds[kind] = kinds.get(kind, 0) + 1
    return {
        "runs": len(runs),
        "distinct_interleavings": len({run["interleaving"] for run in runs}),
        "violating_runs": len(bad),
        "distinct_violating_schedules": len({run["schedule_sha256"] for run in bad}),
        "violation_kinds": dict(sorted(kinds.items())),
    }


def _explore_depth(
    target: Target, cfg: Config, kind: str, depth: int, horizon: int, root: Path,
    seen: set[str], seeds: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    runs: list[dict[str, Any]] = []
    for run in range(cfg.runs):
        result = _execute(target, cfg, kind, depth, run, horizon, root)
        if result["violations"] and result["schedule_sha256"] not in seen:
            seen.add(result["schedule_sha256"])
            if len(seeds) < MAX_SAVED:
                seed: dict[str, Any] = {key: result[key] for key in SEED_KEYS & result.keys()}
                again = _execute(target, cfg, kind, depth, run, horizon, root, result["schedule"], "-script")
                seed.update(schema=SCHEMA, config=dataclasses.asdict(cfg), horizon=horizon,
                            reproduces=_same(again, seed))
                assert seed.keys() == SEED_KEYS
                seeds.append(seed)
        runs.append({key: result[key] for key in ("run", "interleaving", "schedule_sha256", "violations")})
    return runs


def _seed_name(seed: dict[str, Any]) -> str:
    return f"schedule-{seed['scheduler']}-d{seed['depth']}-{seed['schedule_sha256'][:12]}.json"


def explore(cfg: Config, root: Path, seed_dir: Path | None = None) -> dict[str, Any]:
    assert isinstance(root, Path)
    target = _target(cfg, root)
    horizon = cfg.horizon
    if not horizon:
        probe = _execute(target, cfg, "random", 1, cfg.runs, 1, root, tag="-calibrate")
        horizon = max(cfg.depth - 1, 1, min(len(probe["schedule"]), cfg.steps))
    seen: set[str] = set()
    seeds: list[dict[str, Any]] = []
    pooled: dict[str, list[dict[str, Any]]] = {kind: [] for kind in SCHEDULERS}
    depths: list[dict[str, Any]] = []
    for depth in range(1, cfg.depth + 1):
        row: dict[str, Any] = {"depth": depth}
        for kind in SCHEDULERS:
            runs = _explore_depth(target, cfg, kind, depth, horizon, root, seen, seeds)
            pooled[kind].extend(runs)
            first = next((run["run"] for run in runs if run["violations"]), None)
            row[kind] = {**_summary(runs), "first_violating_run": first}
        for name, key in (("interleaving_gain", "distinct_interleavings"), ("violation_gain", "violating_runs")):
            row[name] = row["pct"][key] - row["random"][key]
        depths.append(row)
    assert len(seeds) <= min(len(seen), MAX_SAVED) and len(depths) == cfg.depth
    if seed_dir is not None:
        seed_dir.mkdir(parents=True, exist_ok=True)
        for seed in seeds:
            (seed_dir / _seed_name(seed)).write_text(canon(seed) + "\n", encoding="utf-8")
    return {
        "schema": SCHEMA, "mode": "explore", "config": dataclasses.asdict(cfg), "horizon": horizon,
        "depths": depths,
        "totals": {kind: _summary(pooled[kind]) for kind in SCHEDULERS},
        "seeds": seeds,
        "seed_files": [_seed_name(seed) for seed in seeds] if seed_dir is not None else [],
        "seeds_dropped": len(seen) - len(seeds),
        "unreproduced": sum(not seed["reproduces"] for seed in seeds),
        "ok": not seen,
    }


def load_seed(path: Path) -> dict[str, Any]:
    raw = path.read_bytes()
    if len(raw) > MAX_SEED_BYTES:
        raise ValueError(f"seed: file is larger than {MAX_SEED_BYTES} bytes")
    seed = json.loads(raw.decode("utf-8"))
    if not isinstance(seed, dict) or seed.keys() != SEED_KEYS or seed["schema"] != SCHEMA:
        raise ValueError("seed: expected a schedule-explore seed object of this schema")
    try:
        cfg = Config(**seed["config"])
    except TypeError as exc:
        raise ValueError("seed: bad config") from exc
    schedule, violations = seed["schedule"], seed["violations"]
    valid = (
        seed["scheduler"] in SCHEDULERS
        and all(type(seed[key]) is int for key in ("depth", "run", "horizon"))
        and 1 <= seed["depth"] <= cfg.depth and 0 <= seed["run"] < cfg.runs
        and max(seed["depth"] - 1, 1) <= seed["horizon"] <= MAX_STEPS
        and isinstance(schedule, list) and 0 < len(schedule) <= MAX_PICKS
        and isinstance(violations, list) and 0 < len(violations) <= MAX_SAVED
        and all(isinstance(item, str) for item in (*schedule, *violations))
    )
    if not valid or sha256_text(canon(schedule)) != seed["schedule_sha256"]:
        raise ValueError("seed: schedule fields are invalid or do not match the schedule digest")
    return seed


def replay(seed: dict[str, Any], root: Path) -> dict[str, Any]:
    assert seed.keys() == SEED_KEYS and isinstance(root, Path)
    cfg = Config(**seed["config"])
    target = _target(cfg, root)
    kind, depth, run, horizon = (seed[key] for key in ("scheduler", "depth", "run", "horizon"))
    scripted = _execute(target, cfg, kind, depth, run, horizon, root, seed["schedule"], "-script")
    seeded = _execute(target, cfg, kind, depth, run, horizon, root, tag="-seed")
    checks = {"schedule_replays": _same(scripted, seed), "seed_replays": _same(seeded, seed)}
    return {
        "schema": SCHEMA, "mode": "replay", "config": seed["config"], "horizon": horizon,
        "scheduler": kind, "depth": depth, "run": run, "schedule_sha256": seed["schedule_sha256"],
        "violations": seed["violations"], "observed": {"schedule": scripted["violations"], "seed": seeded["violations"]},
        "checks": checks, "reproduces": all(checks.values()), "ok": all(checks.values()),
    }


def _stat_line(head: str, kind: str, row: dict[str, Any]) -> str:
    kinds = ",".join(f"{name}:{count}" for name, count in row["violation_kinds"].items()) or "none"
    return (
        f"{head} scheduler={kind} runs={row['runs']} interleavings={row['distinct_interleavings']} "
        f"violating_runs={row['violating_runs']} violating_schedules={row['distinct_violating_schedules']} kinds={kinds}"
    )


def format_text(report: dict[str, Any]) -> str:
    cfg = report["config"]
    lines = [
        f"schedule_explore mode={report['mode']} task={cfg['task']} fault={cfg['fault']} "
        f"seed={cfg['seed']} runs={cfg['runs']} horizon={report['horizon']}"
    ]
    if report["mode"] == "replay":
        lines.append(
            f"seed scheduler={report['scheduler']} depth={report['depth']} run={report['run']} "
            f"schedule={report['schedule_sha256'][:12]} violations={','.join(report['violations'])}"
        )
        lines.extend(f"{name}={'PASS' if passed else 'FAIL'}" for name, passed in report["checks"].items())
        return "\n".join([*lines, f"ok={report['ok']}"]) + "\n"
    for row in report["depths"]:
        head = f"depth={row['depth']}"
        lines.extend(_stat_line(head, kind, row[kind]) for kind in SCHEDULERS)
        lines.append(
            f"{head} pct_minus_random interleavings={row['interleaving_gain']:+d} "
            f"violating_runs={row['violation_gain']:+d}"
        )
    lines.extend(_stat_line("total", kind, report["totals"][kind]) for kind in SCHEDULERS)
    lines.extend(
        f"seed {_seed_name(seed)} run={seed['run']} steps={len(seed['schedule'])} "
        f"violations={','.join(seed['violations'])} reproduces={seed['reproduces']}"
        for seed in report["seeds"]
    )
    tail = f"seeds={len(report['seeds'])} seeds_dropped={report['seeds_dropped']} unreproduced={report['unreproduced']}"
    return "\n".join([*lines, tail, f"ok={report['ok']}"]) + "\n"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.schedule_explore",
        description="Explore seat schedules of the policy simulator with a bounded seeded "
        "priority-change-point scheduler and compare it with the default random scheduler.",
    )
    defaults = dataclasses.asdict(Config())
    for name, (low, high, text) in BOUNDS.items():
        parser.add_argument(f"--{name}", type=int, default=defaults[name], help=f"{text} [{low}, {high}]")
    parser.add_argument("--task", default=MODEL, help=f"{MODEL} (in memory) or a suite name (seconds per run)")
    parser.add_argument("--fault", choices=FAULTS, default="none", help="ordering bug injected into the model")
    parser.add_argument("--seed-dir", type=Path, help="save each violating schedule as a seed file here")
    parser.add_argument("--replay", type=Path, help="replay this seed file; other exploration options are ignored")
    parser.add_argument("--strict", action="store_true", help="exit 1 on a violation or a replay that differs")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _config(args: argparse.Namespace) -> Config:
    return Config(**{name: getattr(args, name) for name in dataclasses.asdict(Config())})


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        with tempfile.TemporaryDirectory(prefix="rs-schedule-explore-") as raw:
            if args.replay is not None:
                report = replay(load_seed(args.replay), Path(raw))
            else:
                report = explore(_config(args), Path(raw), args.seed_dir)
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


def _dst_scheduler(root: Path) -> None:
    cfg = Config(seed=7, fault="lost-update", seats=3)
    seats = tuple(f"s{index}" for index in range(cfg.seats))
    model = _Model(seats)
    policies = {seat: _seat_policy(model, seat, cfg) for seat in seats}
    plain = run_policies(cast(World, model), policies, random.Random("7|model|random|1|0"))
    default = _execute(_model_target(cfg), cfg, "random", 1, 0, 1, root)
    assert default["interleaving"] == sha256_text(canon([step for step in plain if step[1] != BLOCKED]))
    for depth in range(1, MAX_DEPTH + 1):
        sched = Scheduler("pct", f"dst|{depth}", seats, depth, 16)
        assert len(set(sched.changes)) == len(sched.changes) == depth - 1
        assert all(1 <= point <= 16 for point in sched.changes)
        assert sorted(sched.priority.values()) == list(range(depth, depth + cfg.seats))
        assert Scheduler("pct", f"dst|{depth}", seats, depth, 16).changes == sched.changes
    lost = Scheduler("random", "dst", seats, script=["s9"])
    assert lost.randrange(3) == 0 and lost.diverged and lost.picks == ["s0"]
    for kind in SCHEDULERS:
        first = _execute(_model_target(cfg), cfg, kind, 3, 1, 12, root)
        again = _execute(_model_target(cfg), cfg, kind, 3, 1, 12, root, first["schedule"])
        assert first == again and not first["diverged"]


def _dst_happy(root: Path) -> None:
    for seats in (2, 3):
        cfg = Config(seed=5, runs=24, seats=seats)
        report = explore(cfg, root, root / "clean")
        assert report["ok"] and report["seeds"] == [] and report["seed_files"] == []
        assert canon(report) == canon(explore(cfg, root, root / "clean"))
        assert [row["depth"] for row in report["depths"]] == [1, 2, 3]
        serial = report["depths"][0]["pct"]["distinct_interleavings"]
        assert 1 < serial <= (2, 6)[seats - 2]
        assert report["depths"][-1]["pct"]["distinct_interleavings"] > serial
        for kind in SCHEDULERS:
            total = report["totals"][kind]
            assert total["runs"] == 3 * cfg.runs and total["violating_runs"] == 0
            assert 0 < total["distinct_interleavings"] <= total["runs"]
    assert not list((root / "clean").iterdir())
    short = explore(Config(seed=5, runs=4, steps=4), root)
    assert short["horizon"] == 4 and not short["ok"]
    assert all(total["violation_kinds"] == {"step_limit": 12} for total in short["totals"].values())
    assert all(seed["reproduces"] for seed in short["seeds"])


def _dst_faults(root: Path) -> list[Path]:
    files: list[Path] = []
    for fault, kind, depth in zip(FAULTS[1:], ("missing_handoff", "lost_update", "deadlock"), (1, 2, 2), strict=True):
        cfg = Config(seed=3, runs=64, work=16, fault=fault)
        report = explore(cfg, root, root / fault)
        assert canon(report) == canon(explore(cfg, root, root / fault)) and not report["ok"]
        rows = {row["depth"]: row for row in report["depths"]}
        assert all(not rows[shallow]["pct"]["violating_runs"] for shallow in range(1, depth))
        assert all(rows[deep]["pct"]["violation_kinds"].get(kind) for deep in range(depth, cfg.depth + 1))
        pct, default = report["totals"]["pct"], report["totals"]["random"]
        assert pct["violating_runs"] > default["violating_runs"] == 0 and set(pct["violation_kinds"]) == {kind}
        assert report["unreproduced"] == report["seeds_dropped"] == 0
        assert len(report["seeds"]) == len(report["seed_files"]) >= pct["distinct_violating_schedules"] > 0
        for seed, name in zip(report["seeds"], report["seed_files"], strict=True):
            loaded = load_seed(root / fault / name)
            assert loaded == seed and seed["violations"] == [kind] and seed["reproduces"]
            verdict = replay(loaded, root)
            assert verdict["ok"] and verdict["observed"] == {"schedule": [kind], "seed": [kind]}
            files.append(root / fault / name)
    return files


def _dst_tamper(root: Path, source: Path) -> Path:
    seed = load_seed(source)
    cut = {**seed, "schedule": seed["schedule"][:-1]}
    stale = root / "stale.json"
    stale.write_text(canon(cut), encoding="utf-8")
    cut["schedule_sha256"] = sha256_text(canon(cut["schedule"]))
    verdict = replay(cut, root)
    assert not verdict["ok"] and verdict["checks"] == {"schedule_replays": False, "seed_replays": False}
    moved = replay({**seed, "run": (seed["run"] + 1) % seed["config"]["runs"]}, root)
    assert moved["checks"]["schedule_replays"] and not moved["ok"]
    tampered = root / "tampered.json"
    tampered.write_text(canon(cut), encoding="utf-8")
    bad = (
        "{", "[]", "\xff", canon({**seed, "schema": 2}), canon({**seed, "depth": 9}),
        canon({**seed, "config": {**seed["config"], "runs": 0}}), canon({**seed, "config": {"nope": 1}}),
        canon({key: value for key, value in seed.items() if key != "detail"}), stale.read_text(encoding="utf-8"),
    )
    for text in bad:
        stale.write_bytes(text.encode("latin-1"))
        code, output, errors = _capture(lambda: main(("--replay", str(stale))))
        assert code == 2 and output == "" and "error:" in errors, text
    return tampered


def _dst_cli(root: Path, seed_file: Path, tampered: Path) -> None:
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and errors == "" and all(flag in output for flag in ("--depth", "--replay", "--seed-dir"))
    for argv in (
        ("--depth", "0"), ("--runs", "0"), ("--seats", "1"), ("--seed", "-1"), ("--fault", "nope"),
        ("--depth", "4", "--horizon", "2"), ("--task", "some-suite", "--fault", "lock-order"),
        ("--replay", str(root / "missing.json")), ("--unknown",),
    ):
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv
    target = root / "nested" / "report.json"
    clean = ("--runs", "8", "--json", "--strict")
    code, output, errors = _capture(lambda: main((*clean, "--out", str(target))))
    assert code == 0 and errors == "" and output == canon(json.loads(output)) + "\n"
    assert target.read_text(encoding="utf-8") == output and json.loads(output)["ok"]
    faulty = ("--fault", "stale-handoff", "--runs", "8", "--seed-dir", str(root / "cli-seeds"))
    code, output, errors = _capture(lambda: main((*faulty, "--strict")))
    assert code == 1 and errors == "" and "ok=False" in output and "\nseed schedule-pct-d1-" in output
    assert "pct_minus_random" in output and len(list((root / "cli-seeds").iterdir())) > 0
    assert _capture(lambda: main(faulty))[0] == 0
    code, output, errors = _capture(lambda: main(("--replay", str(seed_file), "--json", "--strict")))
    assert code == 0 and errors == "" and json.loads(output)["reproduces"]
    code, output, _ = _capture(lambda: main(("--replay", str(tampered), "--strict")))
    assert code == 1 and "schedule_replays=FAIL" in output and "ok=False" in output
    assert _capture(lambda: main(("--replay", str(tampered))))[0] == 0


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_scheduler(root)
    _dst_happy(root)
    files = _dst_faults(root)
    assert len({path.name for path in files}) == len(files) >= 3
    tampered = _dst_tamper(root, files[0])
    _dst_cli(root, files[0], tampered)
    args = build_parser().parse_args(())
    assert _config(args) == Config() and args.seed_dir is None and args.replay is None
    assert args.out is None and not args.strict and not args.json


if __name__ == "__main__":
    raise SystemExit(main())
