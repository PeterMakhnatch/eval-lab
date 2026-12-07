from __future__ import annotations

import argparse
import contextlib
import io
import json
import lzma
import random
import stat
import struct
import sys
import tempfile
import warnings
import zipfile
import zlib
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .rt_common import canon

SCHEMA = 1
DEFAULT_MAX_BYTES = 1 << 30
MAX_MEMBERS = 65_536
_READ_BYTES = 64 << 10
_CORRUPT_ERRORS = (zipfile.BadZipFile, EOFError, zlib.error, lzma.LZMAError, UnicodeError, struct.error)


def _result(status: str, max_bytes: int, members: list[dict[str, Any]], checked: int,
            reason: str = "") -> dict[str, Any]:
    assert 0 <= checked <= max_bytes
    return {"schema": SCHEMA, "ok": status == "ok", "status": status, "max_bytes": max_bytes,
            "bytes_checked": checked, "members": members, "reason": reason}


def _row(info: zipfile.ZipInfo, status: str, checked: int, reason: str = "") -> dict[str, Any]:
    assert 0 <= checked <= info.file_size
    return {"name": info.filename, "status": status, "bytes_checked": checked,
            "declared_size": info.file_size, "reason": reason}


def _check_member(archive: zipfile.ZipFile, info: zipfile.ZipInfo, remaining: int) -> dict[str, Any]:
    assert remaining >= 0
    if info.file_size > remaining:
        return _row(info, "byte_limit", 0, "member exceeds the remaining byte budget")
    checked = 0
    try:
        with archive.open(info) as stream:
            while checked < info.file_size:
                data = stream.read(min(_READ_BYTES, info.file_size - checked))
                if not data:
                    return _row(info, "corrupt", checked, "unexpected end of member")
                checked += len(data)
            if stream.read(1):
                return _row(info, "corrupt", checked, "data beyond declared size")
    except _CORRUPT_ERRORS as exc:
        return _row(info, "corrupt", checked, str(exc))
    except RuntimeError as exc:
        return _row(info, "uncheckable", checked, str(exc))
    except OSError as exc:
        bad_stream = info.compress_type == zipfile.ZIP_BZIP2 and exc.errno is None
        return _row(info, "corrupt" if bad_stream else "uncheckable", checked, str(exc))
    return _row(info, "ok", checked)


def build_report(path: Path, max_bytes: int = DEFAULT_MAX_BYTES) -> dict[str, Any]:
    assert isinstance(path, Path)
    if type(max_bytes) is not int or max_bytes < 0:
        raise ValueError("--max-bytes must be a non-negative integer")
    members: list[dict[str, Any]] = []
    total = 0
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            return _result("uncheckable", max_bytes, members, total, "not a regular input file")
        with zipfile.ZipFile(path) as archive:
            infos = archive.infolist()
            for index in range(min(len(infos), MAX_MEMBERS + 1)):
                info = infos[index]
                if index == MAX_MEMBERS:
                    row = _row(info, "metadata_limit", 0, f"member count exceeds {MAX_MEMBERS}")
                else:
                    row = _check_member(archive, info, max_bytes - total)
                members.append(row)
                total += row["bytes_checked"]
                if row["status"] != "ok":
                    return _result(row["status"], max_bytes, members, total, row["reason"])
    except _CORRUPT_ERRORS as exc:
        return _result("corrupt", max_bytes, members, total, str(exc))
    except (OSError, ValueError, RuntimeError) as exc:
        return _result("uncheckable", max_bytes, members, total, str(exc))
    return _result("ok", max_bytes, members, total)


def format_text(report: dict[str, Any]) -> str:
    lines = [f"ZIP payload integrity: {report['status']}",
             f"Bytes checked: {report['bytes_checked']} (budget {report['max_bytes']})"]
    for member in report["members"]:
        lines.append(f"{member['status']}: {ascii(member['name'])} "
                     f"({member['bytes_checked']}/{member['declared_size']} bytes)")
    if report["reason"]:
        lines.append(f"Reason: {ascii(report['reason'])}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.zip_payload_integrity",
        description="Validate ZIP member payloads by streaming them without extraction.",
    )
    parser.add_argument("archive", type=Path, help="ZIP archive to validate")
    parser.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES,
                        help="cumulative uncompressed byte budget; whole-member admission stops before "
                             "the first member whose declared size exceeds the remaining budget (0 is valid)")
    parser.add_argument("--strict", action="store_true", help="exit 1 for any non-ok report")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON with a trailing newline")
    parser.add_argument("--out", type=Path, help="also write the stdout report to this path, creating parents")
    return parser


def _write_report(source: Path, output: Path, rendered: str) -> None:
    if output.resolve() == source.resolve():
        raise ValueError("--out must not alias the input archive")
    if output.exists():
        if not output.is_file():
            raise ValueError("--out must name a regular file")
        if source.exists() and source.samefile(output):
            raise ValueError("--out must not alias the input archive")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(rendered, encoding="utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.archive, args.max_bytes)
        rendered = (canon(report) if args.json else format_text(report)) + "\n"
        if args.out is not None:
            _write_report(args.archive, args.out, rendered)
    except (OSError, ValueError, RuntimeError) as exc:
        parser.error(str(exc))
    sys.stdout.write(rendered)
    return int(args.strict and not report["ok"])


def _dst_make_zip(path: Path, entries: Sequence[tuple[str, bytes, int]]) -> None:
    with warnings.catch_warnings(), zipfile.ZipFile(path, "w") as archive:
        warnings.filterwarnings("ignore", message="Duplicate name:", category=UserWarning)
        for name, data, method in entries:
            archive.writestr(zipfile.ZipInfo(name), data, compress_type=method)


def _dst_cli(argv: list[str]) -> tuple[int, str]:
    stdout = io.StringIO()
    stderr = io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    assert (code == 2) == ("error:" in stderr.getvalue())
    return code, stdout.getvalue()


def _dst_limits(valid: Path, stored: bytes, deflated: bytes) -> dict[str, Any]:
    _dst_make_zip(valid, [
        ("empty.txt", b"", zipfile.ZIP_STORED),
        ("nested/payload.bin", stored, zipfile.ZIP_STORED),
        ("compressed.bin", deflated, zipfile.ZIP_DEFLATED),
    ])
    total = len(stored) + len(deflated)
    with contextlib.chdir(valid.parent):
        report = build_report(valid, total)
    assert report["ok"] and report["status"] == "ok" and report["bytes_checked"] == total
    assert not (valid.parent / "nested").exists()
    for cap in (len(stored), total - 1):
        stopped = build_report(valid, cap)
        member = stopped["members"][-1]
        assert not stopped["ok"] and stopped["bytes_checked"] == len(stored)
        assert stopped["status"] == member["status"] == "byte_limit"
        assert member["name"] == "compressed.bin" and member["bytes_checked"] == 0
    zero = build_report(valid, 0)
    assert zero["status"] == "byte_limit" and zero["bytes_checked"] == 0
    assert zero["members"][-1]["name"] == "nested/payload.bin"
    return report


def _dst_fault(corrupt: Path, stored: bytes, deflated: bytes) -> None:
    _dst_make_zip(corrupt, [
        ("prefix.bin", deflated, zipfile.ZIP_DEFLATED),
        ("broken.bin", stored, zipfile.ZIP_STORED),
        ("after.txt", b"after", zipfile.ZIP_STORED),
    ])
    raw = bytearray(corrupt.read_bytes())
    offset = raw.index(stored) + random.Random(4107).randrange(len(stored))
    raw[offset] ^= 0xFF
    corrupt.write_bytes(raw)
    bad = build_report(corrupt)
    assert not bad["ok"] and bad["status"] == bad["members"][-1]["status"] == "corrupt"
    assert [row["name"] for row in bad["members"]] == ["prefix.bin", "broken.bin"]
    assert 0 < bad["members"][-1]["bytes_checked"] < len(stored)
    stopped = build_report(corrupt, len(deflated))
    assert stopped["status"] == "byte_limit" and stopped["bytes_checked"] == len(deflated)
    assert stopped["members"][-1]["name"] == "broken.bin"


def _dst_members(work: Path) -> None:
    path = work / "members.zip"
    assert build_report(path)["status"] == "uncheckable"
    path.write_bytes(b"not a zip")
    assert build_report(path)["status"] == "corrupt"
    _dst_make_zip(path, [])
    assert build_report(path, 0)["ok"]
    _dst_make_zip(path, [("empty", b"", zipfile.ZIP_STORED)])
    code, text = _dst_cli([str(path), "--max-bytes", "0", "--strict", "--json"])
    assert code == 0 and json.loads(text)["bytes_checked"] == 0
    _dst_make_zip(path, [("same", b"first", zipfile.ZIP_STORED), ("same", b"second", zipfile.ZIP_STORED)])
    duplicates = build_report(path)
    assert duplicates["ok"] and duplicates["bytes_checked"] == 11
    assert [row["bytes_checked"] for row in duplicates["members"]] == [5, 6]


def _dst_cli_cases(valid: Path, corrupt: Path, report: dict[str, Any]) -> None:
    total = report["bytes_checked"]
    args = [str(valid), "--max-bytes", str(total), "--strict", "--json"]
    output = valid.parent / "nested" / "report.json"
    code, text = _dst_cli([*args, "--out", str(output)])
    assert code == 0 and text == canon(report) + "\n" == output.read_text(encoding="utf-8")
    code, text = _dst_cli([str(valid)])
    assert code == 0 and "ok" in text
    original = valid.read_bytes()
    code, _ = _dst_cli([*args, "--out", str(valid)])
    assert code == 2 and valid.read_bytes() == original
    for status, options in (("corrupt", [str(corrupt)]),
                            ("byte_limit", [str(valid), "--max-bytes", str(total - 1)])):
        for strict in ([], ["--strict"]):
            code, text = _dst_cli([*options, "--json", *strict])
            assert code == int(bool(strict)) and json.loads(text)["status"] == status
    code, text = _dst_cli(["--help"])
    assert code == 0 and "--max-bytes" in text
    code, _ = _dst_cli([str(valid), "--max-bytes", "-1"])
    assert code == 2


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="zip-payload-", dir=root) as tmp:
        work = Path(tmp).resolve()
        stored = bytes(range(256)) * (_READ_BYTES // 256 + 1)
        deflated = b"deflated-payload-" * 1024
        valid, corrupt = work / "valid.zip", work / "corrupt.zip"
        report = _dst_limits(valid, stored, deflated)
        _dst_fault(corrupt, stored, deflated)
        _dst_members(work)
        _dst_cli_cases(valid, corrupt, report)


if __name__ == "__main__":
    raise SystemExit(main())
