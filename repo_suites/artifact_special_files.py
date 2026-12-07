from __future__ import annotations

import argparse
import builtins
import errno
import io
import json
import os
import random
import socket
import stat
import sys
import tempfile
from collections.abc import Generator, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any
from unittest import mock

MAX_ENTRIES = 100_000
MAX_DIRECTORY_DEPTH = 64
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_SPECIAL_KINDS = {
    stat.S_IFIFO: "fifo",
    stat.S_IFSOCK: "socket",
    stat.S_IFCHR: "character-device",
    stat.S_IFBLK: "block-device",
    stat.S_IFLNK: "symlink",
}


class _Scan:
    def __init__(self, max_entries: int) -> None:
        self.max_entries = max_entries
        self.checked = 0
        self.findings: set[tuple[str, str]] = set()

    def reject(self, path: Path, kind: str) -> None:
        self.findings.add((str(path), kind))

    def inspect(
        self, path: Path, source: Path | str, dir_fd: int | None = None
    ) -> os.stat_result | None:
        if self.checked >= self.max_entries:
            raise ValueError(f"scan exceeds --max-entries={self.max_entries} at {str(path)!r}")
        self.checked += 1
        try:
            metadata = os.lstat(source, dir_fd=dir_fd)
        except (OSError, ValueError):
            self.reject(path, "uninspectable")
            return None
        kind = stat.S_IFMT(metadata.st_mode)
        if kind == stat.S_IFDIR:
            return metadata
        if kind != stat.S_IFREG:
            self.reject(path, _SPECIAL_KINDS.get(kind, "unknown"))
        return None


def _directory_entries(
    scan: _Scan,
    path: Path,
    source: Path | str,
    metadata: os.stat_result,
    dir_fd: int | None = None,
) -> Generator[tuple[str, int], None, None]:
    try:
        fd = os.open(source, _DIRECTORY_FLAGS, dir_fd=dir_fd)
        try:
            if not os.path.samestat(metadata, os.fstat(fd)):
                scan.reject(path, "uninspectable")
                return
            with os.scandir(fd) as entries:
                for entry in entries:
                    yield entry.name, fd
        finally:
            os.close(fd)
    except OSError:
        scan.reject(path, "uninspectable")


def _scan_tree(scan: _Scan, root: Path, metadata: os.stat_result) -> None:
    stack = [(root, _directory_entries(scan, root, root, metadata))]
    try:
        for _ in range(2 * scan.max_entries + 1):
            if not stack:
                return
            path, entries = stack[-1]
            try:
                name, fd = next(entries)
            except StopIteration:
                stack.pop()
                continue
            child = path / name
            child_metadata = scan.inspect(child, name, dir_fd=fd)
            if child_metadata is None:
                continue
            if len(stack) >= MAX_DIRECTORY_DEPTH:
                scan.reject(child, "depth-limit")
                continue
            stack.append(
                (child, _directory_entries(scan, child, name, child_metadata, fd))
            )
        raise AssertionError("directory traversal exceeds scan limit")
    finally:
        for _, entries in reversed(stack):
            entries.close()


def build_report(paths: Sequence[Path], max_entries: int = MAX_ENTRIES) -> dict[str, Any]:
    if not paths:
        raise ValueError("specify at least one artifact path")
    if type(max_entries) is not int or not 1 <= max_entries <= MAX_ENTRIES:
        raise ValueError(f"max_entries must be an integer between 1 and {MAX_ENTRIES}")
    scan = _Scan(max_entries)
    for path in paths:
        metadata = scan.inspect(path, path)
        if metadata is not None:
            _scan_tree(scan, path, metadata)
    return {
        "schema": 1,
        "ok": not scan.findings,
        "checked": scan.checked,
        "findings": [
            {"path": path, "kind": kind} for path, kind in sorted(scan.findings)
        ],
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.artifact_special_files",
        description="Inspect artifact paths without opening file contents. Report special files, "
        "symlink inputs and entries (not followed), and paths that cannot be inspected.",
        epilog=f"Directory scans stop at {MAX_DIRECTORY_DEPTH} levels and flag deeper directories. "
        "Results describe the scan only. Keep the inputs stable through collection.",
    )
    parser.add_argument("paths", metavar="PATH", nargs="+", type=Path, help="input file or directory")
    parser.add_argument(
        "--max-entries", type=int, default=MAX_ENTRIES, metavar="N",
        help=f"refuse scans exceeding N entries, including roots (default and maximum: {MAX_ENTRIES})",
    )
    parser.add_argument("--json", action="store_true", help="emit compact JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 if any path is unsafe")
    parser.add_argument("--out", type=Path, help="also write the report to this regular file")
    return parser


def _render(report: dict[str, Any], as_json: bool) -> str:
    if as_json:
        return json.dumps(report, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n"
    findings = report["findings"]
    assert len(findings) <= MAX_ENTRIES
    lines = [f"checked={report['checked']} unsafe={len(findings)}"]
    for row in findings:
        lines.append(f"{row['kind']}\t{json.dumps(row['path'], ensure_ascii=True)}")
    return "\n".join(lines) + "\n"


def _write_report(target: Path, text: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        mode = target.lstat().st_mode
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(mode):
            raise ValueError(f"not a regular output file: {str(target)!r}")
    with tempfile.TemporaryDirectory(dir=target.parent) as raw:
        staged = Path(raw) / "report"
        staged.write_text(text, encoding="ascii")
        staged.replace(target)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.paths, args.max_entries)
        text = _render(report, args.json)
        if args.out is not None:
            _write_report(args.out, text)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    sys.stdout.write(text)
    return int(args.strict and not report["ok"])


def _dst_call(argv: list[str]) -> tuple[int, str, str]:
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            status = main(argv)
        except SystemExit as exc:
            status = exc.code
    assert type(status) is int
    return status, stdout.getvalue(), stderr.getvalue()


def _dst_usage(argv: list[str]) -> None:
    status, output, errors = _dst_call(argv)
    assert status == 2 and output == "" and "error:" in errors
    assert "Traceback" not in errors


def _dst_exact(report: dict[str, Any], checked: int, *findings: tuple[Path, str]) -> None:
    assert report["schema"] == 1 and report["ok"] is (not findings)
    assert report["checked"] == checked
    actual = [(row["path"], row["kind"]) for row in report["findings"]]
    assert actual == sorted((str(path), kind) for path, kind in findings)


def _dst_scan(paths: list[Path], max_entries: int = MAX_ENTRIES) -> dict[str, Any]:
    real_open = os.open

    def directories_only(
        path: str | bytes | Path, flags: int, mode: int = 0o777, *, dir_fd: int | None = None
    ) -> int:
        required = os.O_DIRECTORY | os.O_NOFOLLOW
        assert flags & required == required
        assert stat.S_ISDIR(os.lstat(path, dir_fd=dir_fd).st_mode)
        return real_open(path, flags, mode, dir_fd=dir_fd)

    with (
        mock.patch.object(os, "open", side_effect=directories_only),
        mock.patch.object(io, "open", side_effect=AssertionError("opened artifact contents")),
        mock.patch.object(builtins, "open", side_effect=AssertionError("opened artifact contents")),
    ):
        return build_report(paths, max_entries=max_entries)


def _dst_real(base: Path, endpoint: Path) -> None:
    scan = base / "scan"
    nested = scan / "nested"
    nested.mkdir(parents=True)
    regular = scan / "regular.txt"
    regular.write_text("fixture\n", encoding="utf-8")
    fifo = nested / "fifo"
    os.mkfifo(fifo)
    target = base / "target"
    target.mkdir()
    (target / "not-visited").touch()
    link = scan / os.fsdecode(b"link\n\xff")
    link.symlink_to(target, target_is_directory=True)
    _dst_exact(_dst_scan([regular]), 1)
    _dst_exact(_dst_scan([target]), 2)
    _dst_exact(_dst_scan([fifo]), 1, (fifo, "fifo"))
    _dst_exact(_dst_scan([link]), 1, (link, "symlink"))
    _dst_exact(_dst_scan([endpoint]), 1, (endpoint, "socket"))
    roots = [endpoint, scan]
    report = _dst_scan(roots, max_entries=6)
    _dst_exact(report, 6, (fifo, "fifo"), (link, "symlink"), (endpoint, "socket"))
    assert _dst_scan(list(reversed(roots))) == report
    try:
        _dst_scan(roots, max_entries=5)
    except ValueError:
        pass
    else:
        raise AssertionError("entry budget did not count every root and child")
    _dst_cli(base, regular, roots, report)
    _dst_fifo_output(regular, fifo)


def _dst_faults(base: Path, seed: int) -> None:
    directory = base / f"faults-{seed}"
    directory.mkdir()
    names = ["a", "b", "c", "d"]
    random.Random(seed).shuffle(names)
    character, block, unknown, denied = names
    modes = {character: stat.S_IFCHR, block: stat.S_IFBLK, unknown: 0}
    for name in names:
        (directory / name).touch()
    real_lstat = os.lstat

    def injected_lstat(path: str | bytes | Path, *, dir_fd: int | None = None) -> os.stat_result:
        name = Path(os.fsdecode(path)).name
        if name == denied:
            raise PermissionError(errno.EACCES, "injected lstat failure")
        metadata = real_lstat(path, dir_fd=dir_fd)
        if name in modes:
            return os.stat_result((modes[name] | stat.S_IMODE(metadata.st_mode), *metadata[1:]))
        return metadata

    with mock.patch.object(os, "lstat", side_effect=injected_lstat):
        report = _dst_scan([directory])
    _dst_exact(
        report, 5, (directory / character, "character-device"), (directory / block, "block-device"),
        (directory / unknown, "unknown"), (directory / denied, "uninspectable"),
    )


def _dst_cli(base: Path, regular: Path, roots: list[Path], report: dict[str, Any]) -> None:
    status, output, errors = _dst_call(["--help"])
    assert status == 0 and errors == ""
    assert all(flag in output for flag in ("--json", "--strict", "--out", "--max-entries"))
    args = [str(path) for path in roots]
    status, output, errors = _dst_call(args)
    assert status == 0 and errors == "" and "fifo" in output
    status, output, errors = _dst_call([str(regular), "--strict"])
    assert status == 0 and errors == ""
    status, output, errors = _dst_call([*args, "--strict"])
    assert status == 1 and errors == ""
    out = base / "report.json"
    status, output, errors = _dst_call([*args, "--json", "--strict", "--out", str(out), "--max-entries", "6"])
    assert status == 1 and errors == "" and output.isascii()
    assert json.loads(output) == report
    assert output.rstrip("\n") == json.dumps(report, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    assert out.read_bytes() == output.encode("ascii")
    status, output, errors = _dst_call([*args, "--json"])
    assert status == 0 and errors == "" and json.loads(output) == report
    _dst_usage([*args, "--json", "--max-entries", "5"])
    for limit in ("0", "-1", str(MAX_ENTRIES + 1), "invalid"):
        _dst_usage([str(regular), "--max-entries", limit])
    _dst_usage([str(regular), "--out", str(base)])
    unsafe = base / "output-link"
    unsafe.symlink_to(regular)
    _dst_usage([*args, "--json", "--out", str(unsafe)])
    assert unsafe.is_symlink() and regular.read_text(encoding="utf-8") == "fixture\n"


def _dst_fifo_output(regular: Path, fifo: Path) -> None:
    def refuse_fifo(opener: Any) -> Any:
        def guarded(path: Any, *args: Any, **kwargs: Any) -> Any:
            assert isinstance(path, int) or Path(os.fsdecode(path)).name != fifo.name
            return opener(path, *args, **kwargs)
        return guarded

    with (mock.patch.object(os, "open", side_effect=refuse_fifo(os.open)),
          mock.patch.object(io, "open", side_effect=refuse_fifo(io.open)),
          mock.patch.object(builtins, "open", side_effect=refuse_fifo(builtins.open))):
        _dst_usage([str(regular), "--json", "--out", str(fifo)])
    assert stat.S_ISFIFO(os.lstat(fifo).st_mode)


def _dst_directory_change(base: Path) -> None:
    tree = base / "race"
    child = tree / "child"
    child.mkdir(parents=True)
    with mock.patch.dict(globals(), MAX_DIRECTORY_DEPTH=1):
        _dst_exact(build_report([tree]), 2, (child, "depth-limit"))
    real_open = os.open

    def replace_before_open(path: str | Path, flags: int, *, dir_fd: int | None = None) -> int:
        assert path == tree and dir_fd is None
        tree.rename(base / "moved")
        tree.mkdir()
        return real_open(path, flags, dir_fd=dir_fd)

    with mock.patch.object(os, "open", side_effect=replace_before_open):
        _dst_exact(build_report([tree]), 1, (tree, "uninspectable"))


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root.absolute()) as raw, tempfile.TemporaryDirectory(dir="/tmp") as short:
        base, endpoint = Path(raw), Path(short) / "s"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
            server.bind(str(endpoint))
            _dst_real(base, endpoint)
        for seed in (0, 7):
            _dst_faults(base, seed)
        _dst_directory_change(base)


if __name__ == "__main__":
    raise SystemExit(main())
