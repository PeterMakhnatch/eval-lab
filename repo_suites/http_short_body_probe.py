from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import tempfile
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from http.client import HTTPConnection, IncompleteRead
from io import StringIO
from pathlib import Path
from typing import TypedDict
from unittest.mock import patch

from . import rt_seat
from .rt_common import canon

_BODY = b"\x00asset\xff\n"
_CASES = {
    "complete": (len(_BODY), _BODY),
    "empty": (0, b""),
    "short": (len(_BODY), _BODY[:-1]),
    "short-empty": (len(_BODY), b""),
}
_CLIENT = "repo_suites.rt_seat.asset"


class CaseResult(TypedDict):
    case: str
    content_length: int
    body_bytes: int
    written_bytes: int | None
    client_success: bool
    client_error: str | None
    finding: str | None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.http_short_body_probe",
        description="Check the runner's asset download against fixed HTTP responses without contacting a hub.",
        allow_abbrev=False,
    )
    parser.add_argument("--case", choices=("all", *_CASES), default="all", help="select a response fixture")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 for an accepted short body or a failed control")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _finding(length: int, body: bytes, written: bytes | None, success: bool) -> str | None:
    assert 0 <= len(body) <= length
    if len(body) < length:
        return "accepted_short_body" if success else None
    if not success:
        return "rejected_complete_body"
    return "output_mismatch" if written != body else None


def _probe(name: str, root: Path) -> CaseResult:
    length, body = _CASES[name]
    output = root / name
    assert not output.exists()
    header = f"HTTP/1.1 200 OK\r\nContent-Length: {length}\r\nConnection: close\r\n\r\n"
    env = {"RS_URL": "http://127.0.0.1", "SEAT_TOKEN": "probe"}
    error = None
    reader, peer = socket.socketpair()
    with reader, peer:
        reader.settimeout(0.25)
        peer.settimeout(0.25)
        peer.sendall(header.encode("ascii") + body)
        peer.shutdown(socket.SHUT_WR)

        def attach(connection: HTTPConnection) -> None:
            assert connection.host == "127.0.0.1" and connection.sock is None
            connection.sock = reader

        with (
            patch.dict(os.environ, env),
            patch.object(HTTPConnection, "connect", autospec=True, side_effect=attach) as connect,
        ):
            try:
                rt_seat.asset(argparse.Namespace(name="probe.bin", output=output))
            except (rt_seat.Refused, IncompleteRead) as exc:
                error = type(exc).__name__
            connect.assert_called_once()
    written = output.read_bytes() if output.exists() else None
    return {
        "case": name,
        "content_length": length,
        "body_bytes": len(body),
        "written_bytes": None if written is None else len(written),
        "client_success": error is None,
        "client_error": error,
        "finding": _finding(length, body, written, error is None),
    }


def _format_text(rows: Sequence[CaseResult]) -> str:
    assert 0 < len(rows) <= len(_CASES)
    lines = [f"HTTP short-body probe: {_CLIENT}"]
    for row in rows:
        outcome = row['client_error'] or 'success'
        lines.append(
            f"{row['case']}: Content-Length={row['content_length']} body_bytes={row['body_bytes']} "
            f"client={outcome} finding={row['finding'] or 'none'}"
        )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    names = tuple(_CASES) if args.case == "all" else (args.case,)
    try:
        with tempfile.TemporaryDirectory(prefix="http-short-body-") as directory:
            rows = [_probe(name, Path(directory)) for name in names]
        ok = all(row["finding"] is None for row in rows)
        report = {"schema": 1, "client": _CLIENT, "ok": ok, "cases": rows}
        text = (canon(report) if args.json else _format_text(rows)) + "\n"
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
        sys.stdout.write(text)
    except OSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return int(args.strict and not ok)


def _invoke(*argv: str) -> tuple[int, str, str]:
    with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, out.getvalue(), err.getvalue()


def _dst_responses(root: Path) -> None:
    path = root / "reports" / "all.json"
    code, text, errors = _invoke("--json", "--out", str(path))
    assert code == 0 and not errors and path.read_text(encoding="utf-8") == text
    report = json.loads(text)
    assert text == canon(report) + "\n"
    rows = report["cases"]
    assert [row["case"] for row in rows] == list(_CASES)
    findings = []
    for row, (declared, body) in zip(rows, _CASES.values(), strict=True):
        assert (row["content_length"], row["body_bytes"]) == (declared, len(body))
        if len(body) == declared:
            assert row["client_success"] and row["written_bytes"] == declared
        expected = "accepted_short_body" if row["client_success"] and len(body) < declared else None
        assert row["finding"] == expected
        findings.append(expected)
    assert report["ok"] == (not any(findings))
    assert _invoke("--strict", "--json") == (int(any(findings)), text, "")


def _dst_flags() -> None:
    code, text, errors = _invoke("--strict", "--case", "empty")
    assert code == 0 and not errors and "empty: Content-Length=0 body_bytes=0 client=success" in text
    assert "short:" not in text
    code, text, errors = _invoke("--help")
    assert code == 0 and "--case" in text and "--strict" in text and not errors
    code, text, errors = _invoke("--case", "missing")
    assert code == 2 and not text and "invalid choice" in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as directory:
        _dst_responses(Path(directory))
    _dst_flags()
    length = len(_BODY)
    for size in range(length):
        prefix = _BODY[:size]
        assert _finding(length, prefix, prefix, True) == "accepted_short_body"
        assert _finding(length, prefix, None, False) is None
    assert _finding(length, _BODY, bytes(length), True) == "output_mismatch"
    assert _finding(0, b"", None, True) == "output_mismatch"
    assert _finding(0, b"", None, False) == "rejected_complete_body"


if __name__ == "__main__":
    raise SystemExit(main())
