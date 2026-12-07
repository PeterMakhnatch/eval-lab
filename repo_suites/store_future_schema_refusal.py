from __future__ import annotations

import argparse
import json
import random
import re
import shutil
import sqlite3
import tempfile
from collections.abc import Callable, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

from . import store
from .rt_common import GENESIS, canon, make_row

SCHEMA = 1
DEFAULT_SEED = 23
MAX_AHEAD = 64
WRITES = ("new", "replace")
_PARTS = ("schema", "version", "rows")
_TABLES = ("meta", "runs", "seats", "events", "records", "records_fts", "prefixes", "audits")
_ROW_FILTER = {"meta": " WHERE key<>'schema_version'"}
_MAX_ROWS = 128
_MAX_OBJECTS = 64
State = dict[str, Any]
Inputs = dict[str, tuple[Path, Path]]


def _write_run(root: Path, label: str, seed: int) -> str:
    run = root / label
    run.mkdir()
    token = f"{label}-{random.Random(f'{seed}:{label}').getrandbits(64):016x}"
    prefix = (token + " ") * 8
    events = (
        ("world_started", None, {"task": f"future-{label}", "mode": "solo", "seats": ["solo"]}),
        ("send", "solo", {"text": prefix + "one"}),
        ("send", "solo", {"text": prefix + "two"}),
        ("world_closed", None, {"refs": {}}),
    )
    previous = GENESIS
    with (run / "events.jsonl").open("w", encoding="utf-8") as handle:
        for seq, (kind, seat, data) in enumerate(events, 1):
            row = make_row(previous, seq, float(seq), kind, seat, data)
            handle.write(canon(row) + "\n")
            previous = row["entry_hash"]
    return token


def _write_audit(root: Path, name: str, label: str, token: str, verdict: str) -> Path:
    citations = [{"at": "0.1.0", "field": "text", "quote": token}]
    audit = {
        "verdict": verdict,
        "citations": citations,
        "citation_check": {
            "accepted": verdict == "pass",
            "verified_citations": citations,
            "rejected_citations": [],
        },
    }
    path = root / f"{name}.json"
    path.write_text(canon({"by_run": {label: {"fixture": audit}}}), encoding="utf-8")
    return path


def _inputs(root: Path, seed: int) -> Inputs:
    prior = _write_run(root, "prior", seed)
    candidate = _write_run(root, "candidate", seed)
    return {
        "baseline": (root / "prior", _write_audit(root, "prior-audit", "prior", prior, "pass")),
        "new": (
            root / "candidate",
            _write_audit(root, "candidate-audit", "candidate", candidate, "pass"),
        ),
        "replace": (
            root / "prior",
            _write_audit(root, "prior-revised-audit", "prior", prior, "fail"),
        ),
    }


def _state(db: Path) -> State:
    rows = {}
    with closing(store._readonly(db)) as conn:
        objects = conn.execute(
            "SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name LIMIT ?",
            (_MAX_OBJECTS + 1,),
        ).fetchall()
        assert len(objects) <= _MAX_OBJECTS
        cookie, = conn.execute("PRAGMA schema_version").fetchone()
        user_version, = conn.execute("PRAGMA user_version").fetchone()
        marks = conn.execute("SELECT value FROM meta WHERE key='schema_version' LIMIT 2").fetchall()
        for table in _TABLES:
            found = conn.execute(
                f"SELECT rowid, * FROM {table}{_ROW_FILTER.get(table, '')} ORDER BY rowid LIMIT ?",
                (_MAX_ROWS + 1,),
            ).fetchall()
            assert len(found) <= _MAX_ROWS, table
            rows[table] = found
    return {
        "schema": (cookie, objects),
        "version": ([value for value, in marks], user_version),
        "rows": rows,
    }


def _set_version(db: Path, value: str) -> int:
    with closing(sqlite3.connect(db)) as conn, conn:
        return conn.execute(
            "UPDATE meta SET value=? WHERE key='schema_version'", (value,)
        ).rowcount


def _row_counts(state: State) -> dict[str, int]:
    return {table: len(rows) for table, rows in state["rows"].items()}


def _attempt(
    db: Path, write: str, target: Path, audits: Path, before: State, marked: str
) -> tuple[dict[str, Any], State]:
    error_type = error = None
    try:
        store.ingest_path(db, target, audits)
    except (ValueError, sqlite3.Error) as exc:
        error_type, error = type(exc).__name__, str(exc)
    after = _state(db)
    refused = (
        error_type == "ValueError"
        and re.search(rf"(?<!\d){re.escape(marked)}(?!\d)", error or "") is not None
    )
    changed = [part for part in _PARTS if before[part] != after[part]]
    row = {
        "write": write,
        "refused": refused,
        "error_type": error_type,
        "error": error,
        "changed": changed,
        "changed_tables": [
            table for table in _TABLES if before["rows"][table] != after["rows"][table]
        ],
        "rows_after": _row_counts(after),
    }
    return row, after


def _attempts(
    db: Path, control_db: Path, writes: Sequence[str], inputs: Inputs,
    states: tuple[State, State], marked: str,
) -> list[dict[str, Any]]:
    assert 0 < len(writes) <= len(WRITES)
    control_state, state = states
    rows = []
    for write in writes:
        target, audits = inputs[write]
        control, control_state = _attempt(control_db, write, target, audits, control_state, marked)
        row, state = _attempt(db, write, target, audits, state, marked)
        row["control_applied"] = control["error_type"] is None and control["changed"] == ["rows"]
        row["ok"] = row["refused"] and not row["changed"] and row["control_applied"]
        rows.append(row)
    return rows


def probe(
    root: Path, seed: int = DEFAULT_SEED, ahead: int = 1, write: str = "both"
) -> dict[str, Any]:
    assert isinstance(root, Path) and root.is_dir()
    assert type(seed) is int and 0 <= seed < 2**32
    assert type(ahead) is int and 1 <= ahead <= MAX_AHEAD
    assert write in (*WRITES, "both")
    writes = WRITES if write == "both" else (write,)
    inputs = _inputs(root, seed)
    db, control_db = root / "store.db", root / "control.db"
    store.ingest_path(db, *inputs["baseline"])
    baseline = _state(db)
    current, marked = str(store.SCHEMA_VERSION), str(store.SCHEMA_VERSION + ahead)
    baseline_ok = baseline["version"][0] == [current] and all(
        baseline["rows"][table] for table in _TABLES if table != "meta"
    )
    shutil.copyfile(db, control_db)
    _set_version(db, marked)
    state = _state(db)
    marked_ok = state == {**baseline, "version": ([marked], baseline["version"][1])}
    attempts = _attempts(db, control_db, writes, inputs, (baseline, state), marked)
    assert len(attempts) == len(writes)
    return {
        "schema": SCHEMA,
        "ok": baseline_ok and marked_ok and all(row["ok"] for row in attempts),
        "seed": seed,
        "ahead": ahead,
        "store_version": current,
        "marked_version": marked,
        "baseline_ok": baseline_ok,
        "marked_ok": marked_ok,
        "rows_marked": _row_counts(state),
        "refused_count": sum(row["refused"] for row in attempts),
        "changed_count": sum(bool(row["changed"]) for row in attempts),
        "attempts": attempts,
    }


def _bounded(low: int, high: int) -> Callable[[str], int]:
    assert low <= high
    message = f"must be an integer from {low} to {high}"

    def parse(raw: str) -> int:
        try:
            value = int(raw)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(message) from exc
        if not low <= value <= high:
            raise argparse.ArgumentTypeError(message)
        return value

    return parse


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.store_future_schema_refusal",
        description=(
            "Mark a disposable store ahead of the writer's schema version and check that "
            "the writer refuses it without changing its schema, version, or rows."
        ),
    )
    parser.add_argument(
        "--ahead", type=_bounded(1, MAX_AHEAD), default=1,
        help="schema versions ahead of the writer to mark the store (default: 1)",
    )
    parser.add_argument(
        "--write", choices=(*WRITES, "both"), default="both",
        help="write to attempt: a new run, a replacement of the stored run, or both (default)",
    )
    parser.add_argument(
        "--seed", type=_bounded(0, 2**32 - 1), default=DEFAULT_SEED,
        help="unsigned 32-bit fixture seed",
    )
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument(
        "--strict", action="store_true", help="exit 1 if the refusal check fails"
    )
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def format_text(report: dict[str, Any]) -> str:
    lines = [
        f"Store future schema refusal: {'PASS' if report['ok'] else 'FAIL'}",
        f"Store version {report['store_version']} marked as {report['marked_version']}; "
        f"baseline populated: {report['baseline_ok']}; mark applied: {report['marked_ok']}",
    ]
    for row in report["attempts"]:
        lines.append(
            f"write={row['write']} refused={row['refused']} "
            f"control_applied={row['control_applied']} "
            f"changed={','.join(row['changed']) or 'none'} "
            f"error={row['error_type']}: {row['error']}"
        )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        with tempfile.TemporaryDirectory(prefix="rs-future-schema-") as temporary:
            report = probe(Path(temporary), args.seed, args.ahead, args.write)
        rendered = canon(report) if args.json else format_text(report)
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


_DST_RESIDUE = {
    "downgrade": f"UPDATE meta SET value='{store.SCHEMA_VERSION}' WHERE key='schema_version'",
    "user-version": "PRAGMA user_version=7",
    "ddl": "CREATE INDEX future_residue ON runs(task)",
    "rows": "DELETE FROM audits",
}
_DST_FAULTS = (
    ("downgrade", True, ["version"], True, "ValueError"),
    ("user-version", True, ["version"], True, "ValueError"),
    ("ddl", True, ["schema"], True, "ValueError"),
    ("rows", True, ["rows"], True, "ValueError"),
    ("accept", False, ["rows"], True, None),
    ("silent", False, [], True, None),
    ("crash", False, [], True, "OperationalError"),
    ("sealed", True, [], False, "ValueError"),
)


def _dst_writer(fault: str, marked: str) -> Callable[..., dict[str, Any]]:
    assert fault in {name for name, *_ in _DST_FAULTS}
    ingest = store.ingest_path
    current = str(store.SCHEMA_VERSION)

    def writer(db: Path, target: Path, audits_path: Path | None = None) -> dict[str, Any]:
        if fault == "sealed" and db.exists():
            raise ValueError(f"unsupported warehouse schema version: {marked}")
        try:
            return ingest(db, target, audits_path)
        except ValueError:
            if fault == "silent":
                return {}
            if fault == "crash":
                raise sqlite3.OperationalError("database is locked") from None
            if fault == "accept":
                assert _set_version(db, current) == 1
                result = ingest(db, target, audits_path)
                assert _set_version(db, marked) == 1
                return result
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.execute(_DST_RESIDUE[fault])
            raise

    return writer


def _dst_faults() -> None:
    marked = str(store.SCHEMA_VERSION + 1)
    args = ("--json", "--write", "new")
    for fault, refused, changed, control, error_type in _DST_FAULTS:
        with patch.object(store, "ingest_path", _dst_writer(fault, marked)):
            code, output, errors = _dst_cli((*args, "--strict"))
        report = json.loads(output)
        row, = report["attempts"]
        assert code == 1 and not errors and not report["ok"] and not row["ok"], fault
        assert report["baseline_ok"] and report["marked_ok"], fault
        assert (row["refused"], row["changed"], row["control_applied"], row["error_type"]) == (
            refused, changed, control, error_type
        ), (fault, row)
        assert row["changed_tables"] == (["audits"] if fault == "rows" else []) or fault == "accept"
        assert report["refused_count"] == int(refused), fault
        assert report["changed_count"] == int(bool(changed)), fault
    with patch.object(store, "ingest_path", _dst_writer("silent", marked)):
        code, output, errors = _dst_cli(args)
    assert code == 0 and not errors and not json.loads(output)["ok"]
    with patch(f"{__name__}._set_version", lambda db, value: 0):
        code, output, errors = _dst_cli((*args, "--strict"))
    report = json.loads(output)
    row, = report["attempts"]
    assert code == 1 and not errors and report["baseline_ok"] and not report["marked_ok"]
    assert not row["refused"] and row["changed"] == ["rows"] and row["error_type"] is None


def _dst_restore(root: Path) -> None:
    root.mkdir()
    report = probe(root)
    assert report["ok"] and report["baseline_ok"] and report["marked_ok"]
    assert report["refused_count"] == len(WRITES) and report["changed_count"] == 0
    db = root / "store.db"
    refused = _state(db)
    assert refused["version"][0] == [report["marked_version"]]
    assert _row_counts(refused) == report["rows_marked"]
    assert _set_version(db, report["store_version"]) == 1
    ingested = store.ingest_path(db, root / "candidate", root / "candidate-audit.json")
    assert ingested["runs_ingested"] == ingested["audits_ingested"] == 1
    grown = _state(db)
    assert grown["schema"] == refused["schema"]
    assert grown["version"][0] == [report["store_version"]]
    for table in _TABLES:
        assert all(row in grown["rows"][table] for row in refused["rows"][table]), table
        expected = len(refused["rows"][table]) * (1 if table == "meta" else 2)
        assert len(grown["rows"][table]) == expected, table


def _dst_reports(root: Path) -> None:
    cases = ((1, "both", 0), (3, "new", 2**32 - 1), (MAX_AHEAD, "replace", DEFAULT_SEED))
    for ahead, write, seed in cases:
        args = ("--json", "--strict", "--ahead", str(ahead), "--write", write, "--seed", str(seed))
        target = root / "reports" / f"{write}.json"
        assert _dst_cli((*args, "--out", str(target))) == (0, "", "")
        text = target.read_text(encoding="utf-8")
        report = json.loads(text)
        assert report["ok"] and report["baseline_ok"] and report["marked_ok"]
        assert report["marked_version"] == str(store.SCHEMA_VERSION + ahead)
        assert (report["seed"], report["ahead"], report["schema"]) == (seed, ahead, SCHEMA)
        writes = list(WRITES) if write == "both" else [write]
        assert [row["write"] for row in report["attempts"]] == writes
        assert report["refused_count"] == len(writes) and report["changed_count"] == 0
        for row in report["attempts"]:
            assert row["ok"] and row["refused"] and row["control_applied"]
            assert not row["changed"] and not row["changed_tables"]
            assert row["error_type"] == "ValueError" and report["marked_version"] in row["error"]
            assert row["rows_after"] == report["rows_marked"] and row["rows_after"]["runs"] == 1
        assert text == canon(report) + "\n"
    assert _dst_cli(args) == (0, text, "")


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    code, output, errors = _dst_cli(("--help",))
    assert code == 0 and not errors and "--ahead" in output and "--write" in output
    invalid_cases = (
        ("--ahead", "0"), ("--ahead", str(MAX_AHEAD + 1)), ("--ahead", "x"),
        ("--seed", "-1"), ("--seed", str(2**32)), ("--write", "other"),
        ("--write", "new", "--out", str(root)),
    )
    for invalid in invalid_cases:
        code, output, errors = _dst_cli(invalid)
        assert code == 2 and not output and "error:" in errors, invalid
    args = build_parser().parse_args(())
    assert (args.ahead, args.write, args.seed, args.out) == (1, "both", DEFAULT_SEED, None)
    assert not args.strict and not args.json
    with tempfile.TemporaryDirectory(prefix="future-schema-dst-", dir=root) as raw:
        _dst_restore(Path(raw) / "restore")
        _dst_reports(Path(raw))
    code, output, errors = _dst_cli(())
    assert code == 0 and not errors and "PASS" in output and "FAIL" not in output
    assert output.count("refused=True control_applied=True changed=none") == len(WRITES)
    _dst_faults()


if __name__ == "__main__":
    raise SystemExit(main())
