from __future__ import annotations

import argparse
import json
import math
import random
import sqlite3
import statistics
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from . import store
from .rt_common import canon

SCHEMA = 1
MAX_RUN_MODEL_ROWS = 100_000
MAX_MODELS = 256
SORTS = ("pass-rate", "tokens", "speed", "model")

_DST_PLAN: tuple[tuple[str, str, str, int | None, float, tuple[tuple[str, int, int], ...]], ...] = (
    ("a-pass", "x", "solo", 1, 10.0, (("alpha", 60, 40),)),
    ("a-fail", "x", "solo", 0, 30.0, (("alpha", 120, 80),)),
    ("mixed", "x", "team", 1, 20.0, (("alpha", 20, 10), ("alpha", 10, 10), ("beta", 50, 50))),
    ("b-pass", "x", "solo", 1, 5.0, (("beta", 25, 25),)),
    ("b-fail", "y", "team", 0, 40.0, (("beta", 200, 100),)),
    ("pending", "x", "solo", None, 99.0, (("alpha", 500, 500), ("beta", 500, 500))),
    ("g-fail", "y", "solo", 0, 12.0, (("gamma", 0, 0),)),
)


def _positive_int(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a positive integer") from exc
    if not 0 < value <= MAX_RUN_MODEL_ROWS:
        raise argparse.ArgumentTypeError(f"must be between 1 and {MAX_RUN_MODEL_ROWS}")
    return value


def _nonempty(raw: str) -> str:
    if not raw.strip():
        raise argparse.ArgumentTypeError("must be non-empty text")
    return raw


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.model_cards",
        description="Rank per-model pass rate, token efficiency, and speed.",
    )
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--task", type=_nonempty)
    parser.add_argument("--mode", type=_nonempty)
    parser.add_argument("--min-runs", type=_positive_int, default=1)
    parser.add_argument("--sort", choices=SORTS, default="pass-rate")
    parser.add_argument("--strict", action="store_true", help="exit 1 when any model is ineligible")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _new_accumulator() -> dict[str, Any]:
    return {
        "runs": 0,
        "passed": 0,
        "unmeasured_runs": 0,
        "tokens_in": 0,
        "tokens_out": 0,
        "walls": [],
    }


def _finite_number(name: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be numeric")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite")
    return result


def _accumulate(
    models: dict[str, dict[str, Any]], model: str, reward: Any, wall: Any,
    tokens_in: Any, tokens_out: Any,
) -> None:
    if model not in models:
        if len(models) >= MAX_MODELS:
            raise ValueError(f"scorecard exceeds {MAX_MODELS} models; restrict --task or --mode")
        models[model] = _new_accumulator()
    row = models[model]
    if reward is None:
        row["unmeasured_runs"] += 1
        return
    measured_reward = _finite_number("reward", reward)
    measured_wall = _finite_number("wall_seconds", wall)
    if not 0.0 <= measured_reward <= 1.0:
        raise ValueError("reward must be between 0 and 1")
    if measured_wall < 0:
        raise ValueError("wall_seconds must be nonnegative")
    if type(tokens_in) is not int or type(tokens_out) is not int or tokens_in < 0 or tokens_out < 0:
        raise ValueError("model token totals must be nonnegative integers")
    row["runs"] += 1
    row["passed"] += int(measured_reward == 1.0)
    row["tokens_in"] += tokens_in
    row["tokens_out"] += tokens_out
    row["walls"].append(measured_wall)


def _load_models(db_path: Path, task: str | None, mode: str | None) -> dict[str, dict[str, Any]]:
    models: dict[str, dict[str, Any]] = {}
    with closing(store._readonly(db_path)) as conn:
        rows = conn.execute(
            "SELECT runs.run_key,COALESCE(seats.model,'unknown'),runs.reward,runs.wall_seconds,"
            "COALESCE(SUM(seats.tokens_in),0),COALESCE(SUM(seats.tokens_out),0) "
            "FROM seats JOIN runs USING(run_key) "
            "WHERE (? IS NULL OR runs.task=?) AND (? IS NULL OR runs.mode=?) "
            "GROUP BY runs.run_key,COALESCE(seats.model,'unknown') "
            "ORDER BY runs.run_key,COALESCE(seats.model,'unknown') LIMIT ?",
            (task, task, mode, mode, MAX_RUN_MODEL_ROWS + 1),
        )
        for index, (run_key, model, reward, wall, tokens_in, tokens_out) in enumerate(rows):
            if index >= MAX_RUN_MODEL_ROWS:
                raise ValueError(
                    f"scorecard exceeds {MAX_RUN_MODEL_ROWS} run-model records; restrict --task or --mode"
                )
            assert isinstance(run_key, str) and isinstance(model, str)
            _accumulate(models, model, reward, wall, tokens_in, tokens_out)
    return models


def _ratio(numerator: int, denominator: int) -> float | None:
    assert numerator >= 0 and denominator >= 0
    return round(numerator / denominator, 6) if denominator else None


def _model_row(model: str, data: Mapping[str, Any], min_runs: int) -> dict[str, Any]:
    runs = int(data["runs"])
    passed = int(data["passed"])
    walls = data["walls"]
    assert len(walls) == runs and 0 <= passed <= runs
    tokens_in = int(data["tokens_in"])
    tokens_out = int(data["tokens_out"])
    tokens_total = tokens_in + tokens_out
    mean_wall = round(math.fsum(walls) / runs, 6) if runs else None
    return {
        "model": model,
        "runs": runs,
        "passed": passed,
        "unmeasured_runs": int(data["unmeasured_runs"]),
        "pass_rate": round(passed / runs, 6) if runs else 0.0,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "tokens_total": tokens_total,
        "tokens_per_run": _ratio(tokens_total, runs),
        "tokens_per_pass": _ratio(tokens_total, passed),
        "mean_wall_seconds": mean_wall,
        "median_wall_seconds": round(statistics.median(walls), 6) if walls else None,
        "runs_per_hour": round(3600.0 / mean_wall, 6) if mean_wall else None,
        "eligible": runs >= min_runs and passed > 0,
    }


def _sort_key(row: Mapping[str, Any], sort: str) -> tuple[Any, ...]:
    tokens = row["tokens_per_pass"]
    wall = row["mean_wall_seconds"]
    token_key = (tokens is None, tokens if tokens is not None else 0.0)
    wall_key = (wall is None, wall if wall is not None else 0.0)
    if sort == "model":
        return (row["model"],)
    if sort == "tokens":
        return (*token_key, -row["pass_rate"], *wall_key, row["model"])
    if sort == "speed":
        return (*wall_key, -row["pass_rate"], *token_key, row["model"])
    return (-row["pass_rate"], *token_key, *wall_key, row["model"])


def build_report(
    db_path: Path, task: str | None = None, mode: str | None = None,
    min_runs: int = 1, sort: str = "pass-rate",
) -> dict[str, Any]:
    assert isinstance(db_path, Path)
    if type(min_runs) is not int or not 0 < min_runs <= MAX_RUN_MODEL_ROWS:
        raise ValueError(f"min_runs must be between 1 and {MAX_RUN_MODEL_ROWS}")
    if sort not in SORTS:
        raise ValueError(f"unknown sort: {sort}")
    if task is not None and not task.strip() or mode is not None and not mode.strip():
        raise ValueError("task and mode filters must be non-empty text")
    loaded = _load_models(db_path, task, mode)
    rows = [_model_row(model, loaded[model], min_runs) for model in sorted(loaded)]
    rows.sort(key=lambda row: _sort_key(row, sort))
    ineligible = [row["model"] for row in rows if not row["eligible"]]
    return {
        "schema": SCHEMA,
        "task": task,
        "mode": mode,
        "min_runs": min_runs,
        "sort": sort,
        "model_count": len(rows),
        "ok": bool(rows) and not ineligible,
        "ineligible_models": ineligible,
        "models": rows,
    }


def _number(value: Any) -> str:
    return "n/a" if value is None else f"{value:.6f}".rstrip("0").rstrip(".")


def format_text(report: Mapping[str, Any]) -> str:
    lines = [
        "model\truns\tpassed\tpass_rate\ttokens_total\ttokens_per_pass\t"
        "mean_wall_seconds\tmedian_wall_seconds\truns_per_hour\teligible"
    ]
    for row in report["models"]:
        lines.append("\t".join((
            str(row["model"]), str(row["runs"]), str(row["passed"]), _number(row["pass_rate"]),
            str(row["tokens_total"]), _number(row["tokens_per_pass"]),
            _number(row["mean_wall_seconds"]), _number(row["median_wall_seconds"]),
            _number(row["runs_per_hour"]), str(row["eligible"]).lower(),
        )))
    lines.append(
        f"ok={str(report['ok']).lower()} models={report['model_count']} "
        f"ineligible={','.join(report['ineligible_models']) or 'none'}"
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


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.db, args.task, args.mode, args.min_runs, args.sort)
        return _emit(args, report)
    except (ValueError, OSError, sqlite3.Error) as exc:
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


def _seed_db(db: Path, seed: int) -> None:
    rng = random.Random(seed)
    plan = list(_DST_PLAN)
    assert 0 < len(plan) <= MAX_RUN_MODEL_ROWS
    rng.shuffle(plan)
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
        for index, (label, task, mode, reward, wall, seats) in enumerate(plan):
            key = f"run-{rng.randrange(16**12):012x}-{index}"
            assert 0 < len(seats) <= 64
            tokens_in = sum(row[1] for row in seats)
            tokens_out = sum(row[2] for row in seats)
            conn.execute(
                "INSERT INTO runs(run_key,label,task,mode,reward,wall_seconds,tokens_in,tokens_out) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (key, label, task, mode, reward, wall, tokens_in, tokens_out),
            )
            for seat, (model, seat_in, seat_out) in enumerate(seats):
                conn.execute(
                    "INSERT INTO seats(run_key,seat,model,tokens_in,tokens_out) VALUES (?,?,?,?,?)",
                    (key, f"seat{seat}", model, seat_in, seat_out),
                )


def _dst_report(root: Path) -> tuple[Path, dict[str, Any]]:
    db = root / "cards.db"
    _seed_db(db, 20261206)
    report = build_report(db)
    assert report["ok"] is False and report["model_count"] == 3
    assert report["ineligible_models"] == ["gamma"]
    alpha, beta, gamma = report["models"]
    assert (alpha["model"], beta["model"], gamma["model"]) == ("alpha", "beta", "gamma")
    assert (alpha["runs"], alpha["passed"], alpha["unmeasured_runs"]) == (3, 2, 1)
    assert (alpha["tokens_in"], alpha["tokens_out"], alpha["tokens_total"]) == (210, 140, 350)
    assert alpha["tokens_per_run"] == 116.666667 and alpha["tokens_per_pass"] == 175.0
    assert alpha["mean_wall_seconds"] == 20.0 and alpha["median_wall_seconds"] == 20.0
    assert alpha["runs_per_hour"] == 180.0 and alpha["eligible"]
    assert beta["tokens_total"] == 450 and beta["tokens_per_pass"] == 225.0
    assert beta["mean_wall_seconds"] == 21.666667 and beta["median_wall_seconds"] == 20.0
    assert gamma["tokens_per_run"] == 0.0 and gamma["tokens_per_pass"] is None
    assert gamma["runs_per_hour"] == 300.0 and not gamma["eligible"]
    for seed in range(20261207, 20261210):
        shuffled = root / f"cards-{seed}.db"
        _seed_db(shuffled, seed)
        assert canon(build_report(shuffled)) == canon(report)
    return db, report


def _dst_filters(db: Path) -> None:
    team = build_report(db, mode="team")
    assert team["model_count"] == 2 and team["ok"]
    assert [(row["model"], row["runs"]) for row in team["models"]] == [("alpha", 1), ("beta", 2)]
    assert team["models"][1]["tokens_total"] == 400
    only_x = build_report(db, task="x", min_runs=2)
    assert only_x["ok"] and [row["model"] for row in only_x["models"]] == ["beta", "alpha"]
    assert build_report(db, task="absent")["models"] == []
    assert not build_report(db, task="absent")["ok"]
    assert not build_report(db, min_runs=4)["ok"]
    assert [row["model"] for row in build_report(db, sort="tokens")["models"]] == ["alpha", "beta", "gamma"]
    assert [row["model"] for row in build_report(db, sort="speed")["models"]] == ["gamma", "alpha", "beta"]
    assert [row["model"] for row in build_report(db, sort="model")["models"]] == ["alpha", "beta", "gamma"]
    invalid = (
        lambda: build_report(db, min_runs=0),
        lambda: build_report(db, min_runs=True),
        lambda: build_report(db, sort="unknown"),
        lambda: build_report(db, task=" "),
        lambda: build_report(db, mode=""),
    )
    for action in invalid:
        try:
            action()
        except ValueError:
            pass
        else:
            raise AssertionError("invalid scorecard options accepted")


def _dst_fault(root: Path) -> None:
    db = root / "fault.db"
    _seed_db(db, 20261211)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE runs SET wall_seconds=-1 WHERE label='a-pass'")
    try:
        build_report(db)
    except ValueError as exc:
        assert "wall_seconds" in str(exc)
    else:
        raise AssertionError("negative wall time accepted")


def _dst_cli(db: Path, report: Mapping[str, Any], root: Path) -> None:
    base = ("--db", str(db))
    code, output, errors = _capture(lambda: main((*base, "--task", "x")))
    expected = build_report(db, task="x")
    assert code == 0 and errors == "" and output == format_text(expected) + "\n"
    code, output, errors = _capture(lambda: main((*base, "--task", "x", "--json", "--strict")))
    assert code == 0 and errors == "" and output == canon(build_report(db, task="x")) + "\n"
    assert json.loads(output)["ok"]
    code, output, errors = _capture(lambda: main((*base, "--json", "--strict")))
    assert code == 1 and errors == "" and json.loads(output) == report
    code, output, errors = _capture(lambda: main((*base, "--json")))
    assert code == 0 and errors == "" and json.loads(output) == report
    target = root / "nested" / "cards.json"
    code, output, errors = _capture(lambda: main((*base, "--json", "--out", str(target))))
    assert code == 0 and output == "" and errors == ""
    assert target.read_text(encoding="utf-8") == canon(report) + "\n"
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and errors == "" and "--min-runs" in output and "--strict" in output
    invalid = (
        (), (*base, "--min-runs", "0"), (*base, "--sort", "unknown"),
        (*base, "--task", " "), ("--db", str(root / "absent.db")),
        (*base, "--out", str(root)),
    )
    for argv in invalid:
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    db, report = _dst_report(root)
    _dst_filters(db)
    _dst_fault(root)
    _dst_cli(db, report, root)
    args = build_parser().parse_args(("--db", str(db)))
    assert args.task is None and args.mode is None and args.out is None
    assert args.min_runs == 1 and args.sort == "pass-rate"
    assert not args.strict and not args.json


if __name__ == "__main__":
    raise SystemExit(main())
