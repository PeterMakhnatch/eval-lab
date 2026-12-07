from __future__ import annotations

import argparse
import json
import os
import stat
import sys
import tempfile
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import TypedDict
from unittest.mock import patch

MAX_SCAN_ENTRIES = 1_000_000
MAX_PATH_DEPTH = 4096
WRITE_BITS = stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH
Identity = tuple[int, int]
FileIndex = dict[Identity, list[str]]


class Alias(TypedDict):
    device: int
    inode: int
    control_paths: list[str]
    candidate_paths: list[str]


class Report(TypedDict):
    ok: bool
    aliases: list[Alias]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.workspace_alias_check",
        description="Find hard links shared by control and candidate workspaces.",
        epilog=(
            "Only regular files with owner, group, or other write permission are eligible. "
            "Hidden files are included and interior symlinks are not followed. The workspaces "
            "must be distinct, non-overlapping directories and remain unchanged during the scan."
        ),
    )
    parser.add_argument("--control", type=Path, required=True, metavar="DIR", help="control workspace")
    parser.add_argument("--candidate", type=Path, required=True, metavar="DIR", help="candidate workspace")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON instead of text")
    parser.add_argument("--strict", action="store_true", help="exit 1 when shared hard links are found")
    parser.add_argument(
        "--out", type=Path, metavar="FILE",
        help="also write the report outside both workspaces (existing parent; no linked output files)",
    )
    return parser


def _within(path: Path, root: Path) -> bool:
    current = path
    for _ in range(MAX_PATH_DEPTH):
        if current.samefile(root):
            return True
        if current.parent == current:
            return False
        current = current.parent
    raise ValueError(f"path exceeds {MAX_PATH_DEPTH} ancestors: {path}")


def _root(raw: Path) -> Path:
    path = raw.resolve(strict=True)
    if not path.is_dir():
        raise ValueError(f"workspace is not a directory: {raw}")
    return path


def _roots(control: Path, candidate: Path) -> tuple[Path, Path]:
    roots = (_root(control), _root(candidate))
    left, right = roots
    if _within(left, right) or _within(right, left):
        raise ValueError("control and candidate workspaces must be distinct and non-overlapping")
    return roots


def _output_path(raw: Path | None, roots: tuple[Path, Path]) -> Path | None:
    if raw is None:
        return None
    parent = raw.parent.resolve(strict=True)
    if not parent.is_dir() or not raw.name or raw.name == "..":
        raise ValueError("--out requires a filename in an existing directory")
    if any(_within(parent, root) for root in roots):
        raise ValueError("--out must be outside both workspaces")
    path = parent / raw.name
    try:
        info = path.lstat()
    except FileNotFoundError:
        return path
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("--out can replace only a regular file with one link")
    return path


def _mutable_link(info: os.stat_result) -> Identity | None:
    if stat.S_ISREG(info.st_mode) and info.st_nlink > 1 and info.st_mode & WRITE_BITS:
        return info.st_dev, info.st_ino
    return None


def _scan(root: Path, match: FileIndex | None = None) -> FileIndex:
    files: FileIndex = {}
    pending = [os.fspath(root)]
    seen = 0
    while pending:
        assert len(pending) <= MAX_SCAN_ENTRIES
        directory = pending.pop()
        with os.scandir(directory) as entries:
            for entry in entries:
                if seen >= MAX_SCAN_ENTRIES:
                    raise ValueError(f"workspace exceeds {MAX_SCAN_ENTRIES} entries: {root}")
                seen += 1
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    pending.append(entry.path)
                    continue
                identity = _mutable_link(info)
                if identity is not None and (match is None or identity in match):
                    relative = Path(entry.path).relative_to(root).as_posix()
                    files.setdefault(identity, []).append(relative)
    return files


def _report(control: FileIndex, candidate: FileIndex) -> Report:
    shared = sorted(candidate)
    assert len(shared) <= MAX_SCAN_ENTRIES
    aliases: list[Alias] = [
        {
            "device": identity[0],
            "inode": identity[1],
            "control_paths": sorted(control[identity]),
            "candidate_paths": sorted(candidate[identity]),
        }
        for identity in shared
    ]
    return {"ok": not aliases, "aliases": aliases}


def _text(report: Report) -> str:
    aliases = report["aliases"]
    lines = [f"ok={str(report['ok']).lower()}", f"aliases={len(aliases)}"]
    for row in aliases:
        lines.append(f"device={row['device']} inode={row['inode']}")
        lines.extend(f"control={json.dumps(path)}" for path in row["control_paths"])
        lines.extend(f"candidate={json.dumps(path)}" for path in row["candidate_paths"])
    return "\n".join(lines) + "\n"


def _write(path: Path, text: str) -> None:
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(text)
            handle.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        roots = _roots(args.control, args.candidate)
        output = _output_path(args.out, roots)
        control = _scan(roots[0])
        candidate = _scan(roots[1], match=control)
        report = _report(control, candidate)
        rendered = json.dumps(report, sort_keys=True, separators=(",", ":")) + "\n" if args.json else _text(report)
        if output is not None:
            _write(output, rendered)
        sys.stdout.write(rendered)
    except (OSError, RuntimeError, ValueError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _dst_call(argv: Sequence[str]) -> tuple[int, str, str]:
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_devices() -> None:
    def info(dev: int) -> os.stat_result:
        return os.stat_result((stat.S_IFREG | 0o200, 73, dev, 2, 0, 0, 0, 0, 0, 0))

    assert _mutable_link(info(1)) == (1, 73)
    assert _mutable_link(info(2)) == (2, 73)


def _dst_fixture(control: Path, candidate: Path) -> None:
    for workspace in (control, candidate):
        (workspace / "sub").mkdir(parents=True)
        (workspace / "copy").write_bytes(b"identical")
    original = control / "sub/original"
    original.write_bytes(b"identical")
    (control / ".hidden").hardlink_to(original)
    original.chmod(0o020)
    immutable = candidate / "read-only"
    immutable.touch()
    (control / "read-only").hardlink_to(immutable)
    immutable.chmod(0o444)
    (candidate / "dir-link").symlink_to(control, target_is_directory=True)
    (candidate / "file-link").symlink_to(original)


def _dst_reports(control: Path, candidate: Path, output: Path, base: tuple[str, ...]) -> None:
    flags = (*base, "--json", "--strict")
    status, clean, errors = _dst_call(flags)
    assert status == 0 and not errors
    assert json.loads(clean) == {"ok": True, "aliases": []}
    original = control / "sub/original"
    (candidate / "sub/renamed").hardlink_to(original)
    (candidate / "another").hardlink_to(original)
    identity = original.stat()
    row = {
        "device": identity.st_dev, "inode": identity.st_ino,
        "control_paths": [".hidden", "sub/original"], "candidate_paths": ["another", "sub/renamed"],
    }
    status, dirty, errors = _dst_call((*flags, "--out", str(output)))
    assert status == 1 and not errors
    assert json.loads(dirty) == {"ok": False, "aliases": [row]}
    assert output.read_bytes() == dirty.encode() and dirty.endswith("\n")
    assert _dst_call((*base, "--json")) == (0, dirty, "")
    status, text, errors = _dst_call((*base, "--out", str(output)))
    assert status == 0 and not errors and text == output.read_text(encoding="utf-8")
    for part in (str(identity.st_dev), str(identity.st_ino), ".hidden", "sub/renamed"):
        assert part in text


def _dst_failures(control: Path, candidate: Path, base: tuple[str, ...]) -> None:
    for args in (
        (),
        ("--control", str(control / "copy"), "--candidate", str(candidate)),
        ("--control", str(control), "--candidate", str(control / "sub")),
        ("--control", str(control), "--candidate", str(candidate / "missing")),
        (*base, "--out", str(candidate / "copy")),
        (*base, "--out", str(control / "new")),
    ):
        status, stdout, stderr = _dst_call(args)
        assert status == 2 and not stdout and stderr
    assert not (control / "new").exists() and (candidate / "copy").read_bytes() == b"identical"
    outside = control.parent / "output-link"
    outside.hardlink_to(candidate / "copy")
    status, stdout, stderr = _dst_call((*base, "--out", str(outside)))
    assert status == 2 and not stdout and stderr and outside.read_bytes() == b"identical"
    with patch.object(os, "scandir", side_effect=PermissionError("injected scan failure")):
        status, stdout, stderr = _dst_call((*base, "--strict", "--json"))
    assert status == 2 and not stdout and "injected scan failure" in stderr
    status, stdout, stderr = _dst_call(("--help",))
    assert status == 0 and "--strict" in stdout and not stderr


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_devices()
    with tempfile.TemporaryDirectory(dir=root) as raw:
        workspace = Path(raw)
        control, candidate = workspace / "control", workspace / "candidate"
        base = ("--control", str(control), "--candidate", str(candidate))
        _dst_fixture(control, candidate)
        _dst_reports(control, candidate, workspace / "report", base)
        _dst_failures(control, candidate, base)


if __name__ == "__main__":
    raise SystemExit(main())
