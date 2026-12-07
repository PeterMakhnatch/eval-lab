from __future__ import annotations

import argparse
import io
import json
import os
import re
import stat
import sys
import tempfile
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import TypedDict

from .rt_common import canon

MAX_TREE_ENTRIES = 100_000
MAX_TREE_DEPTH = 64
LINUX_HEADER_BYTES = 256
MAX_INTERPRETERS = 128
BOMS = (b"\xef\xbb\xbf", b"\xff\xfe", b"\xfe\xff", b"\x00\x00\xfe\xff")


class Finding(TypedDict):
    path: str
    code: str


class Report(TypedDict):
    ok: bool
    scripts_checked: int
    findings: list[Finding]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.script_header_check",
        description="Check script interpreter headers in an already-rendered task tree without executing scripts.",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=Path.cwd(),
        help="already-rendered task tree containing environment, tests, and solution (default: current directory)",
    )
    parser.add_argument(
        "--interpreter",
        action="append",
        metavar="PATH",
        help="interpreter present in the target image; repeat for each path (default: check header syntax only)",
    )
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    parser.add_argument("--strict", action="store_true", help="exit 1 when any finding exists")
    return parser


def _discover(root: Path) -> list[str]:
    if root.is_symlink() or not root.is_dir():
        raise ValueError(f"not a rendered task directory: {root}")
    pending = [(root, 0)]
    scripts: list[str] = []
    visited = 0
    while pending:
        current, depth = pending.pop()
        with os.scandir(current) as entries:
            for entry in entries:
                visited += 1
                if visited > MAX_TREE_ENTRIES:
                    raise ValueError(f"{root}: exceeds {MAX_TREE_ENTRIES} directory entries")
                if entry.is_dir(follow_symlinks=False):
                    if depth >= MAX_TREE_DEPTH:
                        raise ValueError(f"{entry.path}: exceeds directory depth {MAX_TREE_DEPTH}")
                    pending.append((Path(entry.path), depth + 1))
                elif entry.name.endswith(".sh") or entry.name == "rs":
                    relative = Path(entry.path).relative_to(root)
                    if (entry.name.endswith(".sh") or relative.match("environment/seat/rs")) and (
                        entry.is_file(follow_symlinks=False)
                    ):
                        scripts.append(relative.as_posix())
    scripts.sort()
    return scripts


def _open_script(path: str, flags: int) -> int:
    return os.open(path, flags | os.O_NONBLOCK | os.O_NOFOLLOW)


def _read_header(path: Path) -> bytes:
    try:
        with open(path, "rb", buffering=0, opener=_open_script) as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError(f"not a regular file: {path}")
            return stream.read(LINUX_HEADER_BYTES)
    except OSError as exc:
        raise ValueError(f"{path}: {exc.strerror}") from exc


def _finding(header: bytes, interpreters: frozenset[bytes] | None) -> str | None:
    assert len(header) <= LINUX_HEADER_BYTES
    if header.startswith(BOMS):
        return "leading-bom"
    if not header.startswith(b"#!"):
        return "missing-interpreter-path"
    line = header.partition(b"\x00")[0].partition(b"\n")
    if line[1] and line[0].endswith(b"\r"):
        return "crlf-interpreter-line"
    match = re.match(rb"#![ \t]*([^ \t]+)", line[0])
    if match is None or match.end() == LINUX_HEADER_BYTES:
        return "missing-interpreter-path"
    if interpreters is not None and match[1] not in interpreters:
        return "missing-interpreter-path"
    return None


def check_tree(root: Path, interpreters: frozenset[bytes] | None = None) -> Report:
    assert isinstance(root, Path)
    scripts = _discover(root)
    if not scripts:
        raise ValueError(f"no script candidates found under rendered task tree: {root}")
    findings: list[Finding] = []
    for relative in scripts:
        code = _finding(_read_header(root / relative), interpreters)
        if code is not None:
            findings.append({"path": relative, "code": code})
    assert len(findings) <= len(scripts) <= MAX_TREE_ENTRIES
    return {"ok": not findings, "scripts_checked": len(scripts), "findings": findings}


def _format_text(report: Report) -> str:
    lines = [f"ok={str(report['ok']).lower()} scripts_checked={report['scripts_checked']}"]
    lines.extend(f"{finding['path']}: {finding['code']}" for finding in report["findings"])
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        interpreters = None
        if args.interpreter is not None:
            if len(args.interpreter) > MAX_INTERPRETERS:
                raise ValueError(f"expected at most {MAX_INTERPRETERS} target interpreter paths")
            interpreters = frozenset(os.fsencode(path) for path in args.interpreter)
        report = check_tree(args.root, interpreters)
        rendered = canon(report) + "\n" if args.json else _format_text(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered, encoding="utf-8")
        sys.stdout.write(rendered)
        return int(args.strict and not report["ok"])
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _dst_invoke(*args: str) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            status = main(args)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            status = exc.code
    return status, stdout.getvalue(), stderr.getvalue()


def _dst_json(expected_status: int, root: Path, *args: str) -> Report:
    status, output, errors = _dst_invoke("--root", str(root), "--json", *args)
    assert status == expected_status and not errors, (status, errors)
    report = json.loads(output)
    assert output == canon(report) + "\n"
    return report


def _dst_check_real_sample(base: Path) -> Path:
    from . import builder
    from .suite_api import CONTENT

    entry = builder.write_task(CONTENT, "solo", base, token_seed="script-header-dst", overwrite=False)
    report = _dst_json(0, base, "--strict", "--interpreter", "/bin/sh")
    assert report["ok"] and report["scripts_checked"] == 5 and not report["findings"], report
    return base / entry["name"]


def _dst_faults(tree: Path, output: Path) -> None:
    faults = (
        ("environment/hub/start.sh", b"\xef\xbb\xbf#!\r\n", "leading-bom"),
        ("environment/seat/rs", b"#!/bin/sh\r\n", "crlf-interpreter-line"),
        ("environment/seat/seat_start.sh", b"#!/bin/sh -eu\r\n", "crlf-interpreter-line"),
        ("solution/solve.sh", b"#! \t\n/bin/sh\n", "missing-interpreter-path"),
        ("tests/test.sh", b"echo no-interpreter\r\n", "missing-interpreter-path"),
    )
    expected: list[Finding] = []
    for relative, data, code in faults:
        (tree / relative).write_bytes(data)
        expected.append({"path": relative, "code": code})
    (tree / "ignored.txt").write_bytes(b"no header\n")
    (tree / "rs").write_bytes(b"also not an entrypoint\n")
    (tree / "body.sh").write_bytes(b"#!\t/bin/sh -e\ninvalid=\xff\r\n")
    (tree / "env.sh").write_bytes(b"#!/usr/bin/env -S bash -eu")
    report = _dst_json(0, tree)
    assert report == {"ok": False, "scripts_checked": 7, "findings": expected}, report
    strict = _dst_json(1, tree, "--strict", "--out", str(output))
    assert strict == report and output.read_bytes() == (canon(report) + "\n").encode()
    status, text, errors = _dst_invoke("--root", str(tree), "--strict")
    assert status == 1 and not errors
    for finding in expected:
        assert f"{finding['path']}: {finding['code']}\n" in text, text
    (tree / "custom.sh").write_bytes(b"#!/opt/target/shell\n")
    inventory = ("--interpreter", "/bin/sh", "--interpreter", "/usr/bin/env")
    limited = _dst_json(1, tree, "--strict", *inventory)
    extra: Finding = {"path": "custom.sh", "code": "missing-interpreter-path"}
    assert limited["findings"] == [extra, *expected], limited
    assert _dst_json(1, tree, "--strict", *inventory, "--interpreter", "/opt/target/shell")[
        "findings"
    ] == expected


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="script-header-dst-", dir=root) as temporary:
        base = Path(temporary)
        status, output, errors = _dst_invoke("--root", str(base))
        assert status == 2 and not output and "no script candidates" in errors
        tree = _dst_check_real_sample(base)
        _dst_faults(tree, base / "reports" / "headers.json")
    status, help_text, errors = _dst_invoke("--help")
    assert status == 0 and not errors
    assert all(flag in help_text for flag in ("--root", "--json", "--out", "--strict", "--interpreter"))
    assert _finding(b"#!\t\x00/bin/sh\n", None) == "missing-interpreter-path"
    assert _finding(b"#!" + b"x" * (LINUX_HEADER_BYTES - 2), None) == "missing-interpreter-path"
    assert _finding((b"#!/bin/sh " + b"x" * LINUX_HEADER_BYTES)[:LINUX_HEADER_BYTES], None) is None


if __name__ == "__main__":
    raise SystemExit(main())
