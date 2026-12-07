from __future__ import annotations

import argparse
import json
import sqlite3
import tempfile
from collections.abc import Sequence
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from typing import TypedDict
from unittest.mock import patch

from .rt_common import canon

_STEPS = (
    ("fts5_create", "CREATE VIRTUAL TABLE docs USING fts5(body)", None),
    ("fts5_insert", "INSERT INTO docs VALUES ('capability alpha'), ('distractor beta')", None),
    (
        "fts5_search",
        "SELECT snippet(docs, 0, '[', ']', '…', 24) FROM docs WHERE docs MATCH 'alpha' "
        "ORDER BY rank, rowid LIMIT 2",
        ("capability [alpha]",),
    ),
    ("upsert_create", "CREATE TABLE items(id INTEGER PRIMARY KEY, value TEXT NOT NULL)", None),
    ("upsert_insert", "INSERT INTO items VALUES (1, 'before')", None),
    (
        "upsert_update",
        "INSERT INTO items VALUES (1, 'after') ON CONFLICT(id) DO UPDATE SET value = excluded.value",
        None,
    ),
    ("upsert_verify", "SELECT id, value FROM items LIMIT 2", (1, "after")),
)


class _Report(TypedDict):
    schema: int
    sqlite_version: str
    ok: bool
    failed_operation: str | None
    error: str | None


def _fail(report: _Report, operation: str, error: str | Exception) -> None:
    message = str(error) or type(error).__name__
    if report["ok"]:
        report["ok"] = False
        report["failed_operation"] = operation
        report["error"] = message
    else:
        report["error"] = f"{report['error']}; {operation}: {message}"


def _run_steps(connection: sqlite3.Connection, report: _Report) -> None:
    for operation, sql, expected in _STEPS:
        try:
            cursor = connection.execute(sql)
            if expected is not None:
                rows = cursor.fetchmany(2)
                if rows != [expected]:
                    _fail(report, operation, f"expected one row {expected!r}, got {rows!r}")
                    return
        except sqlite3.Error as exc:
            _fail(report, operation, exc)
            return


def _probe_database(path: Path, report: _Report) -> None:
    try:
        connection = sqlite3.connect(path, isolation_level=None)
    except sqlite3.Error as exc:
        _fail(report, "open_database", exc)
        return
    try:
        _run_steps(connection, report)
    finally:
        try:
            connection.close()
        except sqlite3.Error as exc:
            _fail(report, "close_database", exc)


def probe(temp_dir: Path | None = None) -> _Report:
    report: _Report = {
        "schema": 1,
        "sqlite_version": sqlite3.sqlite_version,
        "ok": True,
        "failed_operation": None,
        "error": None,
    }
    try:
        temporary = tempfile.TemporaryDirectory(prefix="sqlite-capability-", dir=temp_dir)
    except (OSError, ValueError) as exc:
        _fail(report, "prepare_temp_dir", exc)
        return report
    try:
        _probe_database(Path(temporary.name) / "probe.sqlite3", report)
    finally:
        try:
            temporary.cleanup()
        except OSError as exc:
            _fail(report, "cleanup_temp_dir", exc)
    return report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.sqlite_capability_probe",
        description="Check FTS5 search and conflict updates in a disposable SQLite database.",
    )
    parser.add_argument("--temp-dir", type=Path, help="Create the temporary database under this directory.")
    parser.add_argument("--json", action="store_true", help="Emit canonical JSON.")
    parser.add_argument("--out", type=Path, help="Also write the report to this file.")
    parser.add_argument("--strict", action="store_true", help="Exit 1 if an operation fails.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    report = probe(args.temp_dir)
    if args.json:
        text = canon(report)
    elif report["ok"]:
        text = f"SQLite {report['sqlite_version']}: FTS5 search and conflict update passed"
    else:
        text = f"SQLite {report['sqlite_version']}: {report['failed_operation']} failed: {report['error']}"
    if args.out is not None:
        try:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
        except OSError as exc:
            parser.error(f"cannot write report: {exc}")
    print(text)
    return int(args.strict and not report["ok"])


def _dst_cli(argv: Sequence[str], expected: int) -> str:
    with redirect_stdout(StringIO()) as output:
        code = main(argv)
    assert code == expected, (argv, code, output.getvalue())
    return output.getvalue()


def _dst_report(rendered: str, operation: str | None) -> None:
    report = json.loads(rendered)
    assert rendered == canon(report) + "\n"
    assert report["schema"] == 1 and report["sqlite_version"] == sqlite3.sqlite_version
    assert report["ok"] is (operation is None)
    assert report["failed_operation"] == operation, report
    if operation is None:
        assert report["error"] is None
    else:
        assert isinstance(report["error"], str) and report["error"].strip(), report


def _dst_clean(sentinel: Path) -> None:
    assert tuple(sentinel.parent.iterdir()) == (sentinel,)
    assert sentinel.read_bytes() == b"untouched"


def _dst_fault(sentinel: Path, action: int, name: str, response: int, operation: str) -> None:
    real_connect = sqlite3.connect
    connections: list[sqlite3.Connection] = []

    def authorize(code: int, arg1: str | None, arg2: str | None, db: str | None, source: str | None) -> int:
        if code == action and (arg2 if code == sqlite3.SQLITE_FUNCTION else arg1) == name:
            return response
        return sqlite3.SQLITE_OK

    def connect(path: Path, *, isolation_level: None) -> sqlite3.Connection:
        assert path.parent.parent == sentinel.parent and path != sentinel
        connection = real_connect(path, isolation_level=isolation_level)
        connection.set_authorizer(authorize)
        connections.append(connection)
        return connection

    argv = ("--temp-dir", str(sentinel.parent))
    with patch.object(sqlite3, "connect", connect):
        _dst_report(_dst_cli((*argv, "--strict", "--json"), 1), operation)
        _dst_clean(sentinel)
        assert operation in _dst_cli(argv, 0)
        _dst_clean(sentinel)
    assert len(connections) == 2
    for connection in connections:
        try:
            connection.execute("SELECT 1")
        except sqlite3.ProgrammingError:
            continue
        raise AssertionError("probe left its SQLite connection open")


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with redirect_stdout(StringIO()) as output:
        try:
            main(["--help"])
        except SystemExit as exc:
            assert exc.code == 0
        else:
            raise AssertionError("--help did not exit")
    assert all(flag in output.getvalue() for flag in ("--strict", "--temp-dir", "--json", "--out"))
    with tempfile.TemporaryDirectory(dir=root) as directory:
        fixture = Path(directory)
        parent = fixture / "parent"
        parent.mkdir()
        sentinel = parent / "probe.sqlite3"
        sentinel.write_bytes(b"untouched")
        argv = ("--temp-dir", str(parent), "--strict")
        target = fixture / "nested" / "report"
        text = _dst_cli((*argv, "--out", str(target)), 0)
        assert "FTS5" in text and "conflict update" in text and text == target.read_text(encoding="utf-8")
        rendered = _dst_cli((*argv, "--json", "--out", str(target)), 0)
        _dst_report(rendered, None)
        assert target.read_bytes() == rendered.encode("utf-8")
        _dst_report(_dst_cli(("--temp-dir", str(sentinel), "--strict", "--json"), 1), "prepare_temp_dir")
        _dst_clean(sentinel)
        _dst_fault(sentinel, sqlite3.SQLITE_CREATE_VTABLE, "docs", sqlite3.SQLITE_DENY, "fts5_create")
        _dst_fault(sentinel, sqlite3.SQLITE_FUNCTION, "match", sqlite3.SQLITE_DENY, "fts5_search")
        _dst_fault(sentinel, sqlite3.SQLITE_UPDATE, "items", sqlite3.SQLITE_DENY, "upsert_update")
        _dst_fault(sentinel, sqlite3.SQLITE_UPDATE, "items", sqlite3.SQLITE_IGNORE, "upsert_verify")


if __name__ == "__main__":
    raise SystemExit(main())
