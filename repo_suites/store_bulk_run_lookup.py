from __future__ import annotations

import argparse
import json
import random
import sqlite3
import tempfile
from collections.abc import Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from itertools import batched
from pathlib import Path
from typing import TypedDict
from unittest.mock import patch

from . import store
from .rt_common import canon
from .store_tied_timestamps import _protect_output

MAX_IDS = 1_000_000
MAX_MATCHED_ROWS = 1_000_000
RunIndex = dict[str, list[str] | None]


class Match(TypedDict):
    run_id: str
    run_keys: list[str]


class LookupReport(TypedDict):
    ok: bool
    bind_limit: int
    batch_count: int
    matches: list[Match]
    missing_ids: list[str]


def _index_ids(run_ids: Sequence[str]) -> RunIndex:
    if isinstance(run_ids, (str, bytes)) or not isinstance(run_ids, Sequence):
        raise ValueError("run ids must be a sequence of text values")
    if len(run_ids) > MAX_IDS:
        raise ValueError(f"at most {MAX_IDS} run ids are allowed per lookup")
    keys: RunIndex = {}
    for run_id in run_ids:
        if type(run_id) is not str:
            raise ValueError("every run id must be text")
        keys[run_id] = None
    return keys


def _select_batch(
    conn: sqlite3.Connection, batch: tuple[str, ...], keys: RunIndex, seen: int
) -> int:
    assert len(batch) > 0 and 0 <= seen <= MAX_MATCHED_ROWS
    marks = "?," * (len(batch) - 1) + "?"
    for run_id, run_key in conn.execute(f"SELECT run_id, run_key FROM runs WHERE run_id IN ({marks})", batch):
        seen += 1
        if seen > MAX_MATCHED_ROWS:
            raise ValueError(f"lookup matches more than {MAX_MATCHED_ROWS} runs")
        if type(run_id) is not str or type(run_key) is not str:
            raise ValueError("store holds a run with a run id or run key that is not text")
        group = keys[run_id]
        if group is None:
            keys[run_id] = [run_key]
        else:
            group.append(run_key)
    return seen


def lookup_runs(conn: sqlite3.Connection, run_ids: Sequence[str]) -> LookupReport:
    keys = _index_ids(run_ids)
    limit = conn.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER)
    assert limit >= 0
    if keys and limit == 0:
        raise ValueError("the SQLite variable limit is 0, so no run id can be bound")
    batches = 0
    seen = 0
    for batch in batched(keys, min(limit, len(keys)) or 1):
        seen = _select_batch(conn, batch, keys, seen)
        batches += 1
    matches: list[Match] = []
    missing: list[str] = []
    for run_id, run_keys in keys.items():
        if run_keys is None:
            missing.append(run_id)
        else:
            run_keys.sort()
            matches.append({"run_id": run_id, "run_keys": run_keys})
    assert len(matches) + len(missing) == len(keys)
    return {
        "ok": not missing,
        "bind_limit": limit,
        "batch_count": batches,
        "matches": matches,
        "missing_ids": missing,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.store_bulk_run_lookup",
        description="Look up many run ids (the runs.run_id column) in a store, in batches sized by the SQLite "
        "variable limit, and list every run key for each id in the order requested.",
    )
    parser.add_argument("--db", required=True, type=Path, help="run store; it is opened read-only")
    parser.add_argument("run_ids", nargs="+", metavar="RUN_ID", help="run id to look up; repeats are ignored")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 if any run id is missing")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _lookup_db(db: Path, ids: Sequence[str]) -> LookupReport:
    with closing(store._readonly(db)) as conn:
        conn.execute("BEGIN")
        return lookup_runs(conn, ids)


def format_text(report: LookupReport) -> str:
    lines = [
        f"Run lookup: matched={len(report['matches'])} missing={len(report['missing_ids'])} "
        f"batches={report['batch_count']} bind_limit={report['bind_limit']} ok={report['ok']}"
    ]
    lines.extend(f"MATCH {canon(row['run_id'])} {canon(row['run_keys'])}" for row in report["matches"])
    lines.extend(f"MISSING {canon(run_id)}" for run_id in report["missing_ids"])
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.out is not None:
            _protect_output(args.db, args.out)
        report = _lookup_db(args.db, args.run_ids)
        rendered = canon(report) if args.json else format_text(report)
        if args.out is None:
            print(rendered)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


_DST_ROWS = (("k-b", "r1"), ("k-a", "r1"), ("k-q", "it's"), ("k-z", "r2"), ("no-id", None))
_DST_IDS = ("label", "k-a", "r1", "absent", "it's", "r2", "r1")


def _dst_expected(ids: Sequence[str], limit: int) -> LookupReport:
    unique = dict.fromkeys(ids)
    matches: list[Match] = []
    missing: list[str] = []
    for run_id in unique:
        run_keys = sorted(key for key, stored_id in _DST_ROWS if stored_id == run_id)
        if run_keys:
            matches.append({"run_id": run_id, "run_keys": run_keys})
        else:
            missing.append(run_id)
    return {
        "matches": matches, "missing_ids": missing, "ok": not missing, "bind_limit": limit,
        "batch_count": (len(unique) + limit - 1) // limit if unique else 0,
    }


def _dst_batches(db: Path) -> None:
    rng = random.Random(2027)
    with closing(store._readonly(db)) as conn:
        statements: list[str] = []
        conn.set_trace_callback(statements.append)
        for limit in (1, 2, 3, 5, 6, 100):
            conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, limit)
            for ids in (_DST_IDS, _DST_IDS[:limit], rng.choices(_DST_IDS, k=15), ()):
                statements.clear()
                expected = _dst_expected(ids, limit)
                assert lookup_runs(conn, ids) == expected, (ids, limit)
                assert sum(sql.startswith("SELECT") for sql in statements) == expected["batch_count"]
        conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 0)
        statements.clear()
        assert lookup_runs(conn, ()) == _dst_expected((), 0) and not statements
        try:
            lookup_runs(conn, ("r1",))
        except ValueError as exc:
            assert "limit is 0" in str(exc)
        else:
            raise AssertionError("lookup reported results with no available binds")


def _dst_call(argv: Sequence[str]) -> tuple[int, str, str]:
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_cli(db: Path) -> None:
    base = ("--db", str(db))
    code, help_text, errors = _dst_call(("--help",))
    assert code == 0 and not errors and "--strict" in help_text
    with closing(store._readonly(db)) as conn:
        limit = conn.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER)
    expected = _dst_expected(_DST_IDS, limit)
    report = canon(expected) + "\n"
    assert _dst_call((*base, "--json", *_DST_IDS)) == (0, report, "")
    assert _dst_call((*base, "--strict", "--json", *_DST_IDS)) == (1, report, "")
    code, text, errors = _dst_call((*base, "--strict", "it's", "r1"))
    assert code == 0 and errors == "" and 'MATCH "r1" ["k-a","k-b"]' in text
    out = db.parent / "nested" / "report.json"
    assert _dst_call((*base, "--out", str(out), "--json", *_DST_IDS)) == (0, "", "")
    assert out.read_text(encoding="utf-8") == report
    alias = db.with_suffix(".alias")
    alias.hardlink_to(db)
    absent = db.with_suffix(".absent")
    for args in ((*base, "--out", str(alias), "r1"), ("--db", str(absent), "r1"), base):
        code, text, errors = _dst_call(args)
        assert code == 2 and not text and "error:" in errors
    assert not absent.exists()


def _dst_interleave(db: Path, *, abort: bool) -> None:
    readonly = store._readonly
    count = 0
    out = db.with_suffix(".json")
    with closing(sqlite3.connect(db)) as writer:
        def trace(sql: str) -> None:
            nonlocal count
            if sql.startswith("SELECT"):
                count += 1
                if count == 2 and not abort:
                    with writer:
                        writer.execute("UPDATE runs SET run_id='absent' WHERE run_id='r2'")

        def opened(path: Path) -> sqlite3.Connection:
            conn = readonly(path)
            conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 2)
            conn.set_trace_callback(trace)
            if abort:
                conn.set_progress_handler(lambda: int(count == 2), 1)
            return conn

        with patch.object(store, "_readonly", opened):
            code, text, errors = _dst_call(("--db", str(db), "--json", "--out", str(out), *_DST_IDS))
        if abort:
            assert count == 2 and code == 2 and "interrupted" in errors and not text
            assert not out.exists()
        else:
            assert count == 3 and code == 0 and not text and not errors
            assert writer.execute("SELECT run_id FROM runs WHERE run_key='k-z'").fetchone() == ("absent",)
            assert json.loads(out.read_text(encoding="utf-8")) == _dst_expected(_DST_IDS, 2)


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="rs-bulk-run-lookup-", dir=root) as raw:
        db = Path(raw) / "runs.db"
        with closing(sqlite3.connect(db)) as conn, conn:
            assert conn.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
            store._init_db(conn)
            conn.executemany("INSERT INTO runs(run_key, run_id, label) VALUES (?, ?, 'label')", _DST_ROWS)
        _dst_batches(db)
        _dst_cli(db)
        _dst_interleave(db, abort=True)
        _dst_interleave(db, abort=False)


if __name__ == "__main__":
    raise SystemExit(main())
