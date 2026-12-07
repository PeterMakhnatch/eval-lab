from __future__ import annotations

import argparse
import json
import math
import random
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from pathlib import Path
from typing import Any

from . import compare, store, tool_usage
from .rt_common import canon

SCHEMA = 1
KINDS = ("model", "suite")
DEFAULT_ALPHA = 0.05
DEFAULT_MIN_RUNS = 1
DEFAULT_MAX_COMPARISONS = 10_000
MAX_COMPARISONS = 100_000
MAX_RUNS = 100_000
MAX_SEAT_ROWS = 1_000_000
MAX_MODELS_PER_RUN = 65
DST_SEEDS = range(20261207, 20261211)
Arm = tuple[int, int]
Run = tuple[str, str, bool]
Candidate = tuple[str, str | None, str, str, Arm, Arm]
Tally = dict[str | None, dict[str, list[int]]]
SuiteTally = dict[str, dict[str, list[int]]]

_FILTER = (
    "(:task IS NULL OR COALESCE(runs.task,'unknown')=:task) "
    "AND (:mode IS NULL OR COALESCE(runs.mode,'unknown')=:mode)"
)
_RUNS_SQL = (
    "SELECT runs.run_key, COALESCE(runs.task,'unknown'), COALESCE(runs.mode,'unknown'), runs.reward "
    f"FROM runs WHERE {_FILTER} ORDER BY runs.run_key LIMIT :limit"
)
_SEATS_SQL = (
    "SELECT seats.run_key, seats.model FROM seats JOIN runs ON runs.run_key=seats.run_key "
    f"WHERE seats.model IS NOT NULL AND runs.reward IS NOT NULL AND {_FILTER} "
    "ORDER BY seats.run_key, seats.model LIMIT :limit"
)


def _unit_alpha(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a number strictly between 0 and 1") from exc
    if not math.isfinite(value) or not 0.0 < value < 1.0:
        raise argparse.ArgumentTypeError("must be a number strictly between 0 and 1")
    return value


def _bounded_int(upper: int) -> Callable[[str], int]:
    def parse(raw: str) -> int:
        try:
            value = int(raw)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"must be an integer from 1 to {upper}") from exc
        if not 1 <= value <= upper:
            raise argparse.ArgumentTypeError(f"must be an integer from 1 to {upper}")
        return value

    return parse


def _name(raw: str) -> str:
    if not raw.strip():
        raise argparse.ArgumentTypeError("must be non-empty text")
    return raw


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.multiplicity",
        description="Correct every model-pair and suite comparison in a store as one family (Holm and BH).",
    )
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--alpha", type=_unit_alpha, default=DEFAULT_ALPHA)
    parser.add_argument("--kind", choices=("all", *KINDS), default="all")
    parser.add_argument("--task", type=_name)
    parser.add_argument("--mode", type=_name)
    parser.add_argument("--min-runs", type=_bounded_int(MAX_RUNS), default=DEFAULT_MIN_RUNS)
    parser.add_argument("--max-comparisons", type=_bounded_int(MAX_COMPARISONS), default=DEFAULT_MAX_COMPARISONS)
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--out", type=Path)
    return parser


def _load(db_path: Path, task: str | None, mode: str | None) -> tuple[dict[str, Run], dict[str, set[str]], int]:
    params = {"task": task, "mode": mode, "limit": MAX_RUNS + 1}
    runs: dict[str, Run] = {}
    models: dict[str, set[str]] = {}
    unmeasured = 0
    with closing(store._readonly(db_path)) as conn:
        for index, (key, task_name, mode_name, reward) in enumerate(conn.execute(_RUNS_SQL, params)):
            if index >= MAX_RUNS:
                raise ValueError(f"store exceeds {MAX_RUNS} runs; restrict --task or --mode")
            assert isinstance(key, str) and key not in runs
            if reward is None:
                unmeasured += 1
                continue
            assert math.isfinite(reward)
            runs[key] = (str(task_name), str(mode_name), reward == 1)
        seat_params = {**params, "limit": MAX_SEAT_ROWS + 1}
        for index, (key, model) in enumerate(conn.execute(_SEATS_SQL, seat_params)):
            if index >= MAX_SEAT_ROWS:
                raise ValueError(f"store exceeds {MAX_SEAT_ROWS} seat rows; restrict --task or --mode")
            assert key in runs
            names = models.setdefault(key, set())
            names.add(str(model))
            assert len(names) <= MAX_MODELS_PER_RUN
    return runs, models, unmeasured


def _bump(table: dict[str, list[int]], name: str, passed: bool) -> None:
    cell = table.setdefault(name, [0, 0])
    cell[0] += 1
    cell[1] += int(passed)
    assert 0 <= cell[1] <= cell[0] <= MAX_RUNS


def _tally(runs: Mapping[str, Run], models: Mapping[str, set[str]]) -> tuple[SuiteTally, Tally, Tally]:
    suites: SuiteTally = {}
    singles: Tally = {}
    overlaps: Tally = {}
    for key, (task, mode, passed) in runs.items():
        _bump(suites.setdefault(task, {}), mode, passed)
        names = sorted(models.get(key, ()))
        for scope in (None, task):
            for index, name in enumerate(names):
                _bump(singles.setdefault(scope, {}), name, passed)
                for other in names[index + 1:]:
                    _bump(overlaps.setdefault(scope, {}), json.dumps([name, other]), passed)
    return suites, singles, overlaps


def _scope_order(scope: str | None) -> tuple[bool, str]:
    return scope is not None, scope or ""


def _append(out: list[Candidate], item: Candidate, limit: int) -> None:
    if len(out) >= limit:
        raise ValueError(f"candidate comparisons exceed --max-comparisons {limit}; restrict --task, --mode or --kind")
    out.append(item)


def _candidates(
    suites: SuiteTally, singles: Tally, overlaps: Tally, kinds: Sequence[str], limit: int,
) -> list[Candidate]:
    out: list[Candidate] = []
    if "model" in kinds:
        for scope in sorted(singles, key=_scope_order):
            table = singles[scope]
            names = sorted(table)
            for index, left in enumerate(names):
                for right in names[index + 1:]:
                    shared = overlaps.get(scope, {}).get(json.dumps([left, right]), [0, 0])
                    arm_a = (table[left][0] - shared[0], table[left][1] - shared[1])
                    arm_b = (table[right][0] - shared[0], table[right][1] - shared[1])
                    _append(out, ("model", scope, left, right, arm_a, arm_b), limit)
    if "suite" in kinds:
        for suite in sorted(suites):
            table = suites[suite]
            names = sorted(table)
            for index, left in enumerate(names):
                for right in names[index + 1:]:
                    arms = ((table[left][0], table[left][1]), (table[right][0], table[right][1]))
                    _append(out, ("suite", suite, left, right, *arms), limit)
    return out


def adjust(pvalues: Sequence[float]) -> tuple[list[float], list[float]]:
    assert len(pvalues) <= MAX_COMPARISONS
    assert all(isinstance(p, float) and 0.0 <= p <= 1.0 for p in pvalues)
    count = len(pvalues)
    order = sorted(range(count), key=lambda index: (pvalues[index], index))
    holm = [0.0] * count
    bh = [0.0] * count
    running = 0.0
    for rank, index in enumerate(order):
        running = max(running, min(1.0, (count - rank) * pvalues[index]))
        holm[index] = running
    running = 1.0
    for rank in range(count - 1, -1, -1):
        index = order[rank]
        running = min(running, count * pvalues[index] / (rank + 1))
        bh[index] = min(holm[index], max(pvalues[index], running))
    for index in range(count):
        assert pvalues[index] <= bh[index] <= holm[index] <= 1.0
    return holm, bh


def _row(item: Candidate, p_raw: float, p_holm: float, p_bh: float, alpha: float) -> dict[str, Any]:
    kind, suite, left, right, (a_runs, a_passed), (b_runs, b_passed) = item
    assert a_runs > 0 and b_runs > 0
    return {
        "id": f"{kind}:{'*' if suite is None else suite}:{left} vs {right}",
        "kind": kind, "suite": suite, "a": left, "b": right,
        "a_runs": a_runs, "a_passed": a_passed, "b_runs": b_runs, "b_passed": b_passed,
        "pass_rate_delta": round(b_passed / b_runs - a_passed / a_runs, 6),
        "p_raw": p_raw, "p_holm": p_holm, "p_bh": p_bh,
        "significant_raw": p_raw <= alpha, "significant_holm": p_holm <= alpha, "significant_bh": p_bh <= alpha,
    }


def _lost(row: Mapping[str, Any]) -> dict[str, Any] | None:
    under = [name for name in ("holm", "bh") if row["significant_raw"] and not row[f"significant_{name}"]]
    if not under:
        return None
    keys = ("id", "kind", "suite", "a", "b", "p_raw", "p_holm", "p_bh")
    return {**{key: row[key] for key in keys}, "lost_under": under}


def _sort_key(row: Mapping[str, Any]) -> tuple[Any, ...]:
    return row["p_raw"], row["kind"], *_scope_order(row["suite"]), row["a"], row["b"]


def _family(candidates: Sequence[Candidate], min_runs: int, alpha: float) -> tuple[list[dict[str, Any]], int]:
    tested = [item for item in candidates if min(item[4][0], item[5][0]) >= min_runs]
    pvalues = [
        compare.fisher_two_sided(a_passed, a_runs - a_passed, b_passed, b_runs - b_passed)
        for *_, (a_runs, a_passed), (b_runs, b_passed) in tested
    ]
    holm, bh = adjust(pvalues)
    rows = [_row(item, pvalues[i], holm[i], bh[i], alpha) for i, item in enumerate(tested)]
    rows.sort(key=_sort_key)
    assert len({row["id"] for row in rows}) == len(rows)
    for row in rows:
        assert row["significant_holm"] <= row["significant_bh"] <= row["significant_raw"]
    return rows, len(candidates) - len(tested)


def analyze(
    db_path: Path, *, alpha: float = DEFAULT_ALPHA, kind: str = "all", task: str | None = None,
    mode: str | None = None, min_runs: int = DEFAULT_MIN_RUNS, max_comparisons: int = DEFAULT_MAX_COMPARISONS,
) -> dict[str, Any]:
    assert isinstance(db_path, Path)
    assert math.isfinite(alpha) and 0.0 < alpha < 1.0 and kind in ("all", *KINDS)
    if type(min_runs) is not int or not 1 <= min_runs <= MAX_RUNS:
        raise ValueError(f"min_runs must be an integer from 1 to {MAX_RUNS}")
    if type(max_comparisons) is not int or not 1 <= max_comparisons <= MAX_COMPARISONS:
        raise ValueError(f"max_comparisons must be an integer from 1 to {MAX_COMPARISONS}")
    runs, models, unmeasured = _load(db_path, task, mode)
    suites, singles, overlaps = _tally(runs, models)
    kinds = KINDS if kind == "all" else (kind,)
    rows, skipped = _family(_candidates(suites, singles, overlaps, kinds, max_comparisons), min_runs, alpha)
    lost = [entry for entry in map(_lost, rows) if entry is not None]
    return {
        "schema": SCHEMA, "alpha": alpha, "kind": kind, "task_filter": task, "mode_filter": mode,
        "min_runs": min_runs, "run_count": len(runs), "unmeasured_runs": unmeasured,
        "model_count": len(singles.get(None, {})), "suite_count": len(suites),
        "family_size": len(rows), "skipped_comparisons": skipped,
        "significant": {name: sum(row[f"significant_{name}"] for row in rows) for name in ("raw", "holm", "bh")},
        "comparisons": rows, "lost": lost, "ok": not lost,
    }


def _p(value: float) -> str:
    return format(value, ".6g")


def format_text(report: Mapping[str, Any]) -> str:
    counts = report["significant"]
    lines = [
        f"schema={report['schema']} ok={report['ok']} alpha={report['alpha']} kind={report['kind']} "
        f"family={report['family_size']} skipped={report['skipped_comparisons']} runs={report['run_count']} "
        f"unmeasured={report['unmeasured_runs']}",
        f"significant raw={counts['raw']} holm={counts['holm']} bh={counts['bh']} lost={len(report['lost'])}",
    ]
    for entry in report["lost"]:
        lines.append(
            f"LOST {entry['id']} p_raw={_p(entry['p_raw'])} p_holm={_p(entry['p_holm'])} "
            f"p_bh={_p(entry['p_bh'])} under={','.join(entry['lost_under'])}"
        )
    for row in report["comparisons"]:
        if row["significant_holm"]:
            lines.append(f"KEEP {row['id']} p_raw={_p(row['p_raw'])} p_holm={_p(row['p_holm'])} p_bh={_p(row['p_bh'])}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = analyze(
            args.db, alpha=args.alpha, kind=args.kind, task=args.task, mode=args.mode,
            min_runs=args.min_runs, max_comparisons=args.max_comparisons,
        )
        rendered = canon(report) if args.json else format_text(report)
        if args.out is not None:
            if args.out.resolve() == args.db.resolve():
                raise ValueError("--out must not overwrite the database")
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.error(str(exc))
    if args.out is None:
        print(rendered)
    return int(args.strict and not report["ok"])


_DST_PLAN: tuple[tuple[str, str, float | None, tuple[str | None, ...], int], ...] = (
    ("alpha", "team", 1, ("m-a",), 10), ("alpha", "solo", 0, ("m-a",), 10),
    ("beta", "team", 1, ("m-b",), 6), ("beta", "team", 0, ("m-b",), 1),
    ("beta", "team", 1, ("m-c",), 1), ("beta", "team", 0, ("m-c",), 6),
    ("gamma", "team", 1, ("m-b", "m-c"), 3), ("gamma", "team", 0.5, (None,), 2),
    ("gamma", "team", None, ("m-b",), 4), ("gamma", "solo", 0, (), 2),
    ("delta", "team", 1, ("m-d",), 2), ("delta", "team", 0, ("m-d",), 2),
    ("delta", "solo", 1, ("m-d", "m-d"), 2), ("delta", "solo", 0, ("m-d",), 2),
    ("delta", "silent", 1, ("m-d",), 2), ("delta", "silent", 0, ("m-d",), 2),
)


def _seed_db(db: Path, seed: int) -> None:
    rng = random.Random(seed)
    plan = [(task, mode, reward, seats) for task, mode, reward, seats, count in _DST_PLAN for _ in range(count)]
    rng.shuffle(plan)
    runs, seats = [], []
    for index, (task, mode, reward, models) in enumerate(plan):
        key = f"run-{rng.randrange(16**8):08x}-{index}"
        runs.append((key, task, mode, reward))
        seats.extend((key, f"seat{slot}", model) for slot, model in enumerate(models))
    rng.shuffle(seats)
    db.unlink(missing_ok=True)
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
        conn.executemany("INSERT INTO runs(run_key,task,mode,reward) VALUES (?,?,?,?)", runs)
        conn.executemany("INSERT INTO seats(run_key,seat,model) VALUES (?,?,?)", seats)


def _brute_rejections(pvalues: Sequence[float], alpha: float) -> tuple[set[int], set[int]]:
    count = len(pvalues)
    order = sorted(range(count), key=lambda index: (pvalues[index], index))
    holm: set[int] = set()
    for rank, index in enumerate(order):
        if pvalues[index] > alpha / (count - rank):
            break
        holm.add(index)
    cutoff = 0
    for rank, index in enumerate(order):
        if pvalues[index] <= (rank + 1) * alpha / count:
            cutoff = rank + 1
    return holm, set(order[:cutoff])


def _dst_adjust() -> None:
    holm, bh = adjust([0.01, 0.04, 0.03, 0.005])
    assert all(math.isclose(got, want) for got, want in zip(holm, (0.03, 0.06, 0.06, 0.02), strict=True))
    assert all(math.isclose(got, want) for got, want in zip(bh, (0.02, 0.04, 0.04, 0.02), strict=True))
    assert adjust([]) == ([], []) and adjust([1.0, 1.0]) == ([1.0, 1.0], [1.0, 1.0])
    for seed in range(64):
        rng = random.Random(seed)
        pvalues = [rng.random() ** 3 for _ in range(rng.randint(1, 24))]
        for slot in range(len(pvalues)):
            if rng.random() < 0.25:
                pvalues[slot] = pvalues[0]
        alpha = rng.choice((0.01, 0.05, 0.1))
        holm, bh = adjust(pvalues)
        want_holm, want_bh = _brute_rejections(pvalues, alpha)
        assert {i for i, p in enumerate(holm) if p <= alpha} == want_holm, seed
        assert {i for i, p in enumerate(bh) if p <= alpha} == want_bh, seed
        assert want_holm <= want_bh <= {i for i, p in enumerate(pvalues) if p <= alpha}
        perm = list(range(len(pvalues)))
        rng.shuffle(perm)
        assert adjust([pvalues[i] for i in perm]) == ([holm[i] for i in perm], [bh[i] for i in perm])


def _dst_full(report: Mapping[str, Any]) -> None:
    assert (report["family_size"], report["skipped_comparisons"], report["run_count"]) == (12, 1, 53)
    assert (report["unmeasured_runs"], report["model_count"], report["suite_count"]) == (4, 4, 4)
    assert report["significant"] == {"raw": 4, "holm": 1, "bh": 1} and not report["ok"]
    rows = report["comparisons"]
    holm, bh = adjust([row["p_raw"] for row in rows])
    assert [row["p_holm"] for row in rows] == holm and [row["p_bh"] for row in rows] == bh
    for row in rows:
        a_fail, b_fail = row["a_runs"] - row["a_passed"], row["b_runs"] - row["b_passed"]
        assert row["p_raw"] == compare.fisher_two_sided(row["a_passed"], a_fail, row["b_passed"], b_fail)
    by_id = {row["id"]: row for row in rows}
    beta = by_id["model:beta:m-b vs m-c"]
    assert (beta["a_runs"], beta["a_passed"], beta["b_runs"], beta["b_passed"]) == (7, 6, 7, 1)
    assert by_id["model:*:m-b vs m-c"]["a_runs"] == 7 and "model:gamma:m-b vs m-c" not in by_id
    assert math.isclose(beta["p_holm"], 11 * beta["p_raw"]) and by_id["suite:alpha:solo vs team"]["significant_holm"]
    lost = [(entry["id"], entry["lost_under"]) for entry in report["lost"]]
    assert lost == [("model:*:m-b vs m-c", ["holm", "bh"]), ("model:beta:m-b vs m-c", ["holm", "bh"]),
                    ("model:*:m-a vs m-b", ["holm", "bh"])]
    assert all(entry["p_raw"] <= report["alpha"] < entry["p_holm"] for entry in report["lost"])


def _dst_store(root: Path) -> Path:
    baseline = None
    db = root / "store.db"
    for seed in DST_SEEDS:
        db = root / f"store-{seed}.db"
        _seed_db(db, seed)
        report = analyze(db)
        _dst_full(report)
        baseline = baseline or canon(report)
        assert canon(report) == baseline
    return db


def _raises(error: type[BaseException], call: Callable[[], object]) -> None:
    try:
        call()
    except error:
        return
    raise AssertionError("invalid input accepted")


def _dst_filters(db: Path) -> None:
    beta = analyze(db, task="beta")
    assert beta["family_size"] == 2 and beta["significant"] == {"raw": 2, "holm": 0, "bh": 2}
    assert [entry["lost_under"] for entry in beta["lost"]] == [["holm"], ["holm"]]
    suites = analyze(db, kind="suite")
    assert suites["family_size"] == 5 and suites["ok"] and suites["lost"] == []
    models = analyze(db, kind="model", min_runs=8)
    assert models["family_size"] == 5 and models["skipped_comparisons"] == 3
    assert all(min(row["a_runs"], row["b_runs"]) >= 8 for row in models["comparisons"])
    loose = analyze(db, alpha=0.5)
    assert loose["significant"]["raw"] >= loose["significant"]["bh"] >= loose["significant"]["holm"] >= 1
    team = analyze(db, mode="team")
    assert all(row["kind"] == "model" for row in team["comparisons"]) and team["unmeasured_runs"] == 4
    assert analyze(db, max_comparisons=13)["family_size"] == 12
    _raises(ValueError, lambda: analyze(db, max_comparisons=12))
    for bad in (0, -1, True, MAX_RUNS + 1):
        _raises(ValueError, lambda bad=bad: analyze(db, min_runs=bad))


def _dst_faults(root: Path, db: Path) -> None:
    original = db.read_bytes()
    missing = root / "missing.db"
    _raises(sqlite3.Error, lambda: analyze(missing))
    assert not missing.exists()
    empty = root / "empty.db"
    with closing(sqlite3.connect(empty)) as conn, conn:
        store._init_db(conn)
    blank = analyze(empty)
    assert blank["family_size"] == blank["run_count"] == 0 and blank["ok"] and blank["comparisons"] == []
    broken = root / "broken.db"
    broken.write_bytes(original)
    with closing(sqlite3.connect(broken)) as conn, conn:
        conn.execute("DROP TABLE seats")
    _raises(sqlite3.Error, lambda: analyze(broken))
    garbage = root / "garbage.db"
    garbage.write_bytes(b"not a sqlite database" * 64)
    _raises(sqlite3.Error, lambda: analyze(garbage))
    assert db.read_bytes() == original


def _dst_cli_errors(root: Path, db: Path) -> None:
    prefix = ("--db", str(db))
    invalid = [(), ("--db", str(root / "missing.db")), (*prefix, "--kind", "bogus"), (*prefix, "--task", ""),
               (*prefix, "--mode", " "), (*prefix, "--out", str(db)), (*prefix, "--max-comparisons", "3")]
    invalid += [(*prefix, "--alpha", value) for value in ("0", "1", "-0.1", "nan", "inf", "x")]
    invalid += [(*prefix, "--min-runs", value) for value in ("0", "1.5", str(MAX_RUNS + 1))]
    invalid += [(*prefix, "--max-comparisons", value) for value in ("0", str(MAX_COMPARISONS + 1))]
    for argv in invalid:
        code, output, errors = tool_usage._capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv
    code, output, errors = tool_usage._capture(lambda: main(("--help",)))
    assert code == 0 and "--max-comparisons" in output and "--alpha" in output and errors == ""
    args = build_parser().parse_args(prefix)
    assert (args.alpha, args.kind, args.min_runs, args.max_comparisons) == (
        DEFAULT_ALPHA, "all", DEFAULT_MIN_RUNS, DEFAULT_MAX_COMPARISONS)
    assert args.task is None and args.mode is None and args.out is None and not args.strict and not args.json


def _dst_cli(root: Path, db: Path) -> None:
    original = db.read_bytes()
    prefix = ("--db", str(db))
    code, output, errors = tool_usage._capture(lambda: main((*prefix, "--json")))
    assert code == 0 and errors == "" and output == canon(analyze(db)) + "\n"
    code, output, _ = tool_usage._capture(lambda: main((*prefix, "--json", "--strict")))
    assert code == 1 and not json.loads(output)["ok"]
    code, output, _ = tool_usage._capture(lambda: main((*prefix, "--strict", "--kind", "suite")))
    assert code == 0 and output.startswith("schema=1 ok=True") and "LOST" not in output
    code, output, _ = tool_usage._capture(lambda: main(prefix))
    assert code == 0 and output == format_text(analyze(db)) + "\n"
    assert "LOST model:beta:m-b vs m-c p_raw=0.0291375 p_holm=0.320513 p_bh=0.11655 under=holm,bh" in output
    assert "KEEP suite:alpha:solo vs team" in output
    code, output, _ = tool_usage._capture(lambda: main((*prefix, "--task", "beta", "--strict")))
    assert code == 1 and output.count("under=holm\n") == 2
    target = root / "nested" / "multiplicity.json"
    argv = (*prefix, "--json", "--out", str(target), "--alpha", "0.1", "--min-runs", "2")
    code, output, errors = tool_usage._capture(lambda: main(argv))
    assert code == 0 and output == "" and errors == ""
    assert target.read_text(encoding="utf-8") == canon(analyze(db, alpha=0.1, min_runs=2)) + "\n"
    assert db.read_bytes() == original


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_adjust()
    db = _dst_store(root)
    _dst_filters(db)
    _dst_faults(root, db)
    _dst_cli_errors(root, db)
    _dst_cli(root, db)


if __name__ == "__main__":
    raise SystemExit(main())
