from __future__ import annotations

import argparse
import codecs
import json
import os
import random
import re
import stat
import tempfile
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from itertools import islice
from pathlib import Path
from typing import TypedDict

DEFAULT_CHUNK_SIZE = 64 << 10
MAX_CHUNK_SIZE = 1 << 20
MAX_OFFSETS = 1 << 20
MAX_DIRECTORY_ENTRIES = 65_536
MAX_LOGS = 4096
LOG_SUFFIXES = (".stdout.log", ".stderr.log")
_INVALID_RUN = re.compile(r"[\udc80-\udcff]+")


class LogReport(TypedDict):
    path: str
    bytes: int
    invalid_bytes: int
    invalid_offsets: list[int]
    truncated: bool


class Report(TypedDict):
    schema: int
    ok: bool
    bytes: int
    invalid_bytes: int
    logs: list[LogReport]


def _positive(raw: str, maximum: int) -> int:
    value = int(raw)
    if not 1 <= value <= maximum:
        raise argparse.ArgumentTypeError(f"expected 1..{maximum}")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.seat_log_encoding",
        description="Scan each log at its initial size and report zero-based offsets of invalid UTF-8 bytes.",
    )
    parser.add_argument(
        "--root", type=Path, required=True,
        help="a log file, or a run directory containing *.stdout.log and *.stderr.log",
    )
    parser.add_argument(
        "--chunk-size", type=lambda raw: _positive(raw, MAX_CHUNK_SIZE), default=DEFAULT_CHUNK_SIZE,
        help="bytes per read (default: %(default)s)",
    )
    parser.add_argument(
        "--max-offsets", type=lambda raw: _positive(raw, MAX_OFFSETS), default=MAX_OFFSETS,
        help="maximum offsets to list across all logs; counts stay exact (default: %(default)s)",
    )
    parser.add_argument("--json", action="store_true", help="emit a machine-readable JSON report")
    parser.add_argument("--strict", action="store_true", help="exit 1 if any byte is invalid")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _log_paths(root: Path) -> list[Path]:
    if root.is_symlink():
        raise ValueError(f"refusing symlink: {root}")
    if not root.is_dir():
        return [root]
    logs: list[Path] = []
    with os.scandir(root) as entries:
        for index, entry in enumerate(islice(entries, MAX_DIRECTORY_ENTRIES + 1)):
            if index == MAX_DIRECTORY_ENTRIES:
                raise ValueError(f"directory exceeds {MAX_DIRECTORY_ENTRIES} entries: {root}")
            if not entry.name.endswith(LOG_SUFFIXES):
                continue
            if not entry.is_file(follow_symlinks=False):
                raise ValueError(f"not a regular seat log: {entry.path}")
            if len(logs) == MAX_LOGS:
                raise ValueError(f"directory exceeds {MAX_LOGS} seat logs: {root}")
            logs.append(Path(entry.path))
    if not logs:
        raise ValueError(f"no seat logs in {root}")
    return sorted(logs)


def _count_invalid(
    text: str, byte_cursor: int, offsets: list[int], max_offsets: int
) -> int:
    if text.isascii():
        return 0
    invalid_bytes = 0
    previous = 0
    for match in _INVALID_RUN.finditer(text):
        start, end = match.span()
        count = end - start
        invalid_bytes += count
        if len(offsets) < max_offsets:
            if start != previous:
                byte_cursor += len(text[previous:start].encode("utf-8"))
            recorded = min(count, max_offsets - len(offsets))
            offsets.extend(range(byte_cursor, byte_cursor + recorded))
            byte_cursor += count
            previous = end
    return invalid_bytes


def _scan_file(path: Path, chunk_size: int, max_offsets: int) -> tuple[int, int, list[int]]:
    assert 1 <= chunk_size <= MAX_CHUNK_SIZE
    assert 0 <= max_offsets <= MAX_OFFSETS
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    try:
        snapshot = os.fstat(fd)
        if not stat.S_ISREG(snapshot.st_mode):
            raise ValueError(f"not a regular file: {path}")
        size = snapshot.st_size
        decoder = codecs.getincrementaldecoder("utf-8")("surrogateescape")
        offsets: list[int] = []
        bytes_read = 0
        invalid_bytes = 0
        while bytes_read < size:
            data = os.read(fd, min(chunk_size, size - bytes_read))
            if not data:
                raise OSError(f"log truncated during read: {path}")
            base = bytes_read - len(decoder.getstate()[0])
            bytes_read += len(data)
            text = decoder.decode(data, final=bytes_read == size)
            invalid_bytes += _count_invalid(text, base, offsets, max_offsets)
        if os.fstat(fd).st_size < size:
            raise OSError(f"log truncated during read: {path}")
        assert bytes_read == size
        return bytes_read, invalid_bytes, offsets
    finally:
        os.close(fd)


def _report(paths: list[Path], chunk_size: int, max_offsets: int) -> Report:
    assert 0 < len(paths) <= MAX_LOGS
    assert 1 <= chunk_size <= MAX_CHUNK_SIZE and 1 <= max_offsets <= MAX_OFFSETS
    remaining = max_offsets
    total_bytes = invalid_bytes = 0
    rows: list[LogReport] = []
    for path in paths:
        size, invalid, offsets = _scan_file(path, chunk_size, remaining)
        assert 0 <= invalid <= size and len(offsets) == min(invalid, remaining)
        rows.append(LogReport(
            path=path.name, bytes=size, invalid_bytes=invalid,
            invalid_offsets=offsets, truncated=invalid > len(offsets),
        ))
        total_bytes += size
        invalid_bytes += invalid
        remaining -= len(offsets)
    return Report(schema=1, ok=invalid_bytes == 0, bytes=total_bytes, invalid_bytes=invalid_bytes, logs=rows)


def _format_text(report: Report) -> str:
    lines = [f"logs={len(report['logs'])} bytes={report['bytes']} invalid_bytes={report['invalid_bytes']}"]
    for log in report["logs"]:
        offsets = ",".join(map(str, log["invalid_offsets"]))
        omitted = log["invalid_bytes"] - len(log["invalid_offsets"])
        lines.append(
            f"{log['path']!a}: bytes={log['bytes']} invalid_bytes={log['invalid_bytes']} "
            f"invalid_offsets=[{offsets}]" + (f" omitted={omitted}" if omitted else "")
        )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        paths = _log_paths(args.root)
        if args.out is not None and args.out.exists() and any(args.out.samefile(path) for path in paths):
            raise ValueError("output must not overwrite an input log")
        report = _report(paths, args.chunk_size, args.max_offsets)
        text = json.dumps(report, sort_keys=True, separators=(",", ":")) if args.json else _format_text(report)
        if args.out is None:
            print(text)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
        return int(args.strict and not report["ok"])
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


def _dst_capture(*argv: str) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_scan(path: Path, data: bytes, offsets: list[int], chunks: tuple[int, ...]) -> None:
    path.write_bytes(data)
    for chunk_size in chunks:
        for cap in (0, 1, 4, len(offsets) + 1):
            expected = (len(data), len(offsets), offsets[:cap])
            result = _scan_file(path, chunk_size, cap)
            assert result == expected, (data, chunk_size, cap, result, expected)


def _dst_boundaries(path: Path) -> None:
    cases = (
        (b"", []),
        (b"ASCII\t\r\n\0", []),
        (b"A\xc2\xa2\xe2\x82\xac\xf0\x9f\x98\x80Z", []),
        (b"\xe2\x82X\xf0\x9fY\xc2Z", [0, 1, 3, 4, 6]),
        (b"A\x80\xbf\xff\xfeZ", [1, 2, 3, 4]),
        (b"A\xc2", [1]),
        (b"AB\xe2\x82", [2, 3]),
        (b"ABC\xf0\x9f\x98", [3, 4, 5]),
        (b"\xc0\xaf\xe0\x80\xaf\xf0\x80\x80\xaf", list(range(9))),
        (b"\xed\xa0\x80\xed\xbf\xbf", list(range(6))),
        (b"\xf4\x90\x80\x80\xf5\x80\x80\x80", list(range(8))),
        (b"\xff\xc2\xa2\xe2\x82\xac\x80\xf0\x9f\x98\x80\xe2\x82q\xc2\xa2", [0, 6, 11, 12]),
        (b"\xc2\x80\xdf\xbf\xe0\xa0\x80\xed\x9f\xbf\xee\x80\x80\xf0\x90\x80\x80\xf4\x8f\xbf\xbf", []),
    )
    for data, offsets in cases:
        _dst_scan(path, data, offsets, (*range(1, 9), len(data) + 1))


def _dst_fault_sequence(path: Path) -> None:
    seed = 20261207
    rng = random.Random(seed)
    valid = (b"A", b"\xc2\xa2", b"\xe2\x82\xac", b"\xf0\x9f\x98\x80")
    faults = (b"\xff", b"\x80\xbf", b"\xc0\xaf", b"\xe2\x82", b"\xed\xa0\x80", b"\xf0\x9f\x98")
    data = bytearray()
    expected: list[int] = []
    for _ in range(64):
        data.extend(rng.choice(valid))
        if rng.randrange(3) != 0:
            fault = rng.choice(faults)
            expected.extend(range(len(data), len(data) + len(fault)))
            data.extend(fault)
        data.append(32)
    data.extend(b"\xf0\x90")
    expected.extend(range(len(data) - 2, len(data)))
    chunks = (1, 2, 3, 4, 7, *(rng.randrange(5, 65) for _ in range(8)))
    _dst_scan(path, bytes(data), expected, chunks)


def _dst_error(*argv: str) -> None:
    code, output, errors = _dst_capture(*argv)
    assert code == 2 and not output and errors.strip(), (argv, code, output, errors)


def _dst_inputs(base: Path) -> None:
    run = base / "run"
    run.mkdir()
    empty = base / "empty"
    empty.mkdir()
    (empty / "ignore.log").write_bytes(b"\xff")
    missing = base / "missing"
    for path in (empty, missing):
        _dst_error("--root", str(path), "--json")
    clean = base / "clean.bin"
    clean.write_bytes(b"")
    code, output, errors = _dst_capture("--root", str(clean), "--strict", "--json")
    assert code == 0 and not errors
    report = json.loads(output)
    assert report["ok"] is True and report["invalid_bytes"] == 0
    assert report["logs"] == [{"path": clean.name, "bytes": 0, "invalid_bytes": 0, "invalid_offsets": [], "truncated": False}]
    _dst_error()
    for flag in ("--chunk-size", "--max-offsets"):
        for value in ("0", "-1", "1048577", "bad"):
            _dst_error("--root", str(clean), flag, value)
        _dst_error("--root", str(clean), flag)
    _dst_error("--root", str(clean), "--unknown")
    _dst_error("--root", str(clean), "--out", str(run))
    _dst_error("--root", str(clean), "--out", str(clean))
    assert clean.read_bytes() == b""
    (run / "not-a-file.stderr.log").mkdir()
    _dst_error("--root", str(run))


def _dst_reports(base: Path) -> None:
    run = base / "run"
    run.mkdir()
    marker = b"DST-PAYLOAD-DO-NOT-PRINT"
    files = (
        ("a.pass2.stdout.log", b"A\xff\x80", 2, [1, 2], False),
        ("b.stderr.log", b"ok\xed\xa0\x80", 3, [2], True),
        ("z.stdout.log", marker + b"\xe2\x82", 2, [], True),
        ("zz.stderr.log", marker + b"\xc2\xa2", 0, [], False),
    )
    for name, data, _, _, _ in reversed(files):
        (run / name).write_bytes(data)
    (run / "ignored.log").write_bytes(b"\xff")
    nested = run / "nested"
    nested.mkdir()
    (nested / "ignored.stdout.log").write_bytes(b"\xff")
    expected = [
        {"path": name, "bytes": len(data), "invalid_bytes": invalid, "invalid_offsets": offsets, "truncated": truncated}
        for name, data, invalid, offsets, truncated in files
    ]
    args = ("--root", str(run), "--max-offsets", "3", "--chunk-size", "1")
    code, output, errors = _dst_capture(*args, "--json")
    assert code == 0 and not errors and marker.decode() not in output
    report = json.loads(output)
    assert report["ok"] is False and report["invalid_bytes"] == 7 and report["logs"] == expected
    code, strict, errors = _dst_capture(*args, "--json", "--strict")
    assert code == 1 and not errors and json.loads(strict) == report
    for options in ((), ("--strict",)):
        code, text, errors = _dst_capture(*args, *options)
        assert code == int(bool(options)) and not errors and marker.decode() not in text
        assert all(name in text for name, _, _, _, _ in files)
        assert "invalid_offsets=[1,2]" in text and "invalid_offsets=[2] omitted=2" in text
    target = base / "report.json"
    code, actual, errors = _dst_capture(*args, "--strict", "--json", "--out", str(target))
    assert code == 1 and not actual and not errors
    assert json.loads(target.read_text(encoding="utf-8")) == report
    code, actual, errors = _dst_capture(*args, "--strict", "--out", str(target))
    assert code == 1 and not actual and not errors
    assert target.read_text(encoding="utf-8").strip() == text.strip()
    code, output, errors = _dst_capture("--root", str(run / files[2][0]), "--json", "--chunk-size", "1048576", "--max-offsets", "1048576")
    assert code == 0 and not errors and marker.decode() not in output
    report = json.loads(output)
    assert report["ok"] is False and report["invalid_bytes"] == 2
    assert report["logs"] == [{"path": files[2][0], "bytes": len(marker) + 2, "invalid_bytes": 2, "invalid_offsets": [len(marker), len(marker) + 1], "truncated": False}]


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    code, output, errors = _dst_capture("--help")
    assert code == 0 and not errors
    assert all(flag in output for flag in ("--root", "--json", "--strict", "--out", "--chunk-size", "--max-offsets"))
    with tempfile.TemporaryDirectory(dir=root) as raw:
        base = Path(raw)
        _dst_boundaries(base / "bytes.log")
        _dst_fault_sequence(base / "bytes.log")
        inputs, reports = base / "inputs", base / "reports"
        inputs.mkdir()
        reports.mkdir()
        _dst_inputs(inputs)
        _dst_reports(reports)


if __name__ == "__main__":
    raise SystemExit(main())
