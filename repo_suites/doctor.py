from __future__ import annotations

import argparse
import json
import sqlite3
from collections.abc import Iterator, Mapping, Sequence
from contextlib import closing, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from . import store
from .rt_common import canon

MAX_DOCTOR_ROWS = 200_000
_REQUIRED_TABLES = ("runs", "seats", "prefixes", "records", "records_fts", "events", "audits")
_COUNT_QUERIES = {
    "orphan_seats": (
        ("seats", "runs"),
        "SELECT seats.run_key FROM seats WHERE NOT EXISTS "
        "(SELECT 1 FROM runs WHERE runs.run_key=seats.run_key)",
    ),
    "orphan_records": (
        ("records", "runs"),
        "SELECT records.run_key FROM records WHERE NOT EXISTS "
        "(SELECT 1 FROM runs WHERE runs.run_key=records.run_key)",
    ),
    "orphan_events": (
        ("events", "runs"),
        "SELECT events.run_key FROM events WHERE NOT EXISTS "
        "(SELECT 1 FROM runs WHERE runs.run_key=events.run_key)",
    ),
    "orphan_audits": (
        ("audits", "runs"),
        "SELECT audits.run_key FROM audits WHERE NOT EXISTS "
        "(SELECT 1 FROM runs WHERE runs.run_key=audits.run_key)",
    ),
    "orphan_prefixes": (
        ("prefixes", "records"),
        "SELECT prefixes.digest FROM prefixes WHERE NOT EXISTS "
        "(SELECT 1 FROM records WHERE records.prefix_digest=prefixes.digest)",
    ),
    "duplicate_labels": (
        ("runs",),
        "SELECT label FROM runs WHERE label IS NOT NULL GROUP BY label HAVING COUNT(*)>1",
    ),
}
_FINDING_NAMES = (
    "orphan_seats",
    "orphan_records",
    "orphan_events",
    "orphan_audits",
    "orphan_prefixes",
    "fts_mismatch_count",
    "bad_json_rows",
    "duplicate_labels",
)


def _limited_rows(
    conn: sqlite3.Connection, sql: str, params: Sequence[Any] = ()
) -> Iterator[tuple[Any, ...]]:
    rows = conn.execute(sql, (*params, MAX_DOCTOR_ROWS + 1))
    for index, row in enumerate(rows):
        if index >= MAX_DOCTOR_ROWS:
            raise ValueError(f"doctor query exceeds {MAX_DOCTOR_ROWS} rows")
        yield row


def _count(conn: sqlite3.Connection, sql: str) -> int:
    row = conn.execute(
        f"SELECT COUNT(*) FROM ({sql} LIMIT ?)", (MAX_DOCTOR_ROWS + 1,)
    ).fetchone()
    assert row is not None and type(row[0]) is int
    count = row[0]
    if count > MAX_DOCTOR_ROWS:
        raise ValueError(f"doctor finding exceeds {MAX_DOCTOR_ROWS} rows")
    return count


def _quick_check(conn: sqlite3.Connection) -> list[str]:
    messages = []
    for index, row in enumerate(conn.execute("PRAGMA quick_check")):
        if index >= MAX_DOCTOR_ROWS:
            raise ValueError(f"quick_check exceeds {MAX_DOCTOR_ROWS} rows")
        assert len(row) == 1 and isinstance(row[0], str)
        messages.append(row[0])
    assert messages
    return [] if messages == ["ok"] else messages


def _missing_tables(conn: sqlite3.Connection) -> list[str]:
    placeholders = ",".join("?" for _ in _REQUIRED_TABLES)
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        f"AND name IN ({placeholders}) LIMIT ?",
        (*_REQUIRED_TABLES, len(_REQUIRED_TABLES) + 1),
    )
    present = {row[0] for row in rows}
    assert len(present) <= len(_REQUIRED_TABLES)
    return [name for name in _REQUIRED_TABLES if name not in present]


def _valid_json(value: Any) -> bool:
    if value is None:
        return True
    if not isinstance(value, str):
        return False
    try:
        json.loads(value)
    except json.JSONDecodeError:
        return False
    return True


def _bad_json_rows(conn: sqlite3.Connection, available: set[str]) -> int:
    bad = 0
    inspected = 0
    if "runs" in available:
        rows = _limited_rows(conn, "SELECT flags_json,failures_json FROM runs LIMIT ?")
        for flags_json, failures_json in rows:
            inspected += 1
            bad += not (_valid_json(flags_json) and _valid_json(failures_json))
    if "seats" in available:
        rows = _limited_rows(conn, "SELECT phases_json FROM seats LIMIT ?")
        for (phases_json,) in rows:
            inspected += 1
            bad += not _valid_json(phases_json)
    assert 0 <= bad <= inspected <= 2 * MAX_DOCTOR_ROWS
    return bad


def _storage(conn: sqlite3.Connection, available: set[str]) -> dict[str, Any]:
    if "runs" not in available:
        return {"run_count": 0, "raw_trace_bytes": 0, "stored_trace_bytes": 0, "dedup_ratio": 1.0}
    row = conn.execute(
        "SELECT COUNT(*),COALESCE(SUM(raw_trace_bytes),0),COALESCE(SUM(stored_trace_bytes),0) "
        "FROM (SELECT raw_trace_bytes,stored_trace_bytes FROM runs LIMIT ?)",
        (MAX_DOCTOR_ROWS + 1,),
    ).fetchone()
    assert row is not None and all(type(value) is int for value in row)
    run_count, raw, stored = row
    if run_count > MAX_DOCTOR_ROWS:
        raise ValueError(f"doctor storage exceeds {MAX_DOCTOR_ROWS} runs")
    assert 0 <= stored <= raw
    return {
        "run_count": run_count,
        "raw_trace_bytes": raw,
        "stored_trace_bytes": stored,
        "dedup_ratio": store._dedup_ratio(raw, stored),
    }


def _findings(conn: sqlite3.Connection, available: set[str]) -> dict[str, int]:
    findings = {}
    for name, (tables, sql) in _COUNT_QUERIES.items():
        findings[name] = _count(conn, sql) if all(table in available for table in tables) else 0
    if {"records", "records_fts"} <= available:
        records = _count(conn, "SELECT rowid FROM records")
        records_fts = _count(conn, "SELECT rowid FROM records_fts")
        findings["fts_mismatch_count"] = abs(records - records_fts)
    else:
        findings["fts_mismatch_count"] = 0
    findings["bad_json_rows"] = _bad_json_rows(conn, available)
    assert set(findings) == set(_FINDING_NAMES)
    assert all(type(value) is int and value >= 0 for value in findings.values())
    return findings


def run_doctor(db_path: Path, check_quick: bool = True) -> dict[str, Any]:
    assert isinstance(db_path, Path) and type(check_quick) is bool
    with closing(store._readonly(db_path)) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        quick_errors = _quick_check(conn) if check_quick else []
        missing_tables = _missing_tables(conn)
        available = set(_REQUIRED_TABLES) - set(missing_tables)
        findings = _findings(conn, available)
        storage = _storage(conn, available)
    findings_total = len(quick_errors) + len(missing_tables) + sum(findings.values())
    assert type(findings_total) is int and findings_total >= 0
    return {
        "db": str(db_path),
        "quick_check": "ok" if check_quick and not quick_errors else "failed" if check_quick else "skipped",
        "quick_check_errors": quick_errors,
        "missing_tables": missing_tables,
        **findings,
        **storage,
        "findings_total": findings_total,
        "healthy": findings_total == 0,
    }


def format_doctor_md(report: Mapping[str, Any]) -> str:
    status = "healthy" if report["healthy"] else "unhealthy"
    lines = [
        "## Store doctor",
        "",
        f"Database: `{report['db']}`",
        f"Status: **{status}**; findings: {report['findings_total']}.",
        f"Quick check: {report['quick_check']}.",
        "",
        "### Findings",
        "",
        "| Check | Count |",
        "| --- | ---: |",
        f"| Missing required tables | {len(report['missing_tables'])} |",
    ]
    for name in _FINDING_NAMES:
        lines.append(f"| {name.replace('_', ' ').capitalize()} | {report[name]} |")
    if report["missing_tables"]:
        lines.extend(["", "Missing tables: " + ", ".join(report["missing_tables"]) + "."])
    if report["quick_check_errors"]:
        lines.extend(["", "### Quick check errors", ""])
        lines.extend(f"- {message}" for message in report["quick_check_errors"])
    lines.extend([
        "",
        "### Storage",
        "",
        "| Runs | Raw trace bytes | Stored trace bytes | Dedup ratio |",
        "| ---: | ---: | ---: | ---: |",
        f"| {report['run_count']} | {report['raw_trace_bytes']} | {report['stored_trace_bytes']} "
        f"| {report['dedup_ratio']:.6f} |",
    ])
    return "\n".join(lines)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites.doctor")
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--strict", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        report = run_doctor(args.db)
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    text = canon(report) if args.json else format_doctor_md(report)
    try:
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
        else:
            print(text)
    except OSError as exc:
        parser.error(str(exc))
    return 1 if args.strict and not report["healthy"] else 0


def _seed_clean(db_path: Path) -> None:
    with closing(sqlite3.connect(db_path)) as conn, conn:
        store._init_db(conn)
        conn.execute(
            "INSERT INTO runs(run_key,label,task,mode,reward,flags_json,failures_json,"
            "raw_trace_bytes,stored_trace_bytes) VALUES (?,?,?,?,?,?,?,?,?)",
            ("run-clean", "clean", "alpha", "team", 1.0, "[]", "[]", 120, 60),
        )
        conn.execute(
            "INSERT INTO seats(run_key,seat,phases_json) VALUES (?,?,?)",
            ("run-clean", "s0", "[]"),
        )
        conn.execute(
            "INSERT INTO prefixes(digest,text,bytes) VALUES (?,?,?)",
            ("prefix-clean", "prefix ", 7),
        )
        cursor = conn.execute(
            "INSERT INTO records(run_key,at,kind,source,seat,prefix_digest,suffix_text,is_error,phase) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            ("run-clean", "0001", "tool", "trace", "s0", "prefix-clean", "suffix", 0, "edit"),
        )
        assert type(cursor.lastrowid) is int
        conn.execute(
            "INSERT INTO records_fts(rowid,run_key,label,at,kind,seat,content) VALUES (?,?,?,?,?,?,?)",
            (cursor.lastrowid, "run-clean", "clean", "0001", "tool", "s0", "prefix suffix"),
        )
        conn.execute(
            "INSERT INTO events(run_key,seq,ts,offset_sec,seat,kind,detail_json) VALUES (?,?,?,?,?,?,?)",
            ("run-clean", 1, 1.0, 0.0, "s0", "act", "{}"),
        )
        conn.execute(
            "INSERT INTO audits(run_key,judge,verdict,accepted,verified_count,rejected_count,reason,"
            "citations_json) VALUES (?,?,?,?,?,?,?,?)",
            ("run-clean", "judge", "pass", 1, 1, 0, "ok", "[]"),
        )


def _inject_faults(db_path: Path) -> None:
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(
            "INSERT INTO seats(run_key,seat,phases_json) VALUES (?,?,?)",
            ("missing-seat", "s0", "[]"),
        )
        conn.execute(
            "INSERT INTO records(run_key,at,kind,source,seat,prefix_digest,suffix_text,is_error,phase) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            ("missing-record", "0001", "tool", "trace", "s0", None, "orphan", 0, None),
        )
        conn.execute(
            "INSERT INTO prefixes(digest,text,bytes) VALUES (?,?,?)",
            ("orphan-prefix", "unused", 6),
        )
        conn.execute(
            "INSERT INTO runs(run_key,label,flags_json,failures_json) VALUES (?,?,?,?)",
            ("run-duplicate", "clean", "[]", "[]"),
        )
        conn.execute("UPDATE runs SET flags_json='{' WHERE run_key='run-clean'")


def _check_clean(report: Mapping[str, Any]) -> None:
    assert report["healthy"] is True and report["findings_total"] == 0
    assert report["quick_check"] == "ok" and report["quick_check_errors"] == []
    assert report["missing_tables"] == []
    assert all(report[name] == 0 for name in _FINDING_NAMES)
    assert report["run_count"] == 1
    assert report["raw_trace_bytes"] == 120 and report["stored_trace_bytes"] == 60
    assert report["dedup_ratio"] == 2.0


def _check_faults(report: Mapping[str, Any]) -> None:
    expected = {
        "orphan_seats": 1,
        "orphan_records": 1,
        "orphan_events": 0,
        "orphan_audits": 0,
        "orphan_prefixes": 1,
        "fts_mismatch_count": 1,
        "bad_json_rows": 1,
        "duplicate_labels": 1,
    }
    assert all(report[name] == value for name, value in expected.items())
    assert report["missing_tables"] == [] and report["quick_check"] == "ok"
    assert report["run_count"] == 2 and report["dedup_ratio"] == 2.0
    assert report["findings_total"] == 6 and report["healthy"] is False


def _check_dst_cli(clean: Path, corrupt: Path, report: Mapping[str, Any], root: Path) -> None:
    rendered = format_doctor_md(run_doctor(clean))
    with redirect_stdout(StringIO()) as output:
        assert main(["--db", str(clean), "--strict"]) == 0
    assert output.getvalue() == rendered + "\n"
    with redirect_stdout(StringIO()) as output:
        assert main(["--db", str(corrupt), "--json", "--strict"]) == 1
    assert output.getvalue() == canon(report) + "\n"
    out = root / "nested" / "doctor.json"
    with redirect_stdout(StringIO()) as output:
        assert main(["--db", str(clean), "--json", "--out", str(out)]) == 0
    assert output.getvalue() == "" and out.read_text(encoding="utf-8") == canon(run_doctor(clean)) + "\n"


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    clean = root / "clean.db"
    corrupt = root / "corrupt.db"
    _seed_clean(clean)
    _seed_clean(corrupt)
    _inject_faults(corrupt)
    clean_report = run_doctor(clean)
    fault_report = run_doctor(corrupt)
    _check_clean(clean_report)
    _check_faults(fault_report)
    skipped = run_doctor(clean, check_quick=False)
    assert skipped["quick_check"] == "skipped" and skipped["healthy"] is True
    rendered = format_doctor_md(fault_report)
    assert rendered.startswith("## Store doctor\n")
    assert "Status: **unhealthy**; findings: 6." in rendered
    assert "| Orphan seats | 1 |" in rendered and "| 2 | 120 | 60 | 2.000000 |" in rendered
    _check_dst_cli(clean, corrupt, fault_report, root)


if __name__ == "__main__":
    raise SystemExit(main())
