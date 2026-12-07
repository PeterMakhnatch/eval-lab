from __future__ import annotations

import argparse
import itertools
import json
import math
import shutil
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

from . import audit, builder, spec
from .rt_common import canon
from .spec import TaskContent

SCHEMA = 1
PHASES = ("render", "write", "verify", "audit")
STAT_PHASES = (*PHASES, "total")
MAX_SUITES = 128
MAX_ROWS = MAX_SUITES * len(spec.MODES)
MAX_REPEAT = 32
MAX_WARMUP = 8
DEFAULT_REPEAT = 3
DEFAULT_WARMUP = 1
DEFAULT_MAX_REGRESSION_PCT = 50.0
DEFAULT_NOISE_FLOOR_MS = 1.0
Clock = Callable[[], float]
Baseline = dict[tuple[str, str], dict[str, float]]


@dataclass(frozen=True)
class Options:
    task: str | None = None
    mode: str | None = None
    profile: str = spec.DEFAULT_PROFILE
    repeat: int = DEFAULT_REPEAT
    warmup: int = DEFAULT_WARMUP
    budgets: tuple[tuple[str, float], ...] = ()
    max_regression_pct: float = DEFAULT_MAX_REGRESSION_PCT
    noise_floor_ms: float = DEFAULT_NOISE_FLOOR_MS

    def __post_init__(self) -> None:
        assert self.profile in spec.PROFILES, self.profile
        assert self.mode is None or self.mode in (*spec.MODES, "all"), self.mode
        assert 1 <= self.repeat <= MAX_REPEAT and 0 <= self.warmup <= MAX_WARMUP
        phases = [phase for phase, _ in self.budgets]
        assert len(phases) == len(set(phases)) and set(phases) <= set(STAT_PHASES), phases
        assert all(math.isfinite(limit) and limit >= 0 for _, limit in self.budgets)
        assert math.isfinite(self.max_regression_pct) and self.max_regression_pct >= 0
        assert math.isfinite(self.noise_floor_ms) and self.noise_floor_ms >= 0


def _nonnegative_ms(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a finite nonnegative number") from exc
    if not math.isfinite(value) or value < 0:
        raise argparse.ArgumentTypeError("must be a finite nonnegative number")
    return value


def _bounded_int(low: int, high: int) -> Callable[[str], int]:
    assert 0 <= low <= high

    def parse(raw: str) -> int:
        try:
            value = int(raw)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"must be an integer in [{low}, {high}]") from exc
        if not low <= value <= high:
            raise argparse.ArgumentTypeError(f"must be an integer in [{low}, {high}]")
        return value

    return parse


def _budget(raw: str) -> tuple[str, float]:
    phase, separator, value = raw.partition("=")
    if not separator or phase not in STAT_PHASES:
        raise argparse.ArgumentTypeError(f"expected PHASE=MS with PHASE in {', '.join(STAT_PHASES)}")
    return phase, _nonnegative_ms(value)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.bench_profile",
        description="Profile suite render, write, verify, and audit latency over repeated samples.",
    )
    parser.add_argument("--task", help="profile only this task name")
    parser.add_argument("--mode", choices=(*spec.MODES, "all"), help="default: first mode of each task")
    parser.add_argument("--profile", choices=spec.PROFILES, default=spec.DEFAULT_PROFILE)
    parser.add_argument("--repeat", type=_bounded_int(1, MAX_REPEAT), default=DEFAULT_REPEAT)
    parser.add_argument("--warmup", type=_bounded_int(0, MAX_WARMUP), default=DEFAULT_WARMUP)
    parser.add_argument("--budget", type=_budget, action="append", default=[], metavar="PHASE=MS",
                        help="p95 latency budget for a phase; repeatable")
    parser.add_argument("--baseline", type=Path, help="earlier --json report to compare p50 against")
    parser.add_argument("--max-regression-pct", type=_nonnegative_ms, default=DEFAULT_MAX_REGRESSION_PCT)
    parser.add_argument("--noise-floor-ms", type=_nonnegative_ms, default=DEFAULT_NOISE_FLOOR_MS)
    parser.add_argument("--strict", action="store_true", help="exit 1 on breach, regression, error, or finding")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def options_from_args(args: argparse.Namespace) -> Options:
    phases = [phase for phase, _ in args.budget]
    if len(phases) != len(set(phases)):
        raise ValueError(f"duplicate --budget phase: {', '.join(sorted(phases))}")
    return Options(
        task=args.task,
        mode=args.mode,
        profile=args.profile,
        repeat=args.repeat,
        warmup=args.warmup,
        budgets=tuple(sorted(args.budget)),
        max_regression_pct=args.max_regression_pct,
        noise_floor_ms=args.noise_floor_ms,
    )


def _select(contents: Sequence[TaskContent], task: str | None, mode: str | None) -> tuple[tuple[TaskContent, str], ...]:
    assert 0 < len(contents) <= MAX_SUITES
    names = [content.name for content in contents]
    assert len(names) == len(set(names)), names
    if task is not None and task not in names:
        raise ValueError(f"unknown task: {task}; expected one of {', '.join(sorted(names))}")
    pairs: list[tuple[TaskContent, str]] = []
    for content in contents:
        if task is not None and content.name != task:
            continue
        if mode is None:
            modes = content.modes[:1]
        elif mode == "all":
            modes = content.modes
        else:
            modes = tuple(value for value in content.modes if value == mode)
        pairs.extend((content, value) for value in modes)
    if not pairs:
        raise ValueError(f"no suites match task={task or 'any'} mode={mode or 'first'}")
    assert len(pairs) <= MAX_ROWS
    return tuple(pairs)


def _failure(phase: str, exc: Exception, scratch: Path) -> str:
    text = " ".join(str(exc).replace(str(scratch), "<scratch>").splitlines())
    return f"{phase}: {text or type(exc).__name__}"


def _sample(content: TaskContent, mode: str, profile: str, workdir: Path, clock: Clock) -> dict[str, Any]:
    marks = [clock()]
    phase = PHASES[0]
    try:
        files = builder.render_task(content, mode, builder.DEFAULT_TOKEN_SEED, profile)
        marks.append(clock())
        phase = PHASES[1]
        entry = builder.write_task(
            content, mode, workdir, token_seed=builder.DEFAULT_TOKEN_SEED, overwrite=False, profile=profile
        )
        marks.append(clock())
        phase = PHASES[2]
        digest = builder.tree_digest(workdir / entry["name"])
        marks.append(clock())
        phase = PHASES[3]
        audited = audit.audit_content(content)
        marks.append(clock())
    except (OSError, ValueError) as exc:
        return {"errors": [_failure(phase, exc, workdir.parent)]}
    assert len(marks) == len(PHASES) + 1
    durations = [round((end - start) * 1000.0, 3) for start, end in itertools.pairwise(marks)]
    errors: list[str] = []
    if not all(math.isfinite(value) and value >= 0 for value in durations):
        errors.append("clock: non-monotonic sample")
    if digest != entry["tree_sha256"]:
        errors.append("verify: tree digest mismatch")
    if set(files) != set(entry["files"]):
        errors.append("verify: written file set differs from render")
    return {
        "errors": errors,
        "durations": dict(zip(PHASES, durations, strict=True)),
        "file_count": len(entry["files"]),
        "hidden_keys": audited["hidden_keys_checked"],
        "findings_count": len(audited["findings"]),
    }


def _rank(ordered: Sequence[float], quantile: float) -> float:
    assert ordered and 0.0 < quantile <= 1.0
    return ordered[max(0, math.ceil(quantile * len(ordered)) - 1)]


def _stats(values: Sequence[float]) -> dict[str, float]:
    assert 0 < len(values) <= MAX_REPEAT
    ordered = sorted(values)
    return {
        "min": ordered[0],
        "p50": _rank(ordered, 0.50),
        "p95": _rank(ordered, 0.95),
        "max": ordered[-1],
        "mean": round(math.fsum(ordered) / len(ordered), 3),
    }


def _phase_stats(samples: Sequence[dict[str, Any]]) -> dict[str, dict[str, float]]:
    assert len(samples) <= MAX_REPEAT
    if not samples:
        return {}
    table = {phase: _stats([sample["durations"][phase] for sample in samples]) for phase in PHASES}
    totals = [round(math.fsum(sample["durations"].values()), 3) for sample in samples]
    table["total"] = _stats(totals)
    return table


def _breaches(phases: Mapping[str, Mapping[str, float]], options: Options) -> list[dict[str, Any]]:
    return [
        {"phase": phase, "p95_ms": phases[phase]["p95"], "budget_ms": limit}
        for phase, limit in options.budgets
        if phase in phases and phases[phase]["p95"] > limit
    ]


def _regressions(
    phases: Mapping[str, Mapping[str, float]], base: Mapping[str, float], options: Options
) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    factor = 1.0 + options.max_regression_pct / 100.0
    for phase in STAT_PHASES:
        if phase not in phases or phase not in base:
            continue
        current, previous = phases[phase]["p50"], base[phase]
        delta = round(current - previous, 3)
        if delta > options.noise_floor_ms and current > previous * factor:
            found.append({"phase": phase, "baseline_p50_ms": previous, "p50_ms": current, "delta_ms": delta})
    return found


def _collect(
    content: TaskContent, mode: str, scratch: Path, options: Options, clock: Clock
) -> tuple[list[dict[str, Any]], list[str]]:
    name = spec.task_dir_name(content, mode)
    samples: list[dict[str, Any]] = []
    for index in range(options.warmup + options.repeat):
        workdir = scratch / f"{name}-{index:02d}"
        sample = _sample(content, mode, options.profile, workdir, clock)
        if workdir.exists():
            shutil.rmtree(workdir)
        if sample["errors"]:
            return samples, sample["errors"]
        if index >= options.warmup:
            samples.append(sample)
    assert len(samples) == options.repeat
    return samples, []


def _profile_suite(
    content: TaskContent, mode: str, scratch: Path, options: Options, baseline: Baseline | None, clock: Clock
) -> dict[str, Any]:
    samples, errors = _collect(content, mode, scratch, options, clock)
    for key in ("file_count", "hidden_keys", "findings_count"):
        assert len({sample[key] for sample in samples}) <= 1, key
    last = samples[-1] if samples else {"file_count": 0, "hidden_keys": 0, "findings_count": 0}
    phases = _phase_stats(samples)
    base = None if baseline is None else baseline.get((content.name, mode))
    return {
        "task": content.name,
        "mode": mode,
        "name": spec.task_dir_name(content, mode),
        "samples": len(samples),
        "file_count": last["file_count"],
        "hidden_keys": last["hidden_keys"],
        "findings_count": last["findings_count"],
        "phases": phases,
        "breaches": _breaches(phases, options),
        "baseline": "none" if baseline is None else ("matched" if base is not None else "missing"),
        "regressions": [] if base is None else _regressions(phases, base, options),
        "errors": errors,
    }


def _total_p50(row: Mapping[str, Any]) -> float:
    return row["phases"]["total"]["p50"] if row["phases"] else 0.0


def build_report(
    contents: Sequence[TaskContent],
    scratch: Path,
    options: Options,
    baseline: Baseline | None = None,
    clock: Clock = time.perf_counter,
) -> dict[str, Any]:
    assert isinstance(scratch, Path) and isinstance(options, Options)
    scratch.mkdir(parents=True, exist_ok=True)
    selected = _select(contents, options.task, options.mode)
    suites = [_profile_suite(content, mode, scratch, options, baseline, clock) for content, mode in selected]
    suites.sort(key=lambda row: (-_total_p50(row), row["task"], row["mode"]))
    counts = {
        "breach_count": sum(len(row["breaches"]) for row in suites),
        "regression_count": sum(len(row["regressions"]) for row in suites),
        "error_count": sum(len(row["errors"]) for row in suites),
        "findings_count": sum(row["findings_count"] for row in suites),
    }
    phase_p50 = {
        phase: round(math.fsum(row["phases"][phase]["p50"] for row in suites if row["phases"]), 3)
        for phase in STAT_PHASES
    }
    return {
        "schema": SCHEMA,
        "profile": options.profile,
        "repeat": options.repeat,
        "warmup": options.warmup,
        "budgets": dict(options.budgets),
        "max_regression_pct": options.max_regression_pct,
        "noise_floor_ms": options.noise_floor_ms,
        "baseline_suites": None if baseline is None else len(baseline),
        "suite_count": len(suites),
        "suites": suites,
        "phase_p50_ms": phase_p50,
        **counts,
        "ok": not any(counts.values()),
    }


def _baseline_p50(phases: Mapping[str, Any], phase: str) -> float:
    stats = phases[phase]
    value = stats.get("p50") if isinstance(stats, dict) else None
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(f"baseline: phase {phase} has no numeric p50")
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"baseline: phase {phase} p50 must be finite and nonnegative")
    return float(value)


def parse_baseline(text: str) -> Baseline:
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"baseline: invalid JSON: {exc}") from exc
    if not isinstance(data, dict) or data.get("schema") != SCHEMA or not isinstance(data.get("suites"), list):
        raise ValueError(f"baseline: expected a schema {SCHEMA} bench_profile report")
    if len(data["suites"]) > MAX_ROWS:
        raise ValueError(f"baseline: more than {MAX_ROWS} suites")
    table: Baseline = {}
    for row in data["suites"]:
        if not isinstance(row, dict) or not isinstance(row.get("phases"), dict):
            raise ValueError("baseline: invalid suite row")
        task, mode = row.get("task"), row.get("mode")
        if not isinstance(task, str) or not isinstance(mode, str) or (task, mode) in table:
            raise ValueError("baseline: suite rows need unique task and mode strings")
        phases = row["phases"]
        table[(task, mode)] = {phase: _baseline_p50(phases, phase) for phase in STAT_PHASES if phase in phases}
    return table


def format_text(report: Mapping[str, Any]) -> str:
    lines = [
        f"schema={report['schema']} profile={report['profile']} repeat={report['repeat']} "
        f"warmup={report['warmup']} suites={report['suite_count']} ok={str(report['ok']).lower()} "
        f"breaches={report['breach_count']} regressions={report['regression_count']} "
        f"errors={report['error_count']} findings={report['findings_count']}",
        "phase_p50_ms " + " ".join(f"{phase}={report['phase_p50_ms'][phase]}" for phase in STAT_PHASES),
    ]
    for row in report["suites"]:
        timing = " ".join(
            f"{phase}={row['phases'][phase]['p50']}/{row['phases'][phase]['p95']}"
            for phase in STAT_PHASES
            if phase in row["phases"]
        )
        flags = [f"breach:{item['phase']}" for item in row["breaches"]]
        flags.extend(f"regression:{item['phase']}" for item in row["regressions"])
        flags.extend(f"error:{error}" for error in row["errors"])
        lines.append(
            f"task={row['task']} mode={row['mode']} samples={row['samples']} files={row['file_count']} "
            f"findings={row['findings_count']} p50/p95_ms {timing or 'none'} flags={','.join(flags) or 'none'}"
        )
    return "\n".join(lines)


def _emit(args: argparse.Namespace, report: Mapping[str, Any]) -> int:
    rendered = canon(report) if args.json else format_text(report)
    if args.out is None:
        print(rendered)
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    return int(args.strict and not report["ok"])


def _execute(args: argparse.Namespace, contents: Sequence[TaskContent], scratch: Path, clock: Clock) -> int:
    options = options_from_args(args)
    baseline = None if args.baseline is None else parse_baseline(args.baseline.read_text(encoding="utf-8"))
    return _emit(args, build_report(contents, scratch, options, baseline, clock))


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        with tempfile.TemporaryDirectory(prefix="repo-suites-bench-profile-") as raw:
            return _execute(args, builder.all_contents(), Path(raw), time.perf_counter)
    except (OSError, UnicodeError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _script_clock(deltas: Sequence[float]) -> Clock:
    assert 0 < len(deltas) <= 64
    ticks = itertools.accumulate(itertools.cycle(deltas), initial=0.0)
    return lambda: next(ticks)


SAMPLE_A = (0.125, 0.25, 0.0625, 0.5, 0.0)
SAMPLE_B = (0.25, 0.5, 0.125, 1.0, 0.0)
ALTERNATING = (*SAMPLE_A, *SAMPLE_B)


def _dst_stats(content: TaskContent, root: Path) -> dict[str, Any]:
    options = Options(task=content.name)
    first = build_report((content,), root / "stats-a", options, clock=_script_clock(ALTERNATING))
    second = build_report((content,), root / "stats-b", options, clock=_script_clock(ALTERNATING))
    assert canon(first) == canon(second)
    row = first["suites"][0]
    assert row["samples"] == 3 and not row["errors"] and row["baseline"] == "none"
    assert row["phases"]["render"] == {"min": 125.0, "p50": 250.0, "p95": 250.0, "max": 250.0, "mean": 208.333}
    assert row["phases"]["verify"] == {"min": 62.5, "p50": 125.0, "p95": 125.0, "max": 125.0, "mean": 104.167}
    assert row["phases"]["total"] == {"min": 937.5, "p50": 1875.0, "p95": 1875.0, "max": 1875.0, "mean": 1562.5}
    audited = audit.audit_content(content)
    assert row["hidden_keys"] == audited["hidden_keys_checked"] and row["file_count"] > 0
    assert row["findings_count"] == len(audited["findings"]) == first["findings_count"]
    assert first["phase_p50_ms"]["total"] == 1875.0 and first["ok"] == (first["findings_count"] == 0)
    assert not any((root / "stats-a").iterdir())
    single = _stats((7.0,))
    assert single == {"min": 7.0, "p50": 7.0, "p95": 7.0, "max": 7.0, "mean": 7.0}
    assert _rank([float(value) for value in range(1, 21)], 0.95) == 19.0
    return first


def _dst_baseline(content: TaskContent, root: Path, report: dict[str, Any]) -> None:
    halved = json.loads(canon(report))
    for stats in halved["suites"][0]["phases"].values():
        stats["p50"] = stats["p50"] / 2
    options = Options(task=content.name, repeat=1, warmup=0, budgets=(("audit", 1000.0), ("write", 400.0)))
    clock = _script_clock(SAMPLE_B)
    slow = build_report((content,), root / "baseline", options, parse_baseline(canon(halved)), clock)
    row = slow["suites"][0]
    assert row["baseline"] == "matched" and slow["baseline_suites"] == 1
    assert [item["phase"] for item in row["regressions"]] == list(STAT_PHASES)
    assert row["regressions"][1] == {"phase": "write", "baseline_p50_ms": 250.0, "p50_ms": 500.0, "delta_ms": 250.0}
    assert row["breaches"] == [{"phase": "write", "p95_ms": 500.0, "budget_ms": 400.0}]
    assert not slow["ok"] and slow["regression_count"] == 5 and slow["breach_count"] == 1
    lenient = Options(task=content.name, repeat=1, warmup=0, max_regression_pct=150.0)
    same = build_report((content,), root / "baseline", lenient, parse_baseline(canon(halved)), _script_clock(SAMPLE_B))
    assert same["regression_count"] == 0
    other = build_report((content,), root / "baseline", lenient, {}, _script_clock(SAMPLE_B))
    assert other["suites"][0]["baseline"] == "missing" and other["baseline_suites"] == 0
    bad_p50 = canon({"schema": SCHEMA, "suites": [{"task": "t", "mode": "m", "phases": {"write": {"p50": -1}}}]})
    duplicate = {"task": "t", "mode": "m", "phases": {}}
    for text in ("{", "[]", '{"schema": 2, "suites": []}', '{"schema": 1, "suites": [7]}',
                 '{"schema": 1, "suites": [{"task": "t", "mode": "m", "phases": {"write": {"p50": NaN}}}]}',
                 '{"schema": 1, "suites": [{"task": "t", "mode": "m", "phases": {"write": {"p50": true}}}]}',
                 bad_p50, canon({"schema": SCHEMA, "suites": [duplicate, duplicate]})):
        try:
            parse_baseline(text)
        except ValueError as exc:
            assert str(exc).startswith("baseline:"), exc
        else:
            raise AssertionError(f"baseline accepted: {text}")


def _dst_faults(content: TaskContent, root: Path) -> None:
    options = Options(task=content.name)
    write_task, tree_digest = builder.write_task, builder.tree_digest
    verify_calls = itertools.cycle((False, True))

    def flaky_digest(path: Path) -> str:
        if next(verify_calls):
            raise OSError()
        return tree_digest(path)

    def corrupt(*args: Any, **kwargs: Any) -> dict[str, Any]:
        entry = write_task(*args, **kwargs)
        target = Path(args[2]) / entry["name"] / "task.toml"
        target.write_text(target.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        return entry

    scratch = root / "faults"
    cases = (
        (patch.object(builder, "write_task", side_effect=corrupt), SAMPLE_A, "verify: tree digest mismatch"),
        (patch.object(audit, "audit_content", side_effect=OSError("disk gone")), SAMPLE_A, "audit: disk gone"),
        (patch.object(builder, "render_task", side_effect=ValueError(f"bad {scratch}/x")), SAMPLE_A,
         "render: bad <scratch>/x"),
        (patch.object(builder, "tree_digest", side_effect=flaky_digest), SAMPLE_A, "verify: OSError"),
        (nullcontext(), (0.125, -0.25, 0.0, 0.0, 0.0),
         "clock: non-monotonic sample"),
    )
    for fault, deltas, expected in cases:
        with fault:
            report = build_report((content,), scratch, options, clock=_script_clock(deltas))
        row = report["suites"][0]
        assert row["errors"] == [expected], row["errors"]
        assert row["samples"] == 0 and row["phases"] == {} and not report["ok"]
        assert report["error_count"] == 1 and report["phase_p50_ms"]["total"] == 0.0
        assert "flags=error:" in format_text(report)
        assert not any(scratch.iterdir())


def _dst_execute(content: TaskContent, root: Path) -> None:
    base = ("--task", content.name, "--repeat", "1", "--warmup", "0", "--budget", "write=100", "--json")
    args = build_parser().parse_args((*base, "--strict"))
    code, output, errors = _capture(lambda: _execute(args, (content,), root / "cli", _script_clock(SAMPLE_A)))
    report = json.loads(output)
    assert code == 1 and errors == "" and output == canon(report) + "\n"
    assert report["breach_count"] == 1 and report["budgets"] == {"write": 100.0}
    args = build_parser().parse_args(base)
    code, _, errors = _capture(lambda: _execute(args, (content,), root / "cli", _script_clock(SAMPLE_A)))
    assert code == 0 and errors == ""
    baseline_path = root / "baseline.json"
    baseline_path.write_text(output, encoding="utf-8")
    target = root / "nested" / "profile.txt"
    args = build_parser().parse_args(
        ("--task", content.name, "--repeat", "1", "--warmup", "0", "--strict",
         "--baseline", str(baseline_path), "--out", str(target))
    )
    code, output, errors = _capture(lambda: _execute(args, (content,), root / "cli", _script_clock(SAMPLE_B)))
    text = target.read_text(encoding="utf-8")
    assert code == 1 and output == errors == "" and "regression:write" in text
    assert text.startswith("schema=1 ") and f"task={content.name} " in text


def _dst_main(contents: Sequence[TaskContent], root: Path) -> None:
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and "--budget" in output and "--baseline" in output and errors == ""
    narrow = next(content for content in contents if "solo" not in content.modes)
    invalid = (
        ("--repeat", "0"), ("--repeat", str(MAX_REPEAT + 1)), ("--warmup", "-1"), ("--warmup", "x"),
        ("--budget", "nope"), ("--budget", "write=nan"), ("--budget", "total=-1"),
        ("--budget", "write=1", "--budget", "write=2"), ("--max-regression-pct", "inf"),
        ("--noise-floor-ms", "-0.5"), ("--task", "not-a-real-suite"), ("--mode", "bogus"),
        ("--task", narrow.name, "--mode", "solo"), ("--task", narrow.name, "--baseline", str(root / "absent.json")),
    )
    for argv in invalid:
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv
    real = ("--task", narrow.name, "--repeat", "1", "--warmup", "0", "--json")
    code, output, errors = _capture(lambda: main(real))
    report = json.loads(output)
    assert code == 0 and errors == "" and output == canon(report) + "\n"
    row = report["suites"][0]
    assert row["task"] == narrow.name and row["mode"] == narrow.modes[0] and row["samples"] == 1
    assert all(row["phases"][phase]["p50"] >= 0 for phase in STAT_PHASES)
    multi = next(content for content in contents if len(content.modes) > 1)
    selected = _select(contents, multi.name, "all")
    assert [mode for _, mode in selected] == list(multi.modes)
    assert len(_select(contents, None, None)) == len(contents)


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    contents = builder.all_contents()
    assert 1 < len(contents) <= MAX_SUITES
    content = contents[0]
    report = _dst_stats(content, root)
    _dst_baseline(content, root, report)
    _dst_faults(content, root)
    _dst_execute(content, root)
    _dst_main(contents, root)
    args = build_parser().parse_args(())
    options = options_from_args(args)
    assert options == Options() and args.out is None and args.baseline is None
    assert not args.strict and not args.json


if __name__ == "__main__":
    raise SystemExit(main())
