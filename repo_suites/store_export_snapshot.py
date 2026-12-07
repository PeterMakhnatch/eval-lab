from __future__ import annotations

import argparse
import json
import random
import sqlite3
from collections.abc import Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

from . import export_data, store
from .rt_common import canon

FORMATS = ("csv", "jsonl")
MAX_SEED = 2**32 - 1
TABLES = ("runs", "seats")
RUNS = ("run-a", "run-b")
SEATS = ("builder", "reviewer")
type Snapshot = tuple[bytes, bytes]


def _seed_arg(raw: str) -> int:
    seed = int(raw)
    if not 0 <= seed <= MAX_SEED:
        raise argparse.ArgumentTypeError(f"seed must be between 0 and {MAX_SEED}")
    return seed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.store_export_snapshot",
        description="Check that both files of a store export reflect one committed SQLite snapshot.",
    )
    parser.add_argument("--format", choices=FORMATS, default="csv", help="dataset file format")
    parser.add_argument("--seed", type=_seed_arg, default=0, help="replay a fixture and update")
    parser.add_argument("--split-read", action="store_true", help="end the reader transaction between reads as a negative control")
    parser.add_argument("--json", action="store_true", help="emit a canonical JSON report")
    parser.add_argument("--strict", action="store_true", help="exit 1 for an inconsistent export")
    parser.add_argument("--out", type=Path, help="write the report here instead of stdout")
    return parser


def _seed_store(writer: sqlite3.Connection, rng: random.Random) -> None:
    mode, = writer.execute("PRAGMA journal_mode=WAL").fetchone()
    if mode != "wal":
        raise ValueError("the snapshot probe requires WAL mode")
    with writer:
        store._init_db(writer)
        for run in RUNS:
            tokens = [rng.randint(1, 1000) for _ in SEATS]
            writer.execute(
                "INSERT INTO runs(run_key,label,task,mode,tokens_in,tokens_out) VALUES(?,?,?,?,?,?)",
                (run, run, "api", "team", sum(tokens), 0),
            )
            writer.executemany(
                "INSERT INTO seats(run_key,seat,model,tokens_in,tokens_out) VALUES(?,?,?,?,?)",
                ((run, seat, seat, n, 0) for seat, n in zip(SEATS, tokens, strict=True)),
            )


def _commit_update(writer: sqlite3.Connection, run: str, seat: str) -> None:
    assert run in RUNS and seat in SEATS and not writer.in_transaction
    with writer:
        run_rows = writer.execute(
            "UPDATE runs SET tokens_in=tokens_in+1 WHERE run_key=?", (run,)
        ).rowcount
        seat_rows = writer.execute(
            "UPDATE seats SET tokens_in=tokens_in+1 WHERE run_key=? AND seat=?", (run, seat)
        ).rowcount
        assert run_rows == seat_rows == 1
    assert not writer.in_transaction


def _export(db: Path, out: Path, fmt: str) -> Snapshot:
    export_data.export_dataset(db, out, fmt)
    return (out / f"runs.{fmt}").read_bytes(), (out / f"seats.{fmt}").read_bytes()


def _interleaved_export(
    db: Path, out: Path, fmt: str, writer: sqlite3.Connection, run: str, seat: str, split_read: bool,
) -> Snapshot:
    read_rows = export_data._bounded_rows
    reads = 0

    def read(conn: sqlite3.Connection, sql: str, values: tuple[str, ...], table: str) -> list[sqlite3.Row]:
        nonlocal reads
        if reads >= len(TABLES) or table != TABLES[reads]:
            raise ValueError(f"unexpected export read {reads + 1}: {table}")
        rows = read_rows(conn, sql, values, table)
        reads += 1
        if table == "runs":
            _commit_update(writer, run, seat)
            if split_read:
                conn.commit()
        return rows

    with patch.object(export_data, "_bounded_rows", read):
        observed = _export(db, out, fmt)
    if reads != len(TABLES):
        raise ValueError("the export did not exercise the run/seat read boundary")
    return observed


def _version(before: bytes, observed: bytes, after: bytes) -> str:
    if before == after:
        raise ValueError("the update did not change both reference exports")
    if observed == before:
        return "before"
    return "after" if observed == after else "neither"


def build_report(
    root: Path | None = None, fmt: str = "csv", seed: int = 0, split_read: bool = False,
) -> dict[str, Any]:
    assert fmt in FORMATS and 0 <= seed <= MAX_SEED
    rng = random.Random(seed)
    run, seat = rng.choice(RUNS), rng.choice(SEATS)
    with TemporaryDirectory(prefix="rs-export-snapshot-", dir=root) as raw:
        work = Path(raw)
        db = work / "store.db"
        with closing(sqlite3.connect(db, timeout=0)) as writer:
            _seed_store(writer, rng)
            before = _export(db, work / "before", fmt)
            observed = _interleaved_export(db, work / "observed", fmt, writer, run, seat, split_read)
            after = _export(db, work / "after", fmt)
    runs = _version(before[0], observed[0], after[0])
    seats = _version(before[1], observed[1], after[1])
    snapshot = runs if runs == seats and runs != "neither" else "mixed"
    return {
        "schema": 1, "ok": snapshot != "mixed", "snapshot": snapshot,
        "runs_snapshot": runs, "seats_snapshot": seats, "format": fmt, "seed": seed,
        "updated_run": run, "updated_seat": seat, "split_read": split_read,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(fmt=args.format, seed=args.seed, split_read=args.split_read)
        text = canon(report) if args.json else (
            f"Store export snapshot: {args.format} seed={args.seed} snapshot={report['snapshot']} "
            f"runs={report['runs_snapshot']} seats={report['seats_snapshot']}"
        )
        if args.out is None:
            print(text)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
    except (OSError, sqlite3.Error, ValueError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_replay(root: Path, fmt: str, seed: int) -> None:
    argv = ("--format", fmt, "--seed", str(seed))
    clean = build_report(root, fmt, seed)
    assert clean["ok"] and clean["snapshot"] in ("before", "after")
    assert clean["runs_snapshot"] == clean["seats_snapshot"] == clean["snapshot"]
    assert _capture((*argv, "--strict", "--json")) == (0, canon(clean) + "\n", "")

    fault = build_report(root, fmt, seed, split_read=True)
    assert not fault["ok"] and fault["snapshot"] == "mixed"
    assert (fault["runs_snapshot"], fault["seats_snapshot"]) == ("before", "after")
    code, text, errors = _capture((*argv, "--split-read", "--strict"))
    assert code == 1 and not errors and "snapshot=mixed" in text
    target = root / "reports" / f"{fmt}.json"
    assert _capture((*argv, "--split-read", "--out", str(target), "--json")) == (0, "", "")
    written = target.read_text(encoding="utf-8")
    assert json.loads(written) == fault and written == canon(fault) + "\n"


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=root) as raw:
        for fmt, seed in (("csv", 17), ("jsonl", MAX_SEED)):
            _dst_replay(Path(raw), fmt, seed)
    code, text, errors = _capture(("--help",))
    assert code == 0 and not errors and "--split-read" in text
    for argv in (("--format", "xml"), ("--seed", "-1"), ("--seed", str(MAX_SEED + 1))):
        code, text, errors = _capture(argv)
        assert code == 2 and not text and "error:" in errors


if __name__ == "__main__":
    raise SystemExit(main())
