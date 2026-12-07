from __future__ import annotations

import argparse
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

_PAYLOADS = (("evt-1", "left\u0085right"), ("evt-2", "before\u2028after"))
type _EventRows = list[list[int | str]]


def _make_input(run: Path, reverse: bool) -> _EventRows:
    run.mkdir()
    payloads = _PAYLOADS[::-1] if reverse else _PAYLOADS
    expected = []
    previous = GENESIS
    with (run / "events.jsonl").open("wb") as handle:
        for seq, (event_id, text) in enumerate(payloads, 1):
            row = make_row(previous, seq, float(seq), "send", "solo", {"id": event_id, "text": text})
            encoded = canon(row).encode("utf-8")
            assert encoded.count(text.encode("utf-8")) == 1
            assert b"\n" not in encoded and b"\r" not in encoded
            handle.write(encoded + b"\n")
            expected.append([seq, event_id, text])
            previous = row["entry_hash"]
    return expected


def _probe(root: Path, reverse: bool) -> dict[str, Any]:
    run = root / "run"
    db = root / "store.db"
    expected = _make_input(run, reverse)
    store.ingest_path(db, run)
    result = store.query_sql(
        db,
        "SELECT seq, json_extract(detail_json, '$.id'), json_extract(detail_json, '$.text') "
        "FROM events ORDER BY seq, run_key",
        limit=len(expected) + 1,
    )
    actual = result["rows"]
    return {"ok": actual == expected, "expected": expected, "actual": actual}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.store_jsonl_line_boundaries",
        description="Check that the store preserves literal Unicode separators in native JSONL events.",
    )
    parser.add_argument("--reverse", action="store_true", help="reverse the fixture payload order")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 if persisted events differ")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _text(report: dict[str, Any]) -> str:
    return (
        f"Store JSONL line boundaries: {'PASS' if report['ok'] else 'FAIL'}\n"
        f"Expected: {report['expected']!r}\n"
        f"Actual: {report['actual']!r}"
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        with tempfile.TemporaryDirectory(prefix="rs-store-jsonl-") as temporary:
            report = _probe(Path(temporary), args.reverse)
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


def _dst_report(expected: _EventRows, actual: _EventRows) -> str:
    return canon({"ok": expected == actual, "expected": expected, "actual": actual}) + "\n"


def _dst_fault(
    statement: str, parameters: tuple[int | str, ...], expected: _EventRows, actual: _EventRows
) -> None:
    ingest = store.ingest_path

    def corrupt(db_path: Path, target: Path, audits_path: Path | None = None) -> dict[str, Any]:
        result = ingest(db_path, target, audits_path)
        with closing(sqlite3.connect(db_path)) as conn, conn:
            affected = conn.execute(statement, parameters).rowcount
            assert affected == 1
        return result

    assert actual != expected
    failed = _dst_report(expected, actual)
    with patch.object(store, "ingest_path", corrupt):
        assert _dst_cli(("--json", "--strict")) == (1, failed, "")
        assert _dst_cli(("--json",)) == (0, failed, "")


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    code, output, errors = _dst_cli(("--help",))
    assert code == 0 and not errors
    assert all(flag in output for flag in ("--json", "--out", "--strict", "--reverse"))
    expected: _EventRows = [[1, "evt-1", "left\u0085right"], [2, "evt-2", "before\u2028after"]]
    reversed_expected: _EventRows = [[1, *expected[1][1:]], [2, *expected[0][1:]]]
    with tempfile.TemporaryDirectory(prefix="jsonl-boundaries-dst-", dir=root) as raw:
        for flags, rows in (((), expected), (("--reverse",), reversed_expected)):
            rendered = _dst_report(rows, rows)
            args = ("--json", *flags)
            assert _dst_cli((*args, "--strict")) == (0, rendered, "")
            target = Path(raw) / ("reverse" if flags else "forward") / "report.json"
            assert _dst_cli((*args, "--out", str(target))) == (0, "", "")
            assert target.read_text(encoding="utf-8") == rendered
    code, output, errors = _dst_cli(())
    assert code == 0 and not errors and "PASS" in output
    _dst_fault("DELETE FROM events WHERE seq=?", (1,), expected, [expected[1]])
    update = "UPDATE events SET detail_json=json_set(detail_json,?,?) WHERE seq=?"
    _dst_fault(update, ("$.id", "evt-other", 1), expected, [[1, "evt-other", "left\u0085right"], expected[1]])
    _dst_fault(update, ("$.text", "before after", 2), expected, [expected[0], [2, "evt-2", "before after"]])


if __name__ == "__main__":
    raise SystemExit(main())
