from __future__ import annotations

import argparse
import io
import itertools
import json
import math
import os
import random
import stat
import tempfile
import time
import zipfile
import zlib
from collections.abc import Callable, Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import TypedDict

from .rt_common import canon

MAX_ARTIFACTS = 128
MAX_SAMPLE_BYTES = 8 << 20
MAX_WINDOWS = 3


class Artifact(TypedDict):
    path: str
    size_bytes: int
    sampled_bytes: int
    compressed_bytes: int
    bytes_saved: int
    savings_pct: float | None
    cpu_ns: int
    window_count: int
    recommendation: str


class Report(TypedDict):
    schema: int
    compression_level: int
    sample_bytes: int
    min_savings_pct: float
    sample_policy: str
    codec: str
    artifacts: list[Artifact]
    total_sampled_bytes: int
    total_compressed_bytes: int
    total_bytes_saved: int
    total_cpu_ns: int
    skip_count: int


def _sample_windows(size: int, cap: int) -> list[tuple[int, int]]:
    assert size >= 0 and 1 <= cap <= MAX_SAMPLE_BYTES
    if size <= cap:
        return [(0, size)] if size else []
    count = min(MAX_WINDOWS, cap)
    base, extra = divmod(cap, count)
    free = size - cap
    windows = []
    consumed = 0
    for index in range(count):
        length = base + (1 if index < extra else 0)
        gap = free * index // (count - 1) if count > 1 else 0
        windows.append((consumed + gap, length))
        consumed += length
    assert consumed == cap
    return windows


def _open_artifact(path: str, flags: int) -> int:
    return os.open(path, flags | getattr(os, "O_NONBLOCK", 0))


def _measure_file(
    path: Path, level: int, cap: int, min_savings_pct: float, clock: Callable[[], int]
) -> Artifact:
    with open(path, "rb", buffering=0, opener=_open_artifact) as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise ValueError(f"not a regular input file: {str(path)!r}")
        windows = _sample_windows(before.st_size, cap)
        sampled = compressed = cpu_ns = 0
        for offset, length in windows:
            stream.seek(offset)
            data = stream.read(length)
            if data is None or len(data) != length:
                raise OSError(f"short read sampling {str(path)!r}")
            sampled += length
            if level:
                start = clock()
                encoded = len(zlib.compress(data, level, wbits=-zlib.MAX_WBITS))
                elapsed = clock() - start
                assert elapsed >= 0
                compressed += encoded
                cpu_ns += elapsed
            else:
                compressed += length
        after = os.fstat(stream.fileno())
    if (after.st_size, after.st_mtime_ns) != (before.st_size, before.st_mtime_ns):
        raise OSError(f"artifact changed during sampling: {str(path)!r}")
    assert sampled == min(before.st_size, cap)
    saved = sampled - compressed
    pct = saved * 100 / sampled if sampled else None
    if pct is None:
        recommendation = "empty"
    elif level == 0:
        recommendation = "store"
    elif saved <= 0 or pct < min_savings_pct:
        recommendation = "skip"
    else:
        recommendation = "compress"
    return {
        "path": str(path), "size_bytes": before.st_size, "sampled_bytes": sampled,
        "compressed_bytes": compressed, "bytes_saved": saved, "savings_pct": pct,
        "cpu_ns": cpu_ns, "window_count": len(windows), "recommendation": recommendation,
    }


def build_report(
    paths: Sequence[Path], level: int, sample_bytes: int, min_savings_pct: float,
    clock: Callable[[], int] = time.process_time_ns,
) -> Report:
    if not 1 <= len(paths) <= MAX_ARTIFACTS:
        raise ValueError(f"expected 1..{MAX_ARTIFACTS} artifact files")
    if type(level) is not int or not 0 <= level <= 9:
        raise ValueError("compression level must be an integer in 0..9")
    if type(sample_bytes) is not int or not 1 <= sample_bytes <= MAX_SAMPLE_BYTES:
        raise ValueError(f"sample bytes must be an integer in 1..{MAX_SAMPLE_BYTES}")
    if not 0 <= min_savings_pct <= 100:
        raise ValueError("minimum savings percent must be a finite number in 0..100")
    rows = [_measure_file(path, level, sample_bytes, min_savings_pct, clock) for path in paths]
    return {
        "schema": 1,
        "compression_level": level,
        "sample_bytes": sample_bytes,
        "min_savings_pct": min_savings_pct,
        "sample_policy": "whole_or_independent_start_middle_end",
        "codec": "raw_deflate_or_store",
        "artifacts": rows,
        "total_sampled_bytes": sum(row["sampled_bytes"] for row in rows),
        "total_compressed_bytes": sum(row["compressed_bytes"] for row in rows),
        "total_bytes_saved": sum(row["bytes_saved"] for row in rows),
        "total_cpu_ns": sum(row["cpu_ns"] for row in rows),
        "skip_count": sum(row["recommendation"] == "skip" for row in rows),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.ci_artifact_compression_yield",
        description="Measure the CPU time and bytes saved by compressing local CI upload files.",
        epilog=(
            "Small files are measured whole. Larger files use independent raw DEFLATE windows "
            "spread across the file. Savings compare the sampled payload to storing it unchanged; "
            "they exclude archive headers and are not a projection for the whole upload."
        ),
    )
    parser.add_argument("paths", metavar="FILE", nargs="+", type=Path,
                        help=f"regular files to sample in input order (at most {MAX_ARTIFACTS})")
    parser.add_argument("--compression-level", "--level", type=int, choices=range(10), default=6,
                        help="use the upload's configured DEFLATE level (default: 6; 0 stores)")
    parser.add_argument("--sample-bytes", type=int, default=1 << 20, metavar="N",
                        help=f"sample at most N bytes per file (default: 1048576; max: {MAX_SAMPLE_BYTES})")
    parser.add_argument("--min-savings-pct", type=float, default=1.0, metavar="PCT",
                        help="recommend skipping compression below this percent saved (default: 1); "
                             "zero or negative savings always qualify")
    parser.add_argument("--strict", action="store_true", help="exit 1 for any skip recommendation")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON instead of text")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _text_report(report: Report) -> str:
    rows = report["artifacts"]
    assert 0 < len(rows) <= MAX_ARTIFACTS
    lines = [f"Sampled upload payloads: level={report['compression_level']} "
             f"min_savings_pct={report['min_savings_pct']} (excludes ZIP headers)"]
    for row in rows:
        lines.append(f"{json.dumps(row['path'])}: {row['recommendation']} "
                     f"sampled_bytes={row['sampled_bytes']}/{row['size_bytes']} "
                     f"compressed_bytes={row['compressed_bytes']} bytes_saved={row['bytes_saved']} "
                     f"cpu_ns={row['cpu_ns']}")
    lines.append(f"Total: sampled_bytes={report['total_sampled_bytes']} "
                 f"compressed_bytes={report['total_compressed_bytes']} "
                 f"bytes_saved={report['total_bytes_saved']} cpu_ns={report['total_cpu_ns']} "
                 f"skip_count={report['skip_count']}")
    return "\n".join(lines)


def _write_report(target: Path, text: str, inputs: Sequence[Path]) -> None:
    assert 0 < len(inputs) <= MAX_ARTIFACTS
    try:
        existing = target.lstat()
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(existing.st_mode):
            raise ValueError(f"not a regular output file: {str(target)!r}")
        if any(os.path.samestat(existing, path.stat()) for path in inputs):
            raise ValueError(f"output is an input artifact: {str(target)!r}")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as stage:
        staged = Path(stage) / "report"
        staged.write_text(text + "\n", encoding="utf-8")
        staged.replace(target)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.paths, args.compression_level, args.sample_bytes, args.min_savings_pct)
        text = canon(report) if args.json else _text_report(report)
        if args.out is None:
            print(text)
        else:
            _write_report(args.out, text, args.paths)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return int(args.strict and report["skip_count"] > 0)


def _dst_zip_bytes(data: bytes, level: int) -> int:
    with zipfile.ZipFile(io.BytesIO(), "w", zipfile.ZIP_DEFLATED, compresslevel=level) as archive:
        archive.writestr("sample", data)
        return archive.getinfo("sample").compress_size


def _dst_files(base: Path, rng: random.Random) -> dict[str, Path]:
    contents = {
        "text": b"artifact line 0123456789\n" * 164,
        "noise": rng.randbytes(4096),
        "empty": b"",
        "big": b"A" * 1000 + rng.randbytes(50) * 20 + rng.randbytes(1000),
    }
    files = {name: base / f"{name}.bin" for name in contents}
    for name, data in contents.items():
        files[name].write_bytes(data)
    return files


def _dst_totals(report: Report) -> None:
    rows = report["artifacts"]
    assert len(rows) <= MAX_ARTIFACTS
    assert report["schema"] == 1
    assert report["total_sampled_bytes"] == sum(r["sampled_bytes"] for r in rows)
    assert report["total_compressed_bytes"] == sum(r["compressed_bytes"] for r in rows)
    assert report["total_bytes_saved"] == (
        report["total_sampled_bytes"] - report["total_compressed_bytes"]
    )
    assert report["total_cpu_ns"] == sum(r["cpu_ns"] for r in rows)
    assert report["skip_count"] == sum(r["recommendation"] == "skip" for r in rows)
    for row in rows:
        assert row["bytes_saved"] == row["sampled_bytes"] - row["compressed_bytes"]


def _dst_whole(files: dict[str, Path]) -> None:
    order = [files["text"], files["noise"], files["empty"]]
    for level in (1, 6, 9):
        report = build_report(order, level, 1 << 20, 1.0, itertools.count(0, 7).__next__)
        _dst_totals(report)
        assert report["compression_level"] == level
        assert report["sample_bytes"] == 1 << 20
        assert report["min_savings_pct"] == 1.0
        assert [row["path"] for row in report["artifacts"]] == [str(p) for p in order]
        text, noise, empty = report["artifacts"]
        data = files["text"].read_bytes()
        assert text["size_bytes"] == text["sampled_bytes"] == len(data)
        assert text["compressed_bytes"] == _dst_zip_bytes(data, level)
        assert text["recommendation"] == "compress"
        assert text["cpu_ns"] == 7
        assert noise["bytes_saved"] <= 0 and noise["recommendation"] == "skip"
        assert noise["compressed_bytes"] == _dst_zip_bytes(files["noise"].read_bytes(), level)
        assert empty["recommendation"] == "empty"
        assert empty["size_bytes"] == empty["sampled_bytes"] == empty["compressed_bytes"] == 0
        assert empty["bytes_saved"] == empty["cpu_ns"] == 0
        assert report["skip_count"] == 1 and report["total_cpu_ns"] == 14


def _dst_samples(files: dict[str, Path]) -> None:
    path = files["big"]
    data = path.read_bytes()
    assert len(data) == 3000
    for cap, chunks in (
        (1, (data[:1],)),
        (2, (data[:1], data[-1:])),
        (300, (data[:100], data[1450:1550], data[-100:])),
        (3000, (data,)),
    ):
        report = build_report([path], 9, cap, 1.0, itertools.count(0, 13).__next__)
        row = report["artifacts"][0]
        assert row["sampled_bytes"] == cap and row["window_count"] == len(chunks)
        assert row["compressed_bytes"] == sum(_dst_zip_bytes(chunk, 9) for chunk in chunks)
        assert row["cpu_ns"] == 13 * len(chunks)
        _dst_totals(report)
    pct = 100 * (len(data) - _dst_zip_bytes(data, 9)) / len(data)
    assert 0 < pct < 100
    for threshold, skips in ((pct, 0), (math.nextafter(pct, 100), 1)):
        assert build_report([path], 9, len(data), threshold)["skip_count"] == skips


def _dst_changed_file(path: Path) -> None:
    ticks = itertools.count()

    def truncate_during_sample() -> int:
        tick = next(ticks)
        if tick == 0:
            with path.open("r+b") as writer:
                writer.truncate(1)
        return tick

    try:
        build_report([path], 6, 300, 1.0, truncate_during_sample)
    except OSError as exc:
        assert "short read" in str(exc)
    else:
        raise AssertionError("truncated upload produced a compression recommendation")


def _dst_main(argv: Sequence[object]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = main([str(arg) for arg in argv])
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, out.getvalue(), err.getvalue()


def _dst_cli(base: Path, files: dict[str, Path]) -> None:
    text, noise, empty = files["text"], files["noise"], files["empty"]
    code, help_text, err = _dst_main(["--help"])
    assert code == 0 and not err and "--compression-level" in help_text
    code, summary, err = _dst_main([text, noise, "--strict"])
    assert code == 1 and not err and "skip_count=1" in summary and "cpu_ns=" in summary
    assert _dst_main([noise])[0] == 0 and _dst_main([text, "--strict"])[0] == 0
    assert _dst_main([text, "--strict", "--min-savings-pct", "100"])[0] == 1
    stored = [noise, empty, "--level", 0, "--sample-bytes", 1024, "--strict", "--json"]
    code, output, err = _dst_main(stored)
    r = json.loads(output)
    assert code == 0 and not err and output == canon(r) + "\n"
    assert r["compression_level"] == 0 and r["sample_bytes"] == 1024
    assert r["total_bytes_saved"] == r["total_cpu_ns"] == r["skip_count"] == 0
    assert r["total_compressed_bytes"] == r["total_sampled_bytes"] == 1024
    assert [row["recommendation"] for row in r["artifacts"]] == ["store", "empty"]
    target = base / "reports" / "yield.json"
    assert _dst_main([*stored, "--out", target]) == (0, "", "")
    assert target.read_text(encoding="utf-8") == output
    code, output, err = _dst_main([text, "--compression-level", 1, "--json"])
    assert code == 0 and not err and json.loads(output)["compression_level"] == 1


def _dst_rejections(base: Path, text: Path) -> None:
    before = text.read_bytes()
    alias = base / "hard-link"
    alias.hardlink_to(text)
    for args in (
        [], [base], [base / "missing"], [text] * (MAX_ARTIFACTS + 1),
        [text, "--level", 10], [text, "--sample-bytes", 0],
        [text, "--sample-bytes", MAX_SAMPLE_BYTES + 1], [text, "--min-savings-pct", "nan"],
        [text, "--min-savings-pct", 101], [text, "--out", text], [text, "--out", alias],
    ):
        code, out, err = _dst_main(args)
        assert code == 2 and not out and "error:" in err and "Traceback" not in err
    assert alias.samefile(text) and text.read_bytes() == before


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as raw:
        base = Path(raw)
        files = _dst_files(base, random.Random(1907))
        _dst_whole(files)
        _dst_samples(files)
        _dst_cli(base, files)
        _dst_rejections(base, files["text"])
        _dst_changed_file(files["big"])


if __name__ == "__main__":
    raise SystemExit(main())
