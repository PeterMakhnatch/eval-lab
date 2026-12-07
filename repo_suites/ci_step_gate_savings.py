from __future__ import annotations

import argparse
import heapq
import json
import math
import random
import statistics
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any, NamedTuple
from unittest.mock import patch

from .rt_common import canon

SCHEMA = 1
MAX_INPUT_BYTES = 8 << 20
MAX_JOBS = 256
MAX_NEEDS = 64
MAX_STEPS_PER_JOB = 128
MAX_TOTAL_STEPS = 4096
MAX_SAMPLES = 1024
MAX_NAME_CHARS = 200
MAX_SAMPLE_SECONDS = 7 * 24 * 3600.0
MAX_BUDGET_SECONDS = MAX_SAMPLE_SECONDS * MAX_JOBS * (MAX_STEPS_PER_JOB + 1)
MAX_TOP = MAX_TOTAL_STEPS
MAX_BRUTE_STEPS = 100_000
STATS = ("median", "mean", "min", "max")
STATUSES = ("saves", "parallel_path", "off_critical_path", "zero_duration", "unmeasured")
DST_SEEDS = tuple(range(64))
AGGREGATES: dict[str, Callable[[Sequence[float]], float]] = {
    "median": statistics.median,
    "mean": lambda values: math.fsum(values) / len(values),
    "min": min,
    "max": max,
}


class Step(NamedTuple):
    name: str
    index: int
    duration_ms: int
    samples: int


class Job(NamedTuple):
    name: str
    needs: tuple[str, ...]
    overhead_ms: int
    steps: tuple[Step, ...]


class Model(NamedTuple):
    order: tuple[str, ...]
    jobs: Mapping[str, Job]


def _top(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"must be an integer in [1, {MAX_TOP}]") from exc
    if not 1 <= value <= MAX_TOP:
        raise argparse.ArgumentTypeError(f"must be an integer in [1, {MAX_TOP}]")
    return value


def _budget_seconds(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be finite nonnegative seconds") from exc
    if not math.isfinite(value) or not 0 <= value <= MAX_BUDGET_SECONDS:
        raise argparse.ArgumentTypeError("must be finite nonnegative seconds")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.ci_step_gate_savings",
        description=(
            "Rank CI steps by the gate time saved if each step is removed. The gate is the "
            "longest job dependency path; steps inside a job run in sequence. A step saves "
            "zero when an equally long parallel path remains."
        ),
        epilog=(
            "Input JSON: {\"jobs\": {NAME: {\"needs\": [NAME], \"overhead_seconds\": S, "
            "\"steps\": [{\"name\": STEP, \"seconds\": [S, ...]}]}}}. A step without samples "
            "is unmeasured. Exit codes: 0 report written, 1 findings with --strict, 2 usage "
            "or input error."
        ),
    )
    parser.add_argument("timings", type=Path, help="JSON file with jobs, needs, and step samples")
    parser.add_argument("--stat", choices=STATS, default="median", help="sample aggregate")
    parser.add_argument("--top", type=_top, help="show only the first N ranked steps")
    parser.add_argument(
        "--max-gate-seconds", type=_budget_seconds, help="report a finding above this gate time"
    )
    parser.add_argument("--strict", action="store_true", help="exit 1 when the report has findings")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file, not stdout")
    return parser


def _reject_constant(raw: str) -> Any:
    raise ValueError(f"timings: non-finite number {raw} is not allowed")


def _name(raw: Any, where: str) -> str:
    if not isinstance(raw, str) or not raw or len(raw) > MAX_NAME_CHARS:
        raise ValueError(f"{where}: names must be nonempty strings of at most {MAX_NAME_CHARS} chars")
    return raw


def _samples(raw: Any, where: str) -> tuple[float, ...]:
    values = raw if isinstance(raw, list) else [raw]
    if len(values) > MAX_SAMPLES:
        raise ValueError(f"{where}: at most {MAX_SAMPLES} samples are allowed")
    for value in values:
        number = not isinstance(value, bool) and isinstance(value, int | float)
        if not number or not math.isfinite(value) or not 0 <= value <= MAX_SAMPLE_SECONDS:
            raise ValueError(f"{where}: samples must be seconds in [0, {MAX_SAMPLE_SECONDS:g}]")
    return tuple(float(value) for value in values)


def _aggregate_ms(samples: Sequence[float], stat: str) -> int:
    assert samples and stat in STATS
    value = AGGREGATES[stat](samples)
    assert math.isfinite(value) and 0 <= value <= MAX_SAMPLE_SECONDS
    return round(value * 1000.0)


def _parse_step(raw: Any, where: str, index: int, stat: str) -> Step:
    if not isinstance(raw, dict):
        raise ValueError(f"{where}: must be an object")
    samples = _samples(raw.get("seconds", []), f"{where}.seconds")
    duration_ms = _aggregate_ms(samples, stat) if samples else 0
    return Step(_name(raw.get("name"), f"{where}.name"), index, duration_ms, len(samples))


def _parse_job(name: str, raw: Any, stat: str) -> Job:
    where = f"jobs.{name}"
    if not isinstance(raw, dict):
        raise ValueError(f"{where}: must be an object")
    needs_raw = raw.get("needs", [])
    needs_list = [needs_raw] if isinstance(needs_raw, str) else needs_raw
    if not isinstance(needs_list, list) or len(needs_list) > MAX_NEEDS:
        raise ValueError(f"{where}.needs: must be a name or a list of at most {MAX_NEEDS} names")
    needs = tuple(_name(need, f"{where}.needs") for need in needs_list)
    if len(set(needs)) != len(needs) or name in needs:
        raise ValueError(f"{where}.needs: must not repeat a job or name the job itself")
    steps_raw = raw.get("steps", [])
    if not isinstance(steps_raw, list) or len(steps_raw) > MAX_STEPS_PER_JOB:
        raise ValueError(f"{where}.steps: must be a list of at most {MAX_STEPS_PER_JOB} steps")
    steps = tuple(
        _parse_step(item, f"{where}.steps[{index}]", index, stat)
        for index, item in enumerate(steps_raw)
    )
    overhead = _samples(raw.get("overhead_seconds", []), f"{where}.overhead_seconds")
    overhead_ms = _aggregate_ms(overhead, stat) if overhead else 0
    return Job(name, tuple(sorted(needs)), overhead_ms, steps)


def _topo_order(jobs: Mapping[str, Job]) -> tuple[str, ...]:
    indegree = {name: len(job.needs) for name, job in jobs.items()}
    children: dict[str, list[str]] = {name: [] for name in jobs}
    for name, job in jobs.items():
        for need in job.needs:
            children[need].append(name)
    ready = sorted(name for name, degree in indegree.items() if degree == 0)
    order: list[str] = []
    for _ in range(len(jobs)):
        if not ready:
            break
        name = heapq.heappop(ready)
        order.append(name)
        for child in children[name]:
            indegree[child] -= 1
            if indegree[child] == 0:
                heapq.heappush(ready, child)
    if len(order) != len(jobs):
        stuck = sorted(set(jobs) - set(order))
        raise ValueError(f"jobs: dependency cycle among {', '.join(stuck)}")
    assert len(set(order)) == len(jobs)
    return tuple(order)


def parse_model(document: Any, stat: str) -> Model:
    assert stat in STATS
    if not isinstance(document, dict) or not isinstance(document.get("jobs"), dict):
        raise ValueError("timings: expected an object with a jobs object")
    raw_jobs = document["jobs"]
    if not 0 < len(raw_jobs) <= MAX_JOBS:
        raise ValueError(f"jobs: expected 1 to {MAX_JOBS} jobs")
    jobs = {
        _name(name, "jobs"): _parse_job(name, raw, stat) for name, raw in sorted(raw_jobs.items())
    }
    if sum(len(job.steps) for job in jobs.values()) > MAX_TOTAL_STEPS:
        raise ValueError(f"jobs: at most {MAX_TOTAL_STEPS} steps are allowed")
    for job in jobs.values():
        unknown = [need for need in job.needs if need not in jobs]
        if unknown:
            raise ValueError(f"jobs.{job.name}.needs: unknown job {unknown[0]}")
    return Model(_topo_order(jobs), jobs)


def load_model(path: Path, stat: str) -> Model:
    assert isinstance(path, Path)
    with path.open("rb") as handle:
        data = handle.read(MAX_INPUT_BYTES + 1)
    if len(data) > MAX_INPUT_BYTES:
        raise ValueError(f"timings: input exceeds {MAX_INPUT_BYTES} bytes")
    document = json.loads(data.decode("utf-8"), parse_constant=_reject_constant)
    return parse_model(document, stat)


def _durations(model: Model) -> dict[str, int]:
    return {
        name: job.overhead_ms + sum(step.duration_ms for step in job.steps)
        for name, job in model.jobs.items()
    }


def _forward(model: Model, durations: Mapping[str, int]) -> tuple[int, tuple[str, ...], dict[str, int]]:
    finish: dict[str, int] = {}
    via: dict[str, str | None] = {}
    for name in model.order:
        best, parent = 0, None
        for need in model.jobs[name].needs:
            if parent is None or finish[need] > best:
                best, parent = finish[need], need
        finish[name] = best + durations[name]
        via[name] = parent
    gate = max(finish.values())
    cursor: str | None = min(name for name in model.order if finish[name] == gate)
    path: list[str] = []
    for _ in range(len(model.order)):
        if cursor is None:
            break
        path.append(cursor)
        cursor = via[cursor]
    assert cursor is None and path
    return gate, tuple(reversed(path)), finish


def _tails(model: Model, durations: Mapping[str, int]) -> dict[str, int]:
    tail = {name: 0 for name in model.order}
    for name in reversed(model.order):
        for need in model.jobs[name].needs:
            tail[need] = max(tail[need], durations[name] + tail[name])
    return tail


def _status(step: Step, saved_ms: int, slack_ms: int) -> str:
    if step.samples == 0:
        return "unmeasured"
    if step.duration_ms == 0:
        return "zero_duration"
    if saved_ms > 0:
        return "saves"
    return "parallel_path" if slack_ms == 0 else "off_critical_path"


def _rank_steps(model: Model) -> tuple[int, tuple[str, ...], list[dict[str, Any]]]:
    durations = _durations(model)
    gate, path, finish = _forward(model, durations)
    tail = _tails(model, durations)
    cache: dict[tuple[str, int], tuple[int, tuple[str, ...]]] = {}
    rows: list[dict[str, Any]] = []
    for name in model.order:
        slack = gate - finish[name] - tail[name]
        assert slack >= 0
        for step in model.jobs[name].steps:
            key = (name, step.duration_ms)
            if key not in cache:
                reduced = {**durations, name: durations[name] - step.duration_ms}
                after, path_after, _ = _forward(model, reduced)
                cache[key] = (after, path_after)
            after, path_after = cache[key]
            saved = gate - after
            assert 0 <= saved <= step.duration_ms
            status = _status(step, saved, slack)
            assert status not in ("parallel_path", "off_critical_path") or name not in path_after
            rows.append({
                "job": name, "step": step.name, "index": step.index, "samples": step.samples,
                "duration_ms": step.duration_ms, "saved_ms": saved, "gate_after_ms": after,
                "job_slack_ms": slack, "status": status, "path_after": list(path_after),
            })
    rows.sort(key=lambda row: (-row["saved_ms"], -row["duration_ms"], row["job"], row["index"]))
    for rank, row in enumerate(rows, start=1):
        row["rank"] = rank
    return gate, path, rows


def build_report(
    model: Model, stat: str, top: int | None = None, max_gate_ms: int | None = None
) -> dict[str, Any]:
    assert stat in STATS and (top is None or 1 <= top <= MAX_TOP)
    gate, path, rows = _rank_steps(model)
    findings = sorted(
        f"unmeasured_step: job={row['job']} index={row['index']} step={row['step']}"
        for row in rows
        if row["status"] == "unmeasured"
    )
    if max_gate_ms is not None and gate > max_gate_ms:
        findings.append(f"gate_over_budget: gate_ms={gate} max_gate_ms={max_gate_ms}")
    shown = rows if top is None else rows[:top]
    return {
        "schema": SCHEMA,
        "stat": stat,
        "gate_ms": gate,
        "critical_path": list(path),
        "job_count": len(model.order),
        "step_count": len(rows),
        "saving_steps": sum(row["status"] == "saves" for row in rows),
        "parallel_path_steps": sum(row["status"] == "parallel_path" for row in rows),
        "max_saved_ms": rows[0]["saved_ms"] if rows else 0,
        "steps": shown,
        "findings": findings,
        "ok": not findings,
    }


def format_text(report: Mapping[str, Any]) -> str:
    lines = [
        f"schema={report['schema']} stat={report['stat']} gate_ms={report['gate_ms']} "
        f"jobs={report['job_count']} steps={report['step_count']} "
        f"saving_steps={report['saving_steps']} parallel_path_steps={report['parallel_path_steps']} "
        f"critical_path={'>'.join(report['critical_path'])} ok={report['ok']}"
    ]
    for row in report["steps"]:
        lines.append(
            f"rank={row['rank']} job={row['job']} index={row['index']} step={row['step']} "
            f"duration_ms={row['duration_ms']} saved_ms={row['saved_ms']} "
            f"gate_after_ms={row['gate_after_ms']} job_slack_ms={row['job_slack_ms']} "
            f"status={row['status']} path_after={'>'.join(row['path_after'])}"
        )
    lines.extend(f"finding={finding}" for finding in report["findings"])
    return "\n".join(lines)


def _emit(args: argparse.Namespace, report: Mapping[str, Any]) -> int:
    rendered = canon(report) if args.json else format_text(report)
    if args.out is None:
        print(rendered)
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    return int(args.strict and not report["ok"])


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    budget = None if args.max_gate_seconds is None else round(args.max_gate_seconds * 1000.0)
    try:
        model = load_model(args.timings, args.stat)
        return _emit(args, build_report(model, args.stat, args.top, budget))
    except (OSError, ValueError) as exc:
        parser.error(" ".join(str(exc).splitlines()))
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


def _fixture(integration: float) -> dict[str, Any]:
    return {"jobs": {
        "deploy": {"needs": ["test_a", "test_b"], "steps": [{"name": "publish", "seconds": 10}]},
        "lint": {"steps": [{"name": "ruff", "seconds": [30, 29, 31]}]},
        "build": {"overhead_seconds": 2, "steps": [
            {"name": "checkout", "seconds": [4, 5, 6]}, {"name": "compile", "seconds": [40]},
        ]},
        "test_b": {"needs": "build", "steps": [
            {"name": "setup", "seconds": 20}, {"name": "integration", "seconds": [integration]},
        ]},
        "test_a": {"needs": ["build"], "steps": [{"name": "unit", "seconds": [60.0]}]},
    }}


def _by_step(report: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    rows = {row["step"]: row for row in report["steps"]}
    assert len(rows) == len(report["steps"])
    return rows


def _dst_parallel_tie() -> None:
    report = build_report(parse_model(_fixture(40), "median"), "median")
    rows = _by_step(report)
    assert report["gate_ms"] == 117_000 and report["ok"]
    assert report["critical_path"] == ["build", "test_a", "deploy"]
    assert [row["step"] for row in report["steps"]] == [
        "compile", "publish", "checkout", "unit", "integration", "ruff", "setup",
    ]
    assert [row["saved_ms"] for row in report["steps"]] == [40_000, 10_000, 5_000, 0, 0, 0, 0]
    assert rows["unit"]["status"] == "parallel_path"
    assert rows["unit"]["path_after"] == ["build", "test_b", "deploy"]
    assert rows["integration"]["path_after"] == ["build", "test_a", "deploy"]
    assert rows["setup"]["status"] == "parallel_path" and rows["setup"]["job_slack_ms"] == 0
    assert rows["ruff"]["status"] == "off_critical_path"
    assert rows["ruff"]["job_slack_ms"] == 87_000
    assert report["saving_steps"] == 3 and report["parallel_path_steps"] == 3
    longer = _by_step(build_report(parse_model(_fixture(41), "median"), "median"))
    assert longer["integration"]["saved_ms"] == 1_000
    assert longer["integration"]["status"] == "saves"
    assert longer["setup"]["saved_ms"] == 1_000
    assert longer["unit"]["status"] == "off_critical_path"
    assert longer["unit"]["job_slack_ms"] == 1_000
    shuffled = {"jobs": dict(reversed(list(_fixture(40)["jobs"].items())))}
    assert canon(build_report(parse_model(shuffled, "median"), "median")) == canon(report)
    peak = _by_step(build_report(parse_model(_fixture(40), "max"), "max"))
    assert peak["checkout"]["duration_ms"] == 6_000 and peak["ruff"]["duration_ms"] == 31_000


def _random_document(rng: random.Random) -> dict[str, Any]:
    names = [f"j{index}" for index in range(rng.randint(1, 7))]
    jobs: dict[str, Any] = {}
    for index, name in enumerate(names):
        steps: list[dict[str, Any]] = []
        for position in range(rng.randint(0, 3)):
            step: dict[str, Any] = {"name": f"s{position}"}
            if rng.random() >= 0.1:
                step["seconds"] = [rng.choice((0, 0.5, 1, 2, 2, 3)) for _ in range(rng.randint(1, 3))]
            steps.append(step)
        needs = [other for other in names[:index] if rng.random() < 0.4]
        jobs[name] = {"needs": needs, "overhead_seconds": rng.choice((0, 1)), "steps": steps}
    items = list(jobs.items())
    rng.shuffle(items)
    return {"jobs": dict(items)}


def _brute_lengths(model: Model) -> dict[tuple[str, ...], int]:
    durations = _durations(model)
    children = {name: [c for c in model.order if name in model.jobs[c].needs] for name in model.order}
    stack: list[tuple[str, ...]] = [(name,) for name in model.order if not model.jobs[name].needs]
    lengths: dict[tuple[str, ...], int] = {}
    for _ in range(MAX_BRUTE_STEPS):
        if not stack:
            break
        path = stack.pop()
        lengths[path] = sum(durations[name] for name in path)
        stack.extend((*path, child) for child in children[path[-1]])
    assert not stack and lengths
    return lengths


def _check_random_row(row: Mapping[str, Any], lengths: Mapping[tuple[str, ...], int], gate: int) -> None:
    job, duration = row["job"], row["duration_ms"]
    after = max(length - (duration if job in path else 0) for path, length in lengths.items())
    tie = any(length == gate and job not in path for path, length in lengths.items())
    on_critical = any(length == gate and job in path for path, length in lengths.items())
    assert row["gate_after_ms"] == after and row["saved_ms"] == gate - after
    assert row["status"] in STATUSES
    assert row["status"] != "saves" or (not tie and row["saved_ms"] > 0)
    assert row["status"] != "parallel_path" or (tie and on_critical and duration > 0)
    assert row["status"] != "off_critical_path" or not on_critical
    assert (row["job_slack_ms"] == 0) == on_critical
    assert (row["status"] == "unmeasured") == (row["samples"] == 0)


def _dst_random(seed: int) -> None:
    rng = random.Random(seed)
    document = _random_document(rng)
    model = parse_model(document, "median")
    report = build_report(model, "median")
    reordered = {"jobs": dict(sorted(document["jobs"].items()))}
    assert canon(report) == canon(build_report(parse_model(reordered, "median"), "median"))
    lengths = _brute_lengths(model)
    gate = max(lengths.values())
    durations = _durations(model)
    path = report["critical_path"]
    assert report["gate_ms"] == gate == sum(durations[name] for name in path)
    assert all(left in model.jobs[right].needs for left, right in zip(path, path[1:], strict=False))
    saved = [row["saved_ms"] for row in report["steps"]]
    assert saved == sorted(saved, reverse=True)
    assert [row["rank"] for row in report["steps"]] == list(range(1, len(saved) + 1))
    for row in report["steps"]:
        _check_random_row(row, lengths, gate)
    assert report["ok"] == all(row["samples"] > 0 for row in report["steps"])


def _expect_usage_error(argv: Sequence[str], needle: str) -> None:
    code, output, errors = _capture(lambda: main(argv))
    assert code == 2 and output == "" and "error:" in errors and needle in errors, (argv, errors)


def _dst_faults(root: Path) -> None:
    cases: tuple[tuple[str, bytes, str], ...] = (
        ("truncated", b"{\"jobs\": {", "Expecting"),
        ("nan", b"{\"jobs\": {\"a\": {\"steps\": [{\"name\": \"s\", \"seconds\": NaN}]}}}", "non-finite"),
        ("latin1", b"{\"jobs\": {\"\xff\": {}}}", "utf-8"),
        ("cycle", canon({"jobs": {"a": {"needs": "b"}, "b": {"needs": ["a"]}}}).encode(), "cycle"),
        ("self", canon({"jobs": {"a": {"needs": ["a"]}}}).encode(), "itself"),
        ("unknown", canon({"jobs": {"a": {"needs": ["zz"]}}}).encode(), "unknown job zz"),
        ("negative", canon({"jobs": {"a": {"steps": [{"name": "s", "seconds": -1}]}}}).encode(), "samples"),
        ("bool", canon({"jobs": {"a": {"steps": [{"name": "s", "seconds": [True]}]}}}).encode(), "samples"),
        ("nameless", canon({"jobs": {"a": {"steps": [{"seconds": 1}]}}}).encode(), "name"),
        ("empty", canon({"jobs": {}}).encode(), "1 to"),
        ("list", canon([1, 2]).encode(), "jobs object"),
        ("samples", canon({"jobs": {"a": {"steps": [{"name": "s", "seconds": [1] * 1025}]}}}).encode(), "at most"),
    )
    for label, data, needle in cases:
        target = root / f"fault-{label}.json"
        target.write_bytes(data)
        _expect_usage_error((str(target),), needle)
    _expect_usage_error((str(root / "missing.json"),), "missing.json")
    _expect_usage_error((str(root),), "error:")
    good = root / "fault-good.json"
    good.write_text(canon(_fixture(40)), encoding="utf-8")
    with patch(f"{__name__}.MAX_INPUT_BYTES", 16):
        _expect_usage_error((str(good),), "exceeds 16 bytes")
    with patch.object(Path, "open", side_effect=PermissionError("injected read fault")):
        _expect_usage_error((str(good),), "injected read fault")
    for argv in (("--top", "0"), ("--top", "x"), ("--stat", "p99"), ("--max-gate-seconds", "nan"),
                 ("--max-gate-seconds", "-1"), ("--max-gate-seconds", "inf")):
        _expect_usage_error((str(good), *argv), "error:")
    _expect_usage_error((), "timings")


def _dst_cli(root: Path) -> None:
    good = root / "cli-good.json"
    good.write_text(canon(_fixture(40)), encoding="utf-8")
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and errors == "" and "--max-gate-seconds" in output and "--strict" in output
    code, output, errors = _capture(lambda: main((str(good), "--json", "--top", "2")))
    report = json.loads(output)
    assert code == 0 and errors == "" and output == canon(report) + "\n"
    assert [row["step"] for row in report["steps"]] == ["compile", "publish"]
    assert report["step_count"] == 7
    code, output, errors = _capture(lambda: main((str(good),)))
    assert code == 0 and errors == "" and "status=parallel_path" in output
    assert output.startswith("schema=1 stat=median gate_ms=117000 ")
    target = root / "nested" / "savings.json"
    code, output, errors = _capture(lambda: main((str(good), "--json", "--out", str(target))))
    assert code == 0 and output == "" and errors == ""
    expected = build_report(parse_model(_fixture(40), "median"), "median")
    assert target.read_text(encoding="utf-8") == canon(expected) + "\n"
    budget = (str(good), "--json", "--max-gate-seconds", "100")
    code, output, _ = _capture(lambda: main((*budget, "--strict")))
    assert code == 1 and json.loads(output)["findings"] == [
        "gate_over_budget: gate_ms=117000 max_gate_ms=100000"
    ]
    code, _, _ = _capture(lambda: main(budget))
    assert code == 0
    code, _, _ = _capture(lambda: main((str(good), "--strict", "--max-gate-seconds", "117")))
    assert code == 0
    partial = _fixture(40)
    partial["jobs"]["deploy"]["steps"].append({"name": "notify", "seconds": []})
    unmeasured = root / "cli-unmeasured.json"
    unmeasured.write_text(canon(partial), encoding="utf-8")
    code, output, _ = _capture(lambda: main((str(unmeasured), "--strict")))
    assert code == 1 and "finding=unmeasured_step: job=deploy index=1 step=notify" in output
    assert "status=unmeasured" in output
    code, _, _ = _capture(lambda: main((str(unmeasured),)))
    assert code == 0


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_parallel_tie()
    for seed in DST_SEEDS:
        _dst_random(seed)
    _dst_faults(root)
    _dst_cli(root)
    args = build_parser().parse_args(("timings.json",))
    assert args.stat == "median" and args.top is None and args.max_gate_seconds is None
    assert not args.strict and not args.json and args.out is None


if __name__ == "__main__":
    raise SystemExit(main())
