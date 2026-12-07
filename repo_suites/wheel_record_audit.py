from __future__ import annotations

import argparse
import base64
import binascii
import csv
import hashlib
import io
import json
import os
import random
import re
import stat
import sys
import sysconfig
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any, TextIO

from .rt_common import canon

SCHEMA = 1
MAX_SITE_ENTRIES = 65_536
MAX_DISTRIBUTIONS = 2_048
MAX_FINDINGS = 200_000
STATUSES = ("verified", "missing", "changed", "unhashed", "invalid")
_RECORD_BYTES = 64 * 1024 * 1024
_RECORD_LINES = 100_000
_MAX_HASH_BYTES = 8 << 30
_RECORD_ROW_CHARS = 128 * 1024
_HASH_CHUNK = 1024 * 1024
_CSV_FIELD = r'(?:[^",\r\n]*|"(?:[^"]|"")*")'
_CSV_ROW = re.compile(rf'{_CSV_FIELD},{_CSV_FIELD},{_CSV_FIELD}(?:\r\n|\r|\n)?')
_HASH_NAME = re.compile(r'[a-z0-9][a-z0-9_-]{0,63}')
_HASH_VALUE = re.compile(r'[A-Za-z0-9_-]{1,128}')
_SIZE_VALUE = re.compile(r'[0-9]{1,19}')


def _record_rows(stream: TextIO) -> Iterator[tuple[int, list[str], bool]]:
    raw_lines: list[str] = []
    row_chars = 0

    def lines() -> Iterator[str]:
        nonlocal row_chars
        total_chars = 0
        for index in range(_RECORD_LINES + 1):
            line = stream.readline(_RECORD_ROW_CHARS + 1)
            if not line:
                return
            total_chars += len(line)
            row_chars += len(line)
            if index == _RECORD_LINES or total_chars > _RECORD_BYTES:
                raise ValueError('RECORD exceeds its parsing limit')
            if row_chars > _RECORD_ROW_CHARS:
                raise ValueError('RECORD row exceeds its parsing limit')
            raw_lines.append(line)
            yield line

    reader = csv.reader(lines(), strict=True)
    for row in reader:
        valid = len(row) == 3 and _CSV_ROW.fullmatch(''.join(raw_lines)) is not None
        yield reader.line_num, row, valid
        raw_lines.clear()
        row_chars = 0


def _record_path(site: Path, value: str, root: Path) -> tuple[Path, Path]:
    if not value or '\x00' in value:
        raise ValueError('empty path or NUL in path')
    candidate = site / value
    lexical = Path(os.path.abspath(candidate))
    if not lexical.is_relative_to(root):
        raise ValueError('path is outside install root')
    target = Path(os.path.realpath(candidate, strict=True))
    if not target.is_relative_to(root):
        raise ValueError('resolved path is outside install root')
    return lexical, target


def _record_size(value: str) -> int | None:
    if not value:
        return None
    if _SIZE_VALUE.fullmatch(value) is None:
        raise ValueError('size must be a nonnegative decimal integer')
    size = int(value)
    if size > (1 << 63) - 1:
        raise ValueError('size exceeds the supported file size')
    return size


def _record_digest(value: str) -> tuple[Any, bytes] | None:
    if not value:
        return None
    name, sep, encoded = value.partition('=')
    if not sep or not _HASH_NAME.fullmatch(name):
        raise ValueError('hash must have the form algorithm=base64url')
    try:
        hasher = hashlib.new(name)
    except ValueError as error:
        raise ValueError(f'unsupported hash algorithm: {name}') from error
    if hasher.digest_size < 32 or name.startswith(('md5', 'sha1')):
        raise ValueError(f'weak or variable-size hash algorithm: {name}')
    if not _HASH_VALUE.fullmatch(encoded):
        raise ValueError('digest must use unpadded URL-safe base64')
    try:
        digest = base64.b64decode(encoded + '=' * (-len(encoded) % 4), altchars=b'-_', validate=True)
    except binascii.Error as error:
        raise ValueError('malformed base64 digest') from error
    if base64.urlsafe_b64encode(digest).decode('ascii').rstrip('=') != encoded:
        raise ValueError('digest is not canonical URL-safe base64')
    if len(digest) != hasher.digest_size:
        raise ValueError('digest length does not match algorithm')
    return hasher, digest


def _record_opener(path: str, flags: int) -> int:
    flags |= getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    return os.open(path, flags)


def _record_hash(path: Path, hasher: Any, observed_size: int) -> bytes:
    if observed_size > _MAX_HASH_BYTES:
        raise ValueError('file exceeds hashing limit')
    with open(path, 'rb', opener=_record_opener) as stream:
        metadata = os.fstat(stream.fileno())
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError('not a regular file')
        if metadata.st_size != observed_size:
            raise ValueError('file size changed before read')
        remaining = metadata.st_size
        for _ in range((remaining + _HASH_CHUNK - 1) // _HASH_CHUNK):
            chunk = stream.read(min(remaining, _HASH_CHUNK))
            if not chunk:
                raise ValueError('file shrank during read')
            hasher.update(chunk)
            remaining -= len(chunk)
        if remaining != 0 or stream.read(1):
            raise ValueError('file size changed during read')
        if os.fstat(stream.fileno()).st_mtime_ns != metadata.st_mtime_ns:
            raise ValueError('file changed during read')
    return hasher.digest()


def _verify_record_entry(target: Path, hash_text: str, size_text: str) -> tuple[str, str]:
    try:
        size = _record_size(size_text)
        digest = _record_digest(hash_text)
        metadata = target.stat()
        if not stat.S_ISREG(metadata.st_mode):
            return 'invalid', 'not a regular file'
        size_mismatch = size is not None and metadata.st_size != size
        size_detail = f'size mismatch: expected {size}, found {metadata.st_size}' if size_mismatch else ''
        if digest is None:
            if size_mismatch:
                return 'invalid', size_detail
            return 'unhashed', 'no hash recorded'
        hasher, expected = digest
        if _record_hash(target, hasher, metadata.st_size) != expected:
            return 'changed', f'hash mismatch; {size_detail}' if size_mismatch else 'hash mismatch'
        if size_mismatch:
            return 'invalid', size_detail
        return 'verified', ''
    except (FileNotFoundError, NotADirectoryError):
        return 'missing', 'file does not exist'
    except (OSError, ValueError) as error:
        return 'invalid', str(error)


def _audit_record(site: Path, info: Path, install_root: Path) -> dict[str, Any]:
    counts = dict.fromkeys(STATUSES, 0)
    findings: list[dict[str, str]] = []
    seen: set[Path] = set()
    own_seen = False
    ok = True
    record = info / 'RECORD'
    record_label = str(record.relative_to(site))

    def add(path: str, status: str, detail: str, own: bool = False) -> None:
        nonlocal ok
        counts[status] += 1
        if status != 'verified':
            findings.append({'path': path, 'status': status, 'detail': detail})
            if not (own and status == 'unhashed'):
                ok = False

    try:
        own_lexical, own_target = _record_path(site, str(record), install_root)
        metadata = own_target.stat()
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError('RECORD is not a regular file')
        if metadata.st_size > _RECORD_BYTES:
            raise ValueError('RECORD exceeds its size limit')
        with open(own_target, encoding='utf-8', newline='', opener=_record_opener) as stream:
            opened = os.fstat(stream.fileno())
            if not stat.S_ISREG(opened.st_mode) or opened.st_size != metadata.st_size:
                raise ValueError('RECORD changed before read')
            for line, row, valid in _record_rows(stream):
                if not valid:
                    add(row[0] if row and row[0] else record_label, 'invalid', f'malformed RECORD row ending at line {line}')
                    continue
                path, hash_text, size_text = row
                try:
                    lexical, target = _record_path(site, path, install_root)
                    own = lexical == own_lexical and target == own_target
                    own_seen |= own
                    if lexical in seen:
                        raise ValueError('duplicate RECORD path')
                    seen.add(lexical)
                    status, detail = _verify_record_entry(target, hash_text, size_text)
                    add(path, status, detail, own)
                except (FileNotFoundError, NotADirectoryError):
                    add(path, 'missing', 'file does not exist')
                except (OSError, ValueError) as error:
                    add(path, 'invalid', str(error))
            after = os.fstat(stream.fileno())
            if after.st_size != opened.st_size or after.st_mtime_ns != opened.st_mtime_ns:
                raise ValueError('RECORD changed during read')
        if not own_seen:
            add(record_label, 'invalid', 'RECORD does not list itself')
        elif ok and len(seen) == 1:
            add(record_label, 'invalid', 'RECORD lists no installed files besides itself')
    except (FileNotFoundError, NotADirectoryError):
        add(record_label, 'invalid', 'RECORD is missing')
    except (OSError, ValueError, csv.Error) as error:
        add(record_label, 'invalid', f'cannot read RECORD: {error}')
    findings.sort(key=lambda item: (item['path'], item['status'], item['detail']))
    return {'dist_info': info.name, 'counts': counts, 'findings': findings, 'ok': ok}


def _distribution_name(value: str) -> str:
    if len(value) > 255 or not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?", value):
        raise ValueError(f"invalid distribution name: {value!r}")
    return re.sub(r"[-_.]+", "-", value).lower()


def _discover(site: Path, names: set[str]) -> tuple[list[Path], list[str]]:
    selected: list[Path] = []
    found = set()
    with os.scandir(site) as entries:
        for index, entry in enumerate(entries):
            if index >= MAX_SITE_ENTRIES:
                raise ValueError(f"site directory exceeds {MAX_SITE_ENTRIES} entries")
            if not entry.name.endswith(".dist-info"):
                continue
            if names:
                stem = entry.name.removesuffix(".dist-info").rpartition("-")[0]
                key = re.sub(r"[-_.]+", "-", stem).lower()
                if key not in names:
                    continue
                found.add(key)
            if len(selected) >= MAX_DISTRIBUTIONS:
                raise ValueError(f"selection exceeds {MAX_DISTRIBUTIONS} distributions")
            selected.append(site / entry.name)
    return sorted(selected), sorted(names - found)


def build_report(site: Path, install_root: Path, distributions: Sequence[str]) -> dict[str, Any]:
    if len(distributions) > MAX_DISTRIBUTIONS:
        raise ValueError(f"too many distribution selectors (maximum {MAX_DISTRIBUTIONS})")
    site = Path(os.path.realpath(site, strict=True))
    install_root = Path(os.path.realpath(install_root, strict=True))
    if not site.is_relative_to(install_root):
        raise ValueError("site-packages must be inside the install root")
    infos, missing = _discover(site, {_distribution_name(name) for name in distributions})
    reports = []
    totals = dict.fromkeys(STATUSES, 0)
    findings = 0
    for info in infos:
        row = _audit_record(site, info, install_root)
        findings += len(row["findings"])
        if findings > MAX_FINDINGS:
            raise ValueError(f"audit exceeds {MAX_FINDINGS} findings; select fewer distributions")
        for status in STATUSES:
            totals[status] += row["counts"][status]
        reports.append(row)
    return {"schema": SCHEMA, "ok": bool(reports) and not missing and all(row["ok"] for row in reports),
            "distributions": reports, "missing_distributions": missing, "counts": totals}


def format_text(report: dict[str, Any]) -> str:
    lines = ["Wheel RECORD audit: " + ("PASS" if report["ok"] else "FAIL")]
    for row in report["distributions"]:
        counts = " ".join(f"{key}={row['counts'][key]}" for key in STATUSES)
        lines.append(f"{row['dist_info']!a}: {counts}")
        for item in row["findings"]:
            lines.append(f"  {item['status']} {item['path']!a}: {item['detail']!a}")
    for name in report["missing_distributions"]:
        lines.append(f"distribution not installed: {name}")
    if not report["distributions"]:
        lines.append("No matching .dist-info entries in site-packages.")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.wheel_record_audit",
        description="Compare installed files with local wheel RECORD hashes without importing packages. "
                    "This checks consistency, not the authenticity of RECORD.",
    )
    parser.add_argument("--site-packages", type=Path, metavar="DIR",
                        help="directory containing .dist-info entries (default: this interpreter's purelib)")
    parser.add_argument("--install-root", type=Path, metavar="DIR",
                        help="allow paths under this prefix, including installed scripts; defaults to "
                             "the supplied site-packages directory, or sys.prefix for the active interpreter")
    parser.add_argument("--distribution", action="append", default=[], metavar="NAME",
                        help="audit this installed distribution; repeatable (default: all in site-packages)")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON instead of text")
    parser.add_argument("--strict", action="store_true", help="exit 1 for an incomplete or inconsistent audit; "
                        "only an existing RECORD may omit its own hash without failing")
    parser.add_argument("--out", type=Path, metavar="FILE", help="also write the report to FILE")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        site = args.site_packages or Path(sysconfig.get_path("purelib"))
        install_root = args.install_root or args.site_packages or Path(sys.prefix)
        report = build_report(site, install_root, args.distribution)
        text = (canon(report) if args.json else format_text(report)) + "\n"
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    sys.stdout.write(text)
    return int(args.strict and not report["ok"])


def _dst_row(path: str, data: bytes, algorithm: str = "sha256") -> tuple[str, str, str]:
    digest = hashlib.new(algorithm, data).digest()
    encoded = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return path, f"{algorithm}={encoded}", str(len(data))


def _dst_record(info: Path, rows: list[tuple[str, str, str]]) -> None:
    with (info / "RECORD").open("w", encoding="utf-8", newline="") as stream:
        csv.writer(stream).writerows(rows)


def _dst_file(site: Path, path: str, data: bytes, algorithm: str = "sha256") -> tuple[str, str, str]:
    (site / path).write_bytes(data)
    return _dst_row(path, data, algorithm)


def _dst_cli(args: list[str], expected: int) -> str:
    output = io.StringIO()
    with redirect_stdout(output):
        try:
            code = main(args)
        except SystemExit as error:
            code = error.code
    assert code == expected, (args, code, output.getvalue())
    return output.getvalue()


def _dst_clean(prefix: Path, rng: random.Random) -> tuple[Path, Path, list[tuple[str, str, str]]]:
    site = prefix / "lib" / "site-packages"
    info = site / "audit_pkg-1.0.dist-info"
    other = site / "other_pkg-2.0.dist-info"
    info.mkdir(parents=True)
    other.mkdir()
    (prefix / "bin").mkdir()
    rows = [
        _dst_file(site, "quoted,path.txt", rng.randbytes(31), "sha512"),
        _dst_file(site, "mutable.bin", rng.randbytes(64)),
        _dst_file(site, "missing.bin", rng.randbytes(17)),
        _dst_file(site, "../../bin/audit", rng.randbytes(23)),
        (f"{info.name}/RECORD", "", ""),
    ]
    _dst_record(info, rows)
    _dst_record(other, [_dst_file(site, "other.bin", rng.randbytes(7)), (f"{other.name}/RECORD", "", "")])
    return site, info, rows


def _dst_dirty(site: Path, info: Path, rows: list[tuple[str, str, str]], rng: random.Random) -> dict[str, str]:
    data = bytearray((site / "mutable.bin").read_bytes())
    data[rng.randrange(len(data))] ^= 1
    (site / "mutable.bin").write_bytes(data)
    (site / "missing.bin").unlink()
    (site / "unhashed.txt").write_bytes(b"present")
    (site / "malformed.bin").write_bytes(b"bad")
    (site / "unsupported.bin").write_bytes(b"bad")
    outside = "../../../outside.bin"
    (site / outside).write_bytes(b"outside")
    (site / "escape.bin").symlink_to((site / outside).resolve())
    rows.extend([
        ("unhashed.txt", "", ""),
        ("missing-unhashed.txt", "", ""),
        ("malformed.bin", "sha256=%%%%", "3"),
        ("unsupported.bin", "unknown_algorithm=YWJj", "3"),
        _dst_row(outside, b"outside"),
        _dst_row("escape.bin", b"outside"),
    ])
    _dst_record(info, rows)
    return {
        f"{info.name}/RECORD": "unhashed", "mutable.bin": "changed", "missing.bin": "missing",
        "unhashed.txt": "unhashed", "missing-unhashed.txt": "missing",
        "malformed.bin": "invalid", "unsupported.bin": "invalid",
        outside: "invalid", "escape.bin": "invalid",
    }


def _dst_record_faults(site: Path, info: Path) -> None:
    record = info / "RECORD"
    args = ["--site-packages", str(site), "--distribution", "Audit-Pkg", "--strict", "--json"]
    for payload in (None, b"", b"mutable.bin,,\n", b'"unterminated', b"\xff"):
        if payload is None:
            record.unlink()
        else:
            record.write_bytes(payload)
        report = json.loads(_dst_cli(args, 1))
        assert not report["ok"] and report["counts"]["invalid"] >= 1


def _dst_run(base: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    rng = random.Random(1729)
    prefix = base / "prefix"
    site, info, rows = _dst_clean(prefix, rng)
    args = ["--site-packages", str(site), "--install-root", str(prefix), "--json"]
    assert "--site-packages" in _dst_cli(["--help"], 0)
    clean = json.loads(_dst_cli(args + ["--strict"], 0))
    assert clean["ok"] and clean["schema"] == 1 and not clean["missing_distributions"]
    assert len(clean["distributions"]) == 2
    selected = args + ["--distribution", "Audit-Pkg"]
    one = json.loads(_dst_cli(selected + ["--strict"], 0))
    assert one["ok"] and len(one["distributions"]) == 1
    dist = one["distributions"][0]
    assert dist["dist_info"] == info.name and dist["ok"]
    assert dist["counts"] == {"verified": 4, "missing": 0, "changed": 0, "unhashed": 1, "invalid": 0}
    assert [(f["path"], f["status"]) for f in dist["findings"]] == [(f"{info.name}/RECORD", "unhashed")]
    absent = json.loads(_dst_cli(selected + ["--distribution", "absent", "--strict"], 1))
    assert not absent["ok"] and absent["missing_distributions"] == ["absent"]
    assert absent["distributions"] == [dist]
    empty = json.loads(_dst_cli(args + ["--distribution", "absent"], 0))
    assert not empty["ok"] and not empty["distributions"]
    expected = _dst_dirty(site, info, rows, rng)
    out = base / "report.json"
    stdout = _dst_cli(selected + ["--strict", "--out", str(out)], 1)
    assert out.read_text(encoding="utf-8") == stdout
    assert _dst_cli(selected, 0) == stdout
    dirty = json.loads(stdout)
    assert not dirty["ok"] and len(dirty["distributions"]) == 1
    report = dirty["distributions"][0]
    assert not report["ok"] and report["dist_info"] == info.name
    assert len(report["findings"]) == len(expected)
    assert {f["path"]: f["status"] for f in report["findings"]} == expected
    assert report["counts"] == {"verified": 2, "missing": 2, "changed": 1, "unhashed": 2, "invalid": 4}
    assert dirty["counts"] == report["counts"] and stdout == canon(dirty) + "\n"
    text = _dst_cli([a for a in selected if a != "--json"], 0)
    assert all(f"{status} {path!a}" in text for path, status in expected.items())
    _dst_record_faults(site, info)
    return clean, dirty


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as temporary:
        first = _dst_run(Path(temporary) / "first")
        second = _dst_run(Path(temporary) / "second")
        assert first == second


if __name__ == "__main__":
    raise SystemExit(main())
