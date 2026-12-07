from __future__ import annotations

import argparse
import hashlib
import json
import random
import shutil
import sqlite3
import sys
import tempfile
from collections.abc import Mapping, Sequence
from contextlib import ExitStack, closing, redirect_stderr, redirect_stdout
from io import StringIO
from itertools import combinations
from pathlib import Path
from typing import Any
from unittest.mock import patch

from . import rt_common, store, store_fsck
from .rt_common import canon

SCHEMA = 1
DEFAULT_LIMIT = 100_000
MAX_RUNS = 1_000_000
DEFAULT_BATCH = 64
MAX_BATCH = 4_096
MAX_RUN_ROWS = rt_common.MAX_ROWS
STORES = ("left", "right", "into")
SIDECARS = ("", "-journal", "-wal", "-shm")
CHILD_TABLES = (("seats", "seat"), ("records", "at"), ("events", "seq"), ("audits", "judge"))
CONTENT_TABLES = ("runs", "seats", "records", "prefixes", "events", "audits")
LOCAL_FIELDS = frozenset(("stored_trace_bytes", "ingested_at", "path"))
STATUSES = ("added", "identical", "conflicting")
ACTIONS = ("copy", "skip", "refuse")
Entry = dict[str, Any]
Scan = dict[str, Entry]

_SELECT_RUN = f"SELECT {','.join(store._RUN_FIELDS)} FROM runs WHERE run_key=?"
_INSERT_RUN = (
    f"INSERT INTO runs({','.join(store._RUN_FIELDS)}) "
    f"VALUES ({','.join(':' + field for field in store._RUN_FIELDS)})"
)
_RUN_PREFIXES = """
    SELECT DISTINCT r.prefix_digest, p.text FROM records r LEFT JOIN prefixes p ON p.digest=r.prefix_digest
    WHERE r.run_key=? AND r.prefix_digest IS NOT NULL ORDER BY r.prefix_digest
"""
_INDEX_RECORDS = """
    INSERT INTO records_fts(rowid,run_key,label,at,kind,seat,content)
    SELECT r.rowid, r.run_key, ?, r.at, r.kind, r.seat, COALESCE(p.text,'') || r.suffix_text
    FROM records r LEFT JOIN prefixes p ON p.digest=r.prefix_digest WHERE r.run_key=?
"""
_SUFFIX_BYTES = "SELECT COALESCE(SUM(length(CAST(suffix_text AS BLOB))),0) FROM records WHERE run_key=?"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.store_merge",
        description="Plan or apply a merge of two run stores into a third. A run is added when one store "
        "holds it, identical when every store that holds it has the same content hash, and conflicting "
        "when its records differ; conflicting runs are never written.",
    )
    parser.add_argument("--left", required=True, type=Path, help="first source store; its store-local fields win")
    parser.add_argument("--right", required=True, type=Path, help="second source store")
    parser.add_argument("--into", required=True, type=Path, help="destination store; --apply creates it if missing")
    parser.add_argument("--apply", action="store_true", help="copy the planned runs; the default is a dry run")
    parser.add_argument("--batch", type=int, default=DEFAULT_BATCH, help="runs per destination transaction")
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help="maximum runs per source; fail if exceeded")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--strict", action="store_true", help="exit 1 if any run is conflicting")
    parser.add_argument("--out", type=Path)
    return parser


def _blob(value: Any) -> dict[str, str]:
    if not isinstance(value, bytes):
        raise TypeError(f"cannot hash a {type(value).__name__} value")
    return {"blob": value.hex()}


def _sha(value: Any) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), default=_blob)
    return hashlib.sha256(text.encode("ascii")).hexdigest()


def _rows(conn: sqlite3.Connection, sql: str, key: str, what: str) -> list[tuple[Any, ...]]:
    rows = conn.execute(sql + " LIMIT ?", (key, MAX_RUN_ROWS + 1)).fetchall()
    if len(rows) > MAX_RUN_ROWS:
        raise ValueError(f"{what} exceed {MAX_RUN_ROWS} rows")
    return rows


def _load_run(conn: sqlite3.Connection, key: str, name: str) -> dict[str, Any]:
    what = f"{name} run {key}"
    row = conn.execute(_SELECT_RUN, (key,)).fetchone()
    assert row is not None, what
    run: dict[str, Any] = {"runs": dict(zip(store._RUN_FIELDS, row, strict=True))}
    for table, order in CHILD_TABLES:
        sql = f"SELECT * FROM {table} WHERE run_key=? ORDER BY {order},rowid"
        run[table] = _rows(conn, sql, key, f"{what} {table}")
    prefixes = _rows(conn, _RUN_PREFIXES, key, f"{what} prefixes")
    if not all(isinstance(digest, str) and isinstance(text, str) for digest, text in prefixes):
        raise ValueError(f"{what} references a prefix that is missing or not text")
    run["prefixes"] = dict(prefixes)
    return run


def _entry(run: Mapping[str, Any]) -> Entry:
    shared = {field: value for field, value in run["runs"].items() if field not in LOCAL_FIELDS}
    tables = {table: _sha(shared if table == "runs" else run[table]) for table in CONTENT_TABLES}
    label = run["runs"]["label"]
    return {"label": label if isinstance(label, str) else None, "tables": tables, "sha256": _sha(tables)}


def _check_version(conn: sqlite3.Connection, name: str) -> None:
    try:
        version = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    except sqlite3.DatabaseError as exc:
        raise ValueError(f"{name} store is not readable: {exc}") from exc
    if version != (str(store.SCHEMA_VERSION),):
        raise ValueError(f"{name} store has an unsupported schema version")


def _scan_source(conn: sqlite3.Connection, name: str, limit: int) -> Scan:
    conn.execute("PRAGMA query_only=ON")
    conn.execute("BEGIN")
    _check_version(conn, name)
    keys = [key for key, in conn.execute("SELECT run_key FROM runs ORDER BY rowid LIMIT ?", (limit + 1,))]
    if len(keys) > limit:
        raise ValueError(f"{name} store holds more than {limit} runs")
    if not all(isinstance(key, str) for key in keys):
        raise ValueError(f"{name} store holds a run key that is not text")
    return {key: _entry(_load_run(conn, key, name)) for key in keys}


def _scan_into(conn: sqlite3.Connection, keys: Sequence[str]) -> Scan:
    try:
        ready = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='runs'").fetchone()
    except sqlite3.DatabaseError as exc:
        hint = "; --apply rolls back an interrupted merge" if exc.sqlite_errorname == "SQLITE_READONLY_ROLLBACK" else ""
        raise ValueError(f"into store is not readable: {exc}{hint}") from exc
    if ready is None:
        return {}
    _check_version(conn, "into")
    held = [key for key in keys if conn.execute("SELECT 1 FROM runs WHERE run_key=?", (key,)).fetchone()]
    return {key: _entry(_load_run(conn, key, "into")) for key in held}


def _plan_rows(keys: Sequence[str], scans: Mapping[str, Scan]) -> list[dict[str, Any]]:
    assert tuple(scans) == STORES and len(keys) == len(set(keys)) <= 2 * MAX_RUNS
    rows = []
    for key in keys:
        held = {name: scans[name][key] for name in STORES if key in scans[name]}
        assert held and next(iter(held)) != "into", key
        if len({entry["sha256"] for entry in held.values()}) > 1:
            status, action = "conflicting", "refuse"
        else:
            status = "identical" if len(held) > 1 else "added"
            action = "skip" if "into" in held else "copy"
        rows.append({
            "run_key": key, "label": next(iter(held.values()))["label"], "status": status, "action": action,
            "content_sha256": {name: entry["sha256"] for name, entry in held.items()},
            "differs": [table for table in CONTENT_TABLES
                        if len({entry["tables"][table] for entry in held.values()}) > 1],
        })
    return rows


def _write_run(conn: sqlite3.Connection, run: Mapping[str, Any]) -> None:
    row = run["runs"]
    _, charged = store._insert_prefixes(conn, run["prefixes"])
    for table, _ in CHILD_TABLES:
        rows = run[table]
        if rows:
            conn.executemany(f"INSERT INTO {table} VALUES ({','.join('?' * len(rows[0]))})", rows)
    conn.execute(_INDEX_RECORDS, (row["label"], row["run_key"]))
    suffix_bytes, = conn.execute(_SUFFIX_BYTES, (row["run_key"],)).fetchone()
    conn.execute(_INSERT_RUN, {**row, "stored_trace_bytes": suffix_bytes + charged})


def _apply(
    conn: sqlite3.Connection, sources: Mapping[str, sqlite3.Connection], rows: Sequence[Mapping[str, Any]], batch: int
) -> int:
    todo = [row for row in rows if row["action"] == "copy"]
    for start in range(0, len(todo), batch):
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            for row in todo[start:start + batch]:
                key = row["run_key"]
                origin = "left" if "left" in row["content_sha256"] else "right"
                planned = row["content_sha256"][origin]
                run = _load_run(sources[origin], key, origin)
                assert _entry(run)["sha256"] == planned, key
                _write_run(conn, run)
                if _entry(_load_run(conn, key, "into"))["sha256"] != planned:
                    raise ValueError(f"into store holds stray rows for run {key}; its copy differs from the source")
    return len(todo)


def _same(first: Path, second: Path) -> bool:
    if first.resolve() == second.resolve():
        return True
    return first.exists() and second.exists() and first.samefile(second)


def _check_paths(left: Path, right: Path, into: Path) -> dict[str, Path]:
    paths = dict(zip(STORES, (left.resolve(), right.resolve(), into.resolve()), strict=True))
    for name in STORES[:2]:
        if not paths[name].is_file():
            raise ValueError(f"{name} store not found: {paths[name]}")
    for first, second in combinations(STORES, 2):
        if _same(paths[first], paths[second]):
            raise ValueError(f"{first} and {second} must be different stores")
    return paths


def _protect_output(stores: Sequence[Path], output: Path) -> None:
    for path in stores:
        if any(_same(output, Path(str(path.resolve()) + suffix)) for suffix in SIDECARS):
            raise ValueError("output cannot overwrite a store or its sidecars")


def _report(paths: Mapping[str, Path], rows: list[dict[str, Any]], apply: bool, copied: int) -> dict[str, Any]:
    counts = {
        name: sum(row[field] == name for row in rows)
        for field, names in (("status", STATUSES), ("action", ACTIONS)) for name in names
    }
    assert counts["refuse"] == counts["conflicting"] and copied == (counts["copy"] if apply else 0)
    assert counts["added"] + counts["identical"] + counts["conflicting"] == len(rows)
    return {
        "schema": SCHEMA, "mode": "apply" if apply else "dry-run",
        **{name: str(path) for name, path in paths.items()},
        "runs_total": len(rows), **counts, "copied": copied, "runs": rows,
    }


def merge_stores(
    left: Path, right: Path, into: Path, *, apply: bool = False,
    batch: int = DEFAULT_BATCH, limit: int = DEFAULT_LIMIT,
) -> dict[str, Any]:
    assert all(isinstance(path, Path) for path in (left, right, into)) and isinstance(apply, bool)
    if type(batch) is not int or not 0 < batch <= MAX_BATCH:
        raise ValueError(f"batch must be between 1 and {MAX_BATCH}")
    if type(limit) is not int or not 0 < limit <= MAX_RUNS:
        raise ValueError(f"limit must be between 1 and {MAX_RUNS}")
    paths = _check_paths(left, right, into)
    with ExitStack() as stack:
        sources = {name: stack.enter_context(closing(store._readonly(paths[name]))) for name in STORES[:2]}
        scans = {name: _scan_source(conn, name, limit) for name, conn in sources.items()}
        keys = [*scans["left"], *(key for key in scans["right"] if key not in scans["left"])]
        scans["into"] = {}
        copied = 0
        if apply:
            target = stack.enter_context(closing(sqlite3.connect(paths["into"])))
            with target:
                target.execute("BEGIN IMMEDIATE")
                store._init_db(target)
            scans["into"] = _scan_into(target, keys)
            rows = _plan_rows(keys, scans)
            copied = _apply(target, sources, rows, batch)
        else:
            if paths["into"].exists():
                with closing(store._readonly(paths["into"])) as reader:
                    scans["into"] = _scan_into(reader, keys)
            rows = _plan_rows(keys, scans)
    return _report(paths, rows, apply, copied)


def format_text(report: Mapping[str, Any]) -> str:
    lines = [f"Store merge ({report['mode']})", *(f"{name}: {report[name]}" for name in STORES)]
    lines.append(" ".join(f"{name}={report[name]}" for name in ("runs_total", *STATUSES, *ACTIONS, "copied")))
    for row in report["runs"]:
        held = ",".join(name for name in STORES if name in row["content_sha256"])
        differs = f" differs={','.join(row['differs'])}" if row["differs"] else ""
        lines.append(f"{row['status']} {row['action']} {row['run_key']} label={row['label']} in={held}{differs}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.out is not None:
            _protect_output((args.left, args.right, args.into), args.out)
        report = merge_stores(args.left, args.right, args.into, apply=args.apply, batch=args.batch, limit=args.limit)
        rendered = canon(report) if args.json else format_text(report)
        if args.out is None:
            print(rendered)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    return int(args.strict and report["conflicting"] > 0)


class _Crash(Exception):
    pass


def _dst_capture(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_refused(action: Any, message: str) -> None:
    try:
        action()
    except ValueError as exc:
        assert message in str(exc), exc
    else:
        raise AssertionError(f"expected a refusal: {message}")


def _dst_run(parent: Path, name: str, nonce: int, tail: str) -> None:
    path = parent / name
    path.mkdir(parents=True)
    prev = rt_common.GENESIS
    lines = []
    for seq, kind in enumerate(("world_started", "task_done", "world_closed"), start=1):
        row = rt_common.make_row(prev, seq, 10.0 + seq, kind, None if seq != 2 else "solo", {
            "task": "dst", "mode": "solo", "seats": ["solo"], "nonce": nonce,
        })
        prev = row["entry_hash"]
        lines.append(canon(row))
    (path / "events.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    prefix = "Shared system prompt é " * 12
    logs = [
        {"type": "message_end", "message": {"role": "assistant", "content": prefix + part + tail}}
        for part in (" alpha ", " beta ")
    ]
    (path / "solo.stdout.log").write_text("\n".join(map(canon, logs)) + "\n", encoding="utf-8")


def _dst_sources(root: Path, rng: random.Random) -> tuple[Path, Path]:
    nonces = {name: rng.randrange(10_000) for name in "abcdef"}
    for side, names in (("left", "abcd"), ("right", "cdef")):
        for name in names:
            _dst_run(root / side, f"run-{name}", nonces[name], side if name == "d" else "same")
    audits = root / "audits.json"
    audits.write_text(canon({"by_run": {"run-e": {"judge": {
        "verdict": "pass", "citations": [],
        "citation_check": {"accepted": True, "verified_citations": [], "rejected_citations": []},
    }}}}), encoding="utf-8")
    left, right = root / "left.db", root / "right.db"
    store.ingest_path(left, root / "left")
    store.ingest_path(right, root / "right", audits)
    return left, right


def _dst_snapshot(db: Path) -> dict[str, list[tuple[Any, ...]]]:
    with closing(store._readonly(db)) as conn:
        return {
            table: conn.execute(f"SELECT rowid,* FROM {table} ORDER BY rowid").fetchall()
            for table in store_fsck.TABLES
        }


def _dst_happy(left: Path, right: Path, root: Path) -> tuple[dict[str, Any], Path]:
    into = root / "merged.db"
    plan = merge_stores(left, right, into)
    assert not into.exists() and plan["mode"] == "dry-run" and plan["copied"] == 0
    assert [(row["label"], row["status"], row["action"]) for row in plan["runs"]] == [
        ("run-a", "added", "copy"), ("run-b", "added", "copy"), ("run-c", "identical", "copy"),
        ("run-d", "conflicting", "refuse"), ("run-e", "added", "copy"), ("run-f", "added", "copy"),
    ]
    conflict = plan["runs"][3]
    assert "records" in conflict["differs"] and len(set(conflict["content_sha256"].values())) == 2
    assert all(not row["differs"] for row in plan["runs"] if row is not conflict)
    done = merge_stores(left, right, into, apply=True, batch=2)
    assert done["mode"] == "apply" and done["runs"] == plan["runs"] and done["copied"] == done["copy"] == 5
    health = store_fsck.check_store(into)
    assert health["healthy"] and health["rows"]["runs"] == 5 and health["rows"]["audits"] == 1, health
    assert health["rows"]["prefixes"] > 0
    with closing(store._readonly(into)) as conn:
        path, = conn.execute("SELECT path FROM runs WHERE label='run-c'").fetchone()
    assert Path(path) == (root / "left" / "run-c").resolve()
    before = into.read_bytes()
    again = merge_stores(left, right, into, apply=True)
    assert again["copied"] == again["copy"] == again["added"] == 0 and again["conflicting"] == 1
    assert again["skip"] == again["identical"] == 5 and into.read_bytes() == before
    swapped = root / "swapped.db"
    assert merge_stores(right, left, swapped, apply=True)["copied"] == 5
    mirror = merge_stores(left, right, swapped)
    assert mirror["skip"] == 5 and mirror["copy"] == 0 and store_fsck.check_store(swapped)["healthy"]
    return plan, into


def _dst_crash(left: Path, right: Path, root: Path, point: int, batch: int, reference: Mapping[str, Any]) -> None:
    into, disk = root / "merged.db", root / "disk" / "merged.db"
    disk.parent.mkdir(parents=True)
    real = _write_run
    written: list[str] = []

    def dying(conn: sqlite3.Connection, run: Mapping[str, Any]) -> None:
        if len(written) == point - 1:
            conn.execute("PRAGMA cache_size=1")
        real(conn, run)
        written.append(run["runs"]["run_key"])
        if len(written) == point:
            for suffix in SIDECARS:
                if Path(str(into) + suffix).exists():
                    shutil.copyfile(str(into) + suffix, str(disk) + suffix)
            raise _Crash

    with patch.object(sys.modules[__name__], "_write_run", dying):
        try:
            merge_stores(left, right, into, apply=True, batch=batch)
        except _Crash:
            pass
        else:
            raise AssertionError("the injected crash must stop the merge")
    committed = (point - 1) // batch * batch
    total = len(reference["runs"])
    assert store_fsck.check_store(into)["healthy"] and len(_dst_snapshot(into)["runs"]) == committed
    args = ["--left", str(left), "--right", str(right), "--into", str(disk)]
    if disk.read_bytes() != into.read_bytes():
        code, output, error = _dst_capture(args)
        assert code == 2 and not output and "--apply rolls back" in error and "Traceback" not in error
    for db in (into, disk):
        resumed = merge_stores(left, right, db, apply=True, batch=batch)
        assert resumed["skip"] == committed and resumed["copied"] == total - committed, resumed
        assert _dst_snapshot(db) == reference and store_fsck.check_store(db)["healthy"]
        assert not Path(str(db) + "-journal").exists()


def _dst_destinations(left: Path, right: Path, merged: Path, root: Path) -> None:
    variant = root / "variant.db"
    variant.write_bytes(merged.read_bytes())
    with closing(sqlite3.connect(variant)) as conn, conn:
        conn.execute("UPDATE runs SET ingested_at=0, path='/elsewhere' WHERE label='run-a'")
        conn.execute("UPDATE runs SET task='changed' WHERE label='run-b'")
        key, = conn.execute("SELECT run_key FROM runs WHERE label='run-a'").fetchone()
        digest, = conn.execute("SELECT digest FROM prefixes LIMIT 1").fetchone()
    dirty = variant.read_bytes()
    report = merge_stores(left, right, variant, apply=True)
    rows = {row["label"]: row for row in report["runs"]}
    assert (rows["run-a"]["status"], rows["run-a"]["action"]) == ("identical", "skip")
    assert (rows["run-b"]["status"], rows["run-b"]["differs"]) == ("conflicting", ["runs"])
    assert set(rows["run-b"]["content_sha256"]) == {"left", "into"}
    assert report["conflicting"] == 2 and report["copied"] == 0 and variant.read_bytes() == dirty
    cases = (
        ("INSERT INTO audits(run_key,judge) VALUES (?,'stray')", key, "stray rows"),
        ("INSERT INTO prefixes VALUES (?,'other',5)", digest, "collision"),
    )
    for index, (sql, value, message) in enumerate(cases):
        into = root / f"refused-{index}.db"
        with closing(sqlite3.connect(into)) as conn, conn:
            store._init_db(conn)
            conn.execute(sql, (value,))
        before = into.read_bytes()
        _dst_refused(lambda into=into: merge_stores(left, right, into, apply=True), message)
        assert into.read_bytes() == before


def _dst_sources_faults(left: Path, right: Path, root: Path) -> None:
    into = root / "never.db"
    cases = (
        ("DELETE FROM prefixes", "missing or not text"),
        ("UPDATE meta SET value='999'", "unsupported schema version"),
        ("DROP TABLE meta", "not readable"),
    )
    for index, (sql, message) in enumerate(cases):
        broken = root / f"broken-{index}.db"
        broken.write_bytes(right.read_bytes())
        with closing(sqlite3.connect(broken)) as conn, conn:
            conn.execute(sql)
        for apply in (False, True):
            _dst_refused(lambda broken=broken, apply=apply: merge_stores(left, broken, into, apply=apply), message)
    torn = root / "torn.db"
    torn.write_bytes(right.read_bytes()[:6000])
    code, output, error = _dst_capture(["--left", str(torn), "--right", str(right), "--into", str(into), "--apply"])
    assert code == 2 and not output and "error:" in error and "Traceback" not in error
    _dst_refused(lambda: merge_stores(left, right, into, limit=3), "more than 3 runs")
    assert not into.exists()


def _dst_cli(left: Path, right: Path, root: Path, plan: Mapping[str, Any]) -> None:
    into = root / "cli.db"
    args = ["--left", str(left), "--right", str(right), "--into", str(into)]
    code, text, error = _dst_capture(["--help"])
    assert code == 0 and "--into" in text and "--strict" in text and "--apply" in text and not error
    code, text, error = _dst_capture([*args, "--json"])
    report = json.loads(text)
    assert code == 0 and not error and text == canon(report) + "\n" and report["runs"] == plan["runs"]
    code, text, error = _dst_capture([*args, "--strict"])
    assert code == 1 and not error and "conflicting=1" in text and "differs=" in text and not into.exists()
    out = root / "nested" / "merge.json"
    assert _dst_capture([*args, "--apply", "--batch", "2", "--strict", "--json", "--out", str(out)]) == (1, "", "")
    applied = json.loads(out.read_text(encoding="utf-8"))
    assert applied["mode"] == "apply" and applied["copied"] == 5 and applied["into"] == str(into.resolve())
    assert out.read_text(encoding="utf-8") == canon(applied) + "\n" and store_fsck.check_store(into)["healthy"]
    onward = ["--left", str(left), "--right", str(into), "--into", str(root / "onward.db"), "--strict"]
    code, text, error = _dst_capture(onward)
    assert code == 0 and not error and "added=3 identical=3 conflicting=0 copy=6" in text
    missing = str(root / "missing.db")
    invalid = (
        [], [*args, "--batch", "0"], [*args, "--batch", "x"], [*args, "--limit", "0"], [*args, "--limit", "1"],
        [*args, "--out", str(left)], [*args, "--out", str(into) + "-journal"], [*args[:4], "--into", str(left)],
        [*args[:2], "--right", str(left), "--into", str(into)], [*args[:2], "--right", missing, "--into", str(into)],
        [*args[:4], "--into", str(root)],
    )
    for argv in invalid:
        code, text, error = _dst_capture(argv)
        assert code == 2 and not text and "error:" in error and "Traceback" not in error, argv


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    for seed, batch in ((7, 2), (29, 3)):
        rng = random.Random(seed)
        with tempfile.TemporaryDirectory(prefix=f"store-merge-{seed}-", dir=root) as raw:
            scenario = Path(raw)
            left, right = _dst_sources(scenario, rng)
            sources = left.read_bytes(), right.read_bytes()
            plan, merged = _dst_happy(left, right, scenario)
            reference = _dst_snapshot(merged)
            for point, size in ((1, batch), (batch + 2, batch), (plan["copy"], 1)):
                _dst_crash(left, right, scenario / f"crash-{point}-{size}", point, size, reference)
            _dst_destinations(left, right, merged, scenario)
            _dst_sources_faults(left, right, scenario)
            _dst_cli(left, right, scenario, plan)
            assert (left.read_bytes(), right.read_bytes()) == sources


if __name__ == "__main__":
    raise SystemExit(main())
