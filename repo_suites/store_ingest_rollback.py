from __future__ import annotations

import argparse
import json
import random
import sqlite3
import tempfile
from collections.abc import Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

from . import store
from .rt_common import GENESIS, canon, make_row

_TABLES = ("meta", "runs", "seats", "events", "records", "records_fts", "prefixes", "audits")
_MAX_ROWS = 128
_ABORT = "rollback probe: late candidate write"


def _make_input(root: Path, label: str, seed: int) -> tuple[Path, Path]:
    assert label in ("prior", "candidate")
    run = root / label
    run.mkdir()
    token = f"{label}-{random.Random(seed).getrandbits(64):016x}"
    prefix = (token + " ") * 8
    events = (
        ("world_started", None, {"task": f"rollback-{label}", "mode": "solo", "seats": ["solo"]}),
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
    citations = [{"at": "0.1.0", "field": "text", "quote": token}]
    audit = {
        "verdict": "pass",
        "citations": citations,
        "citation_check": {
            "accepted": True,
            "verified_citations": citations,
            "rejected_citations": [],
        },
    }
    audits = root / f"{label}-audit.json"
    audits.write_text(canon({"by_run": {label: {"fixture": audit}}}), encoding="utf-8")
    return run, audits


def _snapshot(db: Path) -> dict[str, list[tuple[Any, ...]]]:
    snapshot = {}
    with closing(store._readonly(db)) as conn:
        for table in _TABLES:
            rows = conn.execute(
                f"SELECT rowid, * FROM {table} ORDER BY rowid LIMIT ?", (_MAX_ROWS + 1,)
            ).fetchall()
            assert len(rows) <= _MAX_ROWS, table
            snapshot[table] = rows
    return snapshot


def _arm(db: Path, fault_at: str) -> None:
    table = {"event": "events", "audit": "audits"}[fault_at]
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(f"""CREATE TRIGGER abort_candidate AFTER INSERT ON {table}
            WHEN EXISTS (SELECT 1 FROM runs WHERE run_key=NEW.run_key AND label='candidate')
            AND (SELECT COUNT(*) FROM events WHERE run_key=NEW.run_key) >= 2
            BEGIN SELECT RAISE(ABORT, '{_ABORT}'); END""")


def _probe(root: Path, fault_at: str, seed: int) -> dict[str, Any]:
    db = root / "store.db"
    prior, prior_audits = _make_input(root, "prior", seed)
    candidate, candidate_audits = _make_input(root, "candidate", seed)
    store.ingest_path(db, prior, prior_audits)
    before = _snapshot(db)
    baseline_ok = (
        all(before.values())
        and len(before["runs"]) == len(before["audits"]) == 1
        and len(before["events"]) >= 2
        and len(before["records"]) == len(before["records_fts"])
    )
    _arm(db, fault_at)
    fault_observed = False
    error_name = None
    try:
        store.ingest_path(db, candidate, candidate_audits)
    except sqlite3.Error as exc:
        error_name = getattr(exc, "sqlite_errorname", type(exc).__name__)
        fault_observed = error_name == "SQLITE_CONSTRAINT_TRIGGER" and str(exc) == _ABORT
    after = _snapshot(db)
    changed = [table for table in _TABLES if before[table] != after[table]]
    return {
        "ok": baseline_ok and fault_observed and not changed,
        "seed": seed,
        "fault_at": fault_at,
        "baseline_ok": baseline_ok,
        "fault_observed": fault_observed,
        "sqlite_error": error_name,
        "changed_tables": changed,
        "before_rows": {table: len(rows) for table, rows in before.items()},
        "after_rows": {table: len(rows) for table, rows in after.items()},
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.store_ingest_rollback",
        description="Abort a late write during ingest and check the reopened disposable store.",
    )
    parser.add_argument(
        "--fault-at",
        choices=("event", "audit"),
        default="audit",
        help="write to interrupt in the candidate run (default: audit)",
    )
    parser.add_argument("--seed", type=int, default=17, help="unsigned 32-bit fixture seed")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument(
        "--strict", action="store_true", help="exit 1 if rollback verification fails"
    )
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _text(report: dict[str, Any]) -> str:
    changed = ", ".join(report["changed_tables"]) or "none"
    return (
        f"Store ingest rollback: {'PASS' if report['ok'] else 'FAIL'}\n"
        f"Baseline populated: {report['baseline_ok']}\n"
        f"Fault at {report['fault_at']}; observed: {report['fault_observed']} ({report['sqlite_error']})\n"
        f"Changed tables after reopening: {changed}"
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not 0 <= args.seed < 2**32:
        parser.error("--seed must be an unsigned 32-bit integer")
    try:
        with tempfile.TemporaryDirectory(prefix="rs-ingest-rollback-") as temporary:
            report = _probe(Path(temporary), args.fault_at, args.seed)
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


def _dst_fault_detection() -> None:
    ingest = store.ingest_path

    def corrupt_prior(db: Path, target: Path, audits_path: Path | None = None) -> dict[str, Any]:
        try:
            return ingest(db, target, audits_path)
        except sqlite3.IntegrityError:
            with closing(sqlite3.connect(db)) as conn, conn:
                assert (
                    conn.execute("UPDATE runs SET task='changed' WHERE label='prior'").rowcount == 1
                )
            raise

    def commit_too_soon(db: Path, target: Path, audits_path: Path | None = None) -> dict[str, Any]:
        if target.name == "candidate" and audits_path is not None:
            ingest(db, target)
        return ingest(db, target, audits_path)

    args = ("--json", "--fault-at", "audit")
    with patch.object(store, "ingest_path", corrupt_prior):
        code, output, errors = _dst_cli((*args, "--strict"))
        report = json.loads(output)
        assert code == 1 and not errors and not report["ok"] and report["fault_observed"]
        assert report["before_rows"] == report["after_rows"] and report["changed_tables"] == [
            "runs"
        ]
    with patch.object(store, "ingest_path", commit_too_soon):
        code, output, errors = _dst_cli(args)
        report = json.loads(output)
        assert code == 0 and not errors and not report["ok"] and report["fault_observed"]
        assert report["after_rows"]["runs"] == report["before_rows"]["runs"] + 1
        assert "records_fts" in report["changed_tables"]


def _dst_retry(root: Path) -> None:
    report = _probe(root, "event", 17)
    assert report["ok"]
    db = root / "store.db"
    prior = _snapshot(db)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("DROP TRIGGER abort_candidate")
    ingested = store.ingest_path(db, root / "candidate", root / "candidate-audit.json")
    both = _snapshot(db)
    assert ingested["runs_ingested"] == ingested["audits_ingested"] == 1
    for table in _TABLES:
        assert all(row in both[table] for row in prior[table]), table
        assert len(both[table]) == len(prior[table]) * (1 if table == "meta" else 2), table


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    code, output, errors = _dst_cli(("--help",))
    assert code == 0 and not errors and "--fault-at" in output
    for invalid in (("--fault-at", "early"), ("--seed", "-1"), ("--seed", str(2**32))):
        code, output, errors = _dst_cli(invalid)
        assert code == 2 and not output and "error:" in errors
    with tempfile.TemporaryDirectory(prefix="rollback-dst-", dir=root) as raw:
        _dst_retry(Path(raw))
        for fault_at, seed in (("event", 0), ("audit", 2**32 - 1)):
            args = ("--json", "--strict", "--fault-at", fault_at, "--seed", str(seed))
            target = Path(raw) / "reports" / f"{fault_at}.json"
            assert _dst_cli((*args, "--out", str(target))) == (0, "", "")
            text = target.read_text(encoding="utf-8")
            report = json.loads(text)
            assert report["ok"] and report["fault_observed"] and report["fault_at"] == fault_at
            assert not report["changed_tables"] and report["before_rows"] == report["after_rows"]
            assert report["before_rows"]["runs"] == 1 and all(report["before_rows"].values())
            assert _dst_cli(args) == (0, text, "") and text == canon(report) + "\n"
    code, output, errors = _dst_cli(())
    assert (
        code == 0
        and not errors
        and "PASS" in output
        and "Changed tables after reopening: none" in output
    )
    _dst_fault_detection()


if __name__ == "__main__":
    raise SystemExit(main())
