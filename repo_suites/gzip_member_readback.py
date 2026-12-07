from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import re
import zlib
from collections.abc import Callable, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from io import BytesIO, StringIO
from pathlib import Path
from random import Random
from typing import Any

from .rt_common import canon

SCHEMA = 1
MAGIC = b"\x1f\x8b"
GZIP_WBITS = 16 + zlib.MAX_WBITS
CHUNK = 64 << 10
DEFAULT_MAX_BYTES = 64 << 20
MAX_BYTES = 1 << 30
DEFAULT_MAX_MEMBERS = 4096
MAX_MEMBERS = 65536
MAX_COMPRESSED = 256 << 20
MAX_FILES = 64
STATUSES = (
    "complete", "truncated", "corrupt", "trailing_garbage", "oversize", "too_many_members", "empty", "unreadable",
)
NON_ZERO = re.compile(rb"[^\x00]")
SEEDS = (0, 1, 7, 2026, 4099)
EVENTS = ("push accepted", "claim granted", "lease renewed", "verify passed", "retry scheduled", "rotate")


@dataclass(frozen=True)
class Member:
    offset: int
    compressed: int
    data: bytes


@dataclass(frozen=True)
class Readback:
    status: str
    members: tuple[Member, ...]
    stop_offset: int
    padding: int
    partial: int
    detail: str


@dataclass(frozen=True)
class _Step:
    status: str
    data: bytes
    consumed: int
    detail: str


Loader = Callable[[Path], bytes]


def _decode_member(view: memoryview, offset: int, budget: int) -> _Step:
    assert 0 <= offset < len(view) and 0 <= budget <= MAX_BYTES
    decoder = zlib.decompressobj(GZIP_WBITS)
    pieces: list[bytes] = []
    produced = 0
    position = offset
    for _ in range((len(view) - offset) // CHUNK + 1):
        chunk = view[position:position + CHUNK]
        try:
            out = decoder.decompress(chunk, budget - produced + 1)
        except zlib.error as exc:
            return _Step("corrupt", b"".join(pieces), position - offset, str(exc))
        pieces.append(out)
        produced += len(out)
        if produced > budget:
            return _Step("oversize", b"".join(pieces)[:budget], position - offset, f"more than {budget} bytes")
        if decoder.eof:
            consumed = position + len(chunk) - len(decoder.unused_data) - offset
            assert 0 < consumed <= len(view) - offset
            return _Step("member", b"".join(pieces), consumed, "")
        assert not decoder.unconsumed_tail
        position += len(chunk)
    return _Step("truncated", b"".join(pieces), len(view) - offset, "unexpected end of member")


def _skip_padding(data: bytes, offset: int) -> int:
    assert 0 <= offset <= len(data)
    found = NON_ZERO.search(data, offset)
    return len(data) if found is None else found.start()


def _boundary_stop(data: bytes, offset: int, members: list[Member], padding: int, max_members: int) -> Readback | None:
    done = tuple(members)
    if offset == len(data):
        return Readback("complete" if members else "empty", done, offset, padding, 0, "")
    head = data[offset:offset + len(MAGIC)]
    if head != MAGIC[:len(head)]:
        status = "trailing_garbage" if members else "corrupt"
        return Readback(status, done, offset, padding, 0, f"no gzip magic at offset {offset}")
    if len(members) >= max_members:
        return Readback("too_many_members", done, offset, padding, 0, f"more than {max_members} members")
    return None


def read_members(data: bytes, max_bytes: int, max_members: int) -> Readback:
    assert 0 <= max_bytes <= MAX_BYTES and 1 <= max_members <= MAX_MEMBERS
    view = memoryview(data)
    members: list[Member] = []
    offset = produced = padding = 0
    for _ in range(max_members + 1):
        start = _skip_padding(data, offset)
        padding += start - offset
        offset = start
        stop = _boundary_stop(data, offset, members, padding, max_members)
        if stop is not None:
            assert stop.status in STATUSES and stop.stop_offset == offset
            return stop
        step = _decode_member(view, offset, max_bytes - produced)
        if step.status != "member":
            return Readback(step.status, tuple(members), offset, padding, len(step.data), step.detail)
        members.append(Member(offset, step.consumed, step.data))
        offset += step.consumed
        produced += len(step.data)
        assert produced <= max_bytes and offset <= len(data)
    raise AssertionError("member bound exceeded")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _truncation(read: Readback, size: int) -> dict[str, Any] | None:
    if read.status != "truncated":
        return None
    return {
        "member_index": len(read.members),
        "offset": read.stop_offset,
        "compressed_bytes": size - read.stop_offset,
        "partial_bytes": read.partial,
    }


def file_report(label: str, data: bytes, max_bytes: int, max_members: int) -> dict[str, Any]:
    read = read_members(data, max_bytes, max_members)
    recovered = b"".join(member.data for member in read.members)
    first = len(read.members[0].data) if read.members else 0
    report = {
        "path": label,
        "status": read.status,
        "ok": read.status == "complete",
        "compressed_bytes": len(data),
        "complete_members": len(read.members),
        "recovered_bytes": len(recovered),
        "recovered_lines": recovered.count(b"\n"),
        "recovered_sha256": _sha256(recovered),
        "first_member_bytes": first,
        "first_member_only_loses_bytes": len(recovered) - first,
        "stop_offset": read.stop_offset,
        "padding_bytes": read.padding,
        "truncation": _truncation(read, len(data)),
        "detail": read.detail,
        "members": [
            {"index": index, "offset": member.offset, "compressed_bytes": member.compressed,
             "bytes": len(member.data), "sha256": _sha256(member.data)}
            for index, member in enumerate(read.members)
        ],
    }
    assert report["first_member_only_loses_bytes"] >= 0
    return report


def _unreadable(label: str, detail: str) -> dict[str, Any]:
    return {
        "path": label, "status": "unreadable", "ok": False, "compressed_bytes": 0, "complete_members": 0,
        "recovered_bytes": 0, "recovered_lines": 0, "recovered_sha256": _sha256(b""), "first_member_bytes": 0,
        "first_member_only_loses_bytes": 0, "stop_offset": 0, "padding_bytes": 0, "truncation": None,
        "detail": detail, "members": [],
    }


def load_file(path: Path) -> bytes:
    size = path.stat().st_size
    if size > MAX_COMPRESSED:
        raise OSError(f"larger than {MAX_COMPRESSED} bytes")
    with path.open("rb") as handle:
        return handle.read(MAX_COMPRESSED + 1)


def build_report(paths: Sequence[Path], max_bytes: int, max_members: int, loader: Loader) -> dict[str, Any]:
    assert 0 < len(paths) <= MAX_FILES
    files = []
    for path in paths:
        try:
            data = loader(path)
        except OSError as exc:
            files.append(_unreadable(str(path), f"{type(exc).__name__}: {exc.strerror or exc}"))
            continue
        if len(data) > MAX_COMPRESSED:
            files.append(_unreadable(str(path), f"larger than {MAX_COMPRESSED} bytes"))
            continue
        files.append(file_report(str(path), data, max_bytes, max_members))
    report = {
        "schema": SCHEMA,
        "ok": all(row["ok"] for row in files),
        "max_bytes": max_bytes,
        "max_members": max_members,
        "complete_files": sum(1 for row in files if row["ok"]),
        "files": files,
    }
    assert report["complete_files"] <= len(paths) == len(files)
    return report


def _file_line(row: dict[str, Any]) -> str:
    line = (
        f"{row['path']}: {row['status']} members={row['complete_members']} bytes={row['recovered_bytes']} "
        f"first_member_only_loses={row['first_member_only_loses_bytes']}"
    )
    cut = row["truncation"]
    if cut is not None:
        line += (
            f" truncated_member={cut['member_index']} offset={cut['offset']} "
            f"compressed_tail={cut['compressed_bytes']} partial_bytes={cut['partial_bytes']}"
        )
    elif row["detail"]:
        line += f" detail={row['detail']}"
    return line


def format_text(report: dict[str, Any]) -> str:
    lines = [f"Gzip member readback: {report['complete_files']} of {len(report['files'])} files complete"]
    lines.extend(_file_line(row) for row in report["files"])
    return "\n".join(lines)


def _bounded_int(low: int, high: int) -> Callable[[str], int]:
    def parse(raw: str) -> int:
        try:
            value = int(raw)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"must be an integer from {low} to {high}") from exc
        if not low <= value <= high:
            raise argparse.ArgumentTypeError(f"must be an integer from {low} to {high}")
        return value
    return parse


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.gzip_member_readback",
        description="Read back rotated logs made of concatenated gzip members. Require every complete member "
        "and report a truncated last member instead of returning the first member only.",
        allow_abbrev=False,
    )
    parser.add_argument("paths", nargs="+", type=Path, help="gzip log files to read back")
    parser.add_argument("--max-bytes", type=_bounded_int(0, MAX_BYTES), default=DEFAULT_MAX_BYTES,
                        help="largest decompressed size allowed for each file")
    parser.add_argument("--max-members", type=_bounded_int(1, MAX_MEMBERS), default=DEFAULT_MAX_MEMBERS,
                        help="largest number of gzip members allowed for each file")
    parser.add_argument("--strict", action="store_true", help="exit 1 unless every file reads back complete")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _execute(args: argparse.Namespace, loader: Loader) -> int:
    report = build_report(args.paths, args.max_bytes, args.max_members, loader)
    text = canon(report) if args.json else format_text(report)
    if args.out is None:
        print(text)
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text + "\n", encoding="utf-8")
    return int(args.strict and not report["ok"])


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if len(args.paths) > MAX_FILES:
        parser.error(f"at most {MAX_FILES} paths")
    try:
        return _execute(args, load_file)
    except OSError as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


@dataclass(frozen=True)
class _Log:
    data: bytes
    payloads: tuple[bytes, ...]
    offsets: tuple[int, ...]


def _member(payload: bytes, level: int, name: str) -> bytes:
    buffer = BytesIO()
    with gzip.GzipFile(filename=name, mode="wb", compresslevel=level, fileobj=buffer, mtime=0) as handle:
        handle.write(payload)
    return buffer.getvalue()


def _log_lines(rng: Random, count: int, start: int) -> bytes:
    rows = [
        f"2026-12-07T{(start + i) // 3600 % 24:02d}:{(start + i) // 60 % 60:02d}:{(start + i) % 60:02d}Z "
        f"seat-{rng.randrange(4)} {rng.choice(EVENTS)} n={rng.randrange(10**6)}\n"
        for i in range(count)
    ]
    return "".join(rows).encode("utf-8")


def _rotated_log(seed: int, big: bool) -> _Log:
    rng = Random(seed)
    payloads: list[bytes] = []
    parts: list[bytes] = []
    offsets: list[int] = []
    for index in range(2 + rng.randrange(5)):
        payload = _log_lines(rng, 1 + rng.randrange(40), index * 97)
        if index > 0 and rng.random() < 0.2:
            payload = b""
        if big and index == 1:
            payload = rng.randbytes(CHUNK * 2 + rng.randrange(CHUNK))
        offsets.append(sum(len(part) for part in parts))
        payloads.append(payload)
        parts.append(_member(payload, rng.randrange(10), "app.log" if rng.random() < 0.5 else ""))
    log = _Log(b"".join(parts), tuple(payloads), tuple(offsets))
    assert log.payloads[0] and len(log.payloads) == len(log.offsets) >= 2
    return log


def _stdlib(data: bytes) -> bytes | str:
    try:
        return gzip.decompress(data)
    except (EOFError, gzip.BadGzipFile, zlib.error) as exc:
        return type(exc).__name__


def _check(data: bytes, status: str, members: int, payloads: Sequence[bytes]) -> dict[str, Any]:
    report = file_report("log.gz", data, DEFAULT_MAX_BYTES, DEFAULT_MAX_MEMBERS)
    recovered = b"".join(payloads[:members])
    assert report["status"] == status and report["complete_members"] == members, (status, members, report)
    assert report["recovered_sha256"] == _sha256(recovered) and report["recovered_bytes"] == len(recovered)
    first = len(payloads[0]) if members else 0
    assert report["first_member_bytes"] == first and report["ok"] == (status == "complete")
    assert canon(report) == canon(file_report("log.gz", data, DEFAULT_MAX_BYTES, DEFAULT_MAX_MEMBERS))
    return report


def _dst_rotated(log: _Log) -> None:
    report = _check(log.data, "complete", len(log.payloads), log.payloads)
    whole = b"".join(log.payloads)
    assert _stdlib(log.data) == whole and zlib.decompress(log.data, GZIP_WBITS) == log.payloads[0]
    assert report["first_member_only_loses_bytes"] == len(whole) - len(log.payloads[0])
    assert [row["offset"] for row in report["members"]] == list(log.offsets)
    assert report["truncation"] is None and report["padding_bytes"] == 0
    padded = log.data[:log.offsets[1]] + b"\x00" * 5 + log.data[log.offsets[1]:] + b"\x00" * 3
    assert _check(padded, "complete", len(log.payloads), log.payloads)["padding_bytes"] == 8
    assert _stdlib(padded) == whole
    _check(log.data[:log.offsets[-1]], "complete", len(log.payloads) - 1, log.payloads)


def _cuts(log: _Log, rng: Random) -> list[int]:
    start, end = log.offsets[-1], len(log.data)
    fixed = [start + 1, start + 2, start + 10, end - 8, end - 4, end - 1]
    return sorted({cut for cut in fixed + [rng.randrange(start + 1, end) for _ in range(6)] if start < cut < end})


def _dst_truncated(log: _Log, rng: Random) -> None:
    last = len(log.payloads) - 1
    for cut in _cuts(log, rng):
        data = log.data[:cut]
        report = _check(data, "truncated", last, log.payloads)
        truncation = report["truncation"]
        assert truncation["member_index"] == last and truncation["offset"] == log.offsets[-1]
        assert truncation["compressed_bytes"] == cut - log.offsets[-1]
        assert truncation["partial_bytes"] <= len(log.payloads[-1])
        assert _stdlib(data) == ("BadGzipFile" if cut == log.offsets[-1] + 1 else "EOFError")
        assert "truncated_member=" in _file_line(report)
    middle = log.offsets[1] + (log.offsets[2] - log.offsets[1]) // 2 if len(log.offsets) > 2 else None
    if middle is not None:
        assert _check(log.data[:middle], "truncated", 1, log.payloads)["truncation"]["offset"] == log.offsets[1]


def _member_end(log: _Log, index: int) -> int:
    return log.offsets[index + 1] if index + 1 < len(log.offsets) else len(log.data)


def _dst_corrupt(log: _Log, rng: Random) -> None:
    index = rng.randrange(len(log.payloads))
    broken = bytearray(log.data)
    broken[_member_end(log, index) - 1 - rng.randrange(8)] ^= 0x5A
    report = _check(bytes(broken), "corrupt", index, log.payloads)
    assert report["stop_offset"] == log.offsets[index] and report["detail"]
    assert _stdlib(bytes(broken)) in ("BadGzipFile", "error")
    magic = bytearray(log.data)
    magic[log.offsets[index]] ^= 0xFF
    status = "trailing_garbage" if index else "corrupt"
    assert _check(bytes(magic), status, index, log.payloads)["stop_offset"] == log.offsets[index]
    assert _stdlib(bytes(magic)) == "BadGzipFile"
    garbage = log.data + b"\x00\x00rotated"
    _check(garbage, "trailing_garbage", len(log.payloads), log.payloads)
    assert _stdlib(garbage) == "BadGzipFile"


def _dst_limits(log: _Log) -> None:
    total = sum(len(payload) for payload in log.payloads)
    count = len(log.payloads)
    assert file_report("x", log.data, total, count)["status"] == "complete"
    over = file_report("x", log.data, total - 1, count)
    assert over["status"] == "oversize" and over["complete_members"] < count
    assert over["recovered_bytes"] <= total - 1 and not over["ok"]
    many = file_report("x", log.data, total, count - 1)
    assert many["status"] == "too_many_members" and many["complete_members"] == count - 1
    assert many["stop_offset"] == log.offsets[-1]
    for data, status in ((b"", "empty"), (b"\x00" * 9, "empty"), (b"\x1f", "truncated"), (b"plain\n", "corrupt")):
        assert file_report("x", data, total, count)["status"] == status, data


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, out.getvalue(), err.getvalue()


def _faulty_loader(files: dict[str, bytes]) -> Loader:
    def load(path: Path) -> bytes:
        if path.name not in files:
            raise PermissionError(13, "Permission denied", str(path))
        return files[path.name]
    return load


def _dst_loader(log: _Log, root: Path) -> None:
    files = {"good.gz": log.data, "cut.gz": log.data[:-3]}
    paths = (root / "good.gz", root / "cut.gz", root / "locked.gz")
    report = build_report(paths, DEFAULT_MAX_BYTES, DEFAULT_MAX_MEMBERS, _faulty_loader(files))
    assert [row["status"] for row in report["files"]] == ["complete", "truncated", "unreadable"]
    assert report["complete_files"] == 1 and not report["ok"]
    assert report["files"][2]["detail"] == "PermissionError: Permission denied"
    args = build_parser().parse_args(("--strict", *map(str, paths[:1])))
    code, text, errors = _capture(lambda: _execute(args, _faulty_loader(files)))
    assert code == 0 and not errors and text.startswith("Gzip member readback: 1 of 1 files complete")


def _dst_cli(log: _Log, root: Path) -> None:
    good, cut = root / "app.log.1.gz", root / "app.log.2.gz"
    good.write_bytes(log.data)
    cut.write_bytes(log.data[:-5])
    target = root / "nested" / "report.json"
    code, text, errors = _capture(lambda: main(("--strict", "--json", "--out", str(target), str(good), str(cut))))
    written = target.read_text(encoding="utf-8")
    report = json.loads(written)
    assert code == 1 and not text and not errors and written == canon(report) + "\n"
    assert [row["status"] for row in report["files"]] == ["complete", "truncated"]
    code, text, errors = _capture(lambda: main((str(good), str(cut), str(root / "missing.gz"))))
    assert code == 0 and not errors and "0 of 3" not in text and "1 of 3 files complete" in text
    assert f"{cut}: truncated members={len(log.payloads) - 1}" in text and "unreadable" in text
    code, text, errors = _capture(lambda: main(("--strict", "--max-members", "1", str(good))))
    assert code == 1 and "too_many_members" in text and not errors
    code, text, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and "--max-bytes" in text and "--max-members" in text and not errors
    bad = (("--max-bytes", "-1", "x"), ("--max-bytes", "x", "x"), ("--max-members", "0", "x"), ("--bogus", "x"), (),
           tuple(str(root / f"{index}.gz") for index in range(MAX_FILES + 1)))
    for argv in bad:
        code, text, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and not text and "error:" in errors, argv
    args = build_parser().parse_args(("x",))
    assert args.max_bytes == DEFAULT_MAX_BYTES and args.max_members == DEFAULT_MAX_MEMBERS
    assert args.out is None and not args.strict and not args.json


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    for seed in SEEDS:
        rng = Random(seed ^ 0x6A5)
        log = _rotated_log(seed, seed == SEEDS[-1])
        _dst_rotated(log)
        _dst_truncated(log, rng)
        _dst_corrupt(log, rng)
        _dst_limits(log)
    log = _rotated_log(SEEDS[0], False)
    _dst_loader(log, root)
    _dst_cli(log, root)


if __name__ == "__main__":
    raise SystemExit(main())
