from __future__ import annotations

import argparse
import json
import math
import random
import sqlite3
from collections.abc import Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from fractions import Fraction
from io import StringIO
from itertools import combinations
from pathlib import Path
from typing import Any

from . import store
from .rt_common import canon

SCHEMA = 1
MAX_RUN_MODELS = 100_000
MAX_MODELS = 128
MAX_REPORT_ROWS = 100_000
DIMENSIONS = ("suite", "task", "seat_count")
Count = tuple[int, int]
Stratum = tuple[str, ...] | int
Buckets = dict[Stratum, Count]

_SQL = """
WITH roster AS (
    SELECT run_key, COUNT(*) AS seat_count FROM seats GROUP BY run_key
)
SELECT DISTINCT r.run_key, r.task, r.mode, roster.seat_count, s.model, r.reward
FROM runs r JOIN roster USING(run_key) JOIN seats s USING(run_key)
WHERE s.model IS NOT NULL AND TRIM(s.model) <> ''
  AND (:a IS NULL OR s.model IN (:a, :b))
  AND (:task IS NULL OR r.task=:task)
  AND (:mode IS NULL OR r.mode=:mode)
  AND (:seat_count IS NULL OR roster.seat_count=:seat_count)
ORDER BY r.run_key, s.model LIMIT :limit
"""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.simpson_check",
        description="Compare pooled and stratified model pass-rate verdicts.",
    )
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--a", help="first model (requires --b; default: all pairs)")
    parser.add_argument("--b", help="second model (requires --a)")
    parser.add_argument("--task")
    parser.add_argument("--mode")
    parser.add_argument("--seat-count", type=int)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--strict", action="store_true", help="exit 1 on a mix reversal")
    parser.add_argument("--out", type=Path)
    return parser


def _validate_filters(a: str | None, b: str | None, task: str | None, mode: str | None, seats: int | None) -> None:
    if (a is None) != (b is None) or (a is not None and a == b):
        raise ValueError("--a and --b must specify distinct models together")
    for key, value in (("a", a), ("b", b), ("task", task), ("mode", mode)):
        if value is not None and not value.strip():
            raise ValueError(f"--{key} must not be empty")
    if seats is not None and not 1 <= seats <= MAX_RUN_MODELS:
        raise ValueError(f"--seat-count must be between 1 and {MAX_RUN_MODELS}")


def _add(bucket: Buckets, key: Stratum, passed: bool) -> None:
    n, p = bucket.get(key, (0, 0))
    assert 0 <= p <= n < MAX_RUN_MODELS
    bucket[key] = n + 1, p + int(passed)


def _load(db: Path, params: Mapping[str, Any]) -> tuple[dict[str, dict[str, Buckets]], dict[str, int]]:
    models: dict[str, dict[str, Buckets]] = {}
    unmeasured: dict[str, int] = {}
    with closing(store._readonly(db)) as conn:
        rows = conn.execute(_SQL, params)
        for index, (key, task, mode, seats, model, reward) in enumerate(rows):
            if index >= MAX_RUN_MODELS:
                raise ValueError(f"more than {MAX_RUN_MODELS} run-model observations; restrict filters")
            assert isinstance(model, str) and type(seats) is int and seats > 0
            if model not in models:
                if len(models) >= MAX_MODELS:
                    raise ValueError(f"more than {MAX_MODELS} models; restrict filters")
                models[model] = {dimension: {} for dimension in DIMENSIONS}
                unmeasured[model] = 0
            if reward is None:
                unmeasured[model] += 1
                continue
            if not isinstance(reward, (int, float)) or not math.isfinite(reward):
                raise ValueError(f"invalid reward for run {key}")
            if not isinstance(task, str) or not task.strip() or not isinstance(mode, str) or not mode.strip():
                raise ValueError(f"missing task or mode for measured run {key}")
            for dimension, stratum in zip(DIMENSIONS, ((task, mode), (task,), seats), strict=True):
                _add(models[model][dimension], stratum, reward == 1)
    return models, unmeasured


def _total(counts: Sequence[Count]) -> Count:
    result = sum(n for n, _ in counts), sum(p for _, p in counts)
    assert 0 <= result[1] <= result[0] <= MAX_RUN_MODELS
    return result


def _rate(count: Count) -> Fraction | None:
    n, p = count
    assert 0 <= p <= n
    return Fraction(p, n) if n else None


def _delta(a: Count, b: Count) -> Fraction | None:
    x, y = _rate(a), _rate(b)
    return y - x if x is not None and y is not None else None


def _verdict(delta: Fraction | None) -> str:
    if delta is None:
        return "unmeasured"
    return "b" if delta > 0 else "a" if delta < 0 else "tie"


def _opposite(a: Fraction | None, b: Fraction | None) -> bool:
    return a is not None and b is not None and a * b < 0


def _number(value: Fraction | None) -> float | None:
    return float(value) if value is not None else None


def _stats(count: Count) -> dict[str, Any]:
    return {"runs": count[0], "passed": count[1], "pass_rate": _number(_rate(count))}


def _comparison(a: Count, b: Count) -> dict[str, Any]:
    delta = _delta(a, b)
    return {"a": _stats(a), "b": _stats(b), "pass_rate_delta": _number(delta), "verdict": _verdict(delta)}


def _weight(n: int, total: int) -> Fraction:
    assert 0 <= n <= total
    return Fraction(n, total) if total else Fraction(0)


def _stratum_name(dimension: str, key: Stratum) -> dict[str, Any]:
    if dimension == "seat_count":
        assert isinstance(key, int)
        return {"seat_count": key}
    assert isinstance(key, tuple)
    if dimension == "suite":
        assert len(key) == 2
        return {"task": key[0], "mode": key[1]}
    assert dimension == "task" and len(key) == 1
    return {"task": key[0]}


def _stratum_row(
    dimension: str, key: Stratum, a: Count, b: Count, totals: tuple[Count, Count],
    matched: tuple[Count, Count], pooled_delta: Fraction | None,
) -> dict[str, Any]:
    common = a[0] > 0 and b[0] > 0
    wa, wb = _weight(a[0], totals[0][0]), _weight(b[0], totals[1][0])
    ma = _weight(a[0] if common else 0, matched[0][0])
    mb = _weight(b[0] if common else 0, matched[1][0])
    shared = _weight(a[0] + b[0] if common else 0, matched[0][0] + matched[1][0])
    return {
        **_stratum_name(dimension, key), **_comparison(a, b), "matched": common,
        "weight_a": float(wa), "weight_b": float(wb),
        "matched_weight_a": float(ma), "matched_weight_b": float(mb), "common_weight": float(shared),
        "opposes_pooled": _opposite(pooled_delta, _delta(a, b)),
    }


def _standardized(a: Buckets, b: Buckets, keys: Sequence[Stratum], total: int) -> Fraction | None:
    if not keys:
        return None
    assert total > 0
    delta = Fraction(0)
    for key in keys:
        local = _delta(a[key], b[key])
        assert local is not None
        delta += _weight(a[key][0] + b[key][0], total) * local
    return delta


def _dimension(dimension: str, a: Buckets, b: Buckets, totals: tuple[Count, Count]) -> dict[str, Any]:
    keys = sorted(a.keys() | b.keys())
    shared = sorted(a.keys() & b.keys())
    matched = _total([a[key] for key in shared]), _total([b[key] for key in shared])
    pooled_delta = _delta(*totals)
    matched_delta = _delta(*matched)
    standardized = _standardized(a, b, shared, matched[0][0] + matched[1][0])
    complete = len(shared) == len(keys) and bool(shared)
    rows = [_stratum_row(dimension, key, a.get(key, (0, 0)), b.get(key, (0, 0)), totals, matched, pooled_delta)
            for key in keys]
    assert _total(list(a.values())) == totals[0] and _total(list(b.values())) == totals[1]
    unanimous = len(shared) >= 2 and all(_opposite(matched_delta, _delta(a[key], b[key])) for key in shared)
    standardized_reversal = len(shared) >= 2 and _opposite(matched_delta, standardized)
    assert not unanimous or standardized_reversal
    mix_delta = matched_delta - standardized if matched_delta is not None and standardized is not None else None
    return {
        "dimension": dimension, "strata": rows,
        "matched_strata": len(shared), "unmatched_strata": len(keys) - len(shared),
        "complete_support": complete, "matched_pooled": _comparison(*matched),
        "standardized_pass_rate_delta": _number(standardized), "standardized_verdict": _verdict(standardized),
        "mix_delta": _number(mix_delta), "opposite_strata": sum(row["opposes_pooled"] for row in rows),
        "simpson_reversal": complete and unanimous,
        "matched_reversal": unanimous, "standardized_reversal": standardized_reversal,
        "reversal": standardized_reversal,
    }


def _pair(a: str, b: str, models: Mapping[str, dict[str, Buckets]]) -> dict[str, Any]:
    left, right = models[a], models[b]
    totals = _total(list(left["task"].values())), _total(list(right["task"].values()))
    dimensions = {name: _dimension(name, left[name], right[name], totals) for name in DIMENSIONS}
    return {"a": a, "b": b, "pooled": _comparison(*totals), "dimensions": dimensions,
            "reversal": any(row["reversal"] for row in dimensions.values())}


def analyze_simpson(
    db_path: Path, a: str | None = None, b: str | None = None, task: str | None = None,
    mode: str | None = None, seat_count: int | None = None,
) -> dict[str, Any]:
    assert isinstance(db_path, Path)
    _validate_filters(a, b, task, mode, seat_count)
    params = {"a": a, "b": b, "task": task, "mode": mode, "seat_count": seat_count, "limit": MAX_RUN_MODELS + 1}
    models, unmeasured = _load(db_path, params)
    if a is not None and b is not None:
        for model in (a, b):
            models.setdefault(model, {name: {} for name in DIMENSIONS})
            unmeasured.setdefault(model, 0)
        pairs = [(a, b)]
    else:
        pairs = list(combinations(sorted(models), 2))
    rows = 0
    for left, right in pairs:
        rows += sum(len(models[left][name]) + len(models[right][name]) for name in DIMENSIONS)
        if rows > MAX_REPORT_ROWS:
            raise ValueError(f"pair report exceeds {MAX_REPORT_ROWS} stratum entries; restrict filters")
    comparisons = [_pair(left, right, models) for left, right in pairs]
    findings = sum(row["reversal"] for row in comparisons)
    return {
        "schema": SCHEMA, "ok": findings == 0, "pair_count": len(comparisons), "reversal_count": findings,
        "filters": {key: value for key, value in params.items() if key != "limit"},
        "model_count": len(models), "unmeasured_runs": unmeasured, "pairs": comparisons,
        "method": {
            "suite": "task and mode", "task": "task across modes", "seat_count": "all roster seats in a run",
            "reward": "reward=1 passes; null rewards excluded; one observation per distinct known model per run",
            "verdict": "sign of B minus A pass rate; exact counts, not a significance test",
            "weights": "model run fractions; matched weights exclude unsupported strata; common weights pool both model counts on matched strata",
            "reversal": "matched pooled and common-weight verdicts strictly oppose; Simpson reversal requires complete support and every stratum strictly opposite",
        },
    }


def _text(report: Mapping[str, Any]) -> str:
    lines = [f"Simpson check: pairs={report['pair_count']} reversals={report['reversal_count']}"]
    for key, value in report["method"].items():
        lines.append(f"{key}: {value}")
    for pair in report["pairs"]:
        pooled = pair["pooled"]
        lines.append(f"\nA={pair['a']} B={pair['b']} pooled={pooled['verdict']} delta={pooled['pass_rate_delta']}")
        for name, dimension in pair["dimensions"].items():
            status = "SIMPSON REVERSAL" if dimension["simpson_reversal"] else "MIX REVERSAL" if dimension["reversal"] else "no reversal"
            lines.append(f"  {name}: {status}; matched={dimension['matched_strata']} unmatched={dimension['unmatched_strata']} "
                         f"matched verdict={dimension['matched_pooled']['verdict']} common-weight verdict={dimension['standardized_verdict']}")
            for row in dimension["strata"]:
                label = {key: row[key] for key in ("task", "mode", "seat_count") if key in row}
                lines.append(f"    {label}: {row['verdict']} A={row['a']['passed']}/{row['a']['runs']} "
                             f"B={row['b']['passed']}/{row['b']['runs']} weights A={row['weight_a']:.6f} B={row['weight_b']:.6f} "
                             f"matched A={row['matched_weight_a']:.6f} B={row['matched_weight_b']:.6f} common={row['common_weight']:.6f}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = analyze_simpson(args.db, args.a, args.b, args.task, args.mode, args.seat_count)
        rendered = canon(report) if args.json else _text(report)
        if args.out is not None:
            if args.out.resolve() == args.db.resolve() or (args.out.exists() and args.out.samefile(args.db)):
                raise ValueError("--out must not overwrite the database")
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
        else:
            print(rendered)
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _seed_db(db: Path, seed: int, balanced: bool = False) -> None:
    plan = [
        ("hard", "solo", "a", 2, 10, 1), ("hard", "solo", "b", 0, 2, 1),
        ("easy", "team", "a", 2, 2, 3), ("easy", "team", "b", 8, 10, 3),
    ]
    if balanced:
        plan = [("hard", "solo", "a", 2, 10, 1), ("hard", "solo", "b", 0, 10, 1),
                ("easy", "team", "a", 10, 10, 3), ("easy", "team", "b", 8, 10, 3)]
    runs = [(task, mode, model, int(i < passed), seats)
            for task, mode, model, passed, count, seats in plan for i in range(count)]
    rng = random.Random(seed)
    rng.shuffle(runs)
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
        for index, (task, mode, model, reward, seats) in enumerate(runs):
            key = str(index)
            conn.execute("INSERT INTO runs(run_key,task,mode,reward) VALUES (?,?,?,?)", (key, task, mode, reward))
            conn.executemany("INSERT INTO seats(run_key,seat,model) VALUES (?,?,?)",
                             ((key, str(seat), model if seat < 2 else None) for seat in range(seats)))
        conn.execute("INSERT INTO runs(run_key,task,mode,reward) VALUES ('pending','easy','team',NULL)")
        conn.executemany("INSERT INTO seats(run_key,seat,model) VALUES ('pending',?,?)", (("1", "a"), ("2", "a")))


def _dst_reversal(db: Path) -> dict[str, Any]:
    report = analyze_simpson(db)
    assert not report["ok"] and report["pair_count"] == report["reversal_count"] == 1
    assert report["unmeasured_runs"] == {"a": 1, "b": 0}
    pair = report["pairs"][0]
    assert pair["pooled"] == _comparison((12, 4), (12, 8))
    for dimension in pair["dimensions"].values():
        assert dimension["simpson_reversal"] and dimension["matched_reversal"] and dimension["reversal"]
        assert dimension["standardized_verdict"] == "a" and dimension["standardized_pass_rate_delta"] == -0.2
        assert dimension["matched_strata"] == dimension["opposite_strata"] == 2
        assert math.isclose(dimension["mix_delta"], 8 / 15)
        for row in dimension["strata"]:
            assert row["verdict"] == "a" and row["common_weight"] == 0.5
            assert {row["weight_a"], row["weight_b"]} == {1 / 6, 5 / 6}
        for key in ("weight_a", "weight_b", "matched_weight_a", "matched_weight_b", "common_weight"):
            assert math.isclose(sum(row[key] for row in dimension["strata"]), 1)
    reverse = analyze_simpson(db, "b", "a")["pairs"][0]
    assert reverse["pooled"]["verdict"] == "a" and reverse["dimensions"]["task"]["standardized_verdict"] == "b"
    assert analyze_simpson(db, task="hard")["ok"]
    assert analyze_simpson(db, mode="team")["ok"]
    assert analyze_simpson(db, seat_count=1)["ok"]
    return report


def _dst_support(db: Path) -> None:
    with closing(sqlite3.connect(db)) as conn, conn:
        for key, task, reward, model in (("extra", "only-a", 0, "a"), ("third", "hard", 1, "c")):
            conn.execute("INSERT INTO runs(run_key,task,mode,reward) VALUES (?,?, 'solo',?)", (key, task, reward))
            conn.execute("INSERT INTO seats(run_key,seat,model) VALUES (?, '0',?)", (key, model))
    report = analyze_simpson(db)
    assert report["pair_count"] == 3
    pair = report["pairs"][0]
    for name in ("suite", "task"):
        dim = pair["dimensions"][name]
        assert not dim["complete_support"] and not dim["simpson_reversal"] and dim["matched_reversal"]
        row = next(row for row in dim["strata"] if not row["matched"])
        assert row["b"]["pass_rate"] is None and row["common_weight"] == row["matched_weight_a"] == 0
        assert row["weight_a"] == 1 / 13 and row["verdict"] == "unmeasured"
    no_overlap = analyze_simpson(db, "a", "missing")["pairs"][0]
    assert not no_overlap["reversal"] and no_overlap["pooled"]["verdict"] == "unmeasured"
    assert no_overlap["dimensions"]["task"]["standardized_pass_rate_delta"] is None


def _dst_suite_only(db: Path) -> None:
    _seed_db(db, 42)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE runs SET task='same'")
        for seat in ("1", "2"):
            conn.execute("INSERT INTO seats(run_key,seat,model) SELECT run_key,?,NULL FROM runs WHERE mode='solo'", (seat,))
    dimensions = analyze_simpson(db)["pairs"][0]["dimensions"]
    assert dimensions["suite"]["simpson_reversal"]
    for name in ("task", "seat_count"):
        assert dimensions[name]["matched_strata"] == 1 and not dimensions[name]["reversal"]
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("INSERT INTO runs(run_key,task,mode,reward) VALUES ('mixed','same','team',0.5)")
        conn.executemany("INSERT INTO seats(run_key,seat,model) VALUES ('mixed',?,?)", (("0", "a"), ("1", "a"), ("2", "b")))
    pair = analyze_simpson(db)["pairs"][0]
    assert pair["pooled"] == _comparison((13, 4), (13, 8))
    assert pair["dimensions"]["seat_count"]["strata"][0]["seat_count"] == 3


def _dst_mixed() -> None:
    a: Buckets = {("x",): (10, 3), ("y",): (2, 2), ("z",): (2, 0)}
    b: Buckets = {("x",): (2, 0), ("y",): (10, 9), ("z",): (2, 1)}
    row = _dimension("task", a, b, (_total(list(a.values())), _total(list(b.values()))))
    assert row["reversal"] and not row["matched_reversal"] and not row["simpson_reversal"]
    assert row["opposite_strata"] == 2 and row["standardized_verdict"] == "a"
    tie: Buckets = {("x",): (2, 1)}
    row = _dimension("task", tie, tie, ((2, 1), (2, 1)))
    assert not row["reversal"] and row["standardized_verdict"] == "tie"
    left: Buckets = {("x",): (2, 1), ("y",): (10, 0)}
    right: Buckets = {("x",): (2, 0), ("z",): (10, 10)}
    row = _dimension("task", left, right, ((12, 1), (12, 10)))
    assert row["opposite_strata"] == 1 and row["unmatched_strata"] == 2
    assert not row["complete_support"] and not row["reversal"]


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_cli(db: Path, report: Mapping[str, Any]) -> None:
    args = ["--db", str(db)]
    code, text, errors = _capture([*args, "--json", "--strict"])
    assert code == 1 and not errors and json.loads(text) == report and text == canon(report) + "\n"
    assert _capture([*args, "--json"]) == (0, text, "")
    code, text, errors = _capture(args)
    assert code == 0 and not errors and "SIMPSON REVERSAL" in text and "weights A=" in text
    target = db.parent / "nested" / "report.json"
    assert _capture([*args, "--json", "--strict", "--out", str(target)]) == (1, "", "")
    assert target.read_text(encoding="utf-8") == canon(report) + "\n"
    assert _capture([*args, "--strict", "--task", "hard"])[0] == 0
    code, text, errors = _capture(["--help"])
    assert code == 0 and "--seat-count" in text and not errors
    for invalid in ([], [*args, "--a", "a"], [*args, "--seat-count", "0"], [*args, "--out", str(db)],
                    ["--db", str(db.parent / "missing.db")], [*args, "--mode", " "]):
        code, text, errors = _capture(invalid)
        assert code == 2 and not text and "error:" in errors


def _dst_fault(db: Path) -> None:
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE runs SET reward=? WHERE run_key='0'", (float('inf'),))
    code, text, errors = _capture(["--db", str(db), "--json"])
    assert code == 2 and not text and "invalid reward" in errors
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE runs SET reward=1, mode=NULL WHERE run_key='0'")
    code, text, errors = _capture(["--db", str(db)])
    assert code == 2 and not text and "missing task or mode" in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    from tempfile import TemporaryDirectory

    with TemporaryDirectory(dir=root) as temporary:
        db = Path(temporary) / "reversal.db"
        _seed_db(db, 20261207)
        report = _dst_reversal(db)
        _dst_cli(db, report)
        for seed in range(3):
            shuffled = Path(temporary) / f"shuffled-{seed}.db"
            _seed_db(shuffled, seed)
            assert analyze_simpson(shuffled) == report
        balanced = Path(temporary) / "balanced.db"
        _seed_db(balanced, 17, balanced=True)
        assert analyze_simpson(balanced)["ok"]
        _dst_suite_only(Path(temporary) / "suite-only.db")
        _dst_support(db)
        _dst_mixed()
        _dst_fault(db)


if __name__ == "__main__":
    raise SystemExit(main())
