from __future__ import annotations

import argparse
import json
import random
import sqlite3
import tempfile
from collections.abc import Iterable, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from . import rt_common, store
from .rt_common import canon, sha256_text

SCHEMA = 1
MAX_ROWS = 5_000_000
DEFAULT_LIMIT = 1_000_000
TABLES = ("runs", "seats", "events", "records", "records_fts", "prefixes", "audits")
CODES = ("orphan", "truncation", "hash_mismatch", "metadata_mismatch", "database_corrupt")
Finding = dict[str, str]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.store_fsck",
        description="Check run-store integrity without repairing or modifying the database.",
    )
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help="maximum rows per table; fail if exceeded")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--strict", action="store_true", help="exit 1 if any integrity finding exists")
    parser.add_argument("--out", type=Path)
    return parser


def _finding(code: str, table: str, key: Any, detail: str) -> Finding:
    assert code in CODES and detail
    return {"code": code, "table": table, "key": str(key), "detail": detail}


def _counts(conn: sqlite3.Connection, limit: int) -> dict[str, int]:
    version = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    if version != (str(store.SCHEMA_VERSION),):
        raise ValueError("unsupported run-store schema version")
    counts = {}
    for table in TABLES:
        count, = conn.execute(f"SELECT COUNT(*) FROM (SELECT 1 FROM {table} LIMIT ?)", (limit + 1,)).fetchone()
        if count > limit:
            raise ValueError(f"{table} rows exceed limit {limit}")
        counts[table] = count
    return counts


def _orphans(conn: sqlite3.Connection, findings: list[Finding]) -> None:
    for table, column in (("records", "at"), ("seats", "seat"), ("events", "seq"), ("audits", "judge")):
        rows = conn.execute(f"""
            SELECT child.run_key, child.{column} FROM {table} AS child
            WHERE NOT EXISTS (SELECT 1 FROM runs WHERE runs.run_key=child.run_key)
        """)
        for run_key, item in rows:
            findings.append(_finding("orphan", table, f"{run_key}/{item}", "missing parent run"))
    for digest, in conn.execute("""
        SELECT digest FROM prefixes WHERE NOT EXISTS (SELECT 1 FROM records WHERE prefix_digest=digest)
    """):
        findings.append(_finding("orphan", "prefixes", digest, "unreferenced prefix"))
    for run_key, at in conn.execute("""
        SELECT run_key, at FROM records WHERE prefix_digest IS NOT NULL
        AND NOT EXISTS (SELECT 1 FROM prefixes WHERE digest=prefix_digest)
    """):
        findings.append(_finding("orphan", "records", f"{run_key}/{at}", "missing referenced prefix"))


def _size_finding(table: str, key: Any, name: str, expected: Any, actual: int) -> Finding | None:
    if type(expected) is not int or expected < 0:
        return _finding("metadata_mismatch", table, key, f"invalid {name}")
    if expected == actual:
        return None
    code = "truncation" if actual < expected else "metadata_mismatch"
    return _finding(code, table, key, f"{name}: expected {expected}, observed {actual}")


def _prefixes(conn: sqlite3.Connection, findings: list[Finding]) -> None:
    for digest, text, size in conn.execute("SELECT digest,text,bytes FROM prefixes"):
        if not isinstance(text, str):
            findings.append(_finding("metadata_mismatch", "prefixes", digest, "prefix is not text"))
            continue
        if sha256_text(text)[:12] != digest:
            findings.append(_finding("hash_mismatch", "prefixes", digest, "prefix SHA-256 digest differs"))
        issue = _size_finding("prefixes", digest, "bytes", size, len(text.encode("utf-8")))
        if issue is not None:
            findings.append(issue)


def _fts(conn: sqlite3.Connection, findings: list[Finding]) -> None:
    for rowid, in conn.execute("""
        SELECT f.rowid FROM records_fts f WHERE NOT EXISTS (SELECT 1 FROM records r WHERE r.rowid=f.rowid)
    """):
        findings.append(_finding("orphan", "records_fts", rowid, "missing parent record"))
    for run_key, at, missing, shorter in conn.execute("""
        SELECT r.run_key, r.at, f.rowid IS NULL,
            length(CAST(f.content AS BLOB)) < length(CAST(COALESCE(p.text,'') || r.suffix_text AS BLOB))
        FROM records r LEFT JOIN records_fts f ON f.rowid=r.rowid
        LEFT JOIN runs u ON u.run_key=r.run_key LEFT JOIN prefixes p ON p.digest=r.prefix_digest
        WHERE f.rowid IS NULL OR f.run_key IS NOT r.run_key OR f.at IS NOT r.at
            OR f.kind IS NOT r.kind OR f.seat IS NOT r.seat OR f.label IS NOT u.label
            OR f.content IS NOT (COALESCE(p.text,'') || r.suffix_text)
    """):
        code = "truncation" if missing or shorter else "metadata_mismatch"
        findings.append(_finding(code, "records_fts", f"{run_key}/{at}", "missing or inconsistent indexed record"))


def _trace_sizes(conn: sqlite3.Connection, findings: list[Finding]) -> None:
    rows = conn.execute("""
        WITH sizes AS (
            SELECT r.run_key, SUM(length(CAST(r.suffix_text AS BLOB))) AS suffix_bytes,
                SUM(COALESCE(length(CAST(p.text AS BLOB)),0)) AS prefix_bytes
            FROM records r LEFT JOIN prefixes p ON r.prefix_digest=p.digest GROUP BY r.run_key
        ), owners AS (
            SELECT prefix_digest, MIN(u.rowid) AS owner FROM records r JOIN runs u USING(run_key)
            WHERE prefix_digest IS NOT NULL GROUP BY prefix_digest
        ), charges AS (
            SELECT owner, SUM(length(CAST(p.text AS BLOB))) AS size FROM owners JOIN prefixes p
            ON p.digest=prefix_digest GROUP BY owner
        )
        SELECT u.run_key, raw_trace_bytes, stored_trace_bytes,
            COALESCE(s.suffix_bytes,0)+COALESCE(s.prefix_bytes,0),
            COALESCE(s.suffix_bytes,0)+COALESCE(c.size,0)
        FROM runs u LEFT JOIN sizes s USING(run_key) LEFT JOIN charges c ON u.rowid=c.owner
    """)
    for key, raw, stored, actual_raw, actual_stored in rows:
        for name, expected, actual in (("raw_trace_bytes", raw, actual_raw), ("stored_trace_bytes", stored, actual_stored)):
            issue = _size_finding("runs", key, name, expected, actual)
            if issue is not None:
                findings.append(issue)


def _event_head(rows: Iterable[tuple[Any, ...]]) -> tuple[str, str]:
    head = ""
    for expected, (seq, ts, seat, kind, detail) in enumerate(rows, start=1):
        if type(seq) is not int or seq != expected:
            return "", "truncation"
        try:
            data = json.loads(detail)
            if not isinstance(data, dict) or not isinstance(kind, str) or not kind:
                return "", "metadata_mismatch"
            if seat is not None and not isinstance(seat, str):
                return "", "metadata_mismatch"
            if not isinstance(ts, (int, float)):
                return "", "metadata_mismatch"
            head = rt_common.entry_hash({
                "seq": seq, "ts": ts, "kind": kind, "seat": seat, "data": data,
                "prev_hash": head or rt_common.GENESIS,
            })
        except (TypeError, ValueError, OverflowError):
            return "", "metadata_mismatch"
    return head, ""


def _events(conn: sqlite3.Connection, findings: list[Finding]) -> None:
    for run_key, head in conn.execute("SELECT run_key,wal_head FROM runs"):
        rows = conn.execute("""
            SELECT seq,ts,seat,kind,detail_json FROM events WHERE run_key=? ORDER BY seq
        """, (run_key,))
        computed, error = _event_head(rows)
        if error:
            findings.append(_finding(error, "events", run_key, "invalid event sequence or payload"))
        elif not computed and head:
            findings.append(_finding("truncation", "events", run_key, "WAL head exists but events are missing"))
        elif computed != head:
            findings.append(_finding("hash_mismatch", "events", run_key, "reconstructed WAL head differs"))


def _check_database(conn: sqlite3.Connection, limit: int, findings: list[Finding]) -> dict[str, int]:
    conn.execute("PRAGMA query_only=ON")
    conn.execute("BEGIN")
    physical = conn.execute("PRAGMA quick_check(100)").fetchall()
    if physical != [("ok",)]:
        findings.append(_finding("database_corrupt", "database", "", "SQLite quick_check failed"))
        return {}
    counts = _counts(conn, limit)
    _orphans(conn, findings)
    _prefixes(conn, findings)
    _fts(conn, findings)
    _trace_sizes(conn, findings)
    _events(conn, findings)
    return counts


def check_store(db_path: Path, limit: int = DEFAULT_LIMIT) -> dict[str, Any]:
    assert isinstance(db_path, Path)
    if type(limit) is not int or not 0 < limit <= MAX_ROWS:
        raise ValueError(f"limit must be between 1 and {MAX_ROWS}")
    db_path = db_path.resolve()
    if not db_path.is_file():
        raise ValueError(f"database not found: {db_path}")
    findings: list[Finding] = []
    counts: dict[str, int] = {}
    try:
        with closing(store._readonly(db_path)) as conn:
            counts = _check_database(conn, limit, findings)
    except sqlite3.DatabaseError as exc:
        findings.append(_finding("database_corrupt", "database", "", type(exc).__name__))
    findings.sort(key=lambda item: (item["code"], item["table"], item["key"], item["detail"]))
    totals = dict.fromkeys(CODES, 0)
    for issue in findings:
        totals[issue["code"]] += 1
    assert sum(totals.values()) == len(findings)
    return {
        "schema": SCHEMA, "db": str(db_path), "healthy": not findings, "rows": counts,
        **totals, "findings_total": len(findings), "findings": findings,
    }


def _format_human(report: dict[str, Any]) -> str:
    lines = [f"Database: {report['db']}", f"Findings: {report['findings_total']}"]
    lines.extend(f"{table}: {count} rows" for table, count in report["rows"].items())
    lines.extend(f"{code}: {report[code]}" for code in CODES)
    lines.extend(canon(issue) for issue in report["findings"])
    return "\n".join(lines)


def _protect_output(db: Path, output: Path) -> None:
    db, output = db.resolve(), output.resolve()
    for protected in (db, *(Path(str(db) + suffix) for suffix in ("-wal", "-shm", "-journal"))):
        if output == protected or (output.exists() and protected.exists() and output.samefile(protected)):
            raise ValueError("output cannot overwrite the store database or its sidecars")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.out is not None:
            _protect_output(args.db, args.out)
        report = check_store(args.db, args.limit)
        rendered = canon(report) if args.json else _format_human(report)
        if args.out is None:
            print(rendered)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["healthy"])


def _dst_native(root: Path, seed: int) -> Path:
    rng = random.Random(seed)
    path = root / "native"
    path.mkdir()
    prev = rt_common.GENESIS
    lines = []
    for seq, kind in enumerate(("world_started", "task_done", "world_closed"), start=1):
        row = rt_common.make_row(prev, seq, 10.0 + seq, kind, None if seq != 2 else "solo", {
            "task": "dst", "mode": "solo", "seats": ["solo"], "nonce": rng.randrange(1000),
        })
        prev = row["entry_hash"]
        lines.append(canon(row))
    (path / "events.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    prefix = "Repeated system prompt é " * 12 + str(seed)
    logs = [
        {"type": "message_end", "message": {"role": "assistant", "content": prefix + suffix}}
        for suffix in (" alpha", " beta")
    ]
    (path / "solo.stdout.log").write_text("\n".join(map(canon, logs)) + "\n", encoding="utf-8")
    return path


def _dst_seed(root: Path, seed: int) -> Path:
    native = _dst_native(root, seed)
    db = root / "store.db"
    store.ingest_path(db, native)
    second = root / "harbor"
    (second / "agent").mkdir(parents=True)
    (second / "result.json").write_text(canon({
        "task_name": "dst", "trial_name": "harbor", "verifier_result": {"rewards": {"reward": 1.0}},
    }), encoding="utf-8")
    (second / "agent" / "trajectory.json").write_text(canon({"steps": [
        {"step_id": 1, "source": "user", "message": "inspect the run"},
        {"step_id": 2, "source": "agent", "message": "done"},
    ]}), encoding="utf-8")
    store.ingest_path(db, second)
    store.ingest_path(db, native)
    return db


def _dst_capture(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_cli(db: Path, root: Path, expected: int) -> None:
    args = ["--db", str(db)]
    report = check_store(db)
    code, text, error = _dst_capture([*args, "--strict", "--json"])
    assert code == expected and not error and text == canon(report) + "\n"
    code, text, error = _dst_capture(args)
    assert code == 0 and not error and f"Findings: {report['findings_total']}" in text
    target = root / "output" / "fsck.json"
    assert _dst_capture([*args, "--json", "--strict", "--out", str(target)]) == (expected, "", "")
    assert target.read_text(encoding="utf-8") == canon(report) + "\n"
    code, help_text, error = _dst_capture(["--help"])
    assert code == 0 and "--db" in help_text and "--strict" in help_text and not error
    for invalid in ([], [*args, "--limit", "0"], [*args, "--limit", "1"], [*args, "--out", str(db)],
                    [*args, "--out", str(db) + "-wal"], ["--db", str(root / "missing.db")]):
        code, text, error = _dst_capture(invalid)
        assert code == 2 and not text and "error:" in error and "Traceback" not in error


def _dst_faults(db: Path) -> None:
    with closing(sqlite3.connect(db)) as conn, conn:
        digest, text = conn.execute("SELECT digest,text FROM prefixes LIMIT 1").fetchone()
        conn.execute("UPDATE prefixes SET text=? WHERE digest=?", ("X" + text[1:], digest))
        conn.execute("INSERT INTO prefixes VALUES (?,?,?)", (sha256_text("unused")[:12], "unused", 6))
        conn.execute("INSERT INTO audits(run_key,judge) VALUES ('absent','judge')")
        conn.execute("DELETE FROM records_fts WHERE rowid=(SELECT MIN(rowid) FROM records_fts)")
        conn.execute("DELETE FROM events WHERE seq=2")
    report = check_store(db)
    assert not report["healthy"] and report["orphan"] == 2
    assert report["hash_mismatch"] == 1 and report["truncation"] >= 2
    assert {("prefixes", "hash_mismatch"), ("audits", "orphan"), ("records_fts", "truncation"),
            ("events", "truncation")} <= {(row["table"], row["code"]) for row in report["findings"]}
    assert report == check_store(db)


def _dst_isolated(root: Path, clean: bytes) -> None:
    cases = (
        ("DELETE FROM prefixes", "records", "orphan"),
        ("DELETE FROM records WHERE rowid=(SELECT MIN(rowid) FROM records)", "runs", "truncation"),
        ("UPDATE events SET detail_json='{}' WHERE seq=2", "events", "hash_mismatch"),
        ("UPDATE prefixes SET text=substr(text,1,1)", "prefixes", "truncation"),
        ("INSERT INTO records_fts(run_key,content) VALUES ('missing','unused')", "records_fts", "orphan"),
    )
    for index, (sql, table, code) in enumerate(cases):
        path = root / f"fault-{index}.db"
        path.write_bytes(clean)
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute(sql)
        dirty = path.read_bytes()
        report = check_store(path)
        assert not report["healthy"], report
        assert any(row["table"] == table and row["code"] == code for row in report["findings"]), report
        assert path.read_bytes() == dirty


def _dst_truncated(db: Path, root: Path) -> None:
    path = root / "truncated.db"
    data = db.read_bytes()
    path.write_bytes(data[: len(data) // 2])
    original = path.read_bytes()
    report = check_store(path)
    assert not report["healthy"] and report["database_corrupt"] == 1
    assert original == path.read_bytes()
    code, output, error = _dst_capture(["--db", str(path), "--strict", "--json"])
    assert code == 1 and not error and output == canon(report) + "\n"


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    for seed in (7, 29):
        with tempfile.TemporaryDirectory(prefix=f"store-fsck-{seed}-", dir=root) as raw:
            scenario = Path(raw)
            db = _dst_seed(scenario, seed)
            clean = db.read_bytes()
            report = check_store(db)
            assert report["healthy"] and report["findings_total"] == 0, report
            assert report["rows"]["runs"] == 2 and report["rows"]["prefixes"] > 0
            _dst_cli(db, scenario, 0)
            assert db.read_bytes() == clean
            _dst_isolated(scenario, clean)
            _dst_faults(db)
            dirty = db.read_bytes()
            _dst_cli(db, scenario, 1)
            assert db.read_bytes() == dirty
            _dst_truncated(db, scenario)


if __name__ == "__main__":
    raise SystemExit(main())
