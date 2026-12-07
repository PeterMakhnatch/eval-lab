from __future__ import annotations

import argparse
import json
import sqlite3
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import TypedDict
from unittest.mock import patch

from . import store
from .rt_common import GENESIS, canon, make_row


class ProbeReport(TypedDict):
    ok: bool
    timing: str
    valid_committed: bool
    valid_error: str | None
    orphan_committed: bool
    orphan_error: str | None


def _prepare(db: Path, timing: str) -> None:
    assert timing in ("immediate", "deferred")
    constraint = "DEFERRABLE INITIALLY DEFERRED" if timing == "deferred" else "NOT DEFERRABLE"
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
        conn.execute("CREATE TABLE probe_parent(label TEXT PRIMARY KEY)")
        conn.execute("INSERT INTO probe_parent VALUES ('valid')")
        conn.execute(
            f"CREATE TABLE probe_child(label TEXT NOT NULL REFERENCES probe_parent(label) {constraint})"
        )
        conn.execute("""CREATE TRIGGER probe_store_writer AFTER INSERT ON runs BEGIN
            INSERT INTO probe_child(label) VALUES (NEW.label);
        END""")


def _ingest_child(db: Path, label: str) -> str | None:
    assert label in ("valid", "orphan")
    run = db.parent / label
    run.mkdir()
    row = make_row(GENESIS, 1, 1.0, "world_started", None, {"task": "fk-probe", "mode": "solo"})
    (run / "events.jsonl").write_text(canon(row) + "\n", encoding="utf-8")
    try:
        store.ingest_path(db, run)
    except sqlite3.IntegrityError as exc:
        return exc.sqlite_errorname
    return None


def _children(db: Path) -> tuple[str, ...]:
    with closing(store._readonly(db)) as reader:
        rows = reader.execute("SELECT label FROM probe_child ORDER BY label LIMIT 3").fetchall()
    return tuple(label for (label,) in rows)


def probe(temp_dir: Path | None = None, timing: str = "deferred") -> ProbeReport:
    with tempfile.TemporaryDirectory(prefix="rs-store-fk-", dir=temp_dir) as temporary:
        db = Path(temporary) / "store.db"
        _prepare(db, timing)
        valid_error = _ingest_child(db, "valid")
        after_valid = _children(db)
        orphan_error = _ingest_child(db, "orphan")
        after_orphan = _children(db)
    valid_committed = valid_error is None and after_valid == ("valid",) and "valid" in after_orphan
    orphan_rejected = orphan_error == "SQLITE_CONSTRAINT_FOREIGNKEY" and after_orphan == ("valid",)
    return {
        "ok": valid_committed and orphan_rejected,
        "timing": timing,
        "valid_committed": valid_committed,
        "valid_error": valid_error,
        "orphan_committed": "orphan" in after_orphan,
        "orphan_error": orphan_error,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.store_foreign_key_enforcement",
        description="Check foreign-key enforcement on the store writer using a disposable database.",
    )
    parser.add_argument("--temp-dir", type=Path, help="existing directory for probe scratch space")
    parser.add_argument(
        "--timing", choices=("immediate", "deferred"), default="deferred",
        help="check the foreign key at insert or at commit (default: deferred)",
    )
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 unless only the valid child commits")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = probe(args.temp_dir, args.timing)
        text = canon(report) if args.json else (
            f"Store foreign-key enforcement ({report['timing']}): {'PASS' if report['ok'] else 'FAIL'}\n"
            f"Valid child: committed={report['valid_committed']}, error={report['valid_error']}\n"
            f"Orphan child: committed={report['orphan_committed']}, error={report['orphan_error']}"
        )
        if args.out is None:
            print(text)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
    except (OSError, sqlite3.Error, ValueError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


@contextmanager
def _dst_writer(enforce: bool, reject: str | None = None) -> Iterator[None]:
    assert reject in (None, "valid", "orphan")

    def connect(db: str | Path, *, uri: bool = False) -> sqlite3.Connection:
        conn = sqlite3.connect(db, uri=uri)
        if uri:
            return conn
        conn.execute("PRAGMA foreign_keys=ON" if enforce else "PRAGMA foreign_keys=OFF")
        if reject is not None:
            conn.execute(f"""CREATE TEMP TRIGGER reject_child BEFORE INSERT ON probe_child
                WHEN NEW.label = '{reject}' BEGIN SELECT RAISE(ABORT, 'injected rejection'); END""")
        return conn

    with patch.object(store, "sqlite3", wraps=sqlite3) as driver:
        driver.connect.side_effect = connect
        yield


def _dst_cli(argv: Sequence[str]) -> tuple[int, str]:
    with redirect_stdout(StringIO()) as output:
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue()


def _dst_cases(root: Path) -> None:
    args = ("--temp-dir", str(root))
    for timing in ("immediate", "deferred"):
        with _dst_writer(True):
            good = probe(root, timing)
            assert good["ok"] and good["valid_committed"] and good["valid_error"] is None
            assert not good["orphan_committed"] and good["orphan_error"] == "SQLITE_CONSTRAINT_FOREIGNKEY"
            assert _dst_cli((*args, "--timing", timing, "--json", "--strict")) == (0, canon(good) + "\n")
    with _dst_writer(False):
        code, output = _dst_cli((*args, "--strict", "--json"))
        bad = json.loads(output)
        assert code == 1 and not bad["ok"] and bad["valid_committed"] and bad["orphan_committed"]
        assert bad["orphan_error"] is None and _dst_cli((*args, "--json")) == (0, output)
    with _dst_writer(True, "valid"):
        lost = probe(root)
        assert not lost["ok"] and not lost["valid_committed"] and not lost["orphan_committed"]
        assert lost["valid_error"] == "SQLITE_CONSTRAINT_TRIGGER"
        assert lost["orphan_error"] == "SQLITE_CONSTRAINT_FOREIGNKEY"
    with _dst_writer(False, "orphan"):
        unrelated = probe(root)
        assert not unrelated["ok"] and unrelated["valid_committed"] and not unrelated["orphan_committed"]
        assert unrelated["orphan_error"] == "SQLITE_CONSTRAINT_TRIGGER"


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    code, help_text = _dst_cli(("--help",))
    assert code == 0 and "--timing" in help_text and "--strict" in help_text
    with tempfile.TemporaryDirectory(prefix="store-fk-dst-", dir=root) as temporary:
        scratch = Path(temporary)
        sentinel = scratch / "store.db"
        sentinel.write_bytes(b"not a probe database")
        _dst_cases(scratch)
        args = ("--temp-dir", str(scratch))
        observed = probe(scratch)
        assert observed["valid_committed"]
        assert _dst_cli((*args, "--strict", "--json")) == (int(not observed["ok"]), canon(observed) + "\n")
        code, text = _dst_cli(args)
        assert code == 0 and ("PASS" if observed["ok"] else "FAIL") in text
        assert _dst_cli((*args, "--json", "--out", str(scratch / "report.json"))) == (0, "")
        report = scratch / "report.json"
        assert report.read_text(encoding="utf-8") == canon(observed) + "\n"
        assert sentinel.read_bytes() == b"not a probe database"
        assert set(scratch.iterdir()) == {report, sentinel}


if __name__ == "__main__":
    raise SystemExit(main())
