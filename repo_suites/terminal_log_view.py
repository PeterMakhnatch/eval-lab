from __future__ import annotations

import argparse
import codecs
import io
import json
import os
import random
import re
import sys
import tempfile
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Literal, TypedDict
from unittest.mock import patch

from .rt_common import canon

MAX_BYTES = 256 * 1024

FindingKind = Literal["carriage_return", "erase_line", "erase_display", "erase_characters"]


class Finding(TypedDict):
    offset: int
    kind: FindingKind


class ScanReport(TypedDict):
    byte_count: int
    rendered: str
    findings: list[Finding]


_FINDING = re.compile(rb"\r(?!\n)|(?:\x1b\[|\xc2\x9b|\x9b)(?:[0-9;]*[JKX]|\?[0-9;]*[JK])")
_FINDING_KIND: dict[int, FindingKind] = {
    0x0D: "carriage_return",
    ord("J"): "erase_display",
    ord("K"): "erase_line",
    ord("X"): "erase_characters",
}


def _render_byte(byte: int) -> str:
    if byte == 0x5C:
        return "\\\\"
    if byte == 0x0A:
        return "\\n"
    if byte == 0x0D:
        return "\\r"
    if byte == 0x09:
        return "\\t"
    if 0x20 <= byte <= 0x7E:
        return chr(byte)
    return f"\\x{byte:02x}"


_RENDER = tuple(_render_byte(byte) for byte in range(256))


def scan(data: bytes) -> ScanReport:
    if len(data) > MAX_BYTES:
        raise ValueError(f"input exceeds {MAX_BYTES} bytes")
    findings: list[Finding] = []
    for match in _FINDING.finditer(data):
        offset = match.start()
        if data[offset] == 0x9B:
            suffix = data[max(0, offset - 3):offset + 1]
            if not suffix.decode("utf-8", "surrogateescape").endswith("\udc9b"):
                continue
        findings.append({"offset": offset, "kind": _FINDING_KIND[data[match.end() - 1]]})
    return {
        "byte_count": len(data),
        "rendered": "".join(_RENDER[byte] for byte in data),
        "findings": findings,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.terminal_log_view",
        description="Render captured bytes as escaped ASCII and report zero-based input byte offsets.",
        epilog="Findings mark bare CR (not CRLF) and CSI J/K/X erase signatures, not proof of an overwrite.",
    )
    parser.add_argument("path", nargs="?", type=Path, default=Path("-"),
                        help="binary capture file, or - for standard input (default)")
    parser.add_argument("--max-bytes", type=int, default=MAX_BYTES, metavar="N",
                        help=f"reject larger captures without truncating (1 to {MAX_BYTES}; default {MAX_BYTES})")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON instead of text")
    parser.add_argument("--strict", action="store_true", help="exit 1 if any signature is found")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of standard output")
    return parser


def _read_capture(path: Path, limit: int) -> bytes:
    assert 1 <= limit <= MAX_BYTES
    if path == Path("-"):
        data = sys.stdin.buffer.read(limit + 1)
    else:
        with path.open("rb") as capture:
            data = capture.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"capture exceeds --max-bytes ({limit})")
    return data


def _format_text(report: ScanReport) -> str:
    findings = report["findings"]
    lines = [f"Capture ({report['byte_count']} bytes):", report["rendered"],
             f"Findings ({len(findings)}; zero-based byte offsets):"]
    lines.extend(f"byte {item['offset']}: {item['kind']}" for item in findings)
    return "\n".join(lines)


def _same_capture(path: Path, output: Path) -> bool:
    if not output.exists():
        return False
    if path != Path("-"):
        return path.samefile(output)
    try:
        fd = sys.stdin.fileno()
    except io.UnsupportedOperation:
        return False
    return os.path.samefile(fd, output)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not 1 <= args.max_bytes <= MAX_BYTES:
        parser.error(f"--max-bytes must be between 1 and {MAX_BYTES}")
    try:
        report = scan(_read_capture(args.path, args.max_bytes))
        text = (canon(report) if args.json else _format_text(report)) + "\n"
        if args.out is None:
            sys.stdout.write(text)
        else:
            if _same_capture(args.path, args.out):
                raise ValueError("--out must not replace the input capture")
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="ascii")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return int(args.strict and bool(report["findings"]))


def _dst_scan(data: bytes, findings: list[Finding]) -> None:
    report = scan(data)
    assert set(report) == {"byte_count", "rendered", "findings"}
    assert report["byte_count"] == len(data)
    assert report["findings"] == findings
    rendered = report["rendered"]
    assert all(" " <= char <= "~" for char in rendered)
    assert codecs.escape_decode(rendered.encode("ascii"))[0] == data


def _dst_bytes() -> None:
    alphabet = bytes(range(256))
    _dst_scan(alphabet, [{"offset": 13, "kind": "carriage_return"}])
    printable = bytes(range(32, 127)).decode("ascii")
    expected = "".join({9: r"\t", 10: r"\n", 13: r"\r"}.get(n, f"\\x{n:02x}") for n in range(32))
    expected += printable.replace("\\", "\\\\")
    expected += "".join(f"\\x{n:02x}" for n in range(127, 256))
    assert scan(alphabet)["rendered"] == expected
    for clean in (b"", b"\r\n", b"\x1b[2", b"\x9b?", b"\x1b[31m", b"\xd8\x9b2J", b"\xe2\x9b\x842K"):
        _dst_scan(clean, [])
    for clean in (b"\xe2\x80\x9b2K", b"\xf0\x9f\x90\x9bJ", b"\x1b[?2X"):
        _dst_scan(clean, [])
    rng = random.Random(93713)
    benign = (b"ok", b"\r\n", b"\\n", b"\xff", b"\t", b"\xd8\x9b2J", b"\x1b[31m")
    faults: tuple[tuple[bytes, FindingKind], ...] = (
        (b"\r", "carriage_return"),
        (b"\x1b[J", "erase_display"),
        (b"\x1b[2K", "erase_line"),
        (b"\x1b[4X", "erase_characters"),
        (b"\x1b[?2J", "erase_display"),
        (b"\x1b[?K", "erase_line"),
        (b"\xc2\x9b2J", "erase_display"),
        (b"\x9b1J", "erase_display"),
        (b"\x9bK", "erase_line"),
        (b"\x9b3X", "erase_characters"),
        (b"\x9b?1K", "erase_line"),
    )
    for _ in range(24):
        raw = bytearray()
        findings: list[Finding] = []
        order = list(faults)
        rng.shuffle(order)
        for fault, kind in order:
            for _ in range(rng.randrange(5)):
                raw.extend(rng.choice(benign))
            findings.append({"offset": len(raw), "kind": kind})
            raw.extend(fault)
            raw.extend(b"|")
        _dst_scan(bytes(raw), findings)


def _dst_capture(argv: tuple[str, ...], data: bytes = b"") -> tuple[int, str, str]:
    output, errors = io.StringIO(), io.StringIO()
    with (
        io.TextIOWrapper(io.BytesIO(data), encoding="utf-8") as stdin,
        patch.object(sys, "stdin", stdin),
        redirect_stdout(output),
        redirect_stderr(errors),
    ):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_cli(root: Path) -> None:
    clean, dirty, target = root / "clean.log", root / "dirty.log", root / "report"
    clean.write_bytes(b"ok\r\n")
    data = b"01234567890123456789012\xff\r\x1b[2K\n"
    dirty.write_bytes(data)
    report = scan(data)
    args = (str(dirty), "--json")
    code, output, errors = _dst_capture(args)
    assert code == 0 and not errors and output == canon(report) + "\n"
    for positional in ((), ("-",)):
        code, output, errors = _dst_capture((*positional, "--json", "--strict"), data)
        assert code == 1 and not errors and json.loads(output) == report
    code, output, errors = _dst_capture((*args, "--strict", "--out", str(target)))
    assert code == 1 and not output and not errors
    assert json.loads(target.read_text(encoding="utf-8")) == report
    code, output, errors = _dst_capture((str(dirty),))
    assert code == 0 and not errors and report["rendered"] in output
    assert "\x1b" not in output and "\x9b" not in output and "\r" not in output
    assert all(str(row["offset"]) in output for row in report["findings"])
    code, output, errors = _dst_capture((str(dirty), "--out", str(target)))
    assert code == 0 and not output and not errors
    assert report["rendered"] in target.read_text(encoding="utf-8")
    code, output, errors = _dst_capture((str(clean), "--strict", "--json", "--max-bytes", "4"))
    assert code == 0 and not errors and json.loads(output) == scan(b"ok\r\n")
    for limit in (1, MAX_BYTES):
        code, output, errors = _dst_capture(("--json", "--max-bytes", str(limit)), b"a")
        assert code == 0 and not errors and json.loads(output) == scan(b"a")
    code, output, errors = _dst_capture(("--help",))
    assert code == 0 and not errors
    assert all(flag in output for flag in ("--out", "--json", "--strict", "--max-bytes"))


def _dst_errors(root: Path) -> None:
    source, missing = root / "clean.log", root / "missing"
    bad = (
        (str(missing),), (str(root),), (str(source), "--out", str(root)),
        (str(source), "--out", str(source)),
        (str(source), "--max-bytes", "3"),
        (str(source), "--max-bytes", "0"),
        (str(source), "--max-bytes", "-1"),
        (str(source), "--max-bytes", str(MAX_BYTES + 1)),
        (str(source), "--max-bytes", "bad"),
        ("--unknown",),
        ("-", "--max-bytes", "3"),
    )
    for args in bad:
        code, output, errors = _dst_capture(args, b"abcd")
        assert code == 2 and not output and errors
    alias = root / "alias"
    alias.hardlink_to(source)
    code, output, errors = _dst_capture((str(source), "--out", str(alias)))
    assert code == 2 and not output and "input capture" in errors
    assert source.read_bytes() == alias.read_bytes() == b"ok\r\n"
    with patch.object(Path, "open", side_effect=OSError("injected read fault")):
        code, output, errors = _dst_capture((str(source),))
    assert code == 2 and not output and "injected read fault" in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_bytes()
    with tempfile.TemporaryDirectory(dir=root) as directory:
        fixture = Path(directory)
        _dst_cli(fixture)
        _dst_errors(fixture)


if __name__ == "__main__":
    raise SystemExit(main())
