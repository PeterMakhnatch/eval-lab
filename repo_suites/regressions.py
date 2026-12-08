from __future__ import annotations

import argparse
import math
import sqlite3
import statistics
from collections.abc import Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from html import escape
from io import StringIO
from pathlib import Path
from typing import Any

from . import compare, store
from .rt_common import canon

MAX_REGRESSION_RUNS = 100_000
Run = tuple[float, float | None, int]
Selector = tuple[str, str | float, str | float]


def _filter(name: str, value: str | None) -> None:
    if value is not None and (not isinstance(value, str) or not value.strip()):
        raise ValueError(f"{name} must be a non-empty string")


def _selector(
    baseline_mode: str | None, candidate_mode: str | None,
    baseline_model: str | None, candidate_model: str | None, split_at: float | None,
) -> Selector:
    for name, value in (
        ("baseline_mode", baseline_mode), ("candidate_mode", candidate_mode),
        ("baseline_model", baseline_model), ("candidate_model", candidate_model),
    ):
        _filter(name, value)
    modes = baseline_mode is not None or candidate_mode is not None
    models = baseline_model is not None or candidate_model is not None
    if sum((modes, models, split_at is not None)) != 1:
        raise ValueError("select exactly one mode pair, model pair, or split_at")
    if modes:
        if baseline_mode is None or candidate_mode is None or baseline_mode == candidate_mode:
            raise ValueError("provide two distinct mode names")
        return "mode", baseline_mode, candidate_mode
    if models:
        if baseline_model is None or candidate_model is None or baseline_model == candidate_model:
            raise ValueError("provide two distinct model names")
        return "model", baseline_model, candidate_model
    if isinstance(split_at, bool) or not isinstance(split_at, (int, float)) or not math.isfinite(split_at):
        raise ValueError("split_at must be a finite timestamp")
    return "timestamp", float(split_at), float(split_at)


def _load_runs(
    db_path: Path, selector: Selector, task_filter: str | None,
) -> tuple[dict[str, list[Run]], dict[str, list[Run]], dict[str, int]]:
    kind, baseline, candidate = selector
    if kind == "mode":
        left, right = "mode=?", "mode=?"
    elif kind == "model":
        left = right = "EXISTS (SELECT 1 FROM seats WHERE seats.run_key=runs.run_key AND model=?)"
    else:
        assert kind == "timestamp"
        left, right = "ingested_at<?", "ingested_at>=?"
    groups: tuple[dict[str, list[Run]], dict[str, list[Run]]] = ({}, {})
    excluded = {"baseline": 0, "candidate": 0, "overlapping": 0}
    with closing(store._readonly(db_path)) as conn:
        rows = conn.execute(
            f"SELECT task,reward,wall_seconds,COALESCE(tokens_in,0)+COALESCE(tokens_out,0),"
            f"{left} AS in_baseline,{right} AS in_candidate FROM runs "
            "WHERE (? IS NULL OR task=?) AND (in_baseline OR in_candidate) LIMIT ?",
            (baseline, candidate, task_filter, task_filter, MAX_REGRESSION_RUNS + 1),
        )
        for index, (task, reward, wall, tokens, in_baseline, in_candidate) in enumerate(rows):
            if index >= MAX_REGRESSION_RUNS:
                raise ValueError(f"comparison exceeds {MAX_REGRESSION_RUNS} runs; restrict --task")
            assert isinstance(task, str) and task and (in_baseline or in_candidate)
            if in_baseline and in_candidate:
                excluded["overlapping"] += 1
                continue
            arm = 0 if in_baseline else 1
            if reward is None:
                excluded[("baseline", "candidate")[arm]] += 1
                continue
            assert math.isfinite(reward) and (wall is None or (math.isfinite(wall) and wall >= 0))
            assert type(tokens) is int and tokens >= 0
            groups[arm].setdefault(task, []).append((reward, wall, tokens))
    return *groups, excluded


def _metrics(runs: Sequence[Run]) -> dict[str, Any]:
    count = len(runs)
    passed = sum(reward == 1.0 for reward, _, _ in runs)
    walls = [wall for _, wall, _ in runs if wall is not None]
    tokens = sum(tokens for _, _, tokens in runs)
    assert 0 <= passed <= count <= MAX_REGRESSION_RUNS and tokens >= 0
    return {
        "runs": count, "passed": passed, "pass_rate": passed / count if count else None,
        "median_wall_seconds": statistics.median(walls) if walls else None,
        "mean_tokens": tokens / count if count else None,
    }


def _ratio(candidate: float | None, baseline: float | None) -> float | None:
    if candidate is None or baseline is None or baseline == 0:
        return None
    assert candidate >= 0 and baseline > 0
    return candidate / baseline


def _status(delta: float | None, min_drop: float) -> str:
    if delta is None:
        return "unmatched"
    assert -1.0 <= delta <= 1.0
    if delta < 0 and delta <= -min_drop:
        return "regressed"
    if delta > 0 and delta >= min_drop:
        return "improved"
    return "unchanged"


def _comparison(left: Sequence[Run], right: Sequence[Run], min_drop: float) -> dict[str, Any]:
    a, b = _metrics(left), _metrics(right)
    delta = None
    p = None
    if left and right:
        delta = (b["passed"] * a["runs"] - a["passed"] * b["runs"]) / (a["runs"] * b["runs"])
        p = compare.fisher_two_sided(
            a["passed"], a["runs"] - a["passed"], b["passed"], b["runs"] - b["passed"],
        )
        assert 0.0 <= p <= 1.0
    return {
        "baseline": a, "candidate": b, "pass_rate_delta": delta, "status": _status(delta, min_drop),
        "latency_ratio": _ratio(b["median_wall_seconds"], a["median_wall_seconds"]),
        "token_ratio": _ratio(b["mean_tokens"], a["mean_tokens"]), "fisher_p_two_sided": p,
    }


def compare_cohorts(
    db_path: Path,
    baseline_mode: str | None = None,
    candidate_mode: str | None = None,
    baseline_model: str | None = None,
    candidate_model: str | None = None,
    split_at: float | None = None,
    task_filter: str | None = None,
    min_drop: float = 0.15,
) -> dict[str, Any]:
    assert isinstance(db_path, Path)
    if (isinstance(min_drop, bool) or not isinstance(min_drop, (int, float))
        or not 0.0 <= min_drop <= 1.0 or not math.isfinite(min_drop)):
        raise ValueError("min_drop must be a finite number between 0 and 1")
    _filter("task_filter", task_filter)
    selector = _selector(baseline_mode, candidate_mode, baseline_model, candidate_model, split_at)
    left, right, excluded = _load_runs(db_path, selector, task_filter)
    matched = sorted(left.keys() & right.keys())
    per_task = {
        task: _comparison(left.get(task, ()), right.get(task, ()), min_drop)
        for task in sorted(left.keys() | right.keys())
    }
    overall = _comparison(
        [run for task in matched for run in left[task]],
        [run for task in matched for run in right[task]], min_drop,
    )
    overall["pooled_pass_rate_delta"] = overall["pass_rate_delta"]
    regressed = [task for task, row in per_task.items() if row["status"] == "regressed"]
    improved = [task for task, row in per_task.items() if row["status"] == "improved"]
    kind, baseline, candidate = selector
    return {
        "db": str(db_path), "selector": kind, "baseline": baseline, "candidate": candidate,
        "task_filter": task_filter, "min_drop": float(min_drop), "matched_tasks": matched,
        "per_task": per_task, "overall": overall, "regressed_tasks": regressed, "improved_tasks": improved,
        "unmeasured_runs": {arm: excluded[arm] for arm in ("baseline", "candidate")},
        "overlapping_runs": excluded["overlapping"],
        "regression_detected": bool(regressed or overall["status"] == "regressed"),
    }


def _cell(value: Any) -> str:
    return escape(str(value)).replace("\\", "&#92;").replace("|", "&#124;").replace("\n", " ").replace("\r", " ")


def _number(value: float | None, spec: str) -> str:
    return "—" if value is None else format(value, spec)


def _markdown_row(task: str, row: Mapping[str, Any]) -> str:
    cells = [_cell(task)]
    for arm in ("baseline", "candidate"):
        metrics = row[arm]
        cells.append(f"{metrics['passed']}/{metrics['runs']} ({_number(metrics['pass_rate'], '.1%')})")
    cells.extend([
        _number(row["pass_rate_delta"], "+.1%"), row["status"],
        _number(row["latency_ratio"], ".3f"), _number(row["token_ratio"], ".3f"),
        _number(row["fisher_p_two_sided"], ".4g"),
    ])
    return "| " + " | ".join(cells) + " |"


def format_regressions_md(report: Mapping[str, Any]) -> str:
    scope = (
        f"Timestamp split: {report['baseline']} (before vs at or after)"
        if report["selector"] == "timestamp" else
        f"{report['selector'].title()}: {_cell(report['baseline'])} vs {_cell(report['candidate'])}"
    )
    lines = [
        "Run regressions", "===============", "", scope,
        f"Task: {_cell(report['task_filter']) if report['task_filter'] is not None else 'all'}",
        f"Regression detected: {'yes' if report['regression_detected'] else 'no'}",
        f"Minimum change: {report['min_drop']:.1%}", "",
        "| Task | Baseline pass | Candidate pass | Delta | Status | Latency ratio | Token ratio | Fisher p |",
        "| --- | ---: | ---: | ---: | --- | ---: | ---: | ---: |",
    ]
    lines.extend(_markdown_row(task, row) for task, row in sorted(report["per_task"].items()))
    lines.extend([
        _markdown_row("Overall matched (pooled)", report["overall"]), "",
        f"Regressed tasks: {', '.join(map(_cell, report['regressed_tasks'])) or 'none'}",
        f"Improved tasks: {', '.join(map(_cell, report['improved_tasks'])) or 'none'}",
        f"Unmeasured runs: baseline={report['unmeasured_runs']['baseline']}, "
        f"candidate={report['unmeasured_runs']['candidate']}",
        f"Excluded overlapping model runs: {report['overlapping_runs']}", "",
        "Ratios are candidate/baseline (median wall time and mean tokens per measured run).",
        "Overall pools only matched tasks. Regression uses the change threshold, not a Fisher p-value cutoff.",
    ])
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m repo_suites verify regressions")
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--baseline-mode")
    parser.add_argument("--candidate-mode")
    parser.add_argument("--baseline-model")
    parser.add_argument("--candidate-model")
    parser.add_argument("--split-at", type=float)
    parser.add_argument("--task")
    parser.add_argument("--min-drop", type=float, default=0.15)
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    try:
        report = compare_cohorts(
            args.db, args.baseline_mode, args.candidate_mode, args.baseline_model, args.candidate_model,
            args.split_at, args.task, args.min_drop,
        )
        text = canon(report) if args.json else format_regressions_md(report)
        if args.out is None:
            print(text)
        else:
            args.out.write_text(text + "\n", encoding="utf-8")
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    return 1 if args.strict and report["regression_detected"] else 0


def _seed_dst(db: Path) -> None:
    cases = (
        ("regression", (1, 1, 1, 1), (0, 0, 0, 0)),
        ("improvement", (0, 0), (1, 1)),
        ("stable", (1, 0), (0, 1)),
        ("baseline-only", (1,), ()),
        ("candidate-only", (), (0,)),
        ("unmeasured", (None,), (None,)),
    )
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
        for task, baseline, candidate in cases:
            for arm, rewards in enumerate((baseline, candidate)):
                for index, reward in enumerate(rewards):
                    key = f"{task}-{arm}-{index}"
                    conn.execute(
                        "INSERT INTO runs(run_key,task,mode,reward,wall_seconds,tokens_in,tokens_out,ingested_at) "
                        "VALUES (?,?,?,?,?,?,?,?)",
                        (key, task, ("solo", "team")[arm], reward, 10 * (arm + 1), 100 * (arm + 1), 0, arm),
                    )
                    for seat in ("a", "b"):
                        conn.execute("INSERT INTO seats(run_key,seat,model) VALUES (?,?,?)", (key, seat, f"m{arm}"))
        conn.execute("INSERT INTO runs(run_key,task,mode,reward) VALUES ('mixed','mixed','other',1)")
        for arm in (0, 1):
            conn.execute("INSERT INTO seats(run_key,seat,model) VALUES ('mixed',?,?)", (str(arm), f"m{arm}"))


def _dst_reports(db: Path) -> None:
    report = compare_cohorts(db, "solo", "team")
    rows = report["per_task"]
    assert report["regressed_tasks"] == ["regression"] and report["improved_tasks"] == ["improvement"]
    assert report["regression_detected"] and report["unmeasured_runs"] == {"baseline": 1, "candidate": 1}
    assert rows["regression"]["pass_rate_delta"] == -1.0 and rows["stable"]["status"] == "unchanged"
    assert rows["baseline-only"]["status"] == rows["candidate-only"]["status"] == "unmatched"
    assert rows["baseline-only"]["candidate"]["pass_rate"] is None
    assert rows["regression"]["fisher_p_two_sided"] == 2 / math.comb(8, 4)
    overall = report["overall"]
    assert overall["baseline"]["runs"] == overall["candidate"]["runs"] == 8
    assert overall["baseline"]["passed"] == 5 and overall["candidate"]["passed"] == 3
    assert overall["pass_rate_delta"] == -0.25 and overall["latency_ratio"] == overall["token_ratio"] == 2
    assert overall["fisher_p_two_sided"] == compare.fisher_two_sided(5, 3, 3, 5)
    model = compare_cohorts(db, baseline_model="m0", candidate_model="m1")
    assert model["per_task"] == rows and model["overlapping_runs"] == 1
    time = compare_cohorts(db, split_at=1.0)
    assert time["per_task"] == rows and time["overall"] == overall
    assert not compare_cohorts(db, "solo", "team", task_filter="stable", min_drop=0.0)["regression_detected"]
    assert compare_cohorts(db, "solo", "team", min_drop=1.0)["regressed_tasks"] == ["regression"]
    empty = compare_cohorts(db, "solo", "team", task_filter="absent")
    assert empty["overall"]["fisher_p_two_sided"] is None and not empty["regression_detected"]


def _dst_invalid(db: Path) -> None:
    for args in (
        [], ["--baseline-mode", "solo"], ["--candidate-model", "m1"],
        ["--baseline-mode", "solo", "--candidate-mode", "solo"],
        ["--baseline-model", "", "--candidate-model", "m1"],
        ["--baseline-model", "m0", "--candidate-model", "m0"],
        ["--split-at", "nan"], ["--split-at", "inf"], ["--split-at", "1", "--baseline-mode", "solo"],
        ["--split-at", "1", "--task", " "], ["--split-at", "1", "--min-drop", "-0.1"],
        ["--split-at", "1", "--min-drop", "1.1"], ["--split-at", "1", "--min-drop", "nan"],
    ):
        with redirect_stderr(StringIO()) as output:
            try:
                main(["--db", str(db), *args])
            except SystemExit as exc:
                assert exc.code == 2 and "error:" in output.getvalue()
            else:
                raise AssertionError(args)


def _dst_cli(db: Path, root: Path) -> None:
    base = ["--db", str(db), "--split-at", "1"]
    report = compare_cohorts(db, split_at=1.0)
    rendered = format_regressions_md(report)
    assert "Regression detected: yes" in rendered and "-100.0%" in rendered
    with redirect_stdout(StringIO()) as output:
        assert main([*base, "--strict", "--json"]) == 1
    assert output.getvalue() == canon(report) + "\n"
    with redirect_stdout(StringIO()) as output:
        assert main([*base, "--strict", "--task", "stable"]) == 0
    assert "Regression detected: no" in output.getvalue()
    with redirect_stdout(StringIO()) as output:
        assert main(base) == 0
    assert output.getvalue() == rendered + "\n"
    for name, flags, text in (("regressions.json", ["--json"], canon(report)), ("regressions.md", [], rendered)):
        path = root / name
        with redirect_stdout(StringIO()) as output:
            assert main([*base, *flags, "--strict", "--out", str(path)]) == 1
        assert not output.getvalue() and path.read_text(encoding="utf-8") == text + "\n"


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    db = root / "regressions.db"
    _seed_dst(db)
    _dst_reports(db)
    _dst_invalid(db)
    _dst_cli(db, root)


if __name__ == "__main__":
    raise SystemExit(main())
