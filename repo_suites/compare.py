from __future__ import annotations

import argparse
import math
import random
import sqlite3
import statistics
from collections.abc import Mapping, Sequence
from contextlib import closing, redirect_stdout
from html import escape
from io import StringIO
from pathlib import Path
from typing import Any

from . import store
from .rt_common import GENESIS, canon, make_row

MAX_COMPARE_RUNS = 100_000
Run = tuple[float, float, int]


def fisher_two_sided(a_pass: int, a_fail: int, b_pass: int, b_fail: int) -> float:
    assert all(type(n) is int and n >= 0 for n in (a_pass, a_fail, b_pass, b_fail))
    a_total = a_pass + a_fail
    passed = a_pass + b_pass
    failed = a_fail + b_fail
    low = max(0, a_total - failed)
    high = min(a_total, passed)
    assert low <= a_pass <= high
    observed = math.comb(passed, a_pass) * math.comb(failed, a_fail)
    weight = math.comb(passed, low) * math.comb(failed, a_total - low)
    tail = 0
    for k in range(low, high + 1):
        if weight <= observed:
            tail += weight
        if k < high:
            weight = weight * (passed - k) * (a_total - k) // ((k + 1) * (failed - a_total + k + 1))
    denominator = math.comb(passed + failed, a_total)
    assert 0 < observed <= tail <= denominator
    return max(0.0, min(1.0, tail / denominator))


def _load_runs(
    db_path: Path, a: str, b: str, task_filter: str | None,
) -> tuple[dict[str, dict[str, list[Run]]], dict[str, int]]:
    grouped: dict[str, dict[str, list[Run]]] = {a: {}, b: {}}
    unmeasured = {a: 0, b: 0}
    with closing(store._readonly(db_path)) as conn:
        rows = conn.execute(
            "SELECT task,mode,reward,wall_seconds,COALESCE(tokens_in,0)+COALESCE(tokens_out,0) "
            "FROM runs WHERE mode IN (?,?) AND (? IS NULL OR task=?) LIMIT ?",
            (a, b, task_filter, task_filter, MAX_COMPARE_RUNS + 1),
        )
        for index, (task, mode, reward, wall, tokens) in enumerate(rows):
            if index >= MAX_COMPARE_RUNS:
                raise ValueError(f"comparison exceeds {MAX_COMPARE_RUNS} runs; restrict --task")
            if reward is None:
                unmeasured[mode] += 1
                continue
            assert isinstance(task, str) and mode in grouped
            assert math.isfinite(reward) and math.isfinite(wall) and wall >= 0 and tokens >= 0
            grouped[mode].setdefault(task, []).append((reward, wall, tokens))
    return grouped, unmeasured


def _metrics(runs: Sequence[Run]) -> dict[str, Any]:
    count = len(runs)
    passed = sum(reward == 1.0 for reward, _, _ in runs)
    tokens = sum(tokens for _, _, tokens in runs)
    assert 0 <= passed <= count and tokens >= 0
    return {
        "runs": count,
        "passed": passed,
        "pass_rate": passed / count if count else None,
        "median_wall_seconds": statistics.median(wall for _, wall, _ in runs) if count else None,
        "tokens_total": tokens,
        "tokens_per_pass": tokens / passed if passed else None,
    }


def _ratio(numerator: float | None, denominator: float | None) -> float | None:
    if numerator is None or denominator is None or denominator == 0:
        return None
    return numerator / denominator


def _comparison(left: Sequence[Run], right: Sequence[Run]) -> dict[str, Any]:
    a, b = _metrics(left), _metrics(right)
    assert bool(left) == bool(right)
    return {
        "a": a,
        "b": b,
        "pass_rate_delta": b["pass_rate"] - a["pass_rate"] if left else None,
        "time_ratio": _ratio(b["median_wall_seconds"], a["median_wall_seconds"]),
        "token_ratio": _ratio(b["tokens_per_pass"], a["tokens_per_pass"]),
        "fisher_p_two_sided": fisher_two_sided(
            a["passed"], a["runs"] - a["passed"], b["passed"], b["runs"] - b["passed"],
        ) if left else None,
    }


def compare_modes(db_path: Path, a: str, b: str, task_filter: str | None = None) -> dict[str, Any]:
    assert a and b
    grouped, unmeasured = _load_runs(db_path, a, b, task_filter)
    left, right = grouped[a], grouped[b]
    matched = sorted(left.keys() & right.keys())
    per_task = {task: _comparison(left[task], right[task]) for task in matched}
    overall = _comparison(
        [run for task in matched for run in left[task]],
        [run for task in matched for run in right[task]],
    )
    overall["pooled_pass_rate_delta"] = overall["pass_rate_delta"]
    for arm in ("a", "b"):
        overall[arm]["mean_task_pass_rate"] = (
            statistics.mean(row[arm]["pass_rate"] for row in per_task.values()) if matched else None
        )
    overall["pass_rate_delta"] = (
        statistics.mean(row["pass_rate_delta"] for row in per_task.values()) if matched else None
    )
    return {
        "a": a,
        "b": b,
        "task_filter": task_filter,
        "matched_tasks": matched,
        "unmatched_tasks": {"a_only": sorted(left.keys() - right.keys()), "b_only": sorted(right.keys() - left.keys())},
        "unmeasured_runs": {"a": unmeasured[a], "b": unmeasured[b]},
        "per_task": per_task,
        "overall": overall,
    }


def _cell(text: str) -> str:
    return escape(text).replace("\\", "&#92;").replace("|", "&#124;").replace("\n", " ").replace("\r", " ")


def _number(value: float | None, spec: str) -> str:
    return "—" if value is None else format(value, spec)


def _markdown_row(task: str, row: Mapping[str, Any], overall: bool = False) -> str:
    a, b = row["a"], row["b"]
    rate = "mean_task_pass_rate" if overall else "pass_rate"
    cells = [
        _cell(task),
        f'{a["passed"]}/{a["runs"]} ({_number(a[rate], ".1%")})',
        f'{b["passed"]}/{b["runs"]} ({_number(b[rate], ".1%")})',
        _number(row["pass_rate_delta"], "+.1%"),
        _number(a["median_wall_seconds"], ".2f"),
        _number(b["median_wall_seconds"], ".2f"),
        _number(row["time_ratio"], ".3f"),
        _number(a["tokens_per_pass"], ".1f"),
        _number(b["tokens_per_pass"], ".1f"),
        _number(row["token_ratio"], ".3f"),
        _number(row["fisher_p_two_sided"], ".4g"),
    ]
    return "| " + " | ".join(cells) + " |"


def format_compare_md(report: Mapping[str, Any]) -> str:
    lines = [
        "## Paired mode comparison", "",
        f'A: {_cell(report["a"])}; B: {_cell(report["b"])}', "",
        f'Matched tasks: {len(report["matched_tasks"])}', "",
        "| Task | A pass | B pass | B − A | A median s | B median s | Time B/A | "
        "A tokens/pass | B tokens/pass | Token B/A | Fisher p |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    lines.extend(_markdown_row(task, row) for task, row in report["per_task"].items())
    lines.extend([
        _markdown_row("Overall matched", report["overall"], overall=True), "",
        "Overall percentages and delta weight each matched task equally; counts, time, tokens and Fisher p pool matched runs.",
        "Fisher p tests pooled pass/fail counts, not paired individual outcomes.",
        "Tokens/pass includes tokens spent on failed measured runs. Undefined metrics are shown as —.", "",
        f'A-only tasks: {", ".join(map(_cell, report["unmatched_tasks"]["a_only"])) or "none"}',
        f'B-only tasks: {", ".join(map(_cell, report["unmatched_tasks"]["b_only"])) or "none"}',
        f'Excluded unmeasured runs: A={report["unmeasured_runs"]["a"]}, B={report["unmeasured_runs"]["b"]}',
    ])
    return "\n".join(lines)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites verify compare")
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--a", required=True)
    parser.add_argument("--b", required=True)
    parser.add_argument("--task")
    parser.add_argument("--markdown", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if not args.a or not args.b:
        parser.error("mode names must not be empty")
    try:
        report = compare_modes(args.db, args.a, args.b, args.task)
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    print(format_compare_md(report) if args.markdown else canon(report))
    return 0


def _synth_run(path: Path, task: str, mode: str, reward: int | None, rng: random.Random) -> None:
    path.mkdir(parents=True)
    scale = 1 if mode == "solo" else 2
    seats = [f"seat{i}" for i in range(scale)]
    start = make_row(GENESIS, 1, 1.0, "world_started", None, {"task": task, "mode": mode, "seats": seats})
    end = make_row(start["entry_hash"], 2, 1.0 + 10 * scale, "world_closed", None, {})
    (path / "events.jsonl").write_text(canon(start) + "\n" + canon(end) + "\n", encoding="utf-8")
    (path / "summary.json").write_text(canon({"reward": reward}), encoding="utf-8")
    for seat in seats:
        tokens_in = rng.randint(20, 80)
        event = {"type": "message_end", "message": {
            "role": "assistant", "content": "done", "usage": {"input": tokens_in, "output": 100 - tokens_in},
        }}
        (path / f"{seat}.stdout.log").write_text(canon(event) + "\n", encoding="utf-8")


def run_dst(root: Path) -> None:
    assert fisher_two_sided(5, 0, 0, 5) < 0.05
    assert math.isclose(fisher_two_sided(5, 0, 0, 5), 2 / math.comb(10, 5))
    assert fisher_two_sided(3, 3, 3, 3) == fisher_two_sided(0, 0, 0, 0) == 1.0
    assert fisher_two_sided(2, 3, 5, 1) == fisher_two_sided(5, 1, 2, 3)
    rng = random.Random(20261206)
    cases: list[tuple[str, str, int | None]] = [
        ("x", "solo", 1), ("x", "solo", 0), ("x", "team", 1), ("x", "team", 1), ("x", "team", 1),
        ("y", "solo", 1), ("y", "solo", 1), ("y", "team", 0), ("y", "team", 0),
        ("only-a", "solo", 0), ("only-b", "team", 1), ("x", "team", None),
    ]
    rng.shuffle(cases)
    for i, (task, mode, reward) in enumerate(cases):
        _synth_run(root / "runs" / f"run-{i}", task, mode, reward, rng)
    db = root / "compare.db"
    assert store.ingest_path(db, root / "runs")["runs_ingested"] == len(cases)
    result = compare_modes(db, "solo", "team")
    overall = result["overall"]
    assert result["matched_tasks"] == ["x", "y"]
    assert result["unmatched_tasks"] == {"a_only": ["only-a"], "b_only": ["only-b"]}
    assert result["unmeasured_runs"] == {"a": 0, "b": 1}
    assert result["per_task"]["x"]["pass_rate_delta"] == 0.5
    assert result["per_task"]["y"]["pass_rate_delta"] == -1
    assert result["per_task"]["y"]["token_ratio"] is None
    assert overall["a"]["runs"] == 4 and overall["b"]["runs"] == 5
    assert overall["pass_rate_delta"] == -0.25
    assert math.isclose(overall["pooled_pass_rate_delta"], -0.15)
    assert overall["time_ratio"] == 2 and math.isclose(overall["token_ratio"], 2.5)
    assert overall["fisher_p_two_sided"] == fisher_two_sided(3, 1, 3, 2)
    reversed_report = compare_modes(db, "team", "solo")
    assert reversed_report["overall"]["pass_rate_delta"] == 0.25
    assert reversed_report["overall"]["time_ratio"] == 0.5
    assert compare_modes(db, "solo", "team", "x")["overall"]["pass_rate_delta"] == 0.5
    empty = compare_modes(db, "solo", "team", "only-a")
    assert empty["matched_tasks"] == [] and empty["overall"]["fisher_p_two_sided"] is None
    assert empty["overall"]["pass_rate_delta"] is None and empty["overall"]["time_ratio"] is None
    rendered = format_compare_md(result)
    assert "| Task |" in rendered and "| Overall matched |" in rendered and "-25.0%" in rendered
    assert "only-a" in rendered and chr(92) + "$" not in rendered
    with redirect_stdout(StringIO()) as out:
        assert main(["--db", str(db), "--a", "solo", "--b", "team", "--markdown"]) == 0
    assert out.getvalue() == rendered + "\n"
    with redirect_stdout(StringIO()) as out:
        assert main(["--db", str(db), "--a", "solo", "--b", "team", "--task", "x"]) == 0
    assert out.getvalue() == canon(compare_modes(db, "solo", "team", "x")) + "\n"


if __name__ == "__main__":
    raise SystemExit(main())
