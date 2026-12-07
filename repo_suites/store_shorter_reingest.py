from __future__ import annotations

import argparse
import json
import sqlite3
import tempfile
from collections import Counter
from collections.abc import Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

from . import store
from .rt_common import GENESIS, canon, make_row
from .trace_audit import UNTRUSTED

_WAL = (
    ("world_started", None, {"task": "shorter-reingest", "mode": "solo", "seats": ["solo"]}),
    ("send", "solo", {"text": "send"}),
    ("recv", "solo", {"text": "recv"}),
    ("world_closed", None, {"refs": {}}),
)
_EVENT_IDS = {
    "seat-log": ("plan", "inspect", "verify", "finish"),
    "wal": tuple(kind for kind, _, _ in _WAL),
}
_TABLES = ("meta", "runs", "seats", "events", "records", "records_fts", "prefixes", "audits")
_MAX_ROWS = 128
type Snapshot = dict[str, Counter[sqlite3.Row]]


def _fixture(root: Path, trace: str) -> tuple[Path, list[str]]:
    run = root / "run"
    run.mkdir()
    previous = GENESIS
    lines = []
    for seq, (kind, seat, data) in enumerate(_WAL, 1):
        row = make_row(previous, seq, float(seq), kind, seat, data)
        lines.append(canon(row) + "\n")
        previous = row["entry_hash"]
    wal = run / "events.jsonl"
    if trace == "wal":
        return wal, lines
    assert trace == "seat-log"
    wal.write_text("".join(lines), encoding="utf-8")
    return run / "solo.stdout.log", [name + "\n\n" for name in _EVENT_IDS[trace]]


def _snapshot(db: Path) -> Snapshot:
    snapshot = {}
    with closing(store._readonly(db)) as conn:
        conn.row_factory = sqlite3.Row
        for table in _TABLES:
            columns = "*" if table != "runs" else ",".join(
                name for name in store._RUN_FIELDS if name != "ingested_at"
            )
            rows = conn.execute(f"SELECT {columns} FROM {table} LIMIT ?", (_MAX_ROWS + 1,))
            counts = Counter(rows)
            assert counts.total() <= _MAX_ROWS, table
            snapshot[table] = counts
    return snapshot


def _persisted_ids(snapshot: Snapshot, trace: str) -> set[str]:
    if trace == "wal":
        names = {canon({"kind": kind, "seat": seat, "data": data}): kind for kind, seat, data in _WAL}
        found = {row["kind"] for row in snapshot["events"]}
    else:
        names = {UNTRUSTED + name: name for name in _EVENT_IDS[trace]}
        found = set()
    for table, field in (("records", "suffix_text"), ("records_fts", "content")):
        for row in snapshot[table]:
            if (name := names.get(row[field])) is not None:
                found.add(name)
    return found


def _keys(snapshot: Snapshot) -> list[str]:
    return sorted(row["run_key"] for row in snapshot["runs"])


def _counts(snapshot: Snapshot) -> dict[str, int]:
    return {table: rows.total() for table, rows in snapshot.items()}


def _probe(root: Path, trace: str, keep: int) -> dict[str, Any]:
    ids = _EVENT_IDS[trace]
    assert 0 < keep < len(ids)
    path, lines = _fixture(root, trace)
    assert len(lines) == len(ids)
    reingested_db = root / "reingested.db"
    fresh_db = root / "fresh.db"
    path.write_text("".join(lines), encoding="utf-8")
    store.ingest_path(reingested_db, path.parent)
    full = _snapshot(reingested_db)
    if _persisted_ids(full, trace) != set(ids):
        raise ValueError("original ingest does not contain the full fixture")
    path.write_text("".join(lines[:keep]), encoding="utf-8")
    store.ingest_path(reingested_db, path.parent)
    store.ingest_path(fresh_db, path.parent)
    reingested = _snapshot(reingested_db)
    fresh = _snapshot(fresh_db)
    if _persisted_ids(fresh, trace) != set(ids[:keep]):
        raise ValueError("fresh ingest does not match the retained fixture events")
    changed = [table for table in _TABLES if reingested[table] != fresh[table]]
    persisted = _persisted_ids(reingested, trace)
    stale = [event_id for event_id in ids[keep:] if event_id in persisted]
    return {
        "ok": not changed and not stale,
        "trace": trace,
        "keep": keep,
        "changed_tables": sorted(changed),
        "stale_events": stale,
        "full_counts": _counts(full),
        "reingested_counts": _counts(reingested),
        "fresh_counts": _counts(fresh),
        "full_keys": _keys(full),
        "reingested_keys": _keys(reingested),
        "fresh_keys": _keys(fresh),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.store_shorter_reingest",
        description="Compare two disposable stores: full then shortened trace, versus shortened trace only.",
    )
    parser.add_argument("--trace", choices=tuple(_EVENT_IDS), default="seat-log",
                        help="shorten the seat log (same WAL head) or the WAL itself (new head)")
    parser.add_argument("--keep", type=int, choices=range(1, len(_WAL)), default=2,
                        help="number of events to retain from the start of the trace (default: 2)")
    parser.add_argument("--strict", action="store_true", help="exit 1 if the stores differ")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _text(report: dict[str, Any]) -> str:
    changed = ", ".join(report["changed_tables"]) or "none"
    stale = ", ".join(report["stale_events"]) or "none"
    return (
        f"Store shorter reingest: {'PASS' if report['ok'] else 'FAIL'}\n"
        f"Trace: {report['trace']}; retained events: {report['keep']}\n"
        f"Changed tables versus fresh ingest: {changed}\n"
        f"Stale events persisted after shortening: {stale}"
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        with tempfile.TemporaryDirectory(prefix="rs-shorter-reingest-") as temporary:
            report = _probe(Path(temporary), args.trace, args.keep)
        rendered = canon(report) if args.json else _text(report)
        if args.out is None:
            print(rendered)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
    except (OSError, sqlite3.Error, ValueError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _dst_cli(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_wal(root: Path) -> None:
    report = _probe(root, "wal", 2)
    with closing(store._readonly(root / "reingested.db")) as conn:
        tail = [row[0] for row in conn.execute(
            "SELECT kind FROM events WHERE seq > 2 ORDER BY seq LIMIT ?", (_MAX_ROWS,)
        )]
    assert report["stale_events"] == tail
    assert report["fresh_counts"]["runs"] == 1 and report["fresh_counts"]["events"] == 2
    if tail:
        assert tail == ["recv", "world_closed"] and not report["ok"]
        assert {"runs", "events"} <= set(report["changed_tables"])
    else:
        assert report["ok"] and not report["changed_tables"]
    code, text, errors = _dst_cli(("--trace", "wal", "--strict"))
    assert code == int(not report["ok"]) and not errors
    assert text == _text(report) + "\n"
    assert all(name in text for name in tail)


def _dst_fault_detection() -> None:
    ingest = store.ingest_path

    def replace_retained(db: Path, target: Path) -> dict[str, Any]:
        if not db.exists() or db.name != "reingested.db":
            return ingest(db, target)
        with closing(store._readonly(db)) as conn:
            finish = conn.execute(
                "SELECT run_key,label,at,kind,seat,content FROM records_fts WHERE content=?",
                (UNTRUSTED + "finish",),
            ).fetchone()
        assert finish is not None
        result = ingest(db, target)
        with closing(sqlite3.connect(db)) as conn, conn:
            cursor = conn.execute(
                "UPDATE records_fts SET run_key=?,label=?,at=?,kind=?,seat=?,content=? WHERE content=?",
                (*finish, UNTRUSTED + "inspect"),
            )
            assert cursor.rowcount == 1
        return result

    with patch.object(store, "ingest_path", replace_retained):
        for strict in (False, True):
            args = ("--json", "--strict") if strict else ("--json",)
            code, output, errors = _dst_cli(args)
            report = json.loads(output)
            assert code == int(strict) and not errors and not report["ok"]
            assert report["reingested_counts"] == report["fresh_counts"]
            assert report["changed_tables"] == ["records_fts"] and report["stale_events"] == ["finish"]


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    code, output, errors = _dst_cli(("--help",))
    assert code == 0 and not errors
    assert all(flag in output for flag in ("--trace", "--keep", "--strict", "--json", "--out"))
    for invalid in (("--keep", "0"), ("--keep", "4"), ("--keep", "x"), ("--trace", "other")):
        code, output, errors = _dst_cli(invalid)
        assert code == 2 and not output and "error:" in errors
    with tempfile.TemporaryDirectory(prefix="shorter-dst-", dir=root) as raw:
        base = Path(raw)
        _dst_wal(base)
        for keep in (1, 2, 3):
            args = ("--json", "--strict", "--keep", str(keep))
            code, output, errors = _dst_cli(args)
            report = json.loads(output)
            assert code == 0 and not errors and report["ok"] and report["trace"] == "seat-log"
            assert report["keep"] == keep and report["changed_tables"] == report["stale_events"] == []
            assert report["full_keys"] == report["fresh_keys"] == report["reingested_keys"]
            assert len(report["full_keys"]) == 1 and report["full_counts"]["records"] == 8
            assert report["fresh_counts"] == report["reingested_counts"]
            assert report["fresh_counts"]["events"] == 4
            assert report["fresh_counts"]["records"] == report["fresh_counts"]["records_fts"] == 4 + keep
            assert output == canon(report) + "\n"
            target = base / "reports" / f"keep-{keep}.json"
            assert _dst_cli((*args, "--out", str(target))) == (0, "", "")
            assert target.read_text(encoding="utf-8") == output
    _dst_fault_detection()


if __name__ == "__main__":
    raise SystemExit(main())
