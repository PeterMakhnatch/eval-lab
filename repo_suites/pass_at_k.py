from __future__ import annotations

import argparse
import math
import random
import sqlite3
import sys
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from . import store
from .rt_common import canon

SCHEMA = 1
MAX_PASS_AT_K_RECORDS = 100_000
GroupKey = tuple[str, str, str]
Counts = dict[GroupKey, list[int]]


def _positive_int(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a positive integer") from exc
    if value <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.pass_at_k",
        description=(
            "Estimate pass@k without replacement using the unbiased finite-population estimator. "
            "Also report best-of-k under independent attempts, with per-attempt success probability "
            "estimated as passed/measured. Each warehouse run counts once per model."
        ),
    )
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--k", type=_positive_int, default=2)
    parser.add_argument("--task", help="Exact task name")
    parser.add_argument("--mode", help="Exact mode name")
    parser.add_argument("--model", help="Exact model name")
    parser.add_argument("--strict", action="store_true", help="Exit 1 unless every group has at least k measured runs")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--out", type=Path)
    return parser


def _validate_counts(n: int, c: int, k: int) -> None:
    if type(n) is not int or type(c) is not int or type(k) is not int:
        raise ValueError("n, c and k must be integers")
    if not 0 <= c <= n or n > MAX_PASS_AT_K_RECORDS:
        raise ValueError(f"require 0 <= c <= n <= {MAX_PASS_AT_K_RECORDS}")
    if k <= 0:
        raise ValueError("k must be positive")


def pass_at_k(n: int, c: int, k: int) -> float | None:
    _validate_counts(n, c, k)
    if n < k:
        return None
    if c == 0:
        return 0.0
    if n - c < k:
        return 1.0
    failure = 1.0
    for index in range(k):
        failure *= (n - c - index) / (n - index)
    assert 0.0 <= failure <= 1.0
    return 1.0 - failure


def best_of_k(n: int, c: int, k: int) -> float | None:
    _validate_counts(n, c, k)
    if n == 0:
        return None
    if c == 0:
        return 0.0
    if c == n or k > sys.float_info.max:
        return 1.0
    value = -math.expm1(k * math.log1p(-c / n))
    assert 0.0 <= value <= 1.0
    return value


def _validate_filter(name: str, value: str | None) -> None:
    if value is not None and (not isinstance(value, str) or not value.strip()):
        raise ValueError(f"{name} filter must be non-empty text")


def _load(
    db_path: Path, task: str | None, mode: str | None, model: str | None
) -> Counts:
    groups: Counts = {}
    parameters = (
        task, task, mode, mode, model, model, MAX_PASS_AT_K_RECORDS + 1,
    )
    with closing(store._readonly(db_path)) as conn:
        rows = conn.execute(
            "SELECT runs.task, runs.mode, seats.model, runs.run_key, runs.reward "
            "FROM runs JOIN seats USING(run_key) "
            "WHERE (? IS NULL OR runs.task=?) AND (? IS NULL OR runs.mode=?) "
            "AND seats.model IS NOT NULL AND (? IS NULL OR seats.model=?) "
            "GROUP BY runs.run_key, seats.model "
            "ORDER BY runs.task, runs.mode, seats.model, runs.run_key LIMIT ?",
            parameters,
        )
        for index, (task_name, mode_name, model_name, run_key, reward) in enumerate(rows):
            if index >= MAX_PASS_AT_K_RECORDS:
                raise ValueError(
                    f"pass@k exceeds {MAX_PASS_AT_K_RECORDS} run-model records; restrict the filters"
                )
            if not all(isinstance(value, str) for value in (task_name, mode_name, model_name)):
                raise ValueError(f"run {run_key!r} has a null task, mode or model")
            counts = groups.setdefault((task_name, mode_name, model_name), [0, 0, 0, 0])
            counts[0] += 1
            if reward is None:
                counts[2] += 1
                continue
            if isinstance(reward, bool) or not isinstance(reward, (int, float)):
                raise ValueError(f"run {run_key!r} has a malformed reward")
            numeric = float(reward)
            if not math.isfinite(numeric) or not 0.0 <= numeric <= 1.0:
                raise ValueError(f"run {run_key!r} has a nonfinite or out-of-range reward")
            counts[1] += 1
            counts[3] += int(numeric == 1.0)
    assert sum(counts[0] for counts in groups.values()) <= MAX_PASS_AT_K_RECORDS
    return groups


def build_report(
    db_path: Path,
    k: int = 2,
    task: str | None = None,
    mode: str | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    assert isinstance(db_path, Path)
    if type(k) is not int or k <= 0:
        raise ValueError("k must be a positive integer")
    for name, value in (("task", task), ("mode", mode), ("model", model)):
        _validate_filter(name, value)
    groups = _load(db_path, task, mode, model)
    rows: list[dict[str, Any]] = []
    for (task_name, mode_name, model_name), counts in sorted(groups.items()):
        total, measured, unmeasured, passed = counts
        assert total == measured + unmeasured and 0 <= passed <= measured
        rows.append({
            "task": task_name,
            "mode": mode_name,
            "model": model_name,
            "runs": total,
            "measured": measured,
            "unmeasured": unmeasured,
            "passed": passed,
            "pass_rate": passed / measured if measured else None,
            "pass_at_k": pass_at_k(measured, passed, k),
            "best_of_k": best_of_k(measured, passed, k),
        })
    insufficient = sum(row["measured"] < k for row in rows)
    assert len(rows) == len(groups) and 0 <= insufficient <= len(rows)
    return {
        "schema": SCHEMA,
        "k": k,
        "filters": {"task": task, "mode": mode, "model": model},
        "rows": rows,
        "group_count": len(rows),
        "insufficient_groups": insufficient,
        "ok": bool(rows) and insufficient == 0,
    }


def _metric(value: float | None) -> str:
    return "NA" if value is None else format(value, ".12g")


def format_text(report: Mapping[str, Any]) -> str:
    filters = report["filters"]
    selected = ", ".join(
        f"{name}={filters[name] if filters[name] is not None else 'all'}"
        for name in ("task", "mode", "model")
    )
    lines = [
        "Pass@k uses unbiased sampling without replacement; best-of-k assumes independent attempts.",
        f"k={report['k']} groups={report['group_count']} "
        f"insufficient_groups={report['insufficient_groups']} ok={str(report['ok']).lower()}",
        f"Filters: {selected}",
        "task\tmode\tmodel\truns\tmeasured\tunmeasured\tpassed\tpass_rate\tpass_at_k\tbest_of_k",
    ]
    for row in report["rows"]:
        values = [str(row[key]) for key in ("task", "mode", "model", "runs", "measured", "unmeasured", "passed")]
        values.extend(_metric(row[key]) for key in ("pass_rate", "pass_at_k", "best_of_k"))
        lines.append("\t".join(values))
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        assert isinstance(exc.code, int)
        return int(exc.code)
    try:
        report = build_report(args.db, args.k, args.task, args.mode, args.model)
        rendered = canon(report) if args.json else format_text(report)
        if args.out is None:
            print(rendered)
        else:
            same_path = args.out.resolve() == args.db.resolve()
            if same_path or (args.out.exists() and args.out.samefile(args.db)):
                raise ValueError("--out must not overwrite --db")
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.print_usage(sys.stderr)
        print(f"{parser.prog}: error: {exc}", file=sys.stderr)
        return 2
    return int(args.strict and not report["ok"])


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = int(exc.code)
    return code, output.getvalue(), errors.getvalue()


def _raises(action: Callable[[], Any], error: type[BaseException]) -> None:
    try:
        action()
    except error:
        return
    raise AssertionError(f"{error.__name__} was not raised")


def _seed_db(db: Path, seed: int) -> None:
    rng = random.Random(seed)
    plan = [
        ("alpha", "solo", 1, ("m-a", "m-a")),
        ("alpha", "solo", 0, ("m-a",)),
        ("alpha", "solo", 1, ("m-a",)),
        ("alpha", "solo", 0, ("m-a",)),
        ("alpha", "solo", None, ("m-a",)),
        ("alpha", "solo", 1, ("m-b",)),
        ("alpha", "solo", None, ("m-b",)),
        ("alpha", "team", 1, ("m-a",)),
        ("alpha", "team", 1, ("m-a",)),
        ("beta", "solo", None, ("m-a",)),
    ]
    rng.shuffle(plan)
    db.unlink(missing_ok=True)
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
        for index, (task, mode, reward, models) in enumerate(plan):
            key = f"run-{index:02d}"
            conn.execute(
                "INSERT INTO runs(run_key,task,mode,reward) VALUES (?,?,?,?)",
                (key, task, mode, reward),
            )
            conn.executemany(
                "INSERT INTO seats(run_key,seat,model) VALUES (?,?,?)",
                [(key, str(seat), model) for seat, model in enumerate(models)],
            )


def _dst_estimators() -> None:
    four_of_two = pass_at_k(4, 2, 2)
    three_of_one = pass_at_k(3, 1, 2)
    assert four_of_two is not None and math.isclose(four_of_two, 5 / 6)
    assert three_of_one is not None and math.isclose(three_of_one, 2 / 3)
    assert pass_at_k(4, 0, 2) == 0.0
    assert pass_at_k(4, 4, 2) == 1.0
    assert pass_at_k(1, 1, 2) is None
    assert best_of_k(4, 2, 2) == 0.75
    assert best_of_k(4, 0, 2) == 0.0
    assert best_of_k(4, 4, 2) == 1.0
    assert best_of_k(0, 0, 2) is None
    _raises(lambda: pass_at_k(2, 3, 1), ValueError)
    _raises(lambda: best_of_k(2, 1, 0), ValueError)
    _raises(lambda: pass_at_k(MAX_PASS_AT_K_RECORDS + 1, 0, 1), ValueError)


def _dst_report(db: Path, shuffled: Path) -> dict[str, Any]:
    report = build_report(db)
    assert canon(report) == canon(build_report(shuffled))
    assert report["schema"] == SCHEMA and report["k"] == 2
    assert report["group_count"] == 4 and report["insufficient_groups"] == 2
    assert not report["ok"] and len(report["rows"]) == 4
    row = report["rows"][0]
    assert (row["task"], row["mode"], row["model"]) == ("alpha", "solo", "m-a")
    assert (row["runs"], row["measured"], row["unmeasured"], row["passed"]) == (5, 4, 1, 2)
    assert row["pass_rate"] == 0.5
    assert math.isclose(row["pass_at_k"], 5 / 6) and row["best_of_k"] == 0.75
    empty = report["rows"][-1]
    assert empty["task"] == "beta" and empty["runs"] == empty["unmeasured"] == 1
    assert empty["measured"] == empty["passed"] == 0
    assert empty["pass_rate"] is empty["pass_at_k"] is empty["best_of_k"] is None
    filtered = build_report(db, task="alpha", mode="solo", model="m-a")
    assert filtered["ok"] and filtered["group_count"] == 1
    assert filtered["filters"] == {"task": "alpha", "mode": "solo", "model": "m-a"}
    assert build_report(db, task="alpha")["group_count"] == 3
    assert build_report(db, mode="team")["group_count"] == 1
    assert build_report(db, model="m-b")["rows"][0]["measured"] == 1
    absent = build_report(db, task="absent")
    assert absent["rows"] == [] and absent["group_count"] == 0 and not absent["ok"]
    return report


def _dst_faults(root: Path) -> None:
    invalid = root / "invalid.db"
    _seed_db(invalid, 19)
    for reward in (-0.01, 1.01, float("inf"), "bad"):
        with closing(sqlite3.connect(invalid)) as conn, conn:
            conn.execute("UPDATE runs SET reward=? WHERE run_key='run-00'", (reward,))
        _raises(lambda: build_report(invalid), ValueError)
    missing = root / "missing.db"
    corrupt = root / "corrupt.db"
    corrupt.write_bytes(b"not a sqlite warehouse")
    _raises(lambda: build_report(missing), sqlite3.Error)
    _raises(lambda: build_report(corrupt), sqlite3.Error)
    assert not missing.exists()


def _dst_cli(db: Path, report: Mapping[str, Any]) -> None:
    base = ["--db", str(db)]
    code, output, errors = _capture(lambda: main([*base, "--json"]))
    assert code == 0 and errors == "" and output == canon(report) + "\n"
    code, output, errors = _capture(lambda: main(base))
    assert code == 0 and errors == "" and output == format_text(report) + "\n"
    assert "independent attempts" in output and "pass_at_k" in output
    code, output, errors = _capture(lambda: main([*base, "--strict", "--json"]))
    assert code == 1 and errors == "" and output == canon(report) + "\n"
    selected = [*base, "--task", "alpha", "--mode", "solo", "--model", "m-a", "--strict"]
    code, output, errors = _capture(lambda: main(selected))
    assert code == 0 and errors == "" and "groups=1" in output
    target = db.parent / "nested" / "pass-at-k.json"
    code, output, errors = _capture(lambda: main([*base, "--json", "--out", str(target)]))
    assert code == 0 and output == errors == ""
    assert target.read_text(encoding="utf-8") == canon(report) + "\n"
    code, output, errors = _capture(lambda: main(["--help"]))
    assert code == 0 and errors == "" and "independent attempts" in output
    missing = db.parent / "cli-missing.db"
    invalid = [
        [], [*base, "--k", "0"], [*base, "--k", "-1"], [*base, "--k", "bad"],
        [*base, "--task", ""], [*base, "--unknown"], ["--db", str(missing)],
        [*base, "--out", str(db)],
    ]
    for argv in invalid:
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors
    assert not missing.exists()


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    db = root / "pass-at-k.db"
    shuffled = root / "pass-at-k-shuffled.db"
    _seed_db(db, 7)
    _seed_db(shuffled, 23)
    _dst_estimators()
    report = _dst_report(db, shuffled)
    _dst_faults(root)
    _dst_cli(db, report)
    assert canon(build_report(db)) == canon(report)


if __name__ == "__main__":
    raise SystemExit(main())
