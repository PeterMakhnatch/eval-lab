from __future__ import annotations

import argparse
import random
import sqlite3
import tempfile
from collections.abc import Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import Any

from . import store
from .rt_common import canon

SCHEMA = 1
SUPPORTED_VERSION = 1
MAX_DATABASES = 16
MAX_COLUMNS = 128
MAX_ROWS = 1_000_000
DEFAULT_LIMIT = 500_000


@dataclass(frozen=True)
class Table:
    text: str
    integer: str = ""
    real: str = ""
    primary: tuple[str, ...] = ()
    not_null: tuple[str, ...] = ()
    virtual: bool = False

    def columns(self) -> dict[str, str]:
        return {
            **dict.fromkeys(self.text.split(), "" if self.virtual else "TEXT"),
            **dict.fromkeys(self.integer.split(), "INTEGER"),
            **dict.fromkeys(self.real.split(), "REAL"),
        }


V1 = {
    "meta": Table("key value", primary=("key",), not_null=("value",)),
    "runs": Table(
        "run_key label run_id task mode wal_head flags_json failures_json path",
        "chain_ok tokens_in tokens_out tool_calls near_match_loops raw_trace_bytes stored_trace_bytes",
        "reward wall_seconds ingested_at", primary=("run_key",),
    ),
    "seats": Table(
        "run_key seat model phases_json",
        "pushes lines_added lines_removed denied_total free_rider tokens_in tokens_out tool_calls "
        "error_calls near_match_loops",
        "handoff_wait_sec", primary=("run_key", "seat"),
    ),
    "prefixes": Table("digest text", "bytes", primary=("digest",), not_null=("text", "bytes")),
    "records": Table(
        "run_key at kind source seat prefix_digest suffix_text phase", "is_error",
        primary=("run_key", "at"),
    ),
    "records_fts": Table("run_key label at kind seat content", virtual=True),
    "events": Table("run_key seat kind detail_json", "seq", "ts offset_sec", primary=("run_key", "seq")),
    "audits": Table(
        "run_key judge verdict reason citations_json", "accepted verified_count rejected_count",
        primary=("run_key", "judge"),
    ),
}
JSON_FIELDS = {
    "flags_json": "array", "failures_json": "array", "phases_json": "object",
    "detail_json": "object", "citations_json": "array",
}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.schema_guard",
        description="Check warehouse schema versions and read compatibility with the v1 record contract.",
    )
    parser.add_argument("--db", type=Path, action="append", required=True, help="warehouse DB; repeat to compare runs across stores")
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help="maximum rows per table; fail if exceeded")
    parser.add_argument("--strict", action="store_true", help="exit 1 on incompatible schemas or records")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _version(conn: sqlite3.Connection) -> str | None:
    fields = conn.execute("SELECT name FROM pragma_table_info('meta') LIMIT ?", (MAX_COLUMNS + 1,)).fetchall()
    if not {("key",), ("value",)}.issubset(fields):
        return None
    rows = conn.execute("SELECT value FROM meta WHERE key='schema_version' LIMIT 2").fetchall()
    if len(rows) != 1 or not isinstance(rows[0][0], str):
        return None
    return rows[0][0]


def _table_findings(conn: sqlite3.Connection, name: str, spec: Table) -> list[dict[str, Any]]:
    assert name in V1
    rows = conn.execute("SELECT type FROM pragma_table_list(?) WHERE schema='main'", (name,)).fetchmany(2)
    expected_kind = "virtual" if spec.virtual else "table"
    if rows != [(expected_kind,)]:
        return [{"code": "table_kind", "table": name, "expected": expected_kind, "actual": rows[0][0] if rows else None}]
    fields = conn.execute(f"PRAGMA main.table_info({name})").fetchmany(MAX_COLUMNS + 1)
    if len(fields) > MAX_COLUMNS:
        raise ValueError(f"{name} exceeds {MAX_COLUMNS} columns")
    by_name = {row[1]: row for row in fields}
    findings: list[dict[str, Any]] = []
    for field, declared_type in spec.columns().items():
        actual = by_name.get(field)
        if actual is None:
            findings.append({"code": "missing_column", "table": name, "column": field})
            continue
        if actual[2].upper() != declared_type:
            findings.append({"code": "column_type", "table": name, "column": field,
                             "expected": declared_type, "actual": actual[2]})
        if bool(actual[3]) != (field in spec.not_null):
            findings.append({"code": "column_nullability", "table": name, "column": field})
    primary = tuple(row[1] for row in sorted(fields, key=lambda row: row[5]) if row[5])
    if primary != spec.primary:
        findings.append({"code": "primary_key", "table": name, "expected": list(spec.primary), "actual": list(primary)})
    return findings


def _value_check(field: str, declared_type: str, required: bool) -> str:
    allowed = {"": "'text'", "TEXT": "'text'", "INTEGER": "'integer'", "REAL": "'real','integer'"}[declared_type]
    if not required:
        allowed += ",'null'"
    checks = f"CASE WHEN typeof({field}) NOT IN ({allowed}) THEN typeof({field})"
    if field in JSON_FIELDS:
        shape = JSON_FIELDS[field]
        checks += f" WHEN {field} IS NULL THEN NULL WHEN NOT json_valid({field}) THEN 'invalid_json'"
        checks += f" WHEN json_type({field}) != '{shape}' THEN 'json_shape'"
    return checks + " ELSE NULL END"


def _scan_table(
    conn: sqlite3.Connection, name: str, spec: Table, limit: int,
) -> tuple[int, list[dict[str, Any]]]:
    assert name in V1 and 0 < limit <= MAX_ROWS
    columns = spec.columns()
    checks = [_value_check(field, kind, field in spec.primary or field in spec.not_null)
              for field, kind in columns.items()]
    sample = "CASE WHEN typeof(run_key)='text' THEN substr(run_key,1,128) END" if "run_key" in columns else "NULL"
    order = ",".join(spec.primary) or "rowid"
    cursor = conn.execute(f"SELECT {sample},{','.join(checks)} FROM {name} ORDER BY {order} LIMIT ?", (limit + 1,))
    findings: dict[tuple[str, str], dict[str, Any]] = {}
    count = 0
    for _ in range(limit + 1):
        row = cursor.fetchone()
        if row is None:
            break
        count += 1
        if count > limit:
            raise ValueError(f"{name} rows exceed limit {limit}")
        for field, failure in zip(columns, row[1:], strict=True):
            if failure is None:
                continue
            key = (field, failure)
            if key not in findings:
                findings[key] = {"code": "record_type", "table": name, "column": field,
                                 "actual": failure, "count": 0, "first_run_key": row[0]}
            findings[key]["count"] += 1
    assert 0 <= count <= limit
    return count, [findings[key] for key in sorted(findings)]


def _inspect(db: Path, limit: int) -> dict[str, Any]:
    if not db.is_file():
        raise ValueError(f"database not found: {db}")
    findings: list[dict[str, Any]] = []
    tables: dict[str, int | None] = {}
    with closing(store._readonly(db)) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        version = _version(conn)
        if version != str(SUPPORTED_VERSION) or version != str(store.SCHEMA_VERSION):
            findings.append({"code": "schema_version", "expected": str(SUPPORTED_VERSION), "actual": version})
        for name, spec in V1.items():
            errors = _table_findings(conn, name, spec)
            findings.extend(errors)
            tables[name] = None
            if not errors:
                count, record_errors = _scan_table(conn, name, spec, limit)
                tables[name] = count
                findings.extend(record_errors)
    return {"db": str(db.resolve()), "schema_version": version, "rows_checked": tables,
            "run_count": tables["runs"], "findings": findings, "ok": not findings}


def check_databases(databases: Sequence[Path], limit: int = DEFAULT_LIMIT) -> dict[str, Any]:
    if not 0 < len(databases) <= MAX_DATABASES:
        raise ValueError(f"expected 1 to {MAX_DATABASES} databases")
    if type(limit) is not int or not 0 < limit <= MAX_ROWS:
        raise ValueError(f"limit must be between 1 and {MAX_ROWS}")
    reports = [_inspect(db, limit) for db in databases]
    findings = sum(len(report["findings"]) for report in reports)
    return {"schema": SCHEMA, "supported_version": SUPPORTED_VERSION, "store_version": store.SCHEMA_VERSION,
            "databases_checked": len(reports), "findings_total": findings, "ok": findings == 0, "databases": reports}


def _format_text(report: dict[str, Any]) -> str:
    lines = [f"Schema guard: {'PASS' if report['ok'] else 'FAIL'}",
             f"Supported version: {report['supported_version']}; store version: {report['store_version']}",
             f"Databases: {report['databases_checked']}; findings: {report['findings_total']}"]
    for item in report["databases"]:
        lines.append(f"{item['db']}: version={item['schema_version']} runs={item['run_count']}")
        lines.extend(canon(finding) for finding in item["findings"])
    return "\n".join(lines)


def _write_report(out: Path, databases: Sequence[Path], rendered: str) -> None:
    assert 0 < len(databases) <= MAX_DATABASES
    for db in databases:
        resolved = db.resolve()
        for protected in (resolved, *(Path(str(resolved) + suffix) for suffix in ("-wal", "-shm", "-journal"))):
            if out.resolve() == protected or (out.exists() and protected.exists() and out.samefile(protected)):
                raise ValueError("output cannot overwrite the warehouse database or its sidecars")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(rendered + "\n", encoding="utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = check_databases(args.db, args.limit)
        rendered = canon(report) if args.json else _format_text(report)
        if args.out is None:
            print(rendered)
        else:
            _write_report(args.out, args.db, rendered)
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _dst_ingest(root: Path, db: Path, seed: int) -> None:
    rng = random.Random(seed)
    for index in range(2):
        trial = root / f"trial-{index}"
        (trial / "agent").mkdir(parents=True)
        result = {"trial_name": trial.name, "task_name": "demo", "id": f"run-{index}"}
        if index == 0:
            result.pop("id")
        trace = {"steps": [{"source": "user", "message": "Shared context " * 20},
                           {"source": "agent", "message": "Done", "metrics": {"prompt_tokens": rng.randrange(10, 100)}}]}
        (trial / "result.json").write_text(canon(result), encoding="utf-8")
        (trial / "agent" / "trajectory.json").write_text(canon(trace), encoding="utf-8")
        assert store.ingest_path(db, trial)["runs_ingested"] == 1
    assert store.ingest_path(db, root)["runs_ingested"] == 2
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("INSERT INTO events VALUES ((SELECT MIN(run_key) FROM runs),1,1.0,0.0,NULL,'start','{}')")
        conn.execute("INSERT INTO audits VALUES ((SELECT MIN(run_key) FROM runs),'judge','pass',1,0,0,NULL,'[]')")


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_faults(db: Path) -> None:
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE meta SET value='99' WHERE key='schema_version'")
        conn.execute("ALTER TABLE seats RENAME COLUMN model TO new_model")
        conn.execute("UPDATE runs SET tokens_in='not-an-int',flags_json='{}' WHERE label='trial-1'")
        conn.execute("UPDATE records SET suffix_text=x'CAFE' WHERE run_key=(SELECT run_key FROM runs WHERE label='trial-0')")
        conn.execute("UPDATE records SET phase='added' WHERE phase IS NULL")
    report = check_databases((db,))
    assert not report["ok"] and report["findings_total"] == 5
    findings = report["databases"][0]["findings"]
    assert {row["code"] for row in findings} == {"schema_version", "missing_column", "record_type"}
    issues = {row["column"]: row for row in findings if row["code"] == "record_type"}
    assert issues["tokens_in"]["actual"] == "text" and issues["tokens_in"]["count"] == 1
    assert issues["flags_json"]["actual"] == "json_shape"
    assert issues["suffix_text"]["actual"] == "blob" and issues["suffix_text"]["count"] == 2
    assert issues["tokens_in"]["first_run_key"] != issues["suffix_text"]["first_run_key"]
    assert report == check_databases((db,))


def _dst_cli(root: Path, clean: Path, faulty: Path) -> None:
    args = ["--db", str(clean), "--db", str(faulty)]
    report = check_databases((clean, faulty))
    assert not report["ok"] and report["databases_checked"] == 2
    assert report["databases"][0]["ok"] and not report["databases"][1]["ok"]
    assert _capture(["--db", str(clean), "--strict"])[0] == 0
    assert _capture([*args, "--json", "--strict"]) == (1, canon(report) + "\n", "")
    assert _capture([*args, "--json"]) == (0, canon(report) + "\n", "")
    code, text, errors = _capture(args)
    assert code == 0 and "Schema guard: FAIL" in text and not errors
    out = root / "nested" / "guard.json"
    assert _capture([*args, "--json", "--strict", "--out", str(out)]) == (1, "", "")
    assert out.read_text(encoding="utf-8") == canon(report) + "\n"
    code, text, errors = _capture(["--help"])
    assert code == 0 and "--db" in text and not errors
    for extra, message in ((["--limit", "0"], "limit must be"), (["--limit", "1"], "rows exceed"),
                           (["--out", str(clean)], "cannot overwrite"),
                           (["--db", str(root / "missing.db")], "database not found")):
        code, text, errors = _capture([*args, *extra])
        assert code == 2 and not text and message in errors
    code, text, errors = _capture([])
    assert code == 2 and not text and "--db" in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="schema-guard-", dir=root) as raw:
        scenario = Path(raw)
        clean, faulty = scenario / "clean.db", scenario / "faulty.db"
        _dst_ingest(scenario / "runs", clean, 19)
        _dst_ingest(scenario / "other", faulty, 41)
        with closing(sqlite3.connect(clean)) as conn, conn:
            conn.execute("ALTER TABLE records ADD COLUMN optional_note TEXT")
        original = clean.read_bytes()
        report = check_databases((clean, faulty))
        assert report["ok"] and report["findings_total"] == 0
        assert all(row["run_count"] == 2 for row in report["databases"])
        assert all(row["rows_checked"]["records"] == 4 for row in report["databases"])
        _dst_faults(faulty)
        before = faulty.read_bytes()
        _dst_cli(scenario, clean, faulty)
        assert clean.read_bytes() == original and faulty.read_bytes() == before


if __name__ == "__main__":
    raise SystemExit(main())
