from __future__ import annotations

import argparse
import json
import os
import stat
import tempfile
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from io import StringIO
from itertools import chain
from pathlib import Path, PurePosixPath
from typing import Any, TypedDict
from unittest.mock import patch
from uuid import UUID

_MAX_PROC_STAT_BYTES = 64 << 10
_MAX_BOOT_ID_BYTES = 128
_MAX_SNAPSHOT_BYTES = 32 << 20
_MAX_FDS = 4096
_MAX_TARGET_CHARS = 4096
_MAX_PID = 1 << 22
_MAX_FD = (1 << 31) - 1
_MAX_U64 = (1 << 64) - 1
_FD_KINDS = frozenset((0, stat.S_IFREG, stat.S_IFDIR, stat.S_IFCHR, stat.S_IFBLK,
                       stat.S_IFIFO, stat.S_IFSOCK, stat.S_IFLNK))


@dataclass(frozen=True)
class Fd:
    fd: int
    dev: int
    ino: int
    kind: int
    target: str

    @property
    def identity(self) -> tuple[int, int, int]:
        return self.dev, self.ino, self.kind


@dataclass(frozen=True, slots=True)
class Snapshot:
    pid: int
    start_ticks: int
    boot_id: str
    fds: tuple[Fd, ...]

    @property
    def process(self) -> tuple[int, int, str]:
        return self.pid, self.start_ticks, self.boot_id


class Artifact(TypedDict):
    dev: int
    ino: int
    paths: list[str]
    runs: list[str]
    status: str
    before_fds: list[int]
    after_fds: list[int]


class Report(TypedDict):
    schema: int
    pid: int
    runs_root: str
    before_count: int
    after_count: int
    reused_fds: list[int]
    artifacts: list[Artifact]
    ok: bool


def _read_bounded(path: Path, limit: int) -> bytes:
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"input exceeds {limit} bytes: {path}")
    return data


def _is_decimal(value: str) -> bool:
    return value.isascii() and value.isdecimal()


def _integer(value: object, minimum: int, maximum: int, label: str) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"invalid {label}")
    return value


def _pid(value: object) -> int:
    return _integer(value, 1, _MAX_PID, "pid")


def _boot_id(value: object) -> str:
    if not isinstance(value, str) or len(value) != 36 or str(UUID(value)) != value:
        raise ValueError("invalid boot_id")
    return value


def _kind(value: object) -> int:
    if type(value) is not int or value not in _FD_KINDS:
        raise ValueError("invalid fd kind")
    return value


def _target(value: object) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= _MAX_TARGET_CHARS or "\x00" in value:
        raise ValueError("invalid fd target")
    return value


def _start_ticks(proc_root: Path, pid: int) -> int:
    raw = _read_bounded(proc_root / str(pid) / "stat", _MAX_PROC_STAT_BYTES)
    text = raw.decode("utf-8", "surrogateescape")
    left = text.find("(")
    right = text.rfind(")")
    if left < 1 or right <= left or text[:left] != f"{pid} ":
        raise ValueError("invalid process stat")
    fields = text[right + 1:].split()
    if len(fields) < 20 or not _is_decimal(fields[19]):
        raise ValueError("invalid process start_ticks")
    return _integer(int(fields[19]), 0, _MAX_U64, "start_ticks")


def _fd_numbers(fd_dir: Path) -> list[int]:
    numbers: list[int] = []
    with os.scandir(fd_dir) as entries:
        for entry in entries:
            if len(numbers) == _MAX_FDS:
                raise ValueError("too many file descriptors")
            name = entry.name
            if not _is_decimal(name) or (len(name) > 1 and name[0] == "0"):
                raise ValueError("invalid descriptor name")
            numbers.append(_integer(int(name), 0, _MAX_FD, "fd"))
    numbers.sort()
    return numbers


def _fd_identity(info: os.stat_result) -> tuple[int, int, int]:
    return (_integer(info.st_dev, 0, _MAX_U64, "dev"),
            _integer(info.st_ino, 0, _MAX_U64, "ino"),
            _kind(stat.S_IFMT(info.st_mode)))


def _json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


def capture(proc_root: Path, pid: int) -> Snapshot:
    _pid(pid)
    process_dir = proc_root / str(pid)
    fd_dir = process_dir / "fd"
    start_ticks = _start_ticks(proc_root, pid)
    boot_id = _boot_id(_read_bounded(proc_root / "sys/kernel/random/boot_id",
                                    _MAX_BOOT_ID_BYTES).decode("ascii").strip())
    numbers = _fd_numbers(fd_dir)
    fds = []
    for number in numbers:
        link = fd_dir / str(number)
        first_info = os.stat(link, follow_symlinks=True)
        first_target = _target(os.readlink(link))
        second_info = os.stat(link, follow_symlinks=True)
        second_target = _target(os.readlink(link))
        first_identity = _fd_identity(first_info)
        if first_identity != _fd_identity(second_info) or first_target != second_target:
            raise OSError("file descriptor changed during capture")
        dev, ino, kind = first_identity
        fds.append(Fd(number, dev, ino, kind, first_target))
    if numbers != _fd_numbers(fd_dir):
        raise OSError("descriptor set changed during capture")
    if start_ticks != _start_ticks(proc_root, pid):
        raise OSError("process changed during capture")
    return Snapshot(pid, start_ticks, boot_id, tuple(fds))


def load_snapshot(path: Path) -> Snapshot:
    try:
        text = _read_bounded(path, _MAX_SNAPSHOT_BYTES).decode("utf-8")
        value = json.loads(text, object_pairs_hook=_json_object)
    except (UnicodeDecodeError, RecursionError) as error:
        raise ValueError("invalid snapshot JSON") from error
    if not isinstance(value, dict) or set(value) != {"schema", "pid", "start_ticks", "boot_id", "fds"}:
        raise ValueError("invalid snapshot object")
    _integer(value["schema"], 1, 1, "schema")
    pid = _pid(value["pid"])
    start_ticks = _integer(value["start_ticks"], 0, _MAX_U64, "start_ticks")
    boot_id = _boot_id(value["boot_id"])
    rows = value["fds"]
    if not isinstance(rows, list) or len(rows) > _MAX_FDS:
        raise ValueError("invalid fds")
    fds = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"fd", "dev", "ino", "kind", "target"}:
            raise ValueError("invalid fd row")
        number = _integer(row["fd"], 0, _MAX_FD, "fd")
        if number in seen:
            raise ValueError("duplicate fd row")
        seen.add(number)
        fds.append(Fd(number, _integer(row["dev"], 0, _MAX_U64, "dev"),
                      _integer(row["ino"], 0, _MAX_U64, "ino"),
                      _kind(row["kind"]), _target(row["target"])))
    return Snapshot(pid, start_ticks, boot_id, tuple(sorted(fds, key=lambda fd: fd.fd)))


def _files(sample: Snapshot) -> dict[tuple[int, int, int], list[Fd]]:
    files: dict[tuple[int, int, int], list[Fd]] = {}
    for descriptor in sample.fds:
        if descriptor.kind == stat.S_IFREG:
            files.setdefault(descriptor.identity, []).append(descriptor)
    return files


def _artifact(before: Sequence[Fd], after: Sequence[Fd], prefix: str) -> Artifact | None:
    assert after and prefix.endswith("/")
    paths: set[str] = set()
    runs: set[str] = set()
    for descriptor in chain(before, after):
        target = descriptor.target
        if not target.startswith(prefix) or target in paths:
            continue
        parts = PurePosixPath(target[len(prefix):]).parts
        if len(parts) >= 2 and parts[0] != "/" and ".." not in parts:
            paths.add(target)
            runs.add(parts[0])
    if not paths:
        return None
    return Artifact(dev=after[0].dev, ino=after[0].ino, paths=sorted(paths), runs=sorted(runs),
                    status="both_boundaries" if before else "after_only",
                    before_fds=[d.fd for d in before], after_fds=[d.fd for d in after])


def compare(before: Snapshot, after: Snapshot, runs_root: PurePosixPath) -> Report:
    if before.process != after.process:
        raise ValueError("idle boundaries belong to different runner processes or boots")
    if not runs_root.is_absolute() or ".." in runs_root.parts:
        raise ValueError("--runs-root must be an absolute Linux path without '..'")
    prefix = str(runs_root).rstrip("/") + "/"
    slots = {d.fd: d.identity for d in before.fds}
    reused = [d.fd for d in after.fds if d.fd in slots and slots[d.fd] != d.identity]
    old_files = _files(before)
    rows: list[Artifact] = []
    for identity, current in _files(after).items():
        row = _artifact(old_files.get(identity, ()), current, prefix)
        if row is not None:
            rows.append(row)
    rows.sort(key=lambda row: (row["runs"], row["paths"], row["dev"], row["ino"]))
    return Report(schema=1, pid=after.pid, runs_root=str(runs_root), before_count=len(before.fds),
                  after_count=len(after.fds), reused_fds=reused, artifacts=rows, ok=not rows)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.runner_fd_retention",
        description="Sample one Linux runner at caller-selected idle boundaries. "
        "Match regular files by device and inode, not by descriptor number or pathname.",
        epilog="At idle: --pid PID --out before.json. At the next idle: "
        "--before before.json --runs-root /path/to/runs --strict. "
        "Sample from the same PID and mount namespaces. Two snapshots cannot prove "
        "a handle stayed open between them or rule out intervening inode reuse.",
    )
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--pid", type=int, help="sample this PID (snapshot format is always JSON)")
    source.add_argument("--after", type=Path, help="use a saved second snapshot instead of procfs")
    parser.add_argument("--before", type=Path, help="compare against this saved first snapshot; "
                        "default to sampling its PID again")
    parser.add_argument("--proc-root", type=Path, default=Path("/proc"), help="Linux procfs mount")
    parser.add_argument("--runs-root", type=PurePosixPath, help="absolute parent of per-run "
                        "directories, as seen in procfs; loose files in this parent are excluded")
    parser.add_argument("--json", action="store_true", help="emit the comparison as JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 if any run artifact is open "
                        "at the second boundary, including a file absent at the first")
    parser.add_argument("--out", type=Path, help="write to this file instead of standard output")
    return parser


def _json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def _text(report: Report) -> str:
    rows = report["artifacts"]
    lines = [f"Runner {report['pid']}: {report['before_count']} -> {report['after_count']} open descriptors",
             f"Reused descriptor numbers: {report['reused_fds']}",
             f"Run artifact files open at the second idle boundary: {len(rows)}"]
    for row in rows:
        lines.append(f"{row['status']} runs={_json(row['runs'])} paths={_json(row['paths'])} "
                     f"dev:ino={row['dev']}:{row['ino']} fds={row['before_fds']} -> {row['after_fds']}")
    return "\n".join(lines)


def _render(args: argparse.Namespace) -> tuple[str, int]:
    if args.before is None:
        if args.pid is None or args.runs_root is not None:
            raise ValueError("capture with --pid, or compare with --before and --runs-root")
        sample = capture(args.proc_root, args.pid)
        payload = {"schema": 1, "pid": sample.pid, "start_ticks": sample.start_ticks,
                   "boot_id": sample.boot_id, "fds": [vars(d) for d in sample.fds]}
        rendered = _json(payload)
        if len(rendered) + 1 > _MAX_SNAPSHOT_BYTES:
            raise ValueError("encoded snapshot exceeds the saved snapshot size limit")
        return rendered, 0
    if args.runs_root is None:
        raise ValueError("comparison requires --runs-root")
    before = load_snapshot(args.before)
    if args.pid is not None and args.pid != before.pid:
        raise ValueError("--pid does not match the first snapshot")
    after = load_snapshot(args.after) if args.after is not None else capture(args.proc_root, before.pid)
    report = compare(before, after, args.runs_root)
    return (_json(report) if args.json else _text(report)), int(args.strict and not report["ok"])


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        text, code = _render(args)
        if args.out is None:
            print(text)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
        return code
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


def _dst_cli(*args: object, code: int = 0) -> str:
    out, err = StringIO(), StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            status = main([str(arg) for arg in args])
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            status = exc.code
    assert status == code, (status, out.getvalue(), err.getvalue())
    assert bool(err.getvalue()) == (code == 2)
    return out.getvalue()


def _dst_identity(proc: Path, pid: int, start_ticks: int) -> Path:
    stat_path = proc / str(pid) / "stat"
    stat_path.parent.mkdir(parents=True, exist_ok=True)
    fields = ["0"] * 18 + [str(start_ticks)] + ["0"] * 30
    stat_path.write_text(f"{pid} (fixture ) worker) S {' '.join(fields)}\n", encoding="utf-8")
    return stat_path.parent / "fd"


def _dst_fds(fd_dir: Path, targets: dict[int, Path]) -> None:
    assert len(targets) <= 10
    fd_dir.mkdir(parents=True, exist_ok=True)
    for number in _fd_numbers(fd_dir):
        (fd_dir / str(number)).unlink()
    for fd, target in targets.items():
        (fd_dir / str(fd)).symlink_to(target, target_is_directory=target.is_dir())


def _dst_assert_report(report: Report, old: Path, renamed: Path, reused: Path, new: Path) -> None:
    assert (report["before_count"], report["after_count"]) == (6, 7)
    assert report["ok"] is False and report["reused_fds"] == [8]
    rows = sorted(report["artifacts"], key=lambda row: row["after_fds"])
    assert rows == [
        {"dev": renamed.stat().st_dev, "ino": renamed.stat().st_ino,
         "status": "both_boundaries", "before_fds": [3, 4], "after_fds": [4, 7],
         "paths": sorted([str(old), str(renamed)]), "runs": ["run-a"]},
        {"dev": reused.stat().st_dev, "ino": reused.stat().st_ino,
         "status": "after_only", "before_fds": [], "after_fds": [8],
         "paths": [str(reused)], "runs": ["run-a"]},
        {"dev": new.stat().st_dev, "ino": new.stat().st_ino,
         "status": "after_only", "before_fds": [], "after_fds": [9],
         "paths": [str(new)], "runs": ["run-b"]},
    ]


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as temporary:
        base = Path(temporary).resolve()
        proc, runs, pid = base / "proc", base / "runs", 4242
        before, after, clean = (base / name for name in ("before.json", "after.json", "clean.json"))
        boot_id = proc / "sys" / "kernel" / "random" / "boot_id"
        boot_id.parent.mkdir(parents=True, exist_ok=True)
        boot_id.write_text("123e4567-e89b-42d3-a456-426614174000\n", encoding="utf-8")
        fd_dir = _dst_identity(proc, pid, 777)
        old = runs / "run-a" / "old.bin"
        renamed, reused = runs / "run-a" / "renamed.bin", runs / "run-a" / "reused.bin"
        previous, new = base / "previous-reused.bin", runs / "run-b" / "new.bin"
        loose = runs / "loose.bin"
        outside, directory = base / "runs-archive/run-c/other.bin", runs / "run-a/directory"
        for path in (old, reused, loose, outside):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(path.name, encoding="utf-8")
        directory.mkdir(parents=True)
        _dst_fds(fd_dir, {3: old, 4: old, 8: reused, 10: loose, 11: outside, 12: directory})
        _dst_cli("--pid", pid, "--proc-root", proc, "--out", before)
        old.rename(renamed)
        reused.rename(previous)
        for path in (reused, new):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(path.name, encoding="utf-8")
        _dst_fds(fd_dir, {4: renamed, 7: renamed, 8: reused, 9: new, 10: loose, 11: outside, 12: directory})
        _dst_cli("--pid", pid, "--proc-root", proc, "--out", after)
        common = ("--before", before, "--runs-root", runs, "--json")
        persisted = json.loads(_dst_cli(*common, "--after", after))
        live = json.loads(_dst_cli(*common, "--proc-root", proc))
        assert live == persisted
        _dst_assert_report(persisted, old, renamed, reused, new)
        _dst_cli(*common, "--after", after, "--strict", code=1)
        text = _dst_cli("--before", before, "--runs-root", runs, "--after", after)
        assert str(renamed) in text and str(new) in text
        output = base / "report.json"
        written = _dst_cli(*common, "--after", after, "--out", output)
        assert written == "" and json.loads(output.read_text(encoding="utf-8")) == persisted
        _dst_fds(fd_dir, {8: outside, 10: loose, 11: outside, 12: directory})
        _dst_cli("--pid", pid, "--proc-root", proc, "--out", clean)
        clean_report = json.loads(_dst_cli(*common, "--after", clean, "--strict"))
        assert clean_report["ok"] and not clean_report["artifacts"] and clean_report["reused_fds"] == [8]
        assert "--runs-root" in _dst_cli("--help")
        _dst_cli("--pid", 9999, "--proc-root", proc, code=2)
        invalid = base / "invalid.json"
        invalid.write_text("not a snapshot\n", encoding="utf-8")
        _dst_cli("--before", invalid, "--after", after, "--runs-root", runs, code=2)
        with patch.object(os, "readlink", side_effect=("target one", "target two")):
            assert _dst_cli(*common, "--proc-root", proc, code=2) == ""
        _dst_identity(proc, pid, 778)
        _dst_cli(*common, "--pid", pid, "--proc-root", proc, code=2)


if __name__ == "__main__":
    raise SystemExit(main())
