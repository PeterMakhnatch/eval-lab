from __future__ import annotations

import argparse
import json
import math
import random
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from . import harbor_import, trace_audit
from .rt_common import canon

SCHEMA = 1
MAX_RUNS = 256
MAX_TOOLS = 256
MAX_TOP = 256
MAX_STREAM_CALLS = trace_audit.MAX_RECORDS
DEFAULT_TOP = 10
DEFAULT_MAX_ERROR_RATE = 0.5
DEFAULT_MAX_RETRY_RATE = 0.25
DEFAULT_MAX_RETRY_STREAK = 3
OTHER_TOOL = "(other)"
UNNAMED_TOOL = "(unnamed)"
COUNTERS = ("calls", "errors", "retries", "recovered", "abandoned", "chains")
DST_SEEDS = 24
DST_POOL = (("shell", "pytest -q"), ("shell", "rg needle src"), ("edit", "apply_patch"), ("read", "ls"))
Call = tuple[str, str, str, bool]


def _rate(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a number from 0 to 1") from exc
    if not math.isfinite(value) or not 0.0 <= value <= 1.0:
        raise argparse.ArgumentTypeError("must be a number from 0 to 1")
    return value


def _bounded_int(low: int, high: int) -> Callable[[str], int]:
    assert 0 <= low <= high

    def parse(raw: str) -> int:
        try:
            value = int(raw)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"must be an integer from {low} to {high}") from exc
        if not low <= value <= high:
            raise argparse.ArgumentTypeError(f"must be an integer from {low} to {high}")
        return value

    return parse


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.tool_usage",
        description="Report per-seat tool call histograms, error rates, and retry telemetry.",
    )
    parser.add_argument("paths", nargs="+", type=Path, help="run directories or directories of runs")
    parser.add_argument("--seat", help="report only this seat")
    parser.add_argument("--top", type=_bounded_int(1, MAX_TOP), default=DEFAULT_TOP)
    parser.add_argument("--max-error-rate", type=_rate, default=DEFAULT_MAX_ERROR_RATE)
    parser.add_argument("--max-retry-rate", type=_rate, default=DEFAULT_MAX_RETRY_RATE)
    parser.add_argument(
        "--max-retry-streak", type=_bounded_int(0, MAX_STREAM_CALLS), default=DEFAULT_MAX_RETRY_STREAK
    )
    parser.add_argument("--strict", action="store_true", help="exit 1 when a seat breaches a limit")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file")
    return parser


def _run_kind(path: Path) -> str | None:
    if not path.is_dir() or path.is_symlink():
        return None
    if (path / "events.jsonl").is_file() or any(path.glob("*.stdout.log")):
        return "native"
    if (path / "result.json").is_file() and (path / "agent" / "trajectory.json").is_file():
        return "harbor"
    return None


def discover_runs(paths: Sequence[Path]) -> tuple[tuple[Path, str], ...]:
    assert 0 < len(paths) <= MAX_RUNS
    found: dict[Path, str] = {}
    for path in paths:
        if not path.exists():
            raise ValueError(f"path does not exist: {path}")
        kind = _run_kind(path)
        if kind is not None:
            found[path.resolve()] = kind
            continue
        if not path.is_dir():
            raise ValueError(f"not a run directory: {path}")
        children = sorted(child for child in path.iterdir() if child.is_dir() and not child.is_symlink())
        for child in children[: MAX_RUNS + 1]:
            child_kind = _run_kind(child)
            if child_kind is not None:
                found[child.resolve()] = child_kind
        if len(found) > MAX_RUNS:
            raise ValueError(f"more than {MAX_RUNS} runs selected")
    if not found:
        raise ValueError("no native runs or Harbor trials found")
    return tuple(sorted(found.items()))


def _native_streams(run_dir: Path) -> dict[tuple[str, str], list[Call]]:
    streams: dict[tuple[str, str], list[Call]] = {}
    for log in sorted(run_dir.glob("*.stdout.log"))[: trace_audit.MAX_SOURCES]:
        seat = log.name.removesuffix(".stdout.log").removesuffix(".pass2")
        calls = streams.setdefault((log.name, seat), [])
        for step in trace_audit.parse_seat_log(log)["steps"][: trace_audit.MAX_STEPS]:
            if step["kind"] == "tool":
                calls.append((step["tool"] or UNNAMED_TOOL, step["normalized"], step["phase"], step["is_error"]))
    return streams


def _harbor_streams(run_dir: Path) -> tuple[str, dict[tuple[str, str], list[Call]]]:
    report, trace = harbor_import.load_harbor_run(run_dir)
    records = trace["records"]
    assert len(records) <= trace_audit.MAX_RECORDS
    streams: dict[tuple[str, str], list[Call]] = {}
    for index, record in enumerate(records):
        if record["kind"] != "tool_input":
            continue
        result = records[index + 1] if index + 1 < len(records) else {}
        paired = result.get("kind") == "tool_result" and result.get("seat") == record["seat"]
        failed = not paired or bool(result.get("is_error"))
        call = (record["tool"] or UNNAMED_TOOL, record["normalized"], record["phase"], failed)
        streams.setdefault((record["source"], record["seat"]), []).append(call)
    return str(report["label"]), streams


def load_run(run_dir: Path, kind: str) -> tuple[str, dict[tuple[str, str], list[Call]]]:
    assert kind in ("native", "harbor")
    if kind == "harbor":
        return _harbor_streams(run_dir)
    return run_dir.name, _native_streams(run_dir)


def _empty_seat() -> dict[str, Any]:
    return {**dict.fromkeys(COUNTERS, 0), "runs": 0, "max_retry_streak": 0,
            "tools": {}, "phases": dict.fromkeys(trace_audit.PHASES, 0)}


def _tool_row(stats: dict[str, Any], tool: str) -> dict[str, int]:
    tools = stats["tools"]
    name = tool if tool in tools or len(tools) < MAX_TOOLS - 1 else OTHER_TOOL
    return tools.setdefault(name, {"calls": 0, "errors": 0, "retries": 0})


def _walk_stream(calls: Sequence[Call], stats: dict[str, Any]) -> None:
    assert len(calls) <= MAX_STREAM_CALLS
    previous: tuple[str, str] | None = None
    previous_failed = False
    streak = 0
    for tool, normalized, phase, failed in calls:
        row = _tool_row(stats, tool)
        identity = (tool, normalized)
        retry = previous_failed and identity == previous
        if not retry and streak > 0:
            stats["abandoned"] += 1
            streak = 0
        if retry:
            stats["chains"] += int(streak == 0)
            streak += 1
            stats["retries"] += 1
            row["retries"] += 1
            stats["max_retry_streak"] = max(stats["max_retry_streak"], streak)
            if not failed:
                stats["recovered"] += 1
                streak = 0
        stats["calls"] += 1
        stats["errors"] += int(failed)
        stats["phases"][phase] += 1
        row["calls"] += 1
        row["errors"] += int(failed)
        previous, previous_failed = identity, failed
    stats["abandoned"] += int(streak > 0)


def _ratio(numerator: int, denominator: int) -> float:
    assert numerator >= 0 and denominator >= 0
    return round(numerator / denominator, 6) if denominator else 0.0


def _histogram(tools: Mapping[str, Mapping[str, int]], top: int) -> list[dict[str, Any]]:
    ordered = sorted(tools.items(), key=lambda item: (-item[1]["calls"], item[0]))
    return [
        {"tool": tool, **counts, "error_rate": _ratio(counts["errors"], counts["calls"])}
        for tool, counts in ordered[:top]
    ]


def _finish(stats: dict[str, Any], top: int) -> dict[str, Any]:
    assert stats["errors"] <= stats["calls"] and stats["retries"] <= stats["calls"]
    assert stats["recovered"] + stats["abandoned"] == stats["chains"] <= stats["retries"]
    assert stats["max_retry_streak"] <= stats["retries"]
    assert sum(row["calls"] for row in stats["tools"].values()) == stats["calls"]
    assert sum(stats["phases"].values()) == stats["calls"]
    return {
        **{key: value for key, value in stats.items() if key != "tools"},
        "error_rate": _ratio(stats["errors"], stats["calls"]),
        "retry_rate": _ratio(stats["retries"], stats["calls"]),
        "recovery_rate": _ratio(stats["recovered"], stats["chains"]),
        "tool_count": len(stats["tools"]),
        "tools": _histogram(stats["tools"], top),
    }


def _merge(total: dict[str, Any], stats: Mapping[str, Any]) -> None:
    for key in COUNTERS:
        total[key] += stats[key]
    total["runs"] = max(total["runs"], stats["runs"])
    total["max_retry_streak"] = max(total["max_retry_streak"], stats["max_retry_streak"])
    for phase, count in stats["phases"].items():
        total["phases"][phase] += count
    for tool, counts in stats["tools"].items():
        row = _tool_row(total, tool)
        for key, value in counts.items():
            row[key] += value


def _breaches(seats: Mapping[str, Mapping[str, Any]], limits: Mapping[str, float]) -> list[dict[str, Any]]:
    found = []
    for seat in sorted(seats):
        for metric, key in (("error_rate", "max_error_rate"), ("retry_rate", "max_retry_rate"),
                            ("max_retry_streak", "max_retry_streak")):
            value, limit = seats[seat][metric], limits[key]
            if value > limit:
                found.append({"seat": seat, "metric": metric, "value": value, "limit": limit})
    return found


def _accumulate(
    loaded: Sequence[tuple[Path, str, str, Mapping[tuple[str, str], Sequence[Call]]]], seat: str | None
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    assert len(loaded) <= MAX_RUNS
    runs: list[dict[str, Any]] = []
    seats: dict[str, dict[str, Any]] = {}
    for path, kind, label, streams in loaded:
        present: set[str] = set()
        calls = 0
        for (stream, name), stream_calls in streams.items():
            if seat is not None and name != seat:
                continue
            assert stream
            present.add(name)
            calls += len(stream_calls)
            _walk_stream(stream_calls, seats.setdefault(name, _empty_seat()))
        for name in present:
            seats[name]["runs"] += 1
        runs.append({"label": label, "source": kind, "path": str(path), "calls": calls})
    if seat is not None and seat not in seats:
        raise ValueError(f"no tool streams for seat: {seat}")
    return runs, seats


def summarize(
    loaded: Sequence[tuple[Path, str, str, Mapping[tuple[str, str], Sequence[Call]]]],
    seat: str | None = None,
    top: int = DEFAULT_TOP,
    limits: Mapping[str, float] | None = None,
) -> dict[str, Any]:
    assert 0 < top <= MAX_TOP
    limits = dict(limits or {"max_error_rate": DEFAULT_MAX_ERROR_RATE,
                             "max_retry_rate": DEFAULT_MAX_RETRY_RATE,
                             "max_retry_streak": DEFAULT_MAX_RETRY_STREAK})
    assert set(limits) == {"max_error_rate", "max_retry_rate", "max_retry_streak"}
    runs, raw_seats = _accumulate(loaded, seat)
    total = _empty_seat()
    for stats in raw_seats.values():
        _merge(total, stats)
    total["runs"] = len(runs)
    seats = {name: _finish(raw_seats[name], top) for name in sorted(raw_seats)}
    totals = _finish(total, top)
    assert totals["calls"] == sum(row["calls"] for row in runs)
    breaches = _breaches(seats, limits)
    return {"schema": SCHEMA, "seat_filter": seat, "limits": limits, "runs": runs,
            "totals": {key: value for key, value in totals.items() if key != "tools"},
            "histogram": totals["tools"], "seats": seats, "breaches": breaches, "ok": not breaches}


def build_report(paths: Sequence[Path], seat: str | None = None, top: int = DEFAULT_TOP,
                 limits: Mapping[str, float] | None = None) -> dict[str, Any]:
    loaded = [(path, kind, *load_run(path, kind)) for path, kind in discover_runs(paths)]
    return summarize(loaded, seat, top, limits)


def _counts_text(stats: Mapping[str, Any]) -> str:
    return " ".join(f"{key}={stats[key]}" for key in (
        "runs", "calls", "errors", "error_rate", "retries", "retry_rate",
        "recovered", "abandoned", "max_retry_streak",
    ))


def format_text(report: Mapping[str, Any]) -> str:
    lines = [f"schema={report['schema']} ok={report['ok']} {_counts_text(report['totals'])}"]
    lines.extend(
        f"  tool={row['tool']} calls={row['calls']} errors={row['errors']} "
        f"retries={row['retries']} error_rate={row['error_rate']}"
        for row in report["histogram"]
    )
    for name, stats in report["seats"].items():
        lines.append(f"seat={name} {_counts_text(stats)}")
        lines.extend(
            f"  tool={row['tool']} calls={row['calls']} errors={row['errors']} retries={row['retries']}"
            for row in stats["tools"]
        )
    lines.extend(
        f"breach seat={row['seat']} metric={row['metric']} value={row['value']} limit={row['limit']}"
        for row in report["breaches"]
    )
    return "\n".join(lines)


def _limits(args: argparse.Namespace) -> dict[str, float]:
    return {"max_error_rate": args.max_error_rate, "max_retry_rate": args.max_retry_rate,
            "max_retry_streak": args.max_retry_streak}


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.paths, args.seat, args.top, _limits(args))
        rendered = canon(report) if args.json else format_text(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    if args.out is None:
        print(rendered)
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


def _log_lines(calls: Sequence[tuple[str, str, bool]]) -> list[str]:
    assert len(calls) <= trace_audit.MAX_STEPS
    lines = []
    for index, (tool, command, failed) in enumerate(calls):
        call_id = f"call-{index}"
        lines.append(canon({"type": "tool_execution_start", "toolCallId": call_id,
                            "toolName": tool, "args": {"command": command}}))
        lines.append(canon({"type": "tool_execution_end", "toolCallId": call_id,
                            "isError": failed, "result": "failed" if failed else "ok"}))
    return lines


def _oracle(calls: Sequence[tuple[str, str, bool]]) -> dict[str, int]:
    retry = [index > 0 and calls[index - 1][2] and calls[index - 1][:2] == calls[index][:2]
             for index in range(len(calls))]
    chains = sum(1 for index, flag in enumerate(retry) if flag and not (index > 0 and retry[index - 1]))
    recovered = sum(1 for index, flag in enumerate(retry) if flag and not calls[index][2])
    longest = run = 0
    for flag in retry:
        run = run + 1 if flag else 0
        longest = max(longest, run)
    return {"calls": len(calls), "errors": sum(1 for call in calls if call[2]), "retries": sum(retry),
            "recovered": recovered, "abandoned": chains - recovered, "chains": chains,
            "max_retry_streak": longest}


def _random_calls(rng: random.Random) -> list[tuple[str, str, bool]]:
    calls: list[tuple[str, str, bool]] = []
    for _ in range(rng.randrange(0, 40)):
        identity = calls[-1][:2] if calls and rng.random() < 0.55 else rng.choice(DST_POOL)
        calls.append((identity[0], identity[1], rng.random() < 0.45))
    return calls


def _dst_seed(root: Path, seed: int) -> None:
    rng = random.Random(seed)
    run_dir = root / f"seed-{seed:03d}"
    run_dir.mkdir(parents=True)
    expected: dict[str, dict[str, int]] = {}
    for seat in ("a", "b", "c")[: rng.randrange(1, 4)]:
        calls = _random_calls(rng)
        lines = _log_lines(calls)
        clean = run_dir / f"{seat}.stdout.log"
        clean.write_text("".join(line + "\n" for line in lines), encoding="utf-8")
        expected[seat] = _oracle(calls)
    report = build_report([run_dir], top=MAX_TOP)
    assert report == build_report([run_dir], top=MAX_TOP)
    for seat, counts in expected.items():
        got = report["seats"][seat]
        assert {key: got[key] for key in counts} == counts, (seed, seat, got, counts)
    assert report["totals"]["calls"] == sum(row["calls"] for row in expected.values())
    noisy = root / f"noisy-{seed:03d}"
    noisy.mkdir()
    for seat in expected:
        lines = (run_dir / f"{seat}.stdout.log").read_text(encoding="utf-8").splitlines()
        for _ in range(rng.randrange(1, 4) if lines else 0):
            lines.insert(rng.randrange(1, len(lines) + 1), rng.choice(("{not json", "[1, 2]", "")))
        torn = canon({"type": "tool_execution_start", "toolCallId": "torn"})[:17] if lines else ""
        (noisy / f"{seat}.stdout.log").write_text("".join(line + "\n" for line in lines) + torn, encoding="utf-8")
    faulty = build_report([noisy], top=MAX_TOP)
    assert faulty["seats"] == report["seats"] and faulty["totals"] == report["totals"]


def _harbor_step(index: int, command: str, ok: bool) -> dict[str, Any]:
    call_id = f"call-{index}"
    return {"step_id": index, "source": "agent", "tool_calls": [
        {"tool_call_id": call_id, "function_name": "bash", "arguments": {"command": command}}],
        "observation": {"results": [{"source_call_id": call_id, "content": f"exit code {0 if ok else 1}"}]}}


def _dst_harbor(root: Path) -> Path:
    trial = root / "harbor" / "trial-1"
    (trial / "agent").mkdir(parents=True)
    (trial / "result.json").write_text(canon({"trial_name": "dst-trial"}), encoding="utf-8")
    steps = [_harbor_step(2, "pytest -q", False), _harbor_step(3, "pytest -q", False),
             _harbor_step(4, "pytest -q", True), _harbor_step(5, "ls", False)]
    trajectory = {"steps": [{"step_id": 1, "source": "user", "message": "solve"}, *steps],
                  "subagent_trajectories": {"reviewer": {"steps": [_harbor_step(1, "git diff", True)]}}}
    (trial / "agent" / "trajectory.json").write_text(canon(trajectory), encoding="utf-8")
    report = build_report([trial.parent])
    main_seat, reviewer = report["seats"]["main"], report["seats"]["reviewer"]
    assert report["runs"][0]["label"] == "dst-trial" and report["runs"][0]["source"] == "harbor"
    assert (main_seat["calls"], main_seat["errors"], main_seat["retries"]) == (4, 3, 2)
    assert (main_seat["chains"], main_seat["recovered"], main_seat["abandoned"]) == (1, 1, 0)
    assert main_seat["max_retry_streak"] == 2 and main_seat["recovery_rate"] == 1.0
    assert reviewer["calls"] == 1 and reviewer["errors"] == 0 and reviewer["retries"] == 0
    assert report["histogram"] == [{"tool": "bash", "calls": 5, "errors": 3, "retries": 2, "error_rate": 0.6}]
    assert [row["metric"] for row in report["breaches"]] == ["error_rate", "retry_rate"]
    return trial


def _dst_faults(root: Path, native: Path, trial: Path) -> None:
    broken = root / "broken" / "trial"
    (broken / "agent").mkdir(parents=True)
    (broken / "result.json").write_text("{}", encoding="utf-8")
    (broken / "agent" / "trajectory.json").write_text("{\"steps\": [", encoding="utf-8")
    (root / "empty").mkdir()
    (root / "file.txt").write_text("x", encoding="utf-8")
    linked = root / "linked"
    linked.mkdir()
    (linked / "alias").symlink_to(native, target_is_directory=True)
    for argv in ((str(broken),), (str(root / "missing"),), (str(root / "empty"),),
                 (str(root / "file.txt"),), (str(linked),), (str(native), "--seat", "zz"),
                 (str(native), "--top", "0"), (str(native), "--max-retry-streak", "-1")):
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv
    for value in ("-0.1", "1.5", "nan", "inf", "x"):
        for option in ("--max-error-rate", "--max-retry-rate"):
            code, output, errors = _capture(lambda option=option, value=value: main((str(native), option, value)))
            assert code == 2 and output == "" and "error:" in errors
    forward = build_report([native, trial])
    assert canon(forward) == canon(build_report([trial, native, native]))
    assert len(forward["runs"]) == 2


def _dst_cli(root: Path, native: Path, trial: Path) -> None:
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and "--max-retry-rate" in output and errors == ""
    paths = (str(native), str(trial))
    code, output, errors = _capture(lambda: main((*paths, "--json", "--strict")))
    report = json.loads(output)
    assert code == 1 and errors == "" and output == canon(report) + "\n" and not report["ok"]
    code, output, _ = _capture(lambda: main((*paths, "--json")))
    assert code == 0 and json.loads(output) == report
    relaxed = ("--max-error-rate", "1", "--max-retry-rate", "1", "--max-retry-streak", "100")
    code, output, _ = _capture(lambda: main((*paths, "--strict", *relaxed)))
    assert code == 0 and output.startswith("schema=1 ok=True") and "breach " not in output
    code, output, _ = _capture(lambda: main((str(trial), "--seat", "reviewer", "--top", "1")))
    assert code == 0 and "seat=reviewer" in output and "seat=main" not in output
    target = root / "nested" / "usage.json"
    code, output, errors = _capture(lambda: main((*paths, "--json", "--out", str(target))))
    assert code == 0 and output == "" and errors == ""
    assert target.read_text(encoding="utf-8") == canon(report) + "\n"
    args = build_parser().parse_args((str(native),))
    assert args.top == DEFAULT_TOP and args.seat is None and args.out is None
    assert args.max_error_rate == DEFAULT_MAX_ERROR_RATE and args.max_retry_rate == DEFAULT_MAX_RETRY_RATE
    assert args.max_retry_streak == DEFAULT_MAX_RETRY_STREAK and not args.strict and not args.json


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    for seed in range(DST_SEEDS):
        _dst_seed(root / "seeds", seed)
    native = root / "seeds" / "seed-000"
    many = build_report([root / "seeds"], top=1)
    assert len(many["runs"]) == 2 * DST_SEEDS and len(many["histogram"]) == 1
    assert all(len(stats["tools"]) <= 1 for stats in many["seats"].values())
    trial = _dst_harbor(root)
    _dst_faults(root, native, trial)
    _dst_cli(root, native, trial)


if __name__ == "__main__":
    raise SystemExit(main())
