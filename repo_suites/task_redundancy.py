from __future__ import annotations

import argparse
import itertools
import math
import random
import sqlite3
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import dataclass, replace
from functools import partial
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

from . import store
from .rt_common import canon

SCHEMA = 1
MAX_RUNS = 100_000
MAX_RUN_MODELS = 1_000_000
MAX_MODELS = 64
MAX_ITEMS = 500
MAX_NEAR_PAIRS = 200
MAX_MATRIX = 100
MAX_EXACT_LIMIT = 1_000_000
GRANULARITIES = ("task", "task-mode")

Cost = tuple[int, int, float]
Tally = tuple[int, int]
Run = tuple[str, bool]
Execute = Callable[[str, Mapping[str, Any]], Iterable[Sequence[Any]]]

_RUNS_SQL = """
    SELECT run_key, COALESCE(task,'unknown'), COALESCE(mode,'unknown'), reward=1,
           COALESCE(tokens_in,0)+COALESCE(tokens_out,0), COALESCE(wall_seconds,0.0) FROM runs
    WHERE reward IS NOT NULL AND (:mode IS NULL OR COALESCE(mode,'unknown')=:mode) ORDER BY run_key LIMIT :limit
"""
_RUN_MODELS_SQL = """
    SELECT DISTINCT runs.run_key, COALESCE(seats.model,'unknown') FROM runs JOIN seats USING(run_key)
    WHERE runs.reward IS NOT NULL AND (:mode IS NULL OR COALESCE(runs.mode,'unknown')=:mode) ORDER BY 1, 2 LIMIT :limit
"""


@dataclass(frozen=True)
class Options:
    by: str = "task"
    mode: str | None = None
    pass_threshold: float = 0.5
    min_agreement: float = 0.9
    exact_limit: int = 10_000
    matrix_limit: int = 40
    usd_per_mtok: float | None = None


@dataclass(frozen=True)
class Cluster:
    mask: int
    items: tuple[str, ...]
    kind: str


def _is_real(value: object, low: float, high: float) -> bool:
    return isinstance(value, float) and math.isfinite(value) and low <= value <= high


def _validate(options: Options) -> None:
    if options.by not in GRANULARITIES:
        raise ValueError(f"by must be one of {', '.join(GRANULARITIES)}")
    if options.mode is not None and (not isinstance(options.mode, str) or not options.mode.strip()):
        raise ValueError("mode filter must be a non-empty string")
    if not _is_real(options.pass_threshold, 0.0, 1.0) or options.pass_threshold == 0.0:
        raise ValueError("pass threshold must be a finite number in (0, 1]")
    if not _is_real(options.min_agreement, 0.0, 1.0):
        raise ValueError("min agreement must be a finite number in [0, 1]")
    if type(options.exact_limit) is not int or not 1 <= options.exact_limit <= MAX_EXACT_LIMIT:
        raise ValueError(f"exact limit must be an integer between 1 and {MAX_EXACT_LIMIT}")
    if type(options.matrix_limit) is not int or not 0 <= options.matrix_limit <= MAX_MATRIX:
        raise ValueError(f"matrix limit must be an integer between 0 and {MAX_MATRIX}")
    if options.usd_per_mtok is not None and not _is_real(options.usd_per_mtok, 0.0, math.inf):
        raise ValueError("usd per million tokens must be a finite non-negative number")


def _load_runs(execute: Execute, options: Options) -> tuple[dict[str, Run], dict[str, Cost]]:
    runs: dict[str, Run] = {}
    costs: dict[str, Cost] = {}
    for index, row in enumerate(execute(_RUNS_SQL, {"mode": options.mode, "limit": MAX_RUNS + 1})):
        if index >= MAX_RUNS:
            raise ValueError(f"task redundancy exceeds {MAX_RUNS} runs; restrict --mode")
        key, task, mode, passed, tokens, wall = row
        assert isinstance(key, str) and isinstance(task, str) and isinstance(mode, str) and key not in runs and passed in (0, 1)
        if type(tokens) is not int or tokens < 0:
            raise ValueError(f"run {key} has invalid token counts")
        if type(wall) not in (int, float) or not math.isfinite(wall) or wall < 0:
            raise ValueError(f"run {key} has invalid wall_seconds")
        item = f"{task}/{mode}" if options.by == "task-mode" else task
        runs[key] = (item, bool(passed))
        count, total_tokens, total_wall = costs.get(item, (0, 0, 0.0))
        costs[item] = (count + 1, total_tokens + tokens, total_wall + float(wall))
    if len(costs) > MAX_ITEMS:
        raise ValueError(f"task redundancy exceeds {MAX_ITEMS} items; restrict --mode")
    assert sum(cost[0] for cost in costs.values()) == len(runs)
    return runs, costs


def _load_cells(execute: Execute, options: Options, runs: Mapping[str, Run]) -> tuple[dict[str, dict[str, Tally]], list[str]]:
    cells: dict[str, dict[str, Tally]] = {}
    models: set[str] = set()
    for index, row in enumerate(execute(_RUN_MODELS_SQL, {"mode": options.mode, "limit": MAX_RUN_MODELS + 1})):
        if index >= MAX_RUN_MODELS:
            raise ValueError(f"task redundancy exceeds {MAX_RUN_MODELS} run-model pairs; restrict --mode")
        key, model = row
        assert key in runs and isinstance(model, str)
        item, passed = runs[key]
        total, passes = cells.setdefault(item, {}).get(model, (0, 0))
        cells[item][model] = (total + 1, passes + int(passed))
        models.add(model)
    if len(models) > MAX_MODELS:
        raise ValueError(f"task redundancy exceeds {MAX_MODELS} models")
    return cells, sorted(models)


def _masks(cells: Mapping[str, Mapping[str, Tally]], models: Sequence[str], items: Sequence[str], threshold: float) -> tuple[dict[str, int], list[str]]:
    if len(models) < 2:
        return {}, list(items)
    masks: dict[str, int] = {}
    incomplete: list[str] = []
    for item in items:
        row = cells.get(item, {})
        if len(row) != len(models):
            incomplete.append(item)
            continue
        mask = 0
        for bit, model in enumerate(models):
            total, passes = row[model]
            assert 0 <= passes <= total and total > 0
            mask |= int(passes / total >= threshold) << bit
        masks[item] = mask
    assert len(masks) + len(incomplete) == len(items)
    return masks, incomplete


def _clusters(masks: Mapping[str, int], width: int) -> list[Cluster]:
    full = (1 << width) - 1
    groups: dict[int, list[str]] = {}
    for item, mask in masks.items():
        assert 0 <= mask <= full
        groups.setdefault(mask, []).append(item)
    kinds = {full: "all_pass", 0: "all_fail"}
    clusters = [Cluster(mask, tuple(sorted(members)), kinds.get(mask, "mixed")) for mask, members in groups.items()]
    clusters.sort(key=lambda cluster: (-len(cluster.items), cluster.items[0]))
    return clusters


def _scores(masks: Sequence[int], counts: Sequence[int], width: int) -> list[int]:
    scores = [0] * width
    for mask, count in zip(masks, counts, strict=True):
        for bit in range(width):
            scores[bit] += count * (mask >> bit & 1)
    return scores


def _order(scores: Sequence[int]) -> list[int]:
    return sorted(range(len(scores)), key=lambda bit: (-scores[bit], bit))


def _preserves(order: Sequence[int], base: Sequence[int], scores: Sequence[int]) -> bool:
    for left, right in itertools.pairwise(order):
        assert base[left] >= base[right]
        if (base[left] > base[right]) != (scores[left] > scores[right]) or scores[left] < scores[right]:
            return False
    return True


def _check_plan(clusters: Sequence[Cluster], kept: Sequence[int], width: int) -> bool:
    masks = [cluster.mask for cluster in clusters]
    full = _scores(masks, [len(cluster.items) for cluster in clusters], width)
    bounded = all(0 <= count <= len(cluster.items) for cluster, count in zip(clusters, kept, strict=True))
    return bounded and _preserves(_order(full), full, _scores(masks, kept, width))


def _exact(masks: Sequence[int], sizes: Sequence[int], width: int) -> list[int]:
    base = _scores(masks, sizes, width)
    order = _order(base)
    best, best_total = list(sizes), sum(sizes)
    for combo in itertools.product(*(range(size + 1) for size in sizes)):
        total = sum(combo)
        if total < best_total and _preserves(order, base, _scores(masks, combo, width)):
            best, best_total = list(combo), total
    return best


def _greedy(masks: Sequence[int], sizes: Sequence[int], width: int) -> list[int]:
    base = _scores(masks, sizes, width)
    order = _order(base)
    vectors = [[mask >> bit & 1 for bit in range(width)] for mask in masks]
    kept, scores = list(sizes), list(base)
    for _ in range(sum(sizes)):
        candidates = sorted((index for index in range(len(kept)) if kept[index]), key=lambda index: (-kept[index], index))
        trials = ([score - value for score, value in zip(scores, vectors[index], strict=True)] for index in candidates)
        step = next((pair for pair in zip(candidates, trials, strict=True) if _preserves(order, base, pair[1])), None)
        if step is None:
            break
        kept[step[0]] -= 1
        scores = step[1]
    return kept


def _select(clusters: Sequence[Cluster], width: int, limit: int) -> tuple[list[int], str]:
    mixed = [index for index, cluster in enumerate(clusters) if cluster.kind == "mixed"]
    masks = [clusters[index].mask for index in mixed]
    sizes = [len(clusters[index].items) for index in mixed]
    exact = math.prod(size + 1 for size in sizes) <= limit
    chosen = _exact(masks, sizes, width) if exact else _greedy(masks, sizes, width)
    kept = [0] * len(clusters)
    for index, count in zip(mixed, chosen, strict=True):
        kept[index] = count
    assert _check_plan(clusters, kept, width)
    return kept, "exact" if exact else "greedy"


def _agreement(left: int, right: int, width: int) -> float:
    assert width > 0
    return (width - (left ^ right).bit_count()) / width


def _near_pairs(masks: Mapping[str, int], width: int, threshold: float) -> tuple[int, list[dict[str, Any]]]:
    names = sorted(masks)
    pairs: list[tuple[float, str, str]] = []
    for position, left in enumerate(names):
        for right in names[position + 1:]:
            value = _agreement(masks[left], masks[right], width)
            if masks[left] != masks[right] and value >= threshold:
                pairs.append((-value, left, right))
    pairs.sort()
    rows = [{"left": left, "right": right, "agreement": round(-value, 6)} for value, left, right in pairs[:MAX_NEAR_PAIRS]]
    return len(pairs), rows


def _ranking(models: Sequence[str], clusters: Sequence[Cluster], kept: Sequence[int], width: int) -> list[Any]:
    masks = [cluster.mask for cluster in clusters]
    full = _scores(masks, [len(cluster.items) for cluster in clusters], width)
    subset = _scores(masks, kept, width)
    order = _order(full)
    rows: list[dict[str, Any]] = []
    rank = 0
    for position, bit in enumerate(order):
        if position == 0 or full[bit] != full[order[position - 1]]:
            rank = position + 1
        rows.append({"model": models[bit], "rank": rank, "passed_items": full[bit], "subset_passed_items": subset[bit]})
    return rows


def _savings(costs: Mapping[str, Cost], dropped: Sequence[str], price: float | None) -> dict[str, Any]:
    runs_total = sum(cost[0] for cost in costs.values())
    runs_saved = sum(costs[item][0] for item in dropped)
    tokens_saved = sum(costs[item][1] for item in dropped)
    assert 0 <= runs_saved <= runs_total
    return {
        "runs_total": runs_total, "runs_saved": runs_saved, "run_fraction_saved": round(runs_saved / runs_total, 6) if runs_total else 0.0,
        "tokens_total": sum(cost[1] for cost in costs.values()), "tokens_saved": tokens_saved,
        "wall_seconds_total": round(math.fsum(cost[2] for cost in costs.values()), 6),
        "wall_seconds_saved": round(math.fsum(costs[item][2] for item in dropped), 6),
        "usd_saved": None if price is None else round(tokens_saved * price / 1_000_000, 6),
    }


def _cluster_rows(clusters: Sequence[Cluster], kept: Sequence[int], width: int, costs: Mapping[str, Cost]) -> list[Any]:
    rows = []
    for number, (cluster, count) in enumerate(zip(clusters, kept, strict=True), start=1):
        assert 0 <= count <= len(cluster.items)
        chosen = sorted(cluster.items, key=lambda item: (*costs[item], item))[:count]
        pattern = "".join(str(cluster.mask >> bit & 1) for bit in range(width))
        rows.append({"cluster": f"c{number}", "kind": cluster.kind, "pattern": pattern, "size": len(cluster.items),
                     "kept": count, "items": list(cluster.items), "kept_items": sorted(chosen)})
    return rows


def _analyze(costs: Mapping[str, Cost], cells: Mapping[str, Mapping[str, Tally]], models: Sequence[str], options: Options) -> dict[str, Any]:
    masks, incomplete = _masks(cells, models, sorted(costs), options.pass_threshold)
    width = len(models) if masks else 0
    clusters = _clusters(masks, width)
    kept, method = _select(clusters, width, options.exact_limit)
    rows = _cluster_rows(clusters, kept, width, costs)
    picked = {item for row in rows for item in row["kept_items"]}
    dropped = sorted(set(masks) - picked)
    near_count, near = _near_pairs(masks, width, options.min_agreement)
    names = sorted(masks)
    matrix = {"items": names, "rows": [[round(_agreement(masks[a], masks[b], width), 6) for b in names] for a in names]} if len(names) <= options.matrix_limit else None
    return {
        "schema": SCHEMA, "by": options.by, "mode_filter": options.mode,
        "pass_threshold": options.pass_threshold, "min_agreement": options.min_agreement,
        "exact_limit": options.exact_limit, "matrix_limit": options.matrix_limit,
        "usd_per_mtok": options.usd_per_mtok, "model_count": len(models), "pattern_models": list(models)[:width],
        "item_count": len(costs), "complete_item_count": len(masks), "incomplete_items": incomplete,
        "cluster_count": len(clusters), "redundant_cluster_count": sum(row["kept"] < row["size"] for row in rows),
        "models": _ranking(models, clusters, kept, width), "clusters": rows,
        "near_pair_count": near_count, "near_pairs": near, "matrix": matrix, "matrix_omitted": matrix is None,
        "method": method, "subset_items": sorted(picked | set(incomplete)), "dropped_items": dropped,
        "ranking_preserved": _check_plan(clusters, kept, width), "savings": _savings(costs, dropped, options.usd_per_mtok),
        "measurable": bool(masks), "ok": bool(masks) and not dropped,
    }


def _collect(execute: Execute, options: Options) -> dict[str, Any]:
    _validate(options)
    runs, costs = _load_runs(execute, options)
    cells, models = _load_cells(execute, options, runs) if runs else ({}, [])
    report = _analyze(costs, cells, models, options)
    report["run_count"] = len(runs)
    assert len(report["subset_items"]) + len(report["dropped_items"]) == len(costs)
    return report


def analyze_redundancy(db_path: Path, options: Options) -> dict[str, Any]:
    assert isinstance(db_path, Path) and isinstance(options, Options)
    _validate(options)
    with closing(store._readonly(db_path)) as conn:
        conn.execute("BEGIN")
        return _collect(conn.execute, options)


def format_text(report: Mapping[str, Any]) -> str:
    savings = report["savings"]
    usd = "-" if savings["usd_saved"] is None else f"{savings['usd_saved']:.6f}"
    lines = [
        f"schema={report['schema']} by={report['by']} mode={report['mode_filter'] or 'all'} runs={report['run_count']} "
        f"models={report['model_count']} items={report['item_count']} complete={report['complete_item_count']} "
        f"clusters={report['cluster_count']} near_pairs={report['near_pair_count']} method={report['method']} "
        f"subset={len(report['subset_items'])} dropped={len(report['dropped_items'])} runs_saved={savings['runs_saved']}/"
        f"{savings['runs_total']} tokens_saved={savings['tokens_saved']} wall_seconds_saved={savings['wall_seconds_saved']} "
        f"usd_saved={usd} ok={str(report['ok']).lower()}"
    ]
    lines.extend(f"model={row['model']} rank={row['rank']} passed={row['passed_items']} subset_passed={row['subset_passed_items']}" for row in report["models"])
    lines.extend(f"cluster={row['cluster']} kind={row['kind']} size={row['size']} kept={row['kept']} pattern={row['pattern']} items={','.join(row['items'])}" for row in report["clusters"])
    lines.extend(f"pair={row['left']},{row['right']} agreement={row['agreement']:.4f}" for row in report["near_pairs"])
    lines.extend((f"subset={','.join(report['subset_items']) or '-'}", f"dropped={','.join(report['dropped_items']) or '-'}"))
    return "\n".join(lines)


def _finite(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a finite number") from exc
    if not math.isfinite(value):
        raise argparse.ArgumentTypeError("must be a finite number")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites.task_redundancy", description="Cluster tasks that every model passes or fails together and print the smallest task subset that preserves the model ranking, with the runs and cost it saves.")
    parser.add_argument("--db", required=True, type=Path, help="repo_suites store database")
    parser.add_argument("--by", choices=GRANULARITIES, default=Options.by)
    parser.add_argument("--mode", help="only count runs in this mode")
    parser.add_argument("--pass-threshold", type=_finite, default=Options.pass_threshold, help="per-model pass rate that counts as a pass")
    parser.add_argument("--min-agreement", type=_finite, default=Options.min_agreement, help="list distinct task pairs at or above this agreement")
    parser.add_argument("--exact-limit", type=int, default=Options.exact_limit, help="largest exact search space before greedy fallback")
    parser.add_argument("--matrix-limit", type=int, default=Options.matrix_limit, help="emit the agreement matrix up to this many tasks")
    parser.add_argument("--usd-per-mtok", type=_finite, help="price per million tokens for the saved cost")
    parser.add_argument("--strict", action="store_true", help="exit 1 when a task is redundant or nothing is measured")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    options = Options(by=args.by, mode=args.mode, pass_threshold=args.pass_threshold, min_agreement=args.min_agreement, exact_limit=args.exact_limit, matrix_limit=args.matrix_limit, usd_per_mtok=args.usd_per_mtok)
    try:
        report = analyze_redundancy(args.db, options)
        text = canon(report) if args.json else format_text(report)
        if args.out is not None:
            if args.out.resolve() == args.db.resolve() or (args.out.exists() and args.out.samefile(args.db)):
                raise ValueError("--out must not overwrite the database")
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    if args.out is None:
        print(text)
    return int(args.strict and not report["ok"])


Case = tuple[str, str, float | None, str]
_PATTERNS = (("x1", "AB"), ("x2", "AB"), ("y1", "A"), ("y2", "A"), ("z1", "ABC"), ("w1", "BCD"), ("e1", "ABCD"), ("e2", "ABCD"), ("h1", ""))
_EXTRAS: tuple[Case, ...] = (("x1", "team", 1.0, "A"), ("x1", "team", 0.0, "A"), ("partial", "team", 1.0, "A"),
                             ("partial", "team", 0.0, "B"), ("y1", "solo", 0.0, "B"), ("h1", "team", 0.0, ""), ("x2", "team", None, "B"))
_INSERT_RUN = "INSERT INTO runs(run_key,task,mode,reward,tokens_in,tokens_out,wall_seconds) VALUES (?,?,?,?,?,?,?)"


def _seed_db(db: Path, seed: int) -> None:
    cases: list[Case] = [(task, "team", float(model in winners), model) for task, winners in _PATTERNS for model in "ABCD"]
    cases.extend(_EXTRAS)
    assert len(cases) == 43
    rows = [(f"run-{index:03d}", task, mode, reward, 100, 20, 2.5) for index, (task, mode, reward, _) in enumerate(cases)]
    seats = [(f"run-{index:03d}", "0", case[3]) for index, case in enumerate(cases) if case[3]]
    rng = random.Random(seed)
    rng.shuffle(rows)
    rng.shuffle(seats)
    db.unlink(missing_ok=True)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("PRAGMA synchronous=OFF")
        store._init_db(conn)
        conn.executemany(_INSERT_RUN, rows)
        conn.executemany("INSERT INTO seats(run_key,seat,model) VALUES (?,?,?)", seats)


def _dst_report(report: Mapping[str, Any]) -> None:
    assert report["run_count"] == 42 and report["model_count"] == 4 and report["item_count"] == 10
    assert report["complete_item_count"] == 9 and report["incomplete_items"] == ["partial"] and report["measurable"]
    assert report["method"] == "exact" and report["cluster_count"] == 6 and report["redundant_cluster_count"] == 5
    assert report["subset_items"] == ["partial", "x2", "y2", "z1"] and report["ranking_preserved"] and not report["ok"]
    assert report["dropped_items"] == ["e1", "e2", "h1", "w1", "x1", "y1"] and report["near_pair_count"] == 0
    assert [(row["model"], row["rank"], row["passed_items"], row["subset_passed_items"]) for row in report["models"]] == [("A", 1, 7, 3), ("B", 2, 6, 2), ("C", 3, 4, 1), ("D", 4, 3, 0)]
    assert [(row["kind"], row["pattern"], row["size"], row["kept"]) for row in report["clusters"]] == [
        ("all_pass", "1111", 2, 0), ("mixed", "1100", 2, 1), ("mixed", "1000", 2, 1), ("all_fail", "0000", 1, 0), ("mixed", "0111", 1, 0), ("mixed", "1110", 1, 1)]
    assert report["savings"] == {"runs_total": 42, "runs_saved": 28, "run_fraction_saved": round(28 / 42, 6), "tokens_total": 5040,
                                 "tokens_saved": 3360, "wall_seconds_total": 105.0, "wall_seconds_saved": 70.0, "usd_saved": None}
    rows = report["matrix"]["rows"]
    assert report["matrix"]["items"] == sorted(report["subset_items"][1:] + report["dropped_items"])
    assert all(rows[i][j] == rows[j][i] for i in range(9) for j in range(9)) and all(rows[i][i] == 1.0 for i in range(9))
    assert rows[4][5] == 1.0 and rows[5][6] == 0.75 and rows[2][0] == 0.0


def _brute(masks: Sequence[int], width: int) -> int:
    base = _scores(masks, [1] * len(masks), width)
    order = _order(base)
    for size in range(len(masks) + 1):
        for combo in itertools.combinations(masks, size):
            if _preserves(order, base, _scores(combo, [1] * size, width)):
                return size
    raise AssertionError("the full task set must preserve the ranking")


def _dst_random(seed: int) -> None:
    rng = random.Random(seed)
    for _ in range(40):
        width = rng.randint(2, 4)
        masks = {f"t{index}": rng.randrange(1 << width) for index in range(rng.randint(1, 7))}
        clusters = _clusters(masks, width)
        exact, method = _select(clusters, width, MAX_EXACT_LIMIT)
        greedy, fallback = _select(clusters, width, 1)
        assert method == "exact" and _check_plan(clusters, exact, width) and _check_plan(clusters, greedy, width)
        assert sum(exact) == _brute(list(masks.values()), width) <= sum(greedy)
        assert fallback == ("exact" if all(cluster.kind != "mixed" for cluster in clusters) else "greedy")


def _dst_variants(db: Path) -> None:
    greedy = analyze_redundancy(db, Options(exact_limit=1))
    assert greedy["method"] == "greedy" and greedy["subset_items"] == ["partial", "x2", "y2", "z1"]
    near = analyze_redundancy(db, Options(min_agreement=0.75, matrix_limit=8, usd_per_mtok=2.0))
    assert near["near_pair_count"] == 12 and near["near_pairs"][0] == {"left": "e1", "right": "w1", "agreement": 0.75}
    assert near["matrix"] is None and near["matrix_omitted"] and near["savings"]["usd_saved"] == 0.00672
    modes = analyze_redundancy(db, Options(by="task-mode"))
    assert modes["incomplete_items"] == ["partial/team", "y1/solo"] and modes["item_count"] == 11
    assert modes["subset_items"] == ["partial/team", "x2/team", "y1/solo", "y1/team", "z1/team"]
    assert ["x1"] in [row["items"] for row in analyze_redundancy(db, Options(pass_threshold=0.9))["clusters"]]
    solo = analyze_redundancy(db, Options(mode="solo"))
    assert solo["run_count"] == 1 and solo["incomplete_items"] == ["y1"] and not solo["measurable"]
    assert solo["models"] == [] and solo["dropped_items"] == [] and not solo["ok"]
    absent = analyze_redundancy(db, Options(mode="' OR 1=1"))
    assert absent["run_count"] == absent["item_count"] == 0 and not absent["ok"]


def _raised(error: type[BaseException], call: Callable[[], object]) -> BaseException:
    try:
        call()
    except error as exc:
        return exc
    raise AssertionError("fault was not raised")


def _fail_after(rows: Iterable[Sequence[Any]], limit: int) -> Iterator[Sequence[Any]]:
    for index, row in enumerate(rows):
        if index >= limit:
            break
        yield row
    raise sqlite3.OperationalError("injected disk I/O error")


def _faulty(conn: sqlite3.Connection, fail_query: int, fail_row: int) -> Execute:
    calls = itertools.count(1)

    def execute(sql: str, params: Mapping[str, Any]) -> Iterable[Sequence[Any]]:
        rows = conn.execute(sql, params)
        return _fail_after(rows, fail_row) if next(calls) == fail_query else rows

    return execute


def _dst_source_faults(db: Path, seed: int) -> None:
    rng = random.Random(seed)
    with closing(store._readonly(db)) as conn:
        baseline = canon(_collect(conn.execute, Options()))
        for _ in range(8):
            call = partial(_collect, _faulty(conn, rng.choice((1, 2)), rng.randrange(0, 45)), Options())
            assert "injected" in str(_raised(sqlite3.OperationalError, call))
        assert canon(_collect(conn.execute, Options())) == baseline
    limits = (("MAX_RUNS", 10, "exceeds 10 runs"), ("MAX_RUN_MODELS", 10, "run-model pairs"),
              ("MAX_MODELS", 3, "exceeds 3 models"), ("MAX_ITEMS", 5, "exceeds 5 items"))
    for name, value, message in limits:
        with patch.dict(globals(), {name: value}):
            assert message in str(_raised(ValueError, partial(analyze_redundancy, db, Options())))


def _dst_store_faults(root: Path, db: Path) -> None:
    _raised(sqlite3.Error, partial(analyze_redundancy, root / "missing.db", Options()))
    (root / "garbage.db").write_bytes(b"not a sqlite database" * 64)
    _raised(sqlite3.DatabaseError, partial(analyze_redundancy, root / "garbage.db", Options()))
    for column, value, message in (("tokens_in", -50, "invalid token counts"), ("wall_seconds", "x", "wall_seconds")):
        bad = root / f"bad-{column}.db"
        _seed_db(bad, 1)
        with closing(sqlite3.connect(bad)) as conn, conn:
            conn.execute(f"UPDATE runs SET {column}=? WHERE run_key='run-007'", (value,))
        assert message in str(_raised(ValueError, partial(analyze_redundancy, bad, Options())))
    empty = root / "empty.db"
    with closing(sqlite3.connect(empty)) as conn, conn:
        store._init_db(conn)
    report = analyze_redundancy(empty, Options())
    assert report["item_count"] == report["run_count"] == report["model_count"] == 0 and not report["measurable"]
    invalid = (Options(by="suite"), Options(mode=" "), Options(pass_threshold=0.0), Options(pass_threshold=1.5),
               Options(min_agreement=math.nan), Options(min_agreement=-0.1), Options(exact_limit=0),
               Options(matrix_limit=MAX_MATRIX + 1), Options(usd_per_mtok=-1.0), Options(usd_per_mtok=math.inf),
               replace(Options(), exact_limit=True), replace(Options(), pass_threshold=1))
    for options in invalid:
        _raised(ValueError, partial(analyze_redundancy, db, options))
    assert not (root / "missing.db").exists()


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_cli(root: Path, db: Path) -> None:
    prefix = ["--db", str(db)]
    invalid = ([], ["--db", str(root / "missing.db")], [*prefix, "--pass-threshold", "0"], [*prefix, "--pass-threshold", "nan"],
               [*prefix, "--min-agreement", "2"], [*prefix, "--exact-limit", "0"], [*prefix, "--exact-limit", "1.5"],
               [*prefix, "--matrix-limit", "-1"], [*prefix, "--usd-per-mtok", "-1"], [*prefix, "--by", "suite"],
               [*prefix, "--mode", ""], [*prefix, "--out", str(db)])
    original = db.read_bytes()
    for argv in invalid:
        code, output, errors = _capture(argv)
        assert code == 2 and output == "" and "error:" in errors, argv
    assert db.read_bytes() == original and not (root / "missing.db").exists()
    code, output, errors = _capture(["--help"])
    assert code == 0 and errors == "" and all(flag in output for flag in ("--json", "--strict", "--out", "--exact-limit", "--usd-per-mtok"))
    report = analyze_redundancy(db, Options())
    code, output, errors = _capture(prefix)
    assert code == 0 and errors == "" and output == format_text(report) + "\n"
    assert "runs_saved=28/42 tokens_saved=3360" in output and "subset=partial,x2,y2,z1\n" in output
    code, output, _ = _capture([*prefix, "--json"])
    assert code == 0 and output == canon(report) + "\n"
    code, output, _ = _capture([*prefix, "--json", "--strict"])
    assert code == 1 and output == canon(report) + "\n"
    target = root / "nested" / "redundancy.json"
    code, output, errors = _capture([*prefix, "--json", "--out", str(target), "--min-agreement", "0.75", "--usd-per-mtok", "2"])
    assert code == 0 and output == "" and errors == ""
    expected = analyze_redundancy(db, Options(min_agreement=0.75, usd_per_mtok=2.0))
    assert target.read_text(encoding="utf-8") == canon(expected) + "\n"
    text = root / "greedy.txt"
    code, _, _ = _capture([*prefix, "--strict", "--exact-limit", "1", "--matrix-limit", "0", "--out", str(text)])
    assert code == 1 and "method=greedy" in text.read_text(encoding="utf-8")


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    digests: set[str] = set()
    db = root / "redundancy-seed.db"
    for seed in range(20261207, 20261210):
        db = root / f"redundancy-{seed}.db"
        _seed_db(db, seed)
        report = analyze_redundancy(db, Options())
        _dst_report(report)
        digests.add(canon(report))
        _dst_source_faults(db, seed)
        _dst_random(seed)
    assert len(digests) == 1
    _dst_variants(db)
    _dst_store_faults(root, db)
    _dst_cli(root, db)


if __name__ == "__main__":
    raise SystemExit(main())
