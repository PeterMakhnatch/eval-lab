from __future__ import annotations

import argparse
import json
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

MAX_DRIFT_RUNS = 100_000
Run = tuple[float, float | None, int]


def _filter(name: str, value: str | None) -> str | None:
    if value is not None and (not isinstance(value, str) or not value.strip()):
        raise ValueError(f"{name} filter must be a non-empty string")
    return value


def _load_runs(
    db_path: Path, mode: str | None, task: str | None, model: str | None,
) -> list[Run]:
    runs: list[Run] = []
    with closing(store._readonly(db_path)) as conn:
        rows = conn.execute(
            "SELECT reward,wall_seconds,COALESCE(tokens_in,0)+COALESCE(tokens_out,0) "
            "FROM runs WHERE reward IS NOT NULL "
            "AND (? IS NULL OR mode=?) AND (? IS NULL OR task=?) "
            "AND (? IS NULL OR EXISTS (SELECT 1 FROM seats WHERE seats.run_key=runs.run_key AND model=?)) "
            "ORDER BY COALESCE(ingested_at,0.0), rowid LIMIT ?",
            (mode, mode, task, task, model, model, MAX_DRIFT_RUNS + 1),
        )
        for reward, wall, tokens in rows:
            if len(runs) >= MAX_DRIFT_RUNS:
                raise ValueError(f"drift exceeds {MAX_DRIFT_RUNS} measured runs; add a filter")
            assert math.isfinite(reward)
            assert wall is None or (math.isfinite(wall) and wall >= 0)
            assert type(tokens) is int and tokens >= 0
            runs.append((reward, wall, tokens))
    assert len(runs) <= MAX_DRIFT_RUNS
    return runs


def _metrics(runs: Sequence[Run]) -> dict[str, Any]:
    count = len(runs)
    passed = sum(reward == 1.0 for reward, _, _ in runs)
    walls = [wall for _, wall, _ in runs if wall is not None]
    tokens = sum(tokens for _, _, tokens in runs)
    assert 0 <= passed <= count <= MAX_DRIFT_RUNS and tokens >= 0
    return {
        "runs": count,
        "passed": passed,
        "pass_rate": passed / count if count else None,
        "median_wall_s": statistics.median(walls) if walls else None,
        "mean_tokens": tokens / count if count else None,
    }


def detect_drift(
    db_path: Path,
    window: int = 20,
    mode_filter: str | None = None,
    task_filter: str | None = None,
    model_filter: str | None = None,
    min_drop: float = 0.15,
) -> dict[str, Any]:
    assert isinstance(db_path, Path)
    if type(window) is not int or not 0 < window <= MAX_DRIFT_RUNS:
        raise ValueError(f"window must be an integer between 1 and {MAX_DRIFT_RUNS}")
    if (
        isinstance(min_drop, bool) or not isinstance(min_drop, (int, float))
        or not 0.0 <= min_drop <= 1.0 or not math.isfinite(min_drop)
    ):
        raise ValueError("min_drop must be a finite number between 0 and 1")
    filters = {
        "mode": _filter("mode", mode_filter),
        "task": _filter("task", task_filter),
        "model": _filter("model", model_filter),
    }
    runs = _load_runs(db_path, filters["mode"], filters["task"], filters["model"])
    split = max(0, len(runs) - window)
    if len(runs) >= 2:
        split = max(1, split)
    baseline = _metrics(runs[max(0, split - window):split])
    recent = _metrics(runs[split:])
    assert 0 <= baseline["runs"] <= window and 0 <= recent["runs"] <= window
    enough = bool(baseline["runs"] and recent["runs"])
    assert enough == (len(runs) >= 2)
    delta = recent["pass_rate"] - baseline["pass_rate"] if enough else None
    p = compare.fisher_two_sided(
        baseline["passed"], baseline["runs"] - baseline["passed"],
        recent["passed"], recent["runs"] - recent["passed"],
    ) if enough else None
    assert delta is None or -1.0 <= delta <= 1.0
    assert p is None or 0.0 <= p <= 1.0
    return {
        "db": str(db_path), "filters": filters, "window": window, "min_drop": float(min_drop),
        "measured_runs": len(runs), "status": "ok" if enough else "insufficient_data",
        "baseline": baseline, "recent": recent, "pass_rate_delta": delta,
        "fisher_p_two_sided": p, "drift_detected": bool(delta is not None and delta <= -min_drop),
    }


def _number(value: float | None, spec: str) -> str:
    return "—" if value is None else format(value, spec)


def _cell(value: str) -> str:
    return escape(value).replace("|", "&#124;").replace("\n", " ").replace("\r", " ")


def format_drift_md(report: Mapping[str, Any]) -> str:
    filters = report["filters"]
    scope = ", ".join(f"{key}={_cell(filters[key]) if filters[key] else 'all'}" for key in ("mode", "task", "model"))
    lines = [
        "Run drift", "=========", "", f"Scope: {scope}", "",
        f"Status: {report['status']}", f"Drift detected: {'yes' if report['drift_detected'] else 'no'}",
        f"Window: {report['window']}; measured runs: {report['measured_runs']}; "
        f"minimum drop: {report['min_drop']:.1%}", "",
        "| Period | Runs | Passed | Pass rate | Median wall s | Mean tokens |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for period in ("baseline", "recent"):
        row = report[period]
        lines.append(
            f"| {period.title()} | {row['runs']} | {row['passed']} | "
            f"{_number(row['pass_rate'], '.1%')} | {_number(row['median_wall_s'], '.2f')} | "
            f"{_number(row['mean_tokens'], '.1f')} |"
        )
    lines.extend([
        "", f"Pass rate delta (recent − baseline): {_number(report['pass_rate_delta'], '+.1%')}",
        f"Fisher p (two-sided): {_number(report['fisher_p_two_sided'], '.4g')}", "",
        "Unmeasured runs are excluded. Drift uses the minimum drop threshold, not a p-value cutoff.",
    ])
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m repo_suites verify drift")
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--window", type=int, default=20)
    parser.add_argument("--mode")
    parser.add_argument("--task")
    parser.add_argument("--model")
    parser.add_argument("--min-drop", type=float, default=0.15)
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    try:
        report = detect_drift(args.db, args.window, args.mode, args.task, args.model, args.min_drop)
        text = canon(report) if args.json else format_drift_md(report)
        if args.out is None:
            print(text)
        else:
            args.out.write_text(text + "\n", encoding="utf-8")
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    return 1 if args.strict and report["drift_detected"] else 0


def _seed_dst(db: Path) -> None:
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
        index = 0
        for task, mode, model, outcomes in (
            ("regression", "team", "m-a", (1, 1, 1, 1, 1, 1, 0, 0, 0, 0)),
            ("stable", "solo", "m-b", (1, 0, 1, 0, 1, 0, 1, 0)),
            ("singleton", "solo", "m-a", (1,)),
            ("pending", "team", "m-a", (None, None)),
        ):
            for step in reversed(range(len(outcomes))):
                key = f"run-{index}"
                conn.execute(
                    "INSERT INTO runs(run_key,task,mode,reward,wall_seconds,tokens_in,tokens_out,ingested_at) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (key, task, mode, outcomes[step], 10 + step, 20 + step, 30, None if step == 0 else step),
                )
                for seat in ("a", "b"):
                    conn.execute("INSERT INTO seats(run_key,seat,model) VALUES (?,?,?)", (key, seat, model))
                index += 1
        for key, reward, timestamp in (("tie-first", 1, None), ("tie-second", 0, 0.0)):
            conn.execute(
                "INSERT INTO runs(run_key,task,mode,reward,ingested_at) VALUES (?,?,?,?,?)",
                (key, "tie", "team", reward, timestamp),
            )


def _dst_reports(db: Path) -> None:
    report = detect_drift(db, 4, "team", "regression", "m-a")
    assert report["measured_runs"] == 10 and report["status"] == "ok"
    assert report["baseline"] == {"runs": 4, "passed": 4, "pass_rate": 1.0, "median_wall_s": 13.5, "mean_tokens": 53.5}
    assert report["recent"] == {"runs": 4, "passed": 0, "pass_rate": 0.0, "median_wall_s": 17.5, "mean_tokens": 57.5}
    assert report["pass_rate_delta"] == -1.0 and report["drift_detected"]
    assert math.isclose(report["fisher_p_two_sided"], 2 / math.comb(8, 4))
    stable = detect_drift(db, 4, mode_filter="solo", model_filter="m-b")
    assert stable["measured_runs"] == 8 and stable["pass_rate_delta"] == 0.0
    assert stable["fisher_p_two_sided"] == 1.0 and not stable["drift_detected"]
    partial = detect_drift(db, 6, task_filter="regression")
    assert partial["baseline"]["runs"] == 4 and partial["recent"]["runs"] == 6
    assert not detect_drift(db, 6, task_filter="regression", min_drop=1.0)["drift_detected"]
    assert detect_drift(db, 4, task_filter="regression", min_drop=1.0)["drift_detected"]
    for task, expected in (("singleton", 1), ("pending", 0), ("absent", 0)):
        short = detect_drift(db, task_filter=task)
        assert short["status"] == "insufficient_data" and not short["drift_detected"]
        assert short["baseline"]["runs"] == 0 and short["recent"]["runs"] == expected
        assert short["pass_rate_delta"] is None and short["fisher_p_two_sided"] is None
    tied = detect_drift(db, task_filter="tie")
    assert tied["baseline"]["passed"] == 1 and tied["recent"]["passed"] == 0
    assert tied["recent"]["median_wall_s"] is None and tied["recent"]["mean_tokens"] == 0.0
    assert detect_drift(db, mode_filter="solo")["measured_runs"] == 9
    assert detect_drift(db, model_filter="m-a")["measured_runs"] == 11
    assert detect_drift(db, task_filter="regression", model_filter="m-b")["measured_runs"] == 0


def _dst_invalid(db: Path) -> None:
    invalid: tuple[dict[str, Any], ...] = (
        {"window": True}, {"window": 0}, {"window": MAX_DRIFT_RUNS + 1}, {"window": 1.5},
        {"min_drop": False}, {"min_drop": -0.1}, {"min_drop": 1.1},
        {"min_drop": math.nan}, {"min_drop": math.inf}, {"min_drop": "0.1"},
        {"mode_filter": ""}, {"task_filter": " "}, {"model_filter": ""}, {"model_filter": 1},
    )
    for kwargs in invalid:
        try:
            detect_drift(db, **kwargs)
        except ValueError:
            continue
        raise AssertionError(kwargs)
    for args in (["--window", "0"], ["--min-drop", "nan"], ["--mode", ""], ["--task", ""], ["--model", ""]):
        with redirect_stderr(StringIO()) as output:
            try:
                main(["--db", str(db), *args])
            except SystemExit as exc:
                assert exc.code == 2 and "error:" in output.getvalue()
            else:
                raise AssertionError(args)


def _dst_cli(db: Path, root: Path) -> None:
    base = ["--db", str(db), "--window", "4"]
    regression = [*base, "--mode", "team", "--task", "regression", "--model", "m-a"]
    report = detect_drift(db, 4, "team", "regression", "m-a")
    with redirect_stdout(StringIO()) as output:
        assert main([*regression, "--strict", "--json"]) == 1
    assert json.loads(output.getvalue()) == report
    with redirect_stdout(StringIO()) as output:
        assert main([*base, "--task", "stable", "--strict"]) == 0
    assert "Drift detected: no" in output.getvalue()
    with redirect_stdout(StringIO()) as output:
        assert main([*base, "--task", "singleton", "--strict"]) == 0
    assert "insufficient_data" in output.getvalue()
    rendered = format_drift_md(report)
    assert "| Baseline | 4 | 4 | 100.0% |" in rendered and "-100.0%" in rendered
    with redirect_stdout(StringIO()) as output:
        assert main(regression) == 0
    assert output.getvalue() == rendered + "\n"
    out = root / "drift.json"
    with redirect_stdout(StringIO()) as output:
        assert main([*regression, "--strict", "--json", "--out", str(out)]) == 1
    assert not output.getvalue() and json.loads(out.read_text(encoding="utf-8")) == report
    out_md = root / "drift.md"
    assert main([*regression, "--out", str(out_md)]) == 0
    assert out_md.read_text(encoding="utf-8") == rendered + "\n"


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    db = root / "drift.db"
    _seed_dst(db)
    _dst_reports(db)
    _dst_invalid(db)
    _dst_cli(db, root)


if __name__ == "__main__":
    raise SystemExit(main())
