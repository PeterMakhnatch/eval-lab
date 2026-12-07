from __future__ import annotations

import argparse
import io
import json
import os
import random
import re
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Literal, NamedTuple, TypedDict
from unittest.mock import patch
from uuid import UUID

from .rt_common import canon

PROBE_TIMEOUT_SECONDS = 10
MAX_ID_BYTES = 128
_ID_LINE = re.compile(rb"([A-Za-z0-9][A-Za-z0-9._:-]{0,127})(?:\r?\n)?")
_CONNECTION_ERRORS = (
    b"cannot connect to the docker daemon",
    b"failed to connect to the docker",
    b"error during connect",
    b"connection refused",
    b"i/o timeout",
)
type ProbeError = Literal["unreachable", "probe_error", "invalid_response"]


class _Failure(NamedTuple):
    status: ProbeError
    reason: str


class Report(TypedDict):
    status: Literal["recorded", "match", "mismatch"] | ProbeError
    launch_id: str | None
    cleanup_id: str | None
    reason: str


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.docker_daemon_continuity",
        description="Record the active Docker daemon ID at launch or compare it before cleanup. Never runs cleanup.",
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--record-launch", type=Path, metavar="PATH", help="save the launch ID in a new file")
    source.add_argument("--launch-file", type=Path, metavar="PATH", help="compare against a saved single-line ID")
    source.add_argument("--launch-id", metavar="ID", help="compare against this recorded Docker daemon ID")
    parser.add_argument("--json", action="store_true", help="print canonical JSON instead of text")
    parser.add_argument("--strict", action="store_true", help="exit 1 for a mismatch, 2 if the comparison is unknown")
    parser.add_argument("--out", type=Path, help="also write the printed report to this file")
    return parser


def _parse_id(raw: bytes) -> str:
    match = _ID_LINE.fullmatch(raw)
    if match is None:
        raise ValueError(f"expected one Docker daemon ID of at most {MAX_ID_BYTES} ASCII characters")
    return match[1].decode("ascii")


def _probe() -> str | _Failure:
    try:
        result = subprocess.run(
            ("docker", "info", "--format", "{{.ID}}"), stdin=subprocess.DEVNULL,
            capture_output=True, timeout=PROBE_TIMEOUT_SECONDS, check=False,
        )
    except subprocess.TimeoutExpired:
        return _Failure("unreachable", f"Docker did not respond within {PROBE_TIMEOUT_SECONDS} seconds")
    except OSError as exc:
        return _Failure("probe_error", f"Cannot run the Docker CLI: {exc.strerror or 'OS error'}")
    if result.returncode != 0:
        detail = result.stderr[:4096].lower()
        if any(message in detail for message in _CONNECTION_ERRORS):
            return _Failure("unreachable", "Docker could not connect to the daemon")
        return _Failure("probe_error", f"docker info exited {result.returncode} without a usable observation")
    try:
        return _parse_id(result.stdout)
    except ValueError:
        return _Failure("invalid_response", "Docker replied without a valid daemon ID")


def _record(path: Path, daemon_id: str) -> None:
    assert daemon_id.isascii() and 0 < len(daemon_id) <= MAX_ID_BYTES
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete_on_close=False) as staged:
        staged.write(daemon_id.encode("ascii") + b"\n")
        staged.close()
        os.link(staged.name, path)


def _compare(launch_id: str | None, record_path: Path | None) -> Report:
    assert (launch_id is None) == (record_path is not None)
    current = _probe()
    if isinstance(current, _Failure):
        return {"status": current.status, "launch_id": launch_id, "cleanup_id": None, "reason": current.reason}
    if record_path is not None:
        _record(record_path, current)
        return {"status": "recorded", "launch_id": current, "cleanup_id": None, "reason": "Saved the launch daemon ID"}
    assert launch_id is not None
    same = current == launch_id
    return {
        "status": "match" if same else "mismatch", "launch_id": launch_id, "cleanup_id": current,
        "reason": "Cleanup reached the launch daemon" if same else "Cleanup reached a different daemon",
    }


def _launch_id(args: argparse.Namespace) -> str | None:
    path: Path | None = args.record_launch or args.launch_file
    out: Path | None = args.out
    if path is not None and out is not None and (
        os.path.realpath(path) == os.path.realpath(out) or (path.exists() and out.exists() and path.samefile(out))
    ):
        raise ValueError("--out must not overwrite the launch record")
    if args.record_launch is not None:
        if os.path.lexists(args.record_launch):
            raise ValueError("launch record already exists; choose a new path")
        return None
    if args.launch_file is not None:
        if not args.launch_file.is_file():
            raise ValueError("--launch-file must name a regular file containing the launch daemon ID")
        with args.launch_file.open("rb") as source:
            return _parse_id(source.read(MAX_ID_BYTES + 3))
    return _parse_id(args.launch_id.encode("utf-8"))


def _text(report: Report) -> str:
    return (
        f"{report['status']}: {report['reason']}\n"
        f"launch_id={report['launch_id'] or 'unknown'} cleanup_id={report['cleanup_id'] or 'unknown'}"
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = _compare(_launch_id(args), args.record_launch)
        text = (canon(report) if args.json else _text(report)) + "\n"
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
        sys.stdout.write(text)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    if report["status"] in ("match", "recorded") or (not args.strict and args.record_launch is None):
        return 0
    return 1 if report["status"] == "mismatch" else 2


type _Outcome = subprocess.CompletedProcess[bytes] | Exception


def _dst_invoke(argv: Sequence[str], outcome: _Outcome | None = None) -> tuple[int, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with (
        redirect_stdout(stdout), redirect_stderr(stderr),
        patch.object(subprocess, "run", side_effect=[] if outcome is None else [outcome]) as probe,
    ):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    assert probe.call_count == int(outcome is not None)
    if outcome is not None:
        args, kwargs = probe.call_args
        assert tuple(args[0]) == ("docker", "info", "--format", "{{.ID}}")
        assert 0 < kwargs["timeout"] <= 30
        assert kwargs.get("env") is None and not kwargs.get("shell")
    if code == 2 and not stdout.getvalue():
        assert "error:" in stderr.getvalue()
    else:
        assert not stderr.getvalue()
    return code, stdout.getvalue()


def _dst_report(text: str, status: str, launch_id: str | None, cleanup_id: str | None) -> None:
    report = json.loads(text)
    assert (report["status"], report["launch_id"], report["cleanup_id"]) == (status, launch_id, cleanup_id)
    assert report["reason"] and text == canon(report) + "\n"


def _dst_stateful(root: Path, launch_id: str) -> Path:
    evidence = root / "state" / "launch-id"
    destination = root / "reports" / "launch.json"
    original = launch_id.encode() + b"\n"
    reply = subprocess.CompletedProcess([], 0, original, b"")
    code, text = _dst_invoke(("--record-launch", str(evidence), "--json", "--out", str(destination)), reply)
    assert code == 0 and evidence.read_bytes() == original and destination.read_text() == text
    _dst_report(text, "recorded", launch_id, None)
    code, text = _dst_invoke(("--launch-id", launch_id, "--strict", "--json"), reply)
    assert code == 0
    _dst_report(text, "match", launch_id, launch_id)
    changed = launch_id[:-1] + ("0" if launch_id[-1] != "0" else "1")
    for current, status, strict_code in (
        (launch_id, "match", 0), (changed, "mismatch", 1), (launch_id.upper(), "mismatch", 1),
    ):
        reply = subprocess.CompletedProcess([], 0, current.encode() + b"\n", b"")
        argv = ("--launch-file", str(evidence), "--out", str(destination))
        code, text = _dst_invoke((*argv, "--strict", "--json"), reply)
        assert code == strict_code and destination.read_bytes() == text.encode()
        _dst_report(text, status, launch_id, current)
        code, text = _dst_invoke(argv, reply)
        assert code == 0 and status in text and launch_id in text and current in text
        assert destination.read_text() == text and evidence.read_bytes() == original
    return evidence


def _dst_failures(evidence: Path, launch_id: str) -> None:
    raw = evidence.read_bytes()
    offline = subprocess.CompletedProcess([], 1, raw, b"Cannot connect to the Docker daemon")
    faults: tuple[tuple[_Outcome, str], ...] = (
        (offline, "unreachable"),
        (subprocess.TimeoutExpired("docker", 10, output=raw), "unreachable"),
        (FileNotFoundError("docker"), "probe_error"),
        (subprocess.CompletedProcess([], 1, raw, b"template error"), "probe_error"),
        (subprocess.CompletedProcess([], 0, b"", b""), "invalid_response"),
        (subprocess.CompletedProcess([], 0, raw + raw, b""), "invalid_response"),
    )
    for fault, status in faults:
        argv = ("--launch-file", str(evidence), "--json")
        code, text = _dst_invoke((*argv, "--strict"), fault)
        assert code == 2 and evidence.read_bytes() == raw
        _dst_report(text, status, launch_id, None)
        assert _dst_invoke(argv, fault) == (0, text)
    failed = evidence.with_name("failed-launch")
    code, text = _dst_invoke(("--record-launch", str(failed), "--json"), offline)
    assert code == 2 and not failed.exists()
    _dst_report(text, "unreachable", None, None)


def _dst_guards(root: Path, evidence: Path) -> None:
    original = evidence.read_bytes()
    alias = root / "alias"
    alias.hardlink_to(evidence)
    malformed = root / "bad-record"
    malformed.write_bytes(b"x" * (MAX_ID_BYTES + 1))
    for argv in (
        (), ("--record-launch", str(evidence)), ("--record-launch", str(root / "new"), "--out", str(root / "new")),
        ("--launch-file", str(evidence), "--out", str(alias)), ("--launch-file", str(root / "absent")),
        ("--launch-id", "two IDs"), ("--launch-file", str(malformed)), ("--launch-id", "a", "--launch-file", "b"),
    ):
        assert _dst_invoke(argv) == (2, "")
        assert evidence.read_bytes() == original
    code, help_text = _dst_invoke(("--help",))
    assert code == 0 and all(flag in help_text for flag in ("--record-launch", "--launch-file", "--strict", "--json", "--out"))


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    launch_id = str(UUID(int=random.Random(20261207).getrandbits(128), version=4))
    with tempfile.TemporaryDirectory(dir=root) as temporary:
        base = Path(temporary)
        evidence = _dst_stateful(base, launch_id)
        _dst_failures(evidence, launch_id)
        _dst_guards(base, evidence)


if __name__ == "__main__":
    raise SystemExit(main())
