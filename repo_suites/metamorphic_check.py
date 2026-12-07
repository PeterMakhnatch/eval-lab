from __future__ import annotations

import argparse
import json
import math
import random
import sqlite3
import tempfile
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from functools import partial
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

from . import (
    audit_digest,
    budget,
    compare,
    compare_models,
    control_room,
    coord_graph,
    cost_forecast,
    coverage_matrix,
    diff_runs,
    doctor,
    drift,
    dup_runs,
    economics,
    failure_taxonomy,
    flaky,
    health,
    loop_detect,
    matrix,
    model_cards,
    outliers,
    pass_at_k,
    redundant_work,
    regressions,
    run_timeline,
    saturation,
    search,
    seat_stats,
    significance,
    sla_report,
    store,
    task_difficulty,
    timeout_advisor,
    trace_diff,
    triage,
)
from .rt_common import canon

SCHEMA = 1
MAX_SEED = 2**32 - 1
MAX_ROWS = 200_000
MAX_DB_BYTES = 256 * 1024 * 1024
MAX_OUTPUT_BYTES = 32 * 1024 * 1024
MAX_OUTPUT_NODES = 2_000_000
TABLES = ("meta", "runs", "prefixes", "seats", "records", "events", "audits", "records_fts")
GLOBAL_TABLES = ("meta", "prefixes")
RELATIONS = ("record_order", "run_id_relabel", "split_merge")
Row = tuple[Any, ...]
Snapshot = dict[str, list[Row]]
Analyzer = Callable[[Path], Any]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.metamorphic_check",
        description="Check store analyzers against three equivalent warehouse copies.",
    )
    parser.add_argument("--db", type=Path, help="source store (default: a deterministic example store)")
    parser.add_argument("--seed", type=int, default=0, help="seed for transformations")
    parser.add_argument("--query", default="completed", help="search query used for the search analyzer")
    parser.add_argument("--analyzer", action="append", help="check only this named analyzer (repeatable)")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--strict", action="store_true", help="exit 1 on a violation or analyzer error")
    parser.add_argument("--out", type=Path, help="write report instead of stdout")
    return parser


def _read_store(path: Path) -> Snapshot:
    assert isinstance(path, Path)
    with closing(store._readonly(path)) as conn:
        conn.execute("BEGIN")
        pages, = conn.execute("PRAGMA page_count").fetchone()
        size, = conn.execute("PRAGMA page_size").fetchone()
        if pages * size > MAX_DB_BYTES:
            raise ValueError(f"store exceeds {MAX_DB_BYTES} bytes")
        result: Snapshot = {}
        remaining = MAX_ROWS
        for table in TABLES:
            rows = conn.execute(f"SELECT * FROM {table} ORDER BY rowid LIMIT ?", (remaining + 1,)).fetchall()
            if len(rows) > remaining:
                raise ValueError(f"store exceeds {MAX_ROWS} logical rows")
            result[table] = rows
            remaining -= len(rows)
        if ("schema_version", str(store.SCHEMA_VERSION)) not in result["meta"]:
            raise ValueError("unsupported store schema version")
        mismatch = conn.execute(
            "SELECT 1 FROM records_fts f LEFT JOIN records r ON f.rowid=r.rowid "
            "WHERE r.run_key IS NULL OR f.run_key IS NOT r.run_key OR f.at IS NOT r.at LIMIT 1"
        ).fetchone()
        if mismatch is not None:
            raise ValueError("store contains an inconsistent FTS record link")
    return result


def _write_store(path: Path, rows: Snapshot) -> None:
    assert not path.exists() and tuple(rows) == TABLES
    with closing(sqlite3.connect(path)) as conn, conn:
        store._init_db(conn)
        conn.execute("DELETE FROM meta")
        for table in TABLES:
            values = rows[table]
            if not values or table == "records_fts":
                continue
            placeholders = ",".join("?" for _ in values[0])
            conn.executemany(f"INSERT INTO {table} VALUES ({placeholders})", values)
        record_ids = {(key, at): rowid for key, at, rowid in conn.execute("SELECT run_key,at,rowid FROM records")}
        conn.executemany(
            "INSERT INTO records_fts(rowid,run_key,label,at,kind,seat,content) VALUES (?,?,?,?,?,?,?)",
            ((record_ids[(row[0], row[2])], *row) for row in rows["records_fts"]),
        )


def _permuted(rows: Snapshot, rng: random.Random) -> Snapshot:
    result: Snapshot = {}
    for table in TABLES:
        items = list(rows[table])
        rng.shuffle(items)
        if len(items) > 1 and items == rows[table]:
            items.append(items.pop(0))
        result[table] = items
        assert Counter(items) == Counter(rows[table])
    return result


def _identity_map(rows: Snapshot, seed: int) -> dict[str, str]:
    ids = {value for row in rows["runs"] for value in (row[0], row[2]) if value is not None}
    ids.update(row[0] for table in TABLES if table not in (*GLOBAL_TABLES, "runs") for row in rows[table])
    if not all(isinstance(value, str) and value for value in ids):
        raise ValueError("run identities must be non-empty strings")
    prefix = f"metamorphic-{seed:08x}-"
    labels = {row[1] for row in rows["runs"]}
    if any(value.startswith(prefix) for value in ids | {label for label in labels if isinstance(label, str)}):
        raise ValueError("relabel namespace already in use; choose another seed")
    assert len(ids) <= MAX_ROWS * 2
    return {value: f"{prefix}{index:06d}" for index, value in enumerate(sorted(ids))}


def _relabel(rows: Snapshot, ids: Mapping[str, str]) -> Snapshot:
    result: Snapshot = {}
    for table in TABLES:
        if table in GLOBAL_TABLES:
            result[table] = list(rows[table])
        elif table == "runs":
            result[table] = [(ids[row[0]], row[1], ids.get(row[2], row[2]), *row[3:]) for row in rows[table]]
        else:
            result[table] = [(ids[row[0]], *row[1:]) for row in rows[table]]
    assert len(set(ids.values())) == len(ids)
    return result


def _split_merge(rows: Snapshot, root: Path, rng: random.Random) -> Snapshot:
    keys = sorted({row[0] for table in TABLES if table not in GLOBAL_TABLES for row in rows[table]})
    rng.shuffle(keys)
    left = set(keys[::2])
    shards = []
    for index in range(2):
        shard = {
            table: list(rows[table]) if table in GLOBAL_TABLES else
            [row for row in rows[table] if (row[0] in left) == (index == 0)]
            for table in TABLES
        }
        path = root / f"shard-{index}.db"
        _write_store(path, shard)
        shards.append(_read_store(path))
    if len(rows["runs"]) > 1 and shards[0]["runs"] + shards[1]["runs"] == rows["runs"]:
        shards.reverse()
    result = {}
    for table in TABLES:
        if table in GLOBAL_TABLES:
            assert shards[0][table] == shards[1][table]
            result[table] = shards[0][table]
        else:
            result[table] = shards[0][table] + shards[1][table]
        assert Counter(result[table]) == Counter(rows[table])
    return result


def _aggregate_analyzers(query: str) -> dict[str, Analyzer]:
    return {
        "store.stats": store.store_stats,
        "store.leaderboard": store.leaderboard,
        "store.reliability": store.reliability,
        "store.models": store.model_reliability,
        "store.cross-audit": store.cross_audit_summary,
        "audit-digest": audit_digest.build_audit_digest,
        "budget": budget.check_budget,
        "control-room": control_room.build_payload,
        "coord-graph": coord_graph.build_coord_graph,
        "cost-forecast": cost_forecast.compute_forecast,
        "coverage-matrix": coverage_matrix.build_coverage_matrix,
        "doctor": doctor.run_doctor,
        "drift": drift.detect_drift,
        "dup-runs": dup_runs.build_report,
        "econ": economics.compute_economics,
        "failure-taxonomy": failure_taxonomy.build_taxonomy,
        "flaky": flaky.analyze_flaky,
        "health": health.suite_health,
        "loop-detect": loop_detect.build_report,
        "matrix": matrix.build_matrix,
        "model-cards": model_cards.build_report,
        "outliers": outliers.detect_outliers,
        "pass-at-k": pass_at_k.build_report,
        "redundant-work": redundant_work.build_report,
        "saturation": saturation.analyze_saturation,
        "search": partial(search.search_records, query=query),
        "seat-stats": seat_stats.analyze_seats,
        "sla-report": sla_report.analyze_sla,
        "task-difficulty": partial(task_difficulty.analyze_difficulty, options=task_difficulty.Options()),
        "timeout-advisor": timeout_advisor.advise,
        "triage": triage.build_triage,
    }


def _analyzers(rows: Snapshot, query: str) -> tuple[dict[str, Analyzer], dict[str, str]]:
    analyzers = _aggregate_analyzers(query)
    skipped: dict[str, str] = {}
    modes = sorted({row[4] for row in rows["runs"] if row[4]})
    models = sorted({row[2] for row in rows["seats"] if row[2]})
    keys = sorted(row[0] for row in rows["runs"])
    labels = sorted({row[1] for row in rows["runs"] if row[1]})
    event_keys = sorted({row[0] for row in rows["events"]} & set(keys))
    if len(modes) >= 2:
        analyzers["compare"] = partial(compare.compare_modes, a=modes[0], b=modes[1])
        analyzers["regressions"] = partial(regressions.compare_cohorts, baseline_mode=modes[0], candidate_mode=modes[1])
        analyzers["significance"] = partial(significance.compare_significance, a=modes[0], b=modes[1])
    else:
        skipped.update(dict.fromkeys(("compare", "regressions", "significance"), "requires two modes"))
    if len(models) >= 2:
        analyzers["compare-models"] = partial(compare_models.compare_models, model_a=models[0], model_b=models[1])
    else:
        skipped["compare-models"] = "requires two models"
    if len(keys) >= 2:
        analyzers["diff-runs"] = partial(diff_runs.diff_runs, run_a=keys[0], run_b=keys[1])
    else:
        skipped["diff-runs"] = "requires two runs"
    if len(labels) >= 2:
        analyzers["store.diff"] = partial(store.diff_runs, label_a=labels[0], label_b=labels[1])
    else:
        skipped["store.diff"] = "requires two labels"
    if event_keys:
        analyzers["run-timeline"] = partial(run_timeline.build_store_timeline, run=event_keys[0])
    else:
        skipped["run-timeline"] = "requires stored events"
    if len(event_keys) >= 2:
        analyzers["trace-diff"] = lambda db: trace_diff.build_report(event_keys[0], event_keys[1], db=db)
    else:
        skipped["trace-diff"] = "requires two runs with stored events"
    if not keys:
        del analyzers["saturation"]
        skipped["saturation"] = "requires runs"
    return analyzers, skipped


def _normalize(value: Any, path: Path, inverse: Mapping[str, str]) -> Any:
    text = canon(value)
    if len(text) > MAX_OUTPUT_BYTES:
        raise ValueError("analyzer output exceeds size bound")
    root = [json.loads(text)]
    replacements = {**inverse, str(path): "<warehouse>"}
    pending: list[Any] = [root]
    remaining = MAX_OUTPUT_NODES
    for _ in range(MAX_OUTPUT_NODES):
        if not pending:
            return root[0]
        node = pending.pop()
        remaining -= len(node)
        if remaining < 0:
            raise ValueError("analyzer output exceeds node bound")
        if isinstance(node, dict):
            for key, item in list(node.items()):
                new_key = replacements.get(key, key)
                if new_key != key:
                    if new_key in node:
                        raise ValueError("identity normalization collision")
                    del node[key]
                node[new_key] = replacements.get(item, item) if isinstance(item, str) else item
                if isinstance(item, (list, dict)):
                    pending.append(item)
        else:
            assert isinstance(node, list)
            for index, item in enumerate(node):
                if isinstance(item, str):
                    node[index] = replacements.get(item, item)
                elif isinstance(item, (list, dict)):
                    pending.append(item)
    raise ValueError("analyzer output exceeds traversal bound")


def _equal(a: Any, b: Any) -> bool:
    pending = [(a, b)]
    for _ in range(MAX_OUTPUT_NODES):
        if not pending:
            return True
        left, right = pending.pop()
        if type(left) is not type(right):
            return False
        if isinstance(left, dict):
            if left.keys() != right.keys():
                return False
            pending.extend((value, right[key]) for key, value in left.items())
        elif isinstance(left, list):
            if len(left) != len(right):
                return False
            pending.extend(zip(left, right, strict=True))
        elif isinstance(left, float):
            if not math.isclose(left, right, rel_tol=1e-12, abs_tol=1e-12):
                return False
        elif left != right:
            return False
    raise ValueError("comparison exceeds traversal bound")


def _evaluate(name: str, analyzer: Analyzer, path: Path, inverse: Mapping[str, str]) -> tuple[Any, str | None]:
    try:
        value = _normalize(analyzer(path), path, inverse)
        if name == "search":
            if value["truncated"]:
                del value["hits"]
            else:
                value["hits"].sort(key=canon)
        if name == "store.cross-audit":
            value["disagreements"].sort(key=canon)
        if name == "control-room":
            value["cross_audit"]["disagreements"].sort(key=canon)
        return value, None
    except (AssertionError, ValueError, TypeError, KeyError, OSError, sqlite3.Error, OverflowError) as exc:
        return None, type(exc).__name__


def _order_exemptions(rows: Snapshot) -> dict[str, str]:
    result = {}
    times = [row[17] for row in rows["runs"]]
    if len(times) != len(set(times)):
        result["control-room"] = "recent runs have tied ingestion times and use rowid as a tie-break"
    measured = [row[17] or 0.0 for row in rows["runs"] if row[5] is not None]
    if len(measured) != len(set(measured)):
        result["drift"] = "measured runs have tied ingestion times and use rowid as a tie-break"
    pairs = [(row[1], row[17]) for row in rows["runs"]]
    if len(pairs) != len(set(pairs)):
        result["store.diff"] = "run labels have tied ingestion times and use rowid as a tie-break"
    return result


def _compare_analyzers(
    baseline: Path, variants: Mapping[str, tuple[Path, Snapshot, Mapping[str, str]]],
    rows: Snapshot, query: str, selected: Sequence[str],
) -> dict[str, Any]:
    analyzers, skipped = _analyzers(rows, query)
    unknown = set(selected) - analyzers.keys() - skipped.keys()
    if unknown:
        raise ValueError(f"unknown analyzer: {', '.join(sorted(unknown))}")
    names = sorted(set(selected) if selected else analyzers.keys() | skipped.keys())
    transformed = {relation: _analyzers(data, query)[0] for relation, (_, data, _) in variants.items()}
    exemptions = _order_exemptions(rows)
    results = []
    violations = []
    for name in names:
        if name in skipped:
            results.append({"analyzer": name, "status": "skipped", "reason": skipped[name], "checks": {}})
            continue
        reference, error = _evaluate(name, analyzers[name], baseline, {})
        checks = {}
        if error is not None:
            violations.append({"analyzer": name, "relation": "baseline", "reason": error})
        for relation, (path, _, inverse) in variants.items():
            if relation != "run_id_relabel" and name in exemptions:
                checks[relation] = "not_applicable"
                continue
            actual, failure = _evaluate(name, transformed[relation][name], path, inverse)
            if failure is not None:
                checks[relation] = "error"
                violations.append({"analyzer": name, "relation": relation, "reason": failure})
            elif error is not None:
                checks[relation] = "unmeasured"
            elif not _equal(reference, actual):
                checks[relation] = "changed"
                violations.append({"analyzer": name, "relation": relation, "reason": "output changed"})
            else:
                checks[relation] = "preserved"
        status = "ok" if error is None and all(value in ("preserved", "not_applicable") for value in checks.values()) else "failed"
        result = {"analyzer": name, "status": status, "checks": checks}
        if name in exemptions:
            result["reason"] = exemptions[name]
        results.append(result)
    return {"analyzers": results, "violations": violations, "violation_count": len(violations),
            "changed_analyzers": sorted({row["analyzer"] for row in violations if row["reason"] == "output changed"}),
            "ok": not violations and any(row["status"] == "ok" for row in results)}


def check_store(db: Path, seed: int = 0, query: str = "completed", selected: Sequence[str] = ()) -> dict[str, Any]:
    assert isinstance(db, Path)
    if type(seed) is not int or not 0 <= seed <= MAX_SEED:
        raise ValueError(f"seed must be between 0 and {MAX_SEED}")
    rows = _read_store(db)
    with tempfile.TemporaryDirectory(prefix="repo-suites-metamorphic-") as temporary:
        root = Path(temporary)
        baseline = root / "baseline.db"
        _write_store(baseline, rows)
        ids = _identity_map(rows, seed)
        inverse = {value: key for key, value in ids.items()}
        rng = random.Random(seed)
        datasets = (_permuted(rows, rng), _relabel(rows, ids), _split_merge(rows, root, rng))
        variants = {}
        for relation, data in zip(RELATIONS, datasets, strict=True):
            path = root / f"{relation}.db"
            _write_store(path, data)
            copied = _read_store(path)
            assert all(Counter(copied[table]) == Counter(data[table]) for table in TABLES)
            variants[relation] = (path, data, inverse if relation == "run_id_relabel" else {})
        report = _compare_analyzers(baseline, variants, rows, query, selected)
    return {"schema": SCHEMA, "seed": seed, "run_count": len(rows["runs"]),
            "record_count": len(rows["records"]), "relations": list(RELATIONS),
            "relabel_order": "preserves lexical identity tie-breaks",
            "search_comparison": "counts and complete hit sets; excludes rowid ranking and truncated hits",
            **report}


def _seed_store(path: Path) -> None:
    assert not path.exists()
    with closing(sqlite3.connect(path)) as conn, conn:
        store._init_db(conn)
        prefix = "shared completed "
        conn.execute("INSERT INTO prefixes VALUES (?,?,?)", ("shared", prefix, len(prefix)))
        for index in range(6):
            key, label = f"key-{index}", f"run-{index}"
            mode = "solo" if index % 2 == 0 else "team"
            reward = int(index % 3 != 0)
            suffixes = (f"step {index}", f"result {index}")
            raw = sum(len(prefix + suffix) for suffix in suffixes)
            stored = sum(map(len, suffixes)) + (len(prefix) if index == 0 else 0)
            conn.execute("INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
                key, label, f"id-{index}", "api", mode, reward, 1, f"hash-{index}", 10.0 + index,
                100 + index, 20 + index, 2, 0, "[]", "[]", raw, stored, 100.0 + index, str(path.parent / label),
            ))
            conn.execute("INSERT INTO seats VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
                key, "solo" if mode == "solo" else "seat-a", f"model-{index % 2}", 1, 2, 1,
                0, 0.0, 0, 100 + index, 20 + index, 2, 0, 0, "[]",
            ))
            seat = "solo" if mode == "solo" else "seat-a"
            for record_index, suffix in enumerate(suffixes, 1):
                at = f"0001.0001.{record_index:04d}"
                rowid = conn.execute("INSERT INTO records VALUES (?,?,?,?,?,?,?,?,?)", (
                    key, at, "assistant", "trace", seat, "shared", suffix, 0, "edit",
                )).lastrowid
                conn.execute("INSERT INTO records_fts(rowid,run_key,label,at,kind,seat,content) VALUES (?,?,?,?,?,?,?)", (
                    rowid, key, label, at, "assistant", seat, prefix + suffix,
                ))
            for seq, kind in enumerate(("world_started", "world_closed"), 1):
                conn.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?)", (
                    key, seq, float(seq), float(seq - 1), None, kind, "{}",
                ))
            for judge in ("judge-a", "judge-b"):
                conn.execute("INSERT INTO audits VALUES (?,?,?,?,?,?,?,?)", (
                    key, judge, "pass" if reward else "reject", 1, 1, 0, "seeded", "[]",
                ))


def format_text(report: Mapping[str, Any]) -> str:
    lines = [f"Metamorphic check: {'ok' if report['ok'] else 'failed'}; seed={report['seed']}; "
             f"runs={report['run_count']}; violations={report['violation_count']}"]
    for row in report["analyzers"]:
        checks = ", ".join(f"{name}={result}" for name, result in row["checks"].items())
        lines.append(f"{row['analyzer']}: {row['status']} {checks or row.get('reason', '')}")
    for row in report["violations"]:
        lines.append(f"{row['analyzer']} / {row['relation']}: {row['reason']}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        with tempfile.TemporaryDirectory(prefix="repo-suites-metamorphic-input-") as temporary:
            db = args.db if args.db is not None else Path(temporary) / "example.db"
            if args.db is None:
                _seed_store(db)
            if args.out is not None and (args.out.resolve() == db.resolve() or
                                         (args.out.exists() and args.out.samefile(db))):
                raise ValueError("--out must not overwrite the source store")
            report = check_store(db, args.seed, args.query, args.analyzer or ())
        text = canon(report) if args.json else format_text(report)
        if args.out is None:
            print(text)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _faulty_stats(db: Path) -> dict[str, Any]:
    with closing(store._readonly(db)) as conn:
        rows = conn.execute("SELECT run_key,run_id FROM runs ORDER BY rowid").fetchall()
    return {"order": [row[0] for row in rows], "id_lengths": sorted(len(row[1]) for row in rows)}


def _dst_cli(db: Path, root: Path) -> None:
    args = ["--db", str(db), "--seed", "17", "--analyzer", "store.stats"]
    out = root / "reports" / "metamorphic.json"
    with redirect_stdout(StringIO()) as stream:
        assert main([*args, "--strict", "--json", "--out", str(out)]) == 0
        assert stream.getvalue() == ""
    assert json.loads(out.read_text())["ok"]
    with patch.object(store, "store_stats", _faulty_stats), redirect_stdout(StringIO()) as stream:
        assert main([*args, "--json", "--strict"]) == 1
        report = json.loads(stream.getvalue())
    assert report["changed_analyzers"] == ["store.stats"]
    assert {row["relation"] for row in report["violations"]} == set(RELATIONS)
    with patch.object(store, "store_stats", _faulty_stats), redirect_stdout(StringIO()) as stream:
        assert main(args) == 0
        assert "store.stats / run_id_relabel: output changed" in stream.getvalue()
    for argv, code in ((["--help"], 0), ([*args, "--seed", "-1"], 2),
                       ([*args, "--out", str(db)], 2), ([*args, "--analyzer", "missing"], 2)):
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            try:
                main(argv)
            except SystemExit as exc:
                assert exc.code == code
            else:
                raise AssertionError("expected argument parser exit")


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="metamorphic-dst-", dir=root) as temporary:
        work = Path(temporary)
        db = work / "seeded.db"
        _seed_store(db)
        before = db.read_bytes()
        report = check_store(db, seed=17)
        assert report["ok"], report["violations"]
        assert len(report["analyzers"]) >= 30
        assert all(row["checks"] == dict.fromkeys(RELATIONS, "preserved") for row in report["analyzers"])
        rows = _read_store(db)
        first = _permuted(rows, random.Random(17))
        assert first["records"] != rows["records"]
        assert first == _permuted(rows, random.Random(17))
        assert first != _permuted(rows, random.Random(18))
        assert report == check_store(db, seed=17)
        _dst_cli(db, work)
        assert db.read_bytes() == before


if __name__ == "__main__":
    raise SystemExit(main())
