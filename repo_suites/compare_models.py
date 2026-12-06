from __future__ import annotations

import argparse
import math
import random
import sqlite3
import statistics
from collections.abc import Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from . import compare, store
from .rt_common import canon

MAX_MODEL_COMPARE_RUNS = 100_000


def _validate_text(name: str, value: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be non-empty text")


def _load_runs(
    db_path: Path, model_a: str, model_b: str, task_filter: str | None, mode_filter: str | None,
) -> tuple[dict[str, dict[str, list[compare.Run]]], dict[str, int]]:
    grouped: dict[str, dict[str, list[compare.Run]]] = {model_a: {}, model_b: {}}
    unmeasured = {model_a: 0, model_b: 0}
    with closing(store._readonly(db_path)) as conn:
        rows = conn.execute(
            "SELECT runs.task, seats.model, runs.reward, runs.wall_seconds, "
            "COALESCE(SUM(seats.tokens_in),0)+COALESCE(SUM(seats.tokens_out),0) "
            "FROM seats JOIN runs USING(run_key) WHERE seats.model IN (?,?) "
            "AND (? IS NULL OR runs.task=?) AND (? IS NULL OR runs.mode=?) "
            "GROUP BY run_key, seats.model LIMIT ?",
            (model_a, model_b, task_filter, task_filter, mode_filter, mode_filter, MAX_MODEL_COMPARE_RUNS + 1),
        )
        for index, (task, model, reward, wall, tokens) in enumerate(rows):
            if index >= MAX_MODEL_COMPARE_RUNS:
                raise ValueError(f"comparison exceeds {MAX_MODEL_COMPARE_RUNS} run-model records; restrict --task or --mode")
            assert isinstance(task, str) and model in grouped
            if reward is None:
                unmeasured[model] += 1
                continue
            assert math.isfinite(reward) and math.isfinite(wall) and wall >= 0
            assert type(tokens) is int and tokens >= 0
            grouped[model].setdefault(task, []).append((reward, wall, tokens))
    return grouped, unmeasured


def compare_models(
    db_path: Path, model_a: str, model_b: str, task_filter: str | None = None, mode_filter: str | None = None,
) -> dict[str, Any]:
    assert isinstance(db_path, Path)
    _validate_text("model A", model_a)
    _validate_text("model B", model_b)
    if model_a == model_b:
        raise ValueError("models must be distinct")
    if task_filter is not None:
        _validate_text("task filter", task_filter)
    if mode_filter is not None:
        _validate_text("mode filter", mode_filter)
    grouped, unmeasured = _load_runs(db_path, model_a, model_b, task_filter, mode_filter)
    left, right = grouped[model_a], grouped[model_b]
    matched = sorted(left.keys() & right.keys())
    per_task = {task: compare._comparison(left[task], right[task]) for task in matched}
    overall = compare._comparison(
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
    assert overall["a"]["runs"] + overall["b"]["runs"] <= MAX_MODEL_COMPARE_RUNS
    return {
        "a": model_a,
        "b": model_b,
        "task_filter": task_filter,
        "mode_filter": mode_filter,
        "matched_tasks": matched,
        "unmatched_tasks": {"a_only": sorted(left.keys() - right.keys()), "b_only": sorted(right.keys() - left.keys())},
        "unmeasured_runs": {"a": unmeasured[model_a], "b": unmeasured[model_b]},
        "per_task": per_task,
        "overall": overall,
    }


def format_compare_models_md(report: Mapping[str, Any]) -> str:
    task, mode = report["task_filter"], report["mode_filter"]
    lines = [
        "## Paired model comparison", "",
        f'A: {compare._cell(report["a"])}; B: {compare._cell(report["b"])}', "",
        f'Task filter: {compare._cell(task) if task is not None else "all tasks"}',
        f'Mode filter: {compare._cell(mode) if mode is not None else "all modes"}', "",
        f'Matched tasks: {len(report["matched_tasks"])}', "",
        "| Task | A pass | B pass | B − A | A median s | B median s | Time B/A | "
        "A tokens/pass | B tokens/pass | Token B/A | Fisher p |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    lines.extend(compare._markdown_row(task, row) for task, row in report["per_task"].items())
    lines.extend([
        compare._markdown_row("Overall matched", report["overall"], overall=True), "",
        "Overall percentages and delta weight each matched task equally; counts, time, tokens and Fisher p pool matched runs.",
        "Each model receives the run's reward and wall time once, with tokens summed across only that model's seats.",
        "Tokens/pass includes failed measured runs. Undefined metrics are shown as —.",
        "Fisher p is a descriptive pooled pass/fail test, not a paired individual-outcome test. "
        "Runs containing both models count in both arms, so observations may not be independent.", "",
        f'A-only tasks: {", ".join(map(compare._cell, report["unmatched_tasks"]["a_only"])) or "none"}',
        f'B-only tasks: {", ".join(map(compare._cell, report["unmatched_tasks"]["b_only"])) or "none"}',
        f'Excluded unmeasured runs: A={report["unmeasured_runs"]["a"]}, B={report["unmeasured_runs"]["b"]}',
    ])
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m repo_suites.compare_models")
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--a", required=True)
    parser.add_argument("--b", required=True)
    parser.add_argument("--task")
    parser.add_argument("--mode")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    try:
        report = compare_models(args.db, args.a, args.b, args.task, args.mode)
        text = canon(report) if args.json else format_compare_models_md(report)
        if args.out is None:
            print(text)
        else:
            args.out.write_text(text + "\n", encoding="utf-8")
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    return 0


_DST_PLAN: tuple[tuple[str, str, tuple[int | None, ...], float, tuple[tuple[str | None, int], ...]], ...] = (
    ("x", "solo", (1, 0), 10, (("m-a", 100),)),
    ("x", "team", (1, 1, 1), 20, (("m-b", 80), ("m-b", 120))),
    ("x", "team", (1,), 15, (("m-a", 30), ("m-a", 20), ("m-b", 70), ("other", 1000))),
    ("y", "solo", (1, 1), 10, (("m-a", 100),)),
    ("y", "team", (0, 0), 20, (("m-b", 200),)),
    ("only-a", "solo", (0,), 10, (("m-a", 100),)),
    ("only-b", "team", (1,), 20, (("m-b", 200),)),
    ("pending", "team", (None,), 30, (("m-a", 500), ("m-b", 500))),
    ("other", "solo", (1,), 5, ((None, 10), ("other", 10))),
)


def _seed_db(db: Path, seed: int) -> None:
    rng = random.Random(seed)
    plan = [(task, mode, reward, wall, seats) for task, mode, rewards, wall, seats in _DST_PLAN for reward in rewards]
    rng.shuffle(plan)
    db.unlink(missing_ok=True)
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
        for index, (task, mode, reward, wall, seats) in enumerate(plan):
            key = f"run-{rng.randrange(16**12):012x}-{index}"
            splits = [(model, rng.randint(0, tokens), tokens) for model, tokens in seats]
            tokens_in = sum(split[1] for split in splits)
            conn.execute(
                "INSERT INTO runs(run_key,label,task,mode,reward,wall_seconds,tokens_in,tokens_out) VALUES (?,?,?,?,?,?,?,?)",
                (key, key, task, mode, reward, wall, tokens_in, sum(split[2] for split in splits) - tokens_in),
            )
            for seat, (model, seat_in, tokens) in enumerate(splits):
                conn.execute(
                    "INSERT INTO seats(run_key,seat,model,tokens_in,tokens_out) VALUES (?,?,?,?,?)",
                    (key, f"seat{seat}", model, seat_in, tokens - seat_in),
                )


def _dst_full(report: Mapping[str, Any]) -> None:
    assert report["matched_tasks"] == ["x", "y"]
    assert report["unmatched_tasks"] == {"a_only": ["only-a"], "b_only": ["only-b"]}
    assert report["unmeasured_runs"] == {"a": 1, "b": 1}
    x, y = report["per_task"]["x"], report["per_task"]["y"]
    assert (x["a"]["runs"], x["b"]["runs"]) == (3, 4)
    assert (x["a"]["tokens_total"], x["b"]["tokens_total"]) == (250, 670)
    assert math.isclose(x["pass_rate_delta"], 1 / 3)
    assert x["fisher_p_two_sided"] == compare.fisher_two_sided(2, 1, 4, 0)
    assert y["pass_rate_delta"] == -1 and y["token_ratio"] is None
    overall = report["overall"]
    assert (overall["a"]["runs"], overall["b"]["runs"]) == (5, 6)
    assert (overall["a"]["passed"], overall["b"]["passed"]) == (4, 4)
    assert (overall["a"]["tokens_total"], overall["b"]["tokens_total"]) == (450, 1070)
    assert math.isclose(overall["pass_rate_delta"], -1 / 3)
    assert math.isclose(overall["pooled_pass_rate_delta"], -2 / 15)
    assert overall["time_ratio"] == 2 and math.isclose(overall["token_ratio"], 1070 / 450)
    assert overall["fisher_p_two_sided"] == compare.fisher_two_sided(4, 1, 4, 2)


def _dst_filters(db: Path) -> None:
    x = compare_models(db, "m-a", "m-b", task_filter="x")
    assert x["matched_tasks"] == ["x"] and math.isclose(x["overall"]["pass_rate_delta"], 1 / 3)
    assert x["unmatched_tasks"] == {"a_only": [], "b_only": []}
    assert x["unmeasured_runs"] == {"a": 0, "b": 0}
    team = compare_models(db, "m-a", "m-b", mode_filter="team")
    assert team["matched_tasks"] == ["x"] and team["overall"]["pass_rate_delta"] == 0
    assert team["unmatched_tasks"] == {"a_only": [], "b_only": ["only-b", "y"]}
    assert team["overall"]["a"]["runs"] == 1 and team["overall"]["a"]["tokens_total"] == 50
    both = compare_models(db, "m-a", "m-b", "x", "team")
    assert both["overall"] == team["overall"] and both["unmatched_tasks"] == {"a_only": [], "b_only": []}
    empty = compare_models(db, "m-a", "m-b", "x", "solo")
    assert empty["matched_tasks"] == [] and empty["unmatched_tasks"] == {"a_only": ["x"], "b_only": []}
    for metric in ("pass_rate_delta", "time_ratio", "token_ratio", "fisher_p_two_sided"):
        assert empty["overall"][metric] is None
    reversed_report = compare_models(db, "m-b", "m-a")
    assert math.isclose(reversed_report["overall"]["pass_rate_delta"], 1 / 3)
    assert reversed_report["overall"]["time_ratio"] == 0.5
    assert reversed_report["overall"]["fisher_p_two_sided"] == compare.fisher_two_sided(4, 1, 4, 2)
    for a, b in (("m-a", "m-a"), ("", "m-b"), ("m-a", " ")):
        try:
            compare_models(db, a, b)
        except ValueError:
            pass
        else:
            raise AssertionError("invalid model names accepted")


def _dst_cli(db: Path, report: Mapping[str, Any]) -> None:
    args = ["--db", str(db), "--a", "m-a", "--b", "m-b"]
    rendered = format_compare_models_md(report)
    assert "| Overall matched |" in rendered and "-33.3%" in rendered and "only-a" in rendered
    with redirect_stdout(StringIO()) as out:
        assert main(args) == 0
    assert out.getvalue() == rendered + "\n"
    with redirect_stdout(StringIO()) as out:
        assert main([*args, "--json"]) == 0
    assert out.getvalue() == canon(report) + "\n"
    filtered = compare_models(db, "m-a", "m-b", "x", "team")
    for flags, text in (([], format_compare_models_md(filtered)), (["--json"], canon(filtered))):
        target = db.parent / "report.txt"
        with redirect_stdout(StringIO()) as out:
            assert main([*args, "--task", "x", "--mode", "team", *flags, "--out", str(target)]) == 0
        assert not out.getvalue() and target.read_text(encoding="utf-8") == text + "\n"
    invalid = (
        [], args[:-2], [*args, "--b", "m-a"], [*args, "--a", ""], [*args, "--mode", " "],
        [*args, "--task", ""], [*args, "--unknown"], [*args, "--db", str(db.parent / "absent.db")],
        [*args, "--out", str(db.parent)],
    )
    for argv in invalid:
        with redirect_stderr(StringIO()) as err:
            try:
                main(argv)
            except SystemExit as exc:
                assert exc.code == 2 and "error:" in err.getvalue()
            else:
                raise AssertionError(f"invalid arguments accepted: {argv}")


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    db = root / "compare-models.db"
    _seed_db(db, 20261206)
    report = compare_models(db, "m-a", "m-b")
    _dst_full(report)
    for seed in range(20261207, 20261210):
        shuffled = root / f"compare-models-{seed}.db"
        _seed_db(shuffled, seed)
        assert canon(compare_models(shuffled, "m-a", "m-b")) == canon(report)
    _dst_filters(db)
    _dst_cli(db, report)


if __name__ == "__main__":
    raise SystemExit(main())
