from __future__ import annotations

import argparse
import resource
import subprocess
import sys
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from typing import TypedDict

from .rt_common import canon

MAX_FILES = 65_536
PROBE_TIMEOUT_SECONDS = 5
CHILD_PROBE = """\
import errno, os, resource, sys

required = int(sys.argv[1])
soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
if len(sys.argv) == 3:
    cap = int(sys.argv[2])
    if soft == resource.RLIM_INFINITY or cap < soft:
        resource.setrlimit(resource.RLIMIT_NOFILE, (cap, hard))
        soft, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
opened = 0
for _ in range(required):
    try:
        os.open(os.devnull, os.O_RDONLY)
    except OSError as exc:
        if exc.errno != errno.EMFILE:
            raise
        break
    opened += 1
print(opened, soft)
"""


class BudgetReport(TypedDict):
    schema: int
    required_files: int
    achieved_files: int
    soft_limit: int | None
    error: str | None
    ok: bool


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.seat_open_file_budget",
        description="Test simultaneous file opens in a disposable process inside the current seat.",
        epilog="The count excludes standard streams. The child holds each descriptor until it exits.",
    )
    parser.add_argument("--required-files", type=int, required=True, metavar="N",
                        help=f"number of additional open files the workload needs (0..{MAX_FILES})")
    parser.add_argument("--soft-limit", type=int, metavar="N",
                        help="cap the child's soft RLIMIT_NOFILE; never raise the inherited limit")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON (null soft limit means unlimited)")
    parser.add_argument("--strict", action="store_true", help="exit 1 if open returns EMFILE")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def build_report(required_files: int, soft_limit: int | None = None) -> BudgetReport:
    if type(required_files) is not int or not 0 <= required_files <= MAX_FILES:
        raise ValueError(f"--required-files must be between 0 and {MAX_FILES}")
    argv = [sys.executable, "-I", "-S", "-c", CHILD_PROBE, str(required_files)]
    if soft_limit is not None:
        if type(soft_limit) is not int or soft_limit < 0:
            raise ValueError("--soft-limit must be nonnegative")
        argv.append(str(soft_limit))
    try:
        child = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                               timeout=PROBE_TIMEOUT_SECONDS, check=False)
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"seat probe timed out after {PROBE_TIMEOUT_SECONDS} seconds") from exc
    if child.returncode != 0:
        lines = child.stderr.splitlines()
        cause = lines[-1] if lines else "no diagnostic"
        raise ValueError(f"seat probe exited {child.returncode}: {cause}")
    achieved, soft = map(int, child.stdout.split())
    assert 0 <= achieved <= required_files
    assert soft == resource.RLIM_INFINITY or soft >= 0
    ok = achieved == required_files
    return {"schema": 1, "required_files": required_files, "achieved_files": achieved,
            "soft_limit": None if soft == resource.RLIM_INFINITY else soft,
            "error": None if ok else "EMFILE", "ok": ok}


def format_text(report: BudgetReport) -> str:
    soft = report["soft_limit"] if report["soft_limit"] is not None else "unlimited"
    status = report["error"] or "ok"
    return (f"{status}: achieved_files={report['achieved_files']} "
            f"required_files={report['required_files']} soft_limit={soft}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.required_files, args.soft_limit)
        text = canon(report) if args.json else format_text(report)
        if args.out is None:
            print(text)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _dst_call(*argv: str) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_cli(root: Path) -> None:
    from unittest.mock import patch

    code, text, errors = _dst_call("--help")
    assert code == 0 and errors == "" and "--required-files" in text and "--soft-limit" in text
    invalid = (
        (),
        ("--required-files", "-1"),
        ("--required-files", str(MAX_FILES + 1)),
        ("--required-files", "1.5"),
        ("--required-files", "0", "--soft-limit", "-1"),
    )
    for argv in invalid:
        code, text, errors = _dst_call(*argv)
        assert code == 2 and text == "" and "error:" in errors
    target = root / "not-measured.json"
    with patch.object(sys, "executable", str(root / "missing-python")):
        code, text, errors = _dst_call("--required-files", "1", "--json", "--out", str(target))
    assert code == 2 and text == "" and "error:" in errors and not target.exists()


def _dst_boundary(seed: int) -> None:
    available = Random(seed).randint(1, 4)
    cap = available + 3
    for excess in (0, 1):
        required = available + excess
        argv = ("--required-files", str(required), "--soft-limit", str(cap), "--json", "--strict")
        expected = {"schema": 1, "required_files": required, "achieved_files": available,
                    "soft_limit": cap, "error": "EMFILE" if excess else None, "ok": excess == 0}
        assert _dst_call(*argv) == (excess, canon(expected) + "\n", "")


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    limits = resource.getrlimit(resource.RLIMIT_NOFILE)
    soft = None if limits[0] == resource.RLIM_INFINITY else limits[0]
    zero = {"schema": 1, "required_files": 0, "achieved_files": 0, "soft_limit": soft,
            "error": None, "ok": True}
    assert _dst_call("--required-files", "0", "--json", "--strict") == (0, canon(zero) + "\n", "")
    for seed in (7, 42):
        _dst_boundary(seed)
    with TemporaryDirectory(dir=root) as raw:
        scratch = Path(raw)
        _dst_cli(scratch)
        target = scratch / "nested" / "report.json"
        argv = ("--required-files", str(MAX_FILES), "--soft-limit", "3")
        assert _dst_call(*argv, "--strict", "--json", "--out", str(target)) == (1, "", "")
        exhausted = {**zero, "required_files": MAX_FILES, "soft_limit": 3, "error": "EMFILE", "ok": False}
        assert target.read_text(encoding="utf-8") == canon(exhausted) + "\n"
        code, text, errors = _dst_call(*argv)
        assert code == 0 and errors == "" and "EMFILE" in text
        assert "achieved_files=0" in text and "soft_limit=3" in text
    assert resource.getrlimit(resource.RLIMIT_NOFILE) == limits


if __name__ == "__main__":
    raise SystemExit(main())
