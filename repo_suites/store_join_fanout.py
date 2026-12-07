from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import sqlite3
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from itertools import combinations
from pathlib import Path
from typing import Any, NamedTuple
from unittest.mock import patch

from . import store, store_fsck
from .rt_common import canon

SCHEMA = 1
DEFAULT_LIMIT = store_fsck.DEFAULT_LIMIT
CHILDREN = ("seats", "events", "audits", "records")
TABLES = ("runs", *CHILDREN)
JOINS = tuple(join for size in range(1, len(CHILDREN) + 1) for join in combinations(CHILDREN, size))
JOIN_NAMES = tuple("*".join(join) for join in JOINS)
SURFACES = ("stats", "leaderboard", "reliability", "models", "cross-audit")
KINDS = ("fanout", "mismatch", "missing", "invalid", "error")
ZERO = (0,) * (len(JOINS) + 1)
TOTAL_FIELDS = {"run_count": "runs", "passed": "passed"}
RUN_FIELDS = {**TOTAL_FIELDS, "tokens_in": "tokens_in", "tokens_out": "tokens_out", "tokens_total": "tokens"}
GROUP_FIELDS = {"runs": "runs", "passed": "passed"}
BOARD_FIELDS = {**GROUP_FIELDS, "tokens": "tokens_rowsum"}
AUDIT_FIELDS = {"total": "audits", "accepted": "accepted"}
CROSS_FIELDS = {
    "total_audits": "audits", "accepted_audits": "accepted", "audited_runs": "runs", "multi_judge_runs": "multi",
}
CROSS_JUDGE_FIELDS = {**AUDIT_FIELDS, "verified_citations": "verified", "rejected_citations": "rejected"}
LAYOUT: dict[str, tuple[tuple[str, tuple[str, ...], dict[str, str]], ...]] = {
    "stats": (
        ("all", (), RUN_FIELDS), ("task", ("by_task", "*"), RUN_FIELDS), ("mode", ("by_mode", "*"), RUN_FIELDS),
        ("model", ("by_model", "*"), RUN_FIELDS), ("flag", ("flag_counts", "*"), {"": "runs"}),
        ("audit", ("audit_summary",), AUDIT_FIELDS), ("judge", ("audit_summary", "by_judge", "*"), AUDIT_FIELDS),
        ("verdict", ("audit_summary", "by_judge", "*", "by_verdict", "*"), {"count": "audits", "accepted": "accepted"}),
    ),
    "leaderboard": (
        ("all", (), TOTAL_FIELDS), ("mode", ("modes", "*"), BOARD_FIELDS), ("task_mode", ("tasks", "*", "*"), BOARD_FIELDS),
    ),
    "reliability": (
        ("all", (), TOTAL_FIELDS), ("all", ("overall",), GROUP_FIELDS), ("mode", ("modes", "*"), GROUP_FIELDS),
        ("task_mode", ("task_modes", "*", "*"), GROUP_FIELDS),
    ),
    "models": (("model", ("models", "*"), {**GROUP_FIELDS, "tokens_total": "tokens"}),),
    "cross-audit": (("joined", (), CROSS_FIELDS), ("joined_judge", ("by_judge", "*"), CROSS_JUDGE_FIELDS)),
}
DST_SEEDS = (3, 11, 29, 101, 2026)
DST_HEADLINE = {"seats": 2, "events": 3, "audits": 0, "records": 0}
DST_FLAT = {"seats": 1, "events": 1, "audits": 1, "records": 1}
DST_TASKS = ("api", "queue")
DST_MODES = ("team", "solo", None)
DST_MODELS = ("m-a", "m-b", None)
DST_FLAGS = ("loop", "free_rider", "denied")
DST_GHOSTS = (
    "INSERT INTO seats(run_key,seat,model,tokens_in,tokens_out) VALUES ('ghost','s0','m-a',7,7)",
    "INSERT INTO audits VALUES ('ghost','j0','pass',1,1,0,NULL,'[]')",
    "INSERT INTO events(run_key,seq,kind) VALUES ('ghost',0,'tick')",
)

Fact = tuple[str, ...]
Facts = dict[Fact, list[int]]
Observed = list[tuple[str, Fact, Any]]
Rollup = Callable[[Path], Any]


class Snapshot(NamedTuple):
    rows: dict[str, int]
    runs: list[tuple[Any, ...]]
    seats: list[tuple[Any, ...]]
    audits: list[tuple[Any, ...]]
    children: dict[str, dict[Any, int]]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.store_join_fanout",
        description=(
            "Recount a run store from single-table scans and compare every store rollup with those counts, so that a "
            "join of runs with seats, events, audits or records cannot multiply 1 run into several observations."
        ),
        epilog="Exit codes: 0 report written, 1 findings with --strict, 2 usage or store error.",
    )
    parser.add_argument("--db", required=True, type=Path, help="run-store database to check; opened read-only")
    parser.add_argument(
        "--surface", dest="surfaces", action="append", choices=SURFACES, help="rollup to check (repeatable; default: all)"
    )
    parser.add_argument(
        "--require-join", dest="require_joins", action="append", choices=JOIN_NAMES, metavar="JOIN",
        help=(
            "fail when no run in the store can expose this join (repeatable); JOIN is 1 or more of "
            f"{', '.join(CHILDREN)} in that order joined by *, for example seats*events"
        ),
    )
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help="maximum rows per table; fail if exceeded")
    parser.add_argument("--strict", action="store_true", help="exit 1 on a rollup finding or a blind required join")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file, not stdout")
    return parser


def _load(conn: sqlite3.Connection, limit: int) -> Snapshot:
    counts = store_fsck._counts(conn, limit)
    rows = {table: counts[table] for table in TABLES}
    children = {
        table: {key: count for key, count in conn.execute(f"SELECT run_key,COUNT(*) FROM {table} GROUP BY run_key")}
        for table in CHILDREN
    }
    runs = conn.execute("SELECT run_key,task,mode,reward,tokens_in,tokens_out,flags_json FROM runs").fetchall()
    seats = conn.execute("SELECT run_key,model,tokens_in,tokens_out FROM seats").fetchall()
    audits = conn.execute("SELECT run_key,judge,verdict,accepted,verified_count,rejected_count FROM audits").fetchall()
    assert (len(runs), len(seats), len(audits)) == (rows["runs"], rows["seats"], rows["audits"])
    assert all(sum(children[table].values()) == rows[table] for table in CHILDREN)
    return Snapshot(rows, runs, seats, audits, children)


def _int(value: Any, column: str) -> int:
    if value is None:
        return 0
    if type(value) is not int:
        raise ValueError(f"{column} holds a non-integer value: {value!r}")
    return value


def _passed(reward: Any) -> int:
    return int(type(reward) in (int, float) and reward == 1)


def _flags(raw: Any) -> list[str]:
    try:
        flags = [] if raw is None else json.loads(raw)
    except ValueError:
        flags = None
    if not isinstance(flags, list) or not all(isinstance(flag, str) for flag in flags):
        raise ValueError("runs.flags_json is not a JSON list of strings")
    return flags


def _products(snapshot: Snapshot, key: Any, own: str | None = None, own_count: int = 1) -> tuple[int, ...]:
    factors = {table: 0 if key is None else snapshot.children[table].get(key, 0) for table in CHILDREN}
    if own is not None:
        assert own in CHILDREN and own_count > 0
        factors[own] = own_count
    return (1, *(math.prod(factors[table] for table in join) for join in JOINS))


def _add(facts: Facts, scope: Fact, measures: Mapping[str, int], products: Sequence[int]) -> None:
    assert len(products) == len(ZERO)
    for measure, weight in measures.items():
        vector = facts.setdefault((*scope, measure), list(ZERO))
        for index, product in enumerate(products):
            vector[index] += weight * product


def _tally_runs(snapshot: Snapshot, facts: Facts) -> None:
    for key, raw_task, raw_mode, reward, raw_in, raw_out, raw_flags in snapshot.runs:
        products = _products(snapshot, key)
        task, mode = str(raw_task), str(raw_mode)
        tokens_in, tokens_out = _int(raw_in, "runs.tokens_in"), _int(raw_out, "runs.tokens_out")
        measures = {
            "runs": 1, "passed": _passed(reward), "tokens_in": tokens_in, "tokens_out": tokens_out,
            "tokens": tokens_in + tokens_out,
            "tokens_rowsum": 0 if raw_in is None or raw_out is None else tokens_in + tokens_out,
        }
        for scope in (("all",), ("task", task), ("mode", mode), ("task_mode", task, mode)):
            _add(facts, scope, measures, products)
        for flag in _flags(raw_flags):
            _add(facts, ("flag", flag), {"runs": 1}, products)
        _add(facts, ("exposed",), {"runs": 1}, tuple(int(product != 1) for product in products))


def _tally_seats(snapshot: Snapshot, facts: Facts, passed: Mapping[Any, int]) -> None:
    pairs: dict[tuple[Any, str], int] = {}
    for key, raw_model, raw_in, raw_out in snapshot.seats:
        if key not in passed:
            continue
        model = "unknown" if raw_model is None else str(raw_model)
        tokens_in, tokens_out = _int(raw_in, "seats.tokens_in"), _int(raw_out, "seats.tokens_out")
        measures = {"tokens_in": tokens_in, "tokens_out": tokens_out, "tokens": tokens_in + tokens_out}
        _add(facts, ("model", model), measures, _products(snapshot, key, "seats"))
        pairs[(key, model)] = pairs.get((key, model), 0) + 1
    for (key, model), count in pairs.items():
        _add(facts, ("model", model), {"runs": 1, "passed": passed[key]}, _products(snapshot, key, "seats", count))


def _tally_audits(snapshot: Snapshot, facts: Facts, passed: Mapping[Any, int]) -> None:
    judges: dict[Any, set[str]] = {}
    for key, raw_judge, raw_verdict, accepted, verified, rejected in snapshot.audits:
        judge, verdict = str(raw_judge), str(raw_verdict)
        products = _products(snapshot, key, "audits")
        base = {"audits": 1, "accepted": _int(accepted, "audits.accepted")}
        for scope in (("audit",), ("judge", judge), ("verdict", judge, verdict)):
            _add(facts, scope, base, products)
        if key not in passed:
            continue
        cited = {"verified": _int(verified, "audits.verified_count"), "rejected": _int(rejected, "audits.rejected_count")}
        for scope in (("joined",), ("joined_judge", judge)):
            _add(facts, scope, {**base, **cited}, products)
        judges.setdefault(key, set()).add(judge)
    for key, names in judges.items():
        _add(facts, ("joined",), {"runs": 1, "multi": int(len(names) >= 2)}, _products(snapshot, key))


def independent_counts(snapshot: Snapshot) -> Facts:
    facts: Facts = {}
    passed = {row[0]: _passed(row[3]) for row in snapshot.runs if row[0] is not None}
    _tally_runs(snapshot, facts)
    _tally_seats(snapshot, facts, passed)
    _tally_audits(snapshot, facts, passed)
    assert facts.get(("all", "runs"), ZERO)[0] == len(snapshot.runs)
    assert facts.get(("audit", "audits"), ZERO)[0] == len(snapshot.audits)
    return facts


def _rows(data: Any, path: Sequence[str]) -> dict[Fact, Any]:
    nodes: dict[Fact, Any] = {(): data}
    for step in path:
        if step == "*":
            nodes = {(*dims, str(key)): row for dims, node in nodes.items() for key, row in node.items()}
        else:
            nodes = {dims: node[step] for dims, node in nodes.items()}
    return nodes


def _flatten(surface: str, facts: Facts, data: Any) -> Observed:
    out: Observed = []
    for kind, path, fields in LAYOUT[surface]:
        rows = _rows(data, path)
        label = ".".join(step for step in path if step != "*")
        expected = {fact[1:-1] for fact in facts if fact[0] == kind}
        for dims in sorted(expected | rows.keys()):
            prefix = label + (canon(list(dims)) if dims else "")
            for field, measure in fields.items():
                value = None if dims not in rows else rows[dims].get(field) if field else rows[dims]
                out.append((".".join(part for part in (prefix, field) if part), (kind, *dims, measure), value))
    return out


def _rollups() -> dict[str, Rollup]:
    return {
        "stats": store.store_stats, "leaderboard": store.leaderboard, "reliability": store.reliability,
        "models": store.model_reliability, "cross-audit": store.cross_audit_summary,
    }


def _finding(surface: str, metric: str, vector: Sequence[int], observed: Any) -> dict[str, Any] | None:
    expected = vector[0]
    joins: list[str] = []
    if observed is None:
        kind = "missing"
    elif type(observed) not in (int, float) or not math.isfinite(observed):
        kind, observed = "invalid", repr(observed)
    elif observed == expected:
        return None
    else:
        joins = [name for name, fanned in zip(JOIN_NAMES, vector[1:], strict=True) if fanned == observed]
        kind = "fanout" if joins else "mismatch"
    return {"surface": surface, "metric": metric, "kind": kind, "expected": expected, "observed": observed, "joins": joins}


def _check_surface(surface: str, facts: Facts, rollup: Rollup, db_path: Path) -> dict[str, Any]:
    try:
        observed = _flatten(surface, facts, rollup(db_path))
    except (sqlite3.Error, TypeError, ValueError, KeyError, AttributeError) as exc:
        error = type(exc).__name__
        failure = {"surface": surface, "metric": "", "kind": "error", "expected": None, "observed": error, "joins": []}
        return {"surface": surface, "status": "error", "metrics_checked": 0, "findings": [failure]}
    assert len({name for name, _, _ in observed}) == len(observed)
    checked = (_finding(surface, name, facts.get(fact, ZERO), value) for name, fact, value in observed)
    findings = [finding for finding in checked if finding is not None]
    assert all(finding["kind"] in KINDS for finding in findings)
    status = "mismatch" if findings else "ok"
    return {"surface": surface, "status": status, "metrics_checked": len(observed), "findings": findings}


def _snapshot_and_check(
    db_path: Path, surfaces: Sequence[str], limit: int, rollups: Mapping[str, Rollup]
) -> tuple[Snapshot, Facts, list[dict[str, Any]]]:
    with closing(store._readonly(db_path)) as conn:
        conn.execute("PRAGMA query_only=ON")
        version = conn.execute("PRAGMA data_version").fetchone()
        conn.execute("BEGIN")
        snapshot = _load(conn, limit)
        conn.rollback()
        facts = independent_counts(snapshot)
        rows = [_check_surface(surface, facts, rollups[surface], db_path) for surface in surfaces]
        if conn.execute("PRAGMA data_version").fetchone() != version:
            raise ValueError("store changed during the check; rerun on a quiescent store")
    return snapshot, facts, rows


def build_report(
    db_path: Path, surfaces: Sequence[str] = SURFACES, limit: int = DEFAULT_LIMIT,
    required: Sequence[str] = (), rollups: Mapping[str, Rollup] | None = None,
) -> dict[str, Any]:
    assert isinstance(db_path, Path)
    assert 0 < len(surfaces) <= len(SURFACES) and set(surfaces) <= set(SURFACES)
    assert set(required) <= set(JOIN_NAMES)
    if type(limit) is not int or not 0 < limit <= store_fsck.MAX_ROWS:
        raise ValueError(f"limit must be between 1 and {store_fsck.MAX_ROWS}")
    db_path = db_path.resolve()
    if not db_path.is_file():
        raise ValueError(f"database not found: {db_path}")
    snapshot, facts, rows = _snapshot_and_check(db_path, surfaces, limit, {**_rollups(), **(rollups or {})})
    fanned = facts.get(("all", "runs"), ZERO)
    exposed = facts.get(("exposed", "runs"), ZERO)
    blind = [name for name, count in zip(JOIN_NAMES, exposed[1:], strict=True) if count == 0]
    unpowered = [name for name in blind if name in required]
    findings = [finding for row in rows for finding in row["findings"]]
    return {
        "schema": SCHEMA,
        "db": str(db_path),
        "rows": snapshot.rows,
        "observations": {"runs": fanned[0], **dict(zip(JOIN_NAMES, fanned[1:], strict=True))},
        "blind_joins": blind,
        "required_joins": [name for name in JOIN_NAMES if name in required],
        "unpowered_joins": unpowered,
        "surfaces": rows,
        "metrics_checked": sum(row["metrics_checked"] for row in rows),
        "finding_count": len(findings),
        "fanout_count": sum(finding["kind"] == "fanout" for finding in findings),
        "ok": not findings and not unpowered,
    }


def format_text(report: Mapping[str, Any]) -> str:
    lines = [
        f"Store join fan-out: runs={report['rows']['runs']} metrics={report['metrics_checked']} "
        f"findings={report['finding_count']} fanouts={report['fanout_count']} {'PASS' if report['ok'] else 'FAIL'}",
        "observations: " + " ".join(f"{name}={count}" for name, count in report["observations"].items()),
        f"blind joins: {','.join(report['blind_joins']) or '-'}",
        f"unpowered joins: {','.join(report['unpowered_joins']) or '-'}",
    ]
    for row in report["surfaces"]:
        lines.append(f"{row['surface']}: {row['status']} metrics={row['metrics_checked']} findings={len(row['findings'])}")
        for finding in row["findings"]:
            expected = "-" if finding["expected"] is None else finding["expected"]
            lines.append(
                f"  {finding['kind']} {finding['metric'] or '-'} expected={expected} "
                f"observed={finding['observed']} joins={','.join(finding['joins']) or '-'}"
            )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.out is not None:
            store_fsck._protect_output(args.db, args.out)
        surfaces = tuple(dict.fromkeys(args.surfaces or SURFACES))
        report = build_report(args.db, surfaces, args.limit, tuple(args.require_joins or ()))
        rendered = canon(report) if args.json else format_text(report)
        if args.out is None:
            print(rendered)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_run(conn: sqlite3.Connection, key: str, shape: Mapping[str, int], rng: random.Random, nulls: bool) -> None:
    models, modes = (DST_MODELS, DST_MODES) if nulls else (DST_MODELS[:1], DST_MODES[:1])
    seats = [(key, f"s{i}", rng.choice(models), rng.randrange(50), rng.randrange(50)) for i in range(shape["seats"])]
    audits = [
        (key, f"j{index}", rng.choice(("pass", "fail")), rng.randrange(2), rng.randrange(3), rng.randrange(3))
        for index in range(shape["audits"])
    ]
    tokens_in = None if nulls and rng.random() < 0.3 else 1 + sum(seat[3] for seat in seats)
    flags = None if nulls and rng.random() < 0.3 else canon(rng.sample(DST_FLAGS, rng.randrange(3)))
    reward, tokens_out = rng.choice((1.0, 0.0, 0.5)), sum(seat[4] for seat in seats)
    conn.execute(
        "INSERT INTO runs(run_key,label,task,mode,reward,tokens_in,tokens_out,flags_json) VALUES (?,?,?,?,?,?,?,?)",
        (key, key, rng.choice(DST_TASKS), rng.choice(modes), reward, tokens_in, tokens_out, flags),
    )
    conn.executemany("INSERT INTO seats(run_key,seat,model,tokens_in,tokens_out) VALUES (?,?,?,?,?)", seats)
    conn.executemany("INSERT INTO audits VALUES (?,?,?,?,?,?,NULL,'[]')", audits)
    for table, column in (("events", "seq"), ("records", "at")):
        rows = [(key, index) for index in range(shape[table])]
        conn.executemany(f"INSERT INTO {table}(run_key,{column},kind) VALUES (?,?,'dst')", rows)


def _dst_store(path: Path, shapes: Sequence[Mapping[str, int]], seed: int, nulls: bool, extra: Sequence[str] = ()) -> Path:
    assert not path.exists() and 0 < len(shapes) <= 16
    rng = random.Random(seed)
    with closing(sqlite3.connect(path)) as conn:
        store._init_db(conn)
        for index, shape in enumerate(shapes):
            _dst_run(conn, f"run-{index:02d}", shape, rng, nulls)
        for statement in (*(DST_GHOSTS if nulls else ()), *extra):
            conn.execute(statement)
        conn.commit()
    return path


def _dst_edit(surface: str, edit: Callable[[Any, Path], Any]) -> Rollup:
    real = _rollups()[surface]

    def rollup(db_path: Path) -> Any:
        data = real(db_path)
        edit(data, db_path)
        return data

    return rollup


def _dst_joined(db_path: Path, join: Sequence[str], expr: str = "COUNT(*)") -> Any:
    clause = " ".join(f"JOIN {table} USING(run_key)" for table in join)
    with closing(store._readonly(db_path)) as conn:
        return conn.execute(f"SELECT {expr} FROM runs {clause}").fetchone()[0]


def _dst_fanned(surface: str, join: Sequence[str], field: str = "run_count", expr: str = "COUNT(*)") -> Rollup:
    return _dst_edit(surface, lambda data, db_path: data.update({field: _dst_joined(db_path, join, expr)}))


def _dst_seat_rows(data: Any, db_path: Path) -> None:
    with closing(store._readonly(db_path)) as conn:
        for model, count in conn.execute(
            "SELECT COALESCE(model,'unknown'),COUNT(*) FROM seats JOIN runs USING(run_key) GROUP BY 1"
        ):
            data["models"][model]["runs"] = count


def _dst_findings(report: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [finding for row in report["surfaces"] for finding in row["findings"]]


def _dst_headline(root: Path) -> Path:
    db = _dst_store(root / "headline.db", (DST_HEADLINE,), 0, False)
    clean = build_report(db)
    assert clean["ok"] and clean["finding_count"] == 0 and clean["metrics_checked"] > 30, clean
    assert clean["rows"] == {"runs": 1, **DST_HEADLINE} and clean["blind_joins"] == []
    seen = clean["observations"]
    assert (seen["runs"], seen["seats"], seen["events"], seen["seats*events"]) == (1, 2, 3, 6)
    fanout = {"metric": "run_count", "kind": "fanout", "expected": 1, "observed": 6, "joins": ["seats*events"]}
    for surface in ("stats", "leaderboard", "reliability"):
        report = build_report(db, rollups={surface: _dst_fanned(surface, ("seats", "events"))})
        assert not report["ok"] and report["fanout_count"] == 1
        assert _dst_findings(report) == [{"surface": surface, **fanout}]
    tokens = _dst_fanned("stats", ("seats", "events"), "tokens_in", "SUM(runs.tokens_in)")
    hit, = _dst_findings(build_report(db, ("stats",), rollups={"stats": tokens}))
    assert hit["metric"] == "tokens_in" and hit["observed"] == 6 * hit["expected"] > 0
    assert hit["kind"] == "fanout" and hit["joins"] == ["seats*events"]
    hit, = _dst_findings(build_report(db, ("models",), rollups={"models": _dst_edit("models", _dst_seat_rows)}))
    assert (hit["metric"], hit["expected"], hit["observed"]) == ('models["m-a"].runs', 1, 2)
    assert hit["kind"] == "fanout" and hit["joins"] == ["seats"]
    return db


def _dst_seed(root: Path, seed: int) -> None:
    rng = random.Random(seed)
    shapes = [{table: rng.randrange(4) for table in CHILDREN} for _ in range(rng.randrange(2, 7))]
    db = _dst_store(root / f"seed-{seed}.db", shapes, seed, True)
    digest = hashlib.sha256(db.read_bytes()).hexdigest()
    clean = build_report(db)
    assert clean["ok"] and clean["finding_count"] == 0 and canon(clean) == canon(build_report(db)), clean
    assert all(row["status"] == "ok" and row["metrics_checked"] > 0 for row in clean["surfaces"])
    assert clean["rows"]["runs"] == len(shapes) == clean["observations"]["runs"]
    for join, name in zip(JOINS, JOIN_NAMES, strict=True):
        assert _dst_joined(db, join) == clean["observations"][name], (seed, name)
    surface, name = rng.choice(("stats", "leaderboard", "reliability")), rng.choice(JOIN_NAMES)
    report = build_report(db, rollups={surface: _dst_fanned(surface, name.split("*"))})
    hits = _dst_findings(report)
    if clean["observations"][name] == len(shapes):
        assert report["ok"] and not hits, (seed, hits)
    else:
        assert [(hit["surface"], hit["metric"], hit["kind"]) for hit in hits] == [(surface, "run_count", "fanout")]
        assert name in hits[0]["joins"] and name not in report["blind_joins"] and not report["ok"]
        assert hits[0]["observed"] == clean["observations"][name]
    seat_rows = _dst_edit("models", _dst_seat_rows)
    real, fanned = store.model_reliability(db)["models"], seat_rows(db)["models"]
    hits = _dst_findings(build_report(db, ("models",), rollups={"models": seat_rows}))
    assert len(hits) == sum(real[model]["runs"] != fanned[model]["runs"] for model in real), (seed, hits)
    assert all(hit["kind"] == "fanout" and "seats" in hit["joins"] for hit in hits), (seed, hits)
    assert hashlib.sha256(db.read_bytes()).hexdigest() == digest


def _dst_write(db_path: Path) -> Any:
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("INSERT INTO runs(run_key,label,task,mode,reward) VALUES ('late','late','api','team',1.0)")
        conn.commit()
    return store.store_stats(db_path)


def _dst_faults(root: Path, db: Path) -> None:
    ghost = {"runs": 4, "passed": 0, "tokens": 0}
    cases: tuple[tuple[str, Rollup, tuple[Any, ...]], ...] = (
        ("stats", _dst_edit("stats", lambda _, path: store.query_sql(path, "SELECT absent FROM runs")),
         ("", "error", None, "OperationalError")),
        ("leaderboard", lambda path: [path.name], ("", "error", None, "AttributeError")),
        ("reliability", _dst_edit("reliability", lambda data, _: data["modes"].clear()),
         ('modes["team"].runs', "missing", 1, None)),
        ("leaderboard", _dst_edit("leaderboard", lambda data, _: data["modes"].update(ghost=ghost)),
         ('modes["ghost"].runs', "mismatch", 0, 4)),
        ("stats", _dst_edit("stats", lambda data, _: data.update(run_count=True)), ("run_count", "invalid", 1, "True")),
        ("cross-audit", _dst_edit("cross-audit", lambda data, _: data.update(total_audits=5)),
         ("total_audits", "mismatch", 0, 5)),
    )
    for surface, rollup, expected in cases:
        report = build_report(db, rollups={surface: rollup})
        hit = _dst_findings(report)[0]
        assert (hit["metric"], hit["kind"], hit["expected"], hit["observed"]) == expected, (surface, hit)
        assert hit["surface"] == surface and not report["ok"] and report["fanout_count"] == 0
        assert [row["status"] == "ok" for row in report["surfaces"]].count(False) == 1
    flags = _dst_store(root / "flags.db", (DST_FLAT,), 1, False, ("UPDATE runs SET flags_json='{\"loop\":1}'",))
    future = _dst_store(root / "future.db", (DST_FLAT,), 1, False, ("UPDATE meta SET value='99'",))
    victim = _dst_store(root / "victim.db", (DST_HEADLINE,), 2, False)
    refusals: tuple[tuple[Callable[[], Any], str], ...] = (
        (lambda: build_report(flags), "JSON list"),
        (lambda: build_report(future), "schema version"),
        (lambda: build_report(db, limit=2), "exceed limit"),
        (lambda: build_report(root / "absent.db"), "not found"),
        (lambda: build_report(victim, rollups={"stats": _dst_write}), "changed during"),
    )
    for action, message in refusals:
        try:
            action()
        except ValueError as exc:
            assert message in str(exc), (message, exc)
        else:
            raise AssertionError(f"accepted a store that must be refused: {message}")


def _dst_cli(root: Path, db: Path) -> None:
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and "--require-join" in output and "--strict" in output and errors == ""
    garbage = root / "garbage.db"
    garbage.write_text("not a database, not a store\n" * 64, encoding="utf-8")
    digest = hashlib.sha256(db.read_bytes()).hexdigest()
    for argv in ((), ("--db", str(root / "absent.db")), ("--db", str(garbage)), ("--db", str(db), "--limit", "0"),
                 ("--db", str(db), "--limit", "2"), ("--db", str(db), "--surface", "nope"),
                 ("--db", str(db), "--require-join", "events*seats"), ("--db", str(db), "--out", str(db))):
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv
    assert hashlib.sha256(db.read_bytes()).hexdigest() == digest
    base = ("--db", str(db), "--json", "--strict")
    code, output, errors = _capture(lambda: main(base))
    report = json.loads(output)
    assert code == 0 and errors == "" and output == canon(report) + "\n" and report["ok"]
    target = root / "nested" / "fanout.json"
    code, output, errors = _capture(lambda: main((*base, "--out", str(target))))
    assert code == 0 and output == "" and errors == ""
    assert json.loads(target.read_text(encoding="utf-8")) == report
    with patch.object(store, "store_stats", _dst_fanned("stats", ("seats", "events"))):
        code, output, _ = _capture(lambda: main(base))
        assert code == 1 and json.loads(output)["fanout_count"] == 1
        code, output, _ = _capture(lambda: main(("--db", str(db), "--surface", "stats", "--surface", "stats")))
        assert code == 0 and "FAIL" in output and output.count("stats: mismatch") == 1
        assert "fanout run_count expected=1 observed=6 joins=seats*events" in output
        code, output, _ = _capture(lambda: main(("--db", str(db), "--surface", "models", "--strict")))
        assert code == 0 and "PASS" in output and "models: ok" in output and "stats:" not in output
    need = ("--db", str(_dst_store(root / "flat.db", (DST_FLAT,), 4, False)), "--json", "--require-join", "seats*events")
    code, output, _ = _capture(lambda: main((*need, "--strict")))
    report = json.loads(output)
    assert code == 1 and report["finding_count"] == 0 and not report["ok"]
    assert report["unpowered_joins"] == ["seats*events"] and report["blind_joins"] == list(JOIN_NAMES)
    assert _capture(lambda: main(need))[0] == 0 and _capture(lambda: main((*need[:3], "--strict")))[0] == 0


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="rs-store-fanout-dst-", dir=root) as raw:
        workspace = Path(raw)
        db = _dst_headline(workspace)
        for seed in DST_SEEDS:
            _dst_seed(workspace, seed)
        _dst_faults(workspace, db)
        _dst_cli(workspace, db)
    args = build_parser().parse_args(("--db", "store.db"))
    assert args.db == Path("store.db") and args.surfaces is None and args.require_joins is None
    assert args.limit == DEFAULT_LIMIT and not args.strict and not args.json and args.out is None


if __name__ == "__main__":
    raise SystemExit(main())
