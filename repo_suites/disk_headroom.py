from __future__ import annotations

import argparse
import errno
import io
import json
import os
import random
import stat
import struct
import tempfile
from collections.abc import Callable, Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Never, TypedDict
from unittest.mock import patch

from .rt_common import canon

MAX_REQUESTS = 256
MAX_PATH_TRAVERSAL = 4096
STATVFS_UNAVAILABLE = (1 << (8 * struct.calcsize("L"))) - 1


class _Filesystem(TypedDict):
    device: int
    paths: list[str]
    requested_bytes: int
    requested_inodes: int
    available_bytes: int | None
    available_inodes: int | None
    findings: list[str]


class _Report(TypedDict):
    ok: bool
    filesystems: list[_Filesystem]
    errors: list[dict[str, str]]


def _locate(path: Path) -> tuple[Path, int]:
    candidate = path.absolute()
    for _ in range(min(len(candidate.parts), MAX_PATH_TRAVERSAL)):
        try:
            info = candidate.stat()
        except FileNotFoundError as exc:
            if candidate.name == ".." or candidate == candidate.parent:
                raise
            try:
                candidate.lstat()
            except FileNotFoundError:
                candidate = candidate.parent
            else:
                raise FileNotFoundError(
                    errno.ENOENT, "output directory cannot be resolved", str(candidate)
                ) from exc
            continue
        if not stat.S_ISDIR(info.st_mode):
            raise NotADirectoryError(
                errno.ENOTDIR, "output path is not a directory", str(path)
            )
        return candidate, info.st_dev
    raise OSError(errno.ENAMETOOLONG, "path traversal limit exceeded", str(path))


def _capacity(path: Path) -> tuple[int, int | None]:
    info = os.statvfs(path)
    block_size = info.f_frsize or info.f_bsize
    if block_size <= 0 or not 0 <= info.f_bavail < STATVFS_UNAVAILABLE:
        raise OSError(errno.EIO, "statvfs byte capacity is unavailable", str(path))
    available_bytes = info.f_bavail * block_size
    available_inodes = None
    if (
        info.f_files > 0
        and info.f_files != STATVFS_UNAVAILABLE
        and info.f_favail != STATVFS_UNAVAILABLE
        and 0 <= info.f_favail <= info.f_files
    ):
        available_inodes = info.f_favail
    return available_bytes, available_inodes


def _error(path: Path, stage: str, exc: OSError) -> dict[str, str]:
    return {
        "path": str(path),
        "stage": stage,
        "error": type(exc).__name__,
        "message": str(exc),
    }


def _report(
    requests: Sequence[tuple[Path, int, int]],
    locate: Callable[[Path], tuple[Path, int]],
    capacity: Callable[[Path], tuple[int, int | None]],
) -> _Report:
    if not 1 <= len(requests) <= MAX_REQUESTS:
        raise ValueError(f"expected 1..{MAX_REQUESTS} requests, got {len(requests)}")
    groups: dict[int, _Filesystem] = {}
    errors: list[dict[str, str]] = []
    for path, requested_bytes, requested_inodes in requests:
        assert requested_bytes >= 0 and requested_inodes >= 0
        try:
            directory, device = locate(path)
        except OSError as exc:
            errors.append(_error(path, "locate", exc))
            continue
        group = groups.get(device)
        if group is None:
            try:
                available_bytes, available_inodes = capacity(directory)
            except OSError as exc:
                errors.append(_error(path, "capacity", exc))
                available_bytes = available_inodes = None
            group = _Filesystem(
                device=device, paths=[], requested_bytes=0, requested_inodes=0,
                available_bytes=available_bytes, available_inodes=available_inodes, findings=[],
            )
            groups[device] = group
        group["paths"].append(str(path))
        group["requested_bytes"] += requested_bytes
        group["requested_inodes"] += requested_inodes

    filesystems: list[_Filesystem] = []
    for device in sorted(groups):
        group = groups[device]
        available_bytes = group["available_bytes"]
        available_inodes = group["available_inodes"]
        findings = group["findings"]
        if available_bytes is not None and group["requested_bytes"] > available_bytes:
            findings.append("insufficient_bytes")
        if group["requested_inodes"] > 0:
            if available_inodes is None:
                findings.append("unknown_inodes")
            elif group["requested_inodes"] > available_inodes:
                findings.append("insufficient_inodes")
        filesystems.append(group)

    ok = not errors and all(not row["findings"] for row in filesystems)
    return {"ok": ok, "filesystems": filesystems, "errors": errors}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.disk_headroom",
        description="Compare planned output with user-available capacity on each filesystem. "
        "Missing directories are checked at their nearest existing parent. Nothing is created or reserved.",
        epilog="Example: --request ./runs 1048576 10 --request ./cache 4096 2 --strict",
    )
    parser.add_argument(
        "--request", nargs=3, action="append", required=True, metavar=("DIR", "BYTES", "INODES"),
        help=f"add a directory's demand; repeat up to {MAX_REQUESTS} times (use 0 for no demand)",
    )
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 for insufficient or unmeasured headroom")
    parser.add_argument("--out", type=Path, metavar="FILE", help="write the report here instead of stdout")
    return parser


def _count(raw: str) -> int:
    if not raw.isascii() or not raw.isdecimal():
        raise ValueError(f"expected a nonnegative integer, got {raw!r}")
    return int(raw)


def _request(raw: Sequence[str]) -> tuple[Path, int, int]:
    path, size, inodes = raw
    if not path:
        raise ValueError("request directory cannot be empty")
    return Path(path), _count(size), _count(inodes)


def _text(report: _Report) -> str:
    lines = ["Disk headroom: " + ("OK" if report["ok"] else "NOT OK")]
    for row in report["filesystems"]:
        free_bytes = row["available_bytes"]
        free_inodes = row["available_inodes"]
        lines.append(
            f"device {row['device']}: requested/available "
            f"bytes {row['requested_bytes']}/{free_bytes if free_bytes is not None else 'unknown'}, "
            f"inodes {row['requested_inodes']}/{free_inodes if free_inodes is not None else 'unknown'}; "
            f"{', '.join(row['paths'])}"
        )
        if row["findings"]:
            lines.append("  " + ", ".join(row["findings"]))
    lines.extend(f"{err['path']}: {err['message']}" for err in report["errors"])
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if len(args.request) > MAX_REQUESTS:
        parser.error(f"at most {MAX_REQUESTS} requests are supported")
    try:
        requests = [_request(raw) for raw in args.request]
        report = _report(requests, _locate, _capacity)
        text = canon(report) if args.json else _text(report)
        if args.out is None:
            print(text)
        else:
            args.out.write_text(text + "\n", encoding="utf-8")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _dst_unexpected(path: Path) -> Never:
    raise AssertionError(f"unexpected probe of {path}")


def _dst_cli(args: Sequence[str]) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(args)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    assert isinstance(code, int)
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_matrix(seed: int) -> None:
    rng = random.Random(seed)
    device_ids = {"a": 10, "b": 20, "c": 30, "d": 40}
    capacities = {10: (100, 3), 20: (100, 6), 30: (1, None), 40: (10, 0)}
    share = rng.randint(1, 99)
    requests = [
        (Path("/a/logs"), share, 2), (Path("/a/cache"), 100 - share, 1),
        (Path("/b"), 80, 5), (Path("/b"), 30, 2),
        (Path("/c"), 1, 1), (Path("/d"), 0, 1),
    ]
    rng.shuffle(requests)
    calls: list[int] = []

    def locate(path: Path) -> tuple[Path, int]:
        return path, device_ids[path.parts[1]]

    def capacity(path: Path) -> tuple[int, int | None]:
        device = device_ids[path.parts[1]]
        calls.append(device)
        return capacities[device]

    report = _report(requests, locate, capacity)
    rows = {row["device"]: row for row in report["filesystems"]}
    assert not report["ok"] and report["errors"] == []
    assert list(rows) == [10, 20, 30, 40]
    assert rows[10]["requested_bytes"] == 100 and rows[10]["requested_inodes"] == 3
    assert rows[10]["findings"] == [] and sorted(rows[10]["paths"]) == ["/a/cache", "/a/logs"]
    assert rows[20]["requested_bytes"] == 110 and rows[20]["requested_inodes"] == 7
    assert set(rows[20]["findings"]) == {"insufficient_bytes", "insufficient_inodes"}
    assert rows[30]["findings"] == ["unknown_inodes"]
    assert rows[40]["findings"] == ["insufficient_inodes"]
    assert len(calls) == 4 and set(calls) == set(capacities)


def _dst_errors() -> None:
    def fail_locate(path: Path) -> tuple[Path, int]:
        raise OSError("deterministic locate failure")

    failed = _report([(Path("/bad"), 1, 1)], fail_locate, _dst_unexpected)
    assert not failed["ok"] and failed["errors"] and failed["filesystems"] == []

    def fail_capacity(path: Path) -> tuple[int, int | None]:
        raise OSError("deterministic capacity failure")

    failed = _report([(Path("/a"), 1, 1)], lambda path: (path, 1), fail_capacity)
    assert not failed["ok"] and failed["errors"][0]["stage"] == "capacity"
    assert failed["filesystems"][0]["requested_bytes"] == 1


def _dst_paths(existing: Path) -> None:
    missing = existing / "missing" / "leaf"
    found, device = _locate(missing)
    assert found.samefile(existing) and device == existing.stat().st_dev
    assert not (existing / "missing").exists()
    real = _report([(missing, 0, 0), (existing, 0, 0)], _locate, _capacity)
    assert real["ok"] and real["errors"] == []
    assert len(real["filesystems"]) == 1 and not missing.parent.exists()
    available = real["filesystems"][0]["available_bytes"]
    assert available is not None and available >= 0
    alias = existing / "alias"
    alias.symlink_to(existing, target_is_directory=True)
    assert _locate(alias / "absent")[1] == device
    dangling = existing / "dangling"
    dangling.symlink_to(missing)
    file = existing / "file"
    file.touch()
    for bad in (dangling / "child", file / "child"):
        failed = _report([(bad, 1, 0)], _locate, _capacity)
        assert not failed["ok"] and failed["errors"][0]["stage"] == "locate"


def _dst_flags(root: Path) -> None:
    request = ("--request", str(root / "not-created"), "7", "0")
    code, output, _ = _dst_cli(("--strict", *request))
    assert code == 0 and "bytes 7/7" in output and "inodes 0/unknown" in output
    for extra, expected in (((), 0), (("--strict",), 1)):
        code, output, _ = _dst_cli((*extra, "--json", *request, *request))
        row = json.loads(output)["filesystems"][0]
        assert code == expected and row["findings"] == ["insufficient_bytes"]
    code, output, _ = _dst_cli(("--strict", "--json", "--request", str(root), "0", "1"))
    assert code == 1 and json.loads(output)["filesystems"][0]["findings"] == ["unknown_inodes"]
    code, output, _ = _dst_cli(["--help"])
    assert code == 0 and "--request" in output
    code, _, errors = _dst_cli(["--request", str(root), "not-an-integer", "0"])
    assert code == 2 and errors
    destination = root / "report.json"
    code, output, _ = _dst_cli(
        ["--json", "--out", str(destination), *request]
    )
    assert code == 0 and output == ""
    assert json.loads(destination.read_text(encoding="utf-8"))["ok"]
    assert not (root / "not-created").exists()


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    for seed in (20261207, 17, 29):
        _dst_matrix(seed)
    _dst_errors()
    with tempfile.TemporaryDirectory(dir=root) as raw:
        workspace = Path(raw)
        _dst_paths(workspace)
        for total, available in ((0, 0), (30, -1), (30, 31), (STATVFS_UNAVAILABLE, STATVFS_UNAVAILABLE)):
            sample = os.statvfs_result((2, 1, 30, 20, 7, total, 0, available, 0, 255))
            with patch.object(os, "statvfs", return_value=sample):
                assert _capacity(workspace) == (7, None)
        with patch.object(os, "statvfs", return_value=os.statvfs_result((512, 0, 30, 20, 7, 30, 0, 0, 0, 255))):
            assert _capacity(workspace) == (3584, 0)
        with patch.object(os, "statvfs", return_value=os.statvfs_result((2, 1, 30, 20, 7, 0, 0, 0, 0, 255))):
            _dst_flags(workspace)


if __name__ == "__main__":
    raise SystemExit(main())
