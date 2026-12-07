from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Literal, TypedDict
from unittest import mock

from . import make_target_shadow
from .rt_common import canon

FILE_NAME = "sparse.bin"
MIN_SIZE_MIB = 1
MAX_SIZE_MIB = 16
DEFAULT_SIZE_MIB = 1
_MIB = 1024 * 1024
_BLOCK_BYTES = 512
_CHUNK_BYTES = 64 * 1024
_EDGE_BYTES = 4096


class Snapshot(TypedDict):
    size_bytes: int
    sha256: str
    blocks: int | None


ReportStatus = Literal[
    "preserved",
    "holes_allocated",
    "content_changed",
    "allocation_unavailable",
    "source_not_sparse",
]


class Report(TypedDict):
    ok: bool
    status: ReportStatus
    source: Snapshot
    staged: Snapshot
    block_bytes: int
    block_delta: int | None


def _write_fixture(path: Path, size_bytes: int) -> None:
    assert MIN_SIZE_MIB * _MIB <= size_bytes <= MAX_SIZE_MIB * _MIB
    with path.open("xb") as stream:
        stream.write(b"S" * _EDGE_BYTES)
        stream.seek(size_bytes - _EDGE_BYTES)
        stream.write(b"E" * _EDGE_BYTES)


def _allocated_blocks(info: os.stat_result) -> int | None:
    return getattr(info, "st_blocks", None)


def _observe(path: Path) -> Snapshot:
    digest = hashlib.sha256()
    with path.open("r+b") as stream:
        os.fsync(stream.fileno())
        info = os.fstat(stream.fileno())
        size_bytes = info.st_size
        if not 0 <= size_bytes <= MAX_SIZE_MIB * _MIB:
            raise ValueError(f"Staged fixture size outside probe bounds: {size_bytes} bytes")
        for offset in range(0, size_bytes, _CHUNK_BYTES):
            length = min(_CHUNK_BYTES, size_bytes - offset)
            chunk = stream.read(length)
            if len(chunk) != length:
                raise OSError("File ended during observation")
            digest.update(chunk)
        if stream.read(1):
            raise OSError("File grew during observation")
        return {
            "size_bytes": size_bytes,
            "sha256": digest.hexdigest(),
            "blocks": _allocated_blocks(info),
        }


def _report(source: Snapshot, staged: Snapshot) -> Report:
    source_blocks = source["blocks"]
    staged_blocks = staged["blocks"]
    status: ReportStatus
    block_delta = None
    if source_blocks is not None and staged_blocks is not None:
        block_delta = staged_blocks - source_blocks
    if (source["size_bytes"], source["sha256"]) != (
        staged["size_bytes"], staged["sha256"]
    ):
        status = "content_changed"
    elif source_blocks is None or staged_blocks is None:
        status = "allocation_unavailable"
    elif source_blocks * _BLOCK_BYTES >= source["size_bytes"]:
        status = "source_not_sparse"
    elif staged_blocks > source_blocks:
        status = "holes_allocated"
    else:
        status = "preserved"
    return {
        "ok": status == "preserved",
        "status": status,
        "source": source,
        "staged": staged,
        "block_bytes": _BLOCK_BYTES,
        "block_delta": block_delta,
    }


def build_report(work_dir: Path | None, size_mib: int) -> Report:
    if not MIN_SIZE_MIB <= size_mib <= MAX_SIZE_MIB:
        raise ValueError(f"size_mib must be between {MIN_SIZE_MIB} and {MAX_SIZE_MIB}")
    with tempfile.TemporaryDirectory(prefix="rs-sparse-copy-", dir=work_dir) as scratch:
        source = Path(scratch) / "source"
        staged = Path(scratch) / "staged"
        source.mkdir()
        _write_fixture(source / FILE_NAME, size_mib * _MIB)
        before = _observe(source / FILE_NAME)
        errors: list[dict[str, str]] = []
        make_target_shadow._copy_workspace(source, staged, errors)
        if errors:
            raise OSError(f"{errors[0]['subject']}: {errors[0]['reason']}")
        after = _observe(staged / FILE_NAME)
        return _report(before, after)


def _size_mib(raw: str) -> int:
    value = int(raw)
    if not MIN_SIZE_MIB <= value <= MAX_SIZE_MIB:
        raise argparse.ArgumentTypeError(f"size must be {MIN_SIZE_MIB}..{MAX_SIZE_MIB} MiB")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.workspace_sparse_copy",
        description="Check whether staging a sparse fixture increases its allocated block count.",
    )
    parser.add_argument("--work-dir", type=Path, metavar="DIR", help="probe the filesystem of this existing directory")
    parser.add_argument(
        "--size-mib", type=_size_mib, default=DEFAULT_SIZE_MIB, metavar="N",
        help=f"logical fixture size in MiB ({MIN_SIZE_MIB}..{MAX_SIZE_MIB}; default {DEFAULT_SIZE_MIB})",
    )
    parser.add_argument("--json", action="store_true", help="emit canonical JSON instead of text")
    parser.add_argument("--strict", action="store_true", help="exit 1 for a finding or an unmeasurable allocation")
    parser.add_argument("--out", type=Path, metavar="FILE", help="also write the report to FILE")
    return parser


def _text(report: Report) -> str:
    meanings = {
        "preserved": "Size and contents match; the staged file uses no more blocks than the source.",
        "holes_allocated": "Size and contents match, but the staged file uses more blocks than the sparse source.",
        "content_changed": "The staged file differs in size or contents.",
        "allocation_unavailable": "The filesystem did not report block counts for both files.",
        "source_not_sparse": "Block counts do not show a sparse source; hole preservation is unmeasured.",
    }
    status = report["status"]
    lines = [f"{status}: {meanings[status]}"]
    for label, file in (("source", report["source"]), ("staged", report["staged"])):
        blocks = file["blocks"]
        lines.append(
            f"{label}: {file['size_bytes']} bytes, {blocks if blocks is not None else 'unknown'} blocks "
            f"(512 bytes/block), sha256={file['sha256']}"
        )
    if report["block_delta"] is not None:
        lines.append(f"Allocated block change: {report['block_delta']:+d}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.work_dir, args.size_mib)
        text = (canon(report) if args.json else _text(report)) + "\n"
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
        sys.stdout.write(text)
    except (OSError, ValueError, make_target_shadow.ProbeFault) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _dst_call(argv: list[str]) -> tuple[int, str, str]:
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            status = main(argv)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            status = exc.code
    return status, stdout.getvalue(), stderr.getvalue()


def _dst_usage(argv: list[str]) -> None:
    status, output, errors = _dst_call(argv)
    assert status == 2 and not output and "error:" in errors
    assert "Traceback" not in errors


def _dst_real(base: Path) -> None:
    report = build_report(base, 1)
    source, staged = report["source"], report["staged"]
    assert source["size_bytes"] == staged["size_bytes"] == 1024 * 1024
    assert source["sha256"] == staged["sha256"]
    before, after = source["blocks"], staged["blocks"]
    if before is None or after is None:
        assert report["status"] == "allocation_unavailable"
        assert report["block_delta"] is None
    else:
        assert report["block_bytes"] == 512 and report["block_delta"] == after - before
        if before * report["block_bytes"] >= source["size_bytes"]:
            assert report["status"] == "source_not_sparse"
        elif after > before:
            assert report["status"] == "holes_allocated"
        else:
            assert report["status"] == "preserved"
    assert report["ok"] is (report["status"] == "preserved")
    assert not any(base.iterdir())


def _dst_allocations(base: Path) -> None:
    module = sys.modules[__name__]
    for before, after, expected in (
        (8, 8, "preserved"),
        (16, 8, "preserved"),
        (8, 16, "holes_allocated"),
        (None, 8, "allocation_unavailable"),
        (8, None, "allocation_unavailable"),
        (2048, 2056, "source_not_sparse"),
    ):
        with mock.patch.object(module, "_allocated_blocks", side_effect=[before, after]):
            report = build_report(base, 1)
        assert report["status"] == expected and report["ok"] is (expected == "preserved")
        source, staged = report["source"], report["staged"]
        assert source["size_bytes"] == staged["size_bytes"] == 1024 * 1024
        assert source["sha256"] == staged["sha256"]
        assert source["blocks"] == before and staged["blocks"] == after
        assert report["block_delta"] == (None if before is None or after is None else after - before)
        assert not any(base.iterdir())


def _dst_mutations(base: Path) -> None:
    copy_workspace = make_target_shadow._copy_workspace
    module = sys.modules[__name__]

    def change_content(source: Path, target: Path, errors: list[dict[str, str]]) -> None:
        copy_workspace(source, target, errors)
        with (target / FILE_NAME).open("r+b") as stream:
            byte = stream.read(1)
            assert len(byte) == 1
            stream.seek(0)
            stream.write(bytes([byte[0] ^ 1]))

    def change_size(source: Path, target: Path, errors: list[dict[str, str]]) -> None:
        copy_workspace(source, target, errors)
        with (target / FILE_NAME).open("r+b") as stream:
            stream.truncate(512)

    cases = ((change_content, True, [8, 16]), (change_size, False, [None, None]))
    for mutate, sizes_match, allocation in cases:
        with (
            mock.patch.object(make_target_shadow, "_copy_workspace", side_effect=mutate),
            mock.patch.object(module, "_allocated_blocks", side_effect=allocation),
        ):
            report = build_report(base, 1)
        assert report["status"] == "content_changed" and not report["ok"]
        source, staged = report["source"], report["staged"]
        assert (source["size_bytes"] == staged["size_bytes"]) is sizes_match
        assert source["sha256"] != staged["sha256"]
        assert not any(base.iterdir())


def _dst_cli(base: Path, work: Path) -> None:
    module = sys.modules[__name__]
    args = ["--work-dir", str(work), "--size-mib", "1"]
    status, output, errors = _dst_call(["--help"])
    assert status == 0 and not errors
    for flag in ("--work-dir", "--size-mib", "--json", "--strict", "--out"):
        assert flag in output
    for size in ("0", "17", "invalid"):
        _dst_usage(["--work-dir", str(work), "--size-mib", size])
    _dst_usage(["--work-dir", str(base / "absent")])
    out = base / "nested" / "report.json"
    with mock.patch.object(module, "_allocated_blocks", side_effect=[8, 16]):
        status, output, errors = _dst_call([*args, "--json", "--strict", "--out", str(out)])
    assert status == 1 and not errors
    report = json.loads(output)
    assert report["status"] == "holes_allocated" and not report["ok"]
    assert output == canon(report) + "\n"
    assert out.read_bytes() == output.encode("utf-8")
    with mock.patch.object(module, "_allocated_blocks", side_effect=[8, 16]):
        status, output, errors = _dst_call([*args, "--json"])
    assert status == 0 and not errors and json.loads(output) == report
    text_out = base / "nested" / "report.txt"
    with mock.patch.object(module, "_allocated_blocks", side_effect=[8, 8]):
        status, output, errors = _dst_call(["--work-dir", str(work), "--strict", "--out", str(text_out)])
    assert status == 0 and not errors and "preserved" in output
    assert "source" in output.lower() and "staged" in output.lower()
    assert text_out.read_text(encoding="utf-8") == output
    assert not any(work.iterdir())


def _dst_copy_failure(work: Path) -> None:
    copy_workspace = make_target_shadow._copy_workspace
    args = ["--work-dir", str(work), "--json"]

    def report_failure(source: Path, target: Path, errors: list[dict[str, str]]) -> None:
        copy_workspace(source, target, errors)
        errors.append({"subject": FILE_NAME, "reason": "special_file_not_copied"})

    with mock.patch.object(make_target_shadow, "_copy_workspace", side_effect=report_failure):
        _dst_usage(args)
    assert not any(work.iterdir())
    fault = make_target_shadow.ProbeFault(".", "workspace_oserror")
    with mock.patch.object(make_target_shadow, "_copy_workspace", side_effect=fault):
        _dst_usage(args)
    assert not any(work.iterdir())


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as raw:
        base = Path(raw)
        work = base / "scratch"
        work.mkdir()
        _dst_real(work)
        _dst_allocations(work)
        _dst_mutations(work)
        _dst_cli(base, work)
        _dst_copy_failure(work)
    assert not base.exists()


if __name__ == "__main__":
    raise SystemExit(main())
