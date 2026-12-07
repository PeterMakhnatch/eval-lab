from __future__ import annotations

import argparse
import hashlib
import io
import json
import tarfile
import tempfile
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

from .rt_common import canon

SCHEMA = 1
MAX_MEMBERS = 100_000
MAX_MEMBER_BYTES = 1 << 30
MAX_TOTAL_BYTES = 8 << 30
READ_CHUNK_BYTES = 1 << 20
SeenFiles = dict[str, tuple[int, str, int]]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.tar_member_redefinition",
        description=(
            "Scan a tar archive without extracting it and report consecutive occurrences "
            "of a regular-file path whose bytes differ. Member positions are one-based."
        ),
    )
    parser.add_argument("archive", type=Path, help="tar, tar.gz, tar.bz2, or tar.xz artifact")
    parser.add_argument("--max-members", type=int, default=MAX_MEMBERS)
    parser.add_argument("--max-member-bytes", type=int, default=MAX_MEMBER_BYTES)
    parser.add_argument("--max-total-bytes", type=int, default=MAX_TOTAL_BYTES)
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 when redefinitions are found")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _validate_limits(max_members: int, max_member_bytes: int, max_total_bytes: int) -> None:
    if type(max_members) is not int or not 0 < max_members <= MAX_MEMBERS:
        raise ValueError(f"max members must be between 1 and {MAX_MEMBERS}")
    if type(max_member_bytes) is not int or not 0 < max_member_bytes <= MAX_MEMBER_BYTES:
        raise ValueError(f"max member bytes must be between 1 and {MAX_MEMBER_BYTES}")
    if type(max_total_bytes) is not int or not 0 < max_total_bytes <= MAX_TOTAL_BYTES:
        raise ValueError(f"max total bytes must be between 1 and {MAX_TOTAL_BYTES}")


def _hash_member(archive: tarfile.TarFile, member: tarfile.TarInfo) -> str:
    assert member.isreg() and member.size >= 0
    source = archive.extractfile(member)
    if source is None:
        raise ValueError(f"cannot read archive member {member.name!r}")
    digest = hashlib.sha256()
    remaining = member.size
    chunks = (member.size + READ_CHUNK_BYTES - 1) // READ_CHUNK_BYTES
    with source:
        for _ in range(chunks):
            chunk = source.read(min(READ_CHUNK_BYTES, remaining))
            if not chunk or len(chunk) > remaining:
                raise ValueError(f"truncated archive member {member.name!r}")
            digest.update(chunk)
            remaining -= len(chunk)
    assert remaining == 0
    return digest.hexdigest()


def _record_file(
    member: tarfile.TarInfo,
    position: int,
    digest: str,
    seen: SeenFiles,
    findings: list[dict[str, Any]],
) -> int:
    assert 0 < position <= MAX_MEMBERS and len(digest) == 64
    previous = seen.get(member.name)
    if previous is not None and previous[1] != digest:
        findings.append(
            {
                "path": member.name,
                "first_position": previous[0],
                "second_position": position,
                "first_sha256": previous[1],
                "second_sha256": digest,
                "first_size": previous[2],
                "second_size": member.size,
            }
        )
    seen[member.name] = (position, digest, member.size)
    assert len(seen) <= MAX_MEMBERS and len(findings) <= MAX_MEMBERS
    return int(previous is not None)


def scan_archive(
    path: Path,
    *,
    max_members: int = MAX_MEMBERS,
    max_member_bytes: int = MAX_MEMBER_BYTES,
    max_total_bytes: int = MAX_TOTAL_BYTES,
) -> dict[str, Any]:
    assert isinstance(path, Path)
    _validate_limits(max_members, max_member_bytes, max_total_bytes)
    seen: SeenFiles = {}
    findings: list[dict[str, Any]] = []
    member_count = 0
    file_count = 0
    duplicate_count = 0
    total_bytes = 0
    with path.open("rb") as raw, tarfile.open(fileobj=raw, mode="r:*") as archive:
        for _ in range(max_members + 1):
            member = archive.next()
            if member is None:
                break
            member_count += 1
            if member_count > max_members:
                raise ValueError(f"archive exceeds {max_members} members")
            if not member.isreg():
                continue
            if member.size < 0 or member.size > max_member_bytes:
                raise ValueError(f"member {member_count} exceeds the per-member byte limit")
            if total_bytes > max_total_bytes - member.size:
                raise ValueError(f"archive exceeds {max_total_bytes} regular-file bytes")
            total_bytes += member.size
            file_count += 1
            digest = _hash_member(archive, member)
            duplicate_count += _record_file(member, member_count, digest, seen, findings)
    assert file_count <= member_count <= max_members
    assert duplicate_count <= file_count and len(findings) <= duplicate_count
    return {
        "schema": SCHEMA,
        "archive": str(path),
        "ok": not findings,
        "member_count": member_count,
        "file_count": file_count,
        "duplicate_count": duplicate_count,
        "redefinition_count": len(findings),
        "regular_file_bytes": total_bytes,
        "findings": findings,
    }


def _text_report(report: dict[str, Any]) -> str:
    lines = [
        f"archive={json.dumps(report['archive'])}",
        f"member_count={report['member_count']} file_count={report['file_count']} "
        f"duplicate_count={report['duplicate_count']} "
        f"redefinition_count={report['redefinition_count']}",
    ]
    for row in report["findings"]:
        lines.append(
            f"path={json.dumps(row['path'])} first_position={row['first_position']} "
            f"second_position={row['second_position']} first_sha256={row['first_sha256']} "
            f"second_sha256={row['second_sha256']} first_size={row['first_size']} "
            f"second_size={row['second_size']}"
        )
    return "\n".join(lines)


def _write_report(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError(f"--out must name a regular file: {path}")
    with tempfile.TemporaryDirectory(dir=path.parent) as staging:
        temporary = Path(staging) / "report"
        with temporary.open("x", encoding="utf-8") as output:
            print(text, file=output)
        temporary.replace(path)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.out is not None and args.out.resolve() == args.archive.resolve():
            raise ValueError("--out must not overwrite the input archive")
        report = scan_archive(
            args.archive,
            max_members=args.max_members,
            max_member_bytes=args.max_member_bytes,
            max_total_bytes=args.max_total_bytes,
        )
        text = canon(report) if args.json else _text_report(report)
        if args.out is None:
            print(text)
        else:
            _write_report(args.out, text)
    except (OSError, EOFError, tarfile.TarError, ValueError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _dst_capture(argv: Sequence[str]) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_archive(path: Path, rows: Sequence[tuple[str, bytes]]) -> None:
    assert 0 < len(rows) <= 32
    mode = "w:gz" if path.suffix == ".gz" else "w"
    with tarfile.open(path, mode) as archive:
        for name, data in rows:
            assert name and len(data) <= 1024
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mtime = 0
            info.mode = 0o644
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            archive.addfile(info, io.BytesIO(data))


def _dst_reports(root: Path) -> tuple[Path, Path, dict[str, Any]]:
    clean = root / "clean.tar"
    changed = root / "changed.tar"
    compressed = root / "changed.tar.gz"
    _dst_archive(clean, (("same.txt", b"same"), ("same.txt", b"same"), ("empty", b"")))
    rows = (
        ("a.txt", b"one"),
        ("other.txt", b"z"),
        ("a.txt", b"two"),
        ("a.txt", b"two"),
        ("a.txt", b"three"),
    )
    _dst_archive(changed, rows)
    _dst_archive(compressed, rows)
    clean_report = scan_archive(clean)
    assert clean_report["ok"] and clean_report["member_count"] == 3
    assert clean_report["file_count"] == 3 and clean_report["duplicate_count"] == 1
    assert clean_report["redefinition_count"] == 0
    report = scan_archive(changed)
    assert not report["ok"] and report["member_count"] == report["file_count"] == 5
    assert report["duplicate_count"] == 3 and report["redefinition_count"] == 2
    first, second = report["findings"]
    assert (first["first_position"], first["second_position"]) == (1, 3)
    assert (second["first_position"], second["second_position"]) == (4, 5)
    assert first["first_sha256"] == hashlib.sha256(b"one").hexdigest()
    assert first["second_sha256"] == hashlib.sha256(b"two").hexdigest()
    assert second["second_sha256"] == hashlib.sha256(b"three").hexdigest()
    compressed_report = scan_archive(compressed)
    assert compressed_report["findings"] == report["findings"]
    assert compressed_report["regular_file_bytes"] == report["regular_file_bytes"] == 15
    assert canon(scan_archive(changed)) == canon(report)
    return clean, changed, report


def _dst_cli(root: Path, clean: Path, changed: Path, report: dict[str, Any]) -> None:
    argv = (str(changed),)
    code, output, errors = _dst_capture((*argv, "--json", "--strict"))
    assert code == 1 and errors == "" and output == canon(report) + "\n"
    assert json.loads(output) == report
    code, text, errors = _dst_capture(argv)
    assert code == 0 and errors == "" and "redefinition_count=2" in text
    assert "first_position=1 second_position=3" in text
    assert "first_position=4 second_position=5" in text
    out = root / "nested" / "report.json"
    assert _dst_capture((*argv, "--json", "--strict", "--out", str(out))) == (1, "", "")
    assert out.read_text(encoding="utf-8") == canon(report) + "\n"
    code, output, errors = _dst_capture((str(clean), "--json", "--strict"))
    assert code == 0 and errors == "" and json.loads(output)["duplicate_count"] == 1
    code, output, errors = _dst_capture(("--help",))
    assert code == 0 and errors == ""
    assert all(flag in output for flag in ("--json", "--strict", "--out", "--max-members"))


def _dst_errors(root: Path, changed: Path) -> None:
    invalid = root / "invalid.tar"
    invalid.write_bytes(b"not a tar archive")
    missing = root / "missing.tar"
    cases = (
        (str(missing),),
        (str(invalid),),
        (str(changed), "--max-members", "0"),
        (str(changed), "--max-members", "1"),
        (str(changed), "--max-member-bytes", "1"),
        (str(changed), "--max-total-bytes", "3"),
        (str(changed), "--out", str(changed)),
    )
    original = changed.read_bytes()
    for argv in cases:
        code, output, errors = _dst_capture(argv)
        assert code == 2 and output == "" and "error:" in errors
    assert changed.read_bytes() == original
    with patch.object(tarfile.TarFile, "extractfile", side_effect=OSError("injected read failure")):
        code, output, errors = _dst_capture((str(changed), "--json", "--strict"))
    assert code == 2 and output == "" and "injected read failure" in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="tar-member-redefinition-", dir=root) as raw:
        fixture = Path(raw)
        clean, changed, report = _dst_reports(fixture)
        _dst_cli(fixture, clean, changed, report)
        _dst_errors(fixture, changed)
    args = build_parser().parse_args(("artifact.tar",))
    assert args.max_members == MAX_MEMBERS
    assert args.max_member_bytes == MAX_MEMBER_BYTES
    assert args.max_total_bytes == MAX_TOTAL_BYTES
    assert args.out is None and not args.json and not args.strict


if __name__ == "__main__":
    raise SystemExit(main())
