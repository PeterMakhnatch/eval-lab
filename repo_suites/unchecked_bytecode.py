from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import stat
import sys
from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path
from typing import Any

MAX_ENTRIES = 50_000
MAX_SOURCES = 10_000
MAX_SOURCE_BYTES = 8 * 1024 * 1024
HEADER_BYTES = 16
CACHE_NAME = re.compile(
    rf"(.+)\.{re.escape(sys.implementation.cache_tag or '')}(?:\.opt-[A-Za-z0-9]+)?\.pyc",
    re.DOTALL,
)


def _fault(errors: list[dict[str, str]], path: Path, reason: str) -> None:
    assert reason and reason == reason.lower()
    errors.append({"path": str(path), "reason": reason})


def _os_fault(errors: list[dict[str, str]], path: Path, exc: OSError) -> None:
    reason = type(exc).__name__.replace("Error", "").lower() or "os"
    _fault(errors, path, f"{reason}_error")


def _directory_sources(root: Path, errors: list[dict[str, str]]) -> list[Path]:
    sources: list[Path] = []
    pending = [root]
    visited = 0
    while pending and visited <= MAX_ENTRIES:
        directory = pending.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    visited += 1
                    if visited > MAX_ENTRIES:
                        raise ValueError("entry_limit")
                    if entry.name in {".git", "__pycache__"}:
                        continue
                    path = Path(entry.path)
                    try:
                        mode = entry.stat(follow_symlinks=False).st_mode
                    except OSError as exc:
                        _os_fault(errors, path, exc)
                        continue
                    if stat.S_ISDIR(mode):
                        pending.append(path)
                    elif stat.S_ISREG(mode) and path.suffix == ".py":
                        sources.append(path)
                        if len(sources) > MAX_SOURCES:
                            raise ValueError("source_limit")
                    elif path.suffix == ".py":
                        _fault(errors, path, "not_a_regular_source")
        except OSError as exc:
            _os_fault(errors, directory, exc)
    return sources


def _find_sources(path: Path, errors: list[dict[str, str]]) -> list[Path]:
    try:
        mode = path.lstat().st_mode
    except OSError as exc:
        _os_fault(errors, path, exc)
        return []
    if stat.S_ISDIR(mode):
        return _directory_sources(path, errors)
    if not stat.S_ISREG(mode):
        _fault(errors, path, "not_a_regular_source_or_directory")
        return []
    if path.suffix != ".py":
        _fault(errors, path, "not_a_python_source")
        return []
    return [path]


def _cache_dirs(parent: Path) -> tuple[Path, ...]:
    adjacent = parent / "__pycache__"
    if sys.pycache_prefix is None:
        return (adjacent,)
    active = Path(importlib.util.cache_from_source(str(parent / "x.py"), optimization="")).parent
    return (adjacent,) if active == adjacent else (adjacent, active)


def _cache_files(sources: set[Path], errors: list[dict[str, str]]) -> dict[Path, list[Path]]:
    found: dict[Path, list[Path]] = defaultdict(list)
    visited = 0
    for parent in sorted({path.parent for path in sources}):
        for directory in _cache_dirs(parent):
            try:
                mode = directory.lstat().st_mode
            except FileNotFoundError:
                continue
            except OSError as exc:
                _os_fault(errors, directory, exc)
                continue
            if not stat.S_ISDIR(mode):
                _fault(errors, directory, "not_a_cache_directory")
                continue
            try:
                with os.scandir(directory) as entries:
                    for entry in entries:
                        visited += 1
                        if visited > MAX_ENTRIES:
                            raise ValueError("cache_entry_limit")
                        match = CACHE_NAME.fullmatch(entry.name)
                        if match and (source := parent / (match[1] + ".py")) in sources:
                            found[source].append(Path(entry.path))
            except OSError as exc:
                _os_fault(errors, directory, exc)
    return found


def _unchecked_header(cache: Path, errors: list[dict[str, str]]) -> bytes | None:
    try:
        mode = cache.lstat().st_mode
    except OSError as exc:
        _os_fault(errors, cache, exc)
        return None
    if not stat.S_ISREG(mode):
        _fault(errors, cache, "not_a_regular_cache")
        return None
    try:
        with cache.open("rb", buffering=0) as handle:
            header = handle.read(HEADER_BYTES)
    except OSError as exc:
        _os_fault(errors, cache, exc)
        return None
    if len(header) >= 4 and header[:4] != importlib.util.MAGIC_NUMBER:
        return None
    if len(header) != HEADER_BYTES:
        _fault(errors, cache, "short_or_invalid_current_header")
        return None
    flags = int.from_bytes(header[4:8], "little")
    if flags & ~3:
        _fault(errors, cache, "invalid_header_flags")
    if flags != 1:
        return None
    return header[8:16]


def _source_hash(source: Path) -> bytes:
    metadata = source.lstat()
    if not stat.S_ISREG(metadata.st_mode):
        raise ValueError("source_is_not_a_regular_file")
    if metadata.st_size > MAX_SOURCE_BYTES:
        raise ValueError("source_size_limit")
    with source.open("rb") as handle:
        raw = handle.read(metadata.st_size + 1)
    if len(raw) != metadata.st_size:
        raise ValueError("source_size_changed")
    return importlib.util.source_hash(raw)


def _inspect_source(
    source: Path, caches: list[Path], errors: list[dict[str, str]]
) -> tuple[int, list[dict[str, str]]]:
    candidates: list[tuple[Path, bytes]] = []
    for cache in caches:
        header_hash = _unchecked_header(cache, errors)
        if header_hash is not None:
            candidates.append((cache, header_hash))
    if not candidates:
        return 0, []
    try:
        expected_hash = _source_hash(source)
    except OSError as exc:
        _os_fault(errors, source, exc)
        return 0, []
    except ValueError as exc:
        _fault(errors, source, str(exc))
        return 0, []
    findings = [
        {
            "source": str(source),
            "cache": str(cache),
            "expected_hash": expected_hash.hex(),
            "header_hash": header_hash.hex(),
        }
        for cache, header_hash in candidates
        if header_hash != expected_hash
    ]
    return len(candidates), findings


def build_report(path: Path) -> dict[str, Any]:
    assert isinstance(path, Path)
    errors: list[dict[str, str]] = []
    try:
        sources = set(_find_sources(path, errors))
        caches = _cache_files(sources, errors)
    except ValueError as exc:
        sources, caches = set(), {}
        errors = [{"path": str(path), "reason": str(exc)}]
    if not sources and not errors:
        _fault(errors, path, "no_python_sources")
    findings: list[dict[str, str]] = []
    unchecked_checked = 0
    for source, paths in caches.items():
        checked, source_findings = _inspect_source(source, paths, errors)
        unchecked_checked += checked
        findings.extend(source_findings)
    findings.sort(key=lambda row: (row["source"], row["cache"]))
    errors.sort(key=lambda row: (row["path"], row["reason"]))
    assert len(findings) <= unchecked_checked <= MAX_ENTRIES and len(sources) <= MAX_SOURCES
    return {
        "schema": 1,
        "ok": bool(sources) and not findings and not errors,
        "sources_checked": len(sources),
        "unchecked_checked": unchecked_checked,
        "findings": findings,
        "errors": errors,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.unchecked_bytecode",
        description=(
            "Compare unchecked-hash cache headers with verifier source without loading bytecode. "
            "Inspect adjacent __pycache__ directories and the active cache prefix, if set. "
            "Only caches for the running interpreter are in scope."
        ),
    )
    parser.add_argument("path", type=Path, help="verifier .py file or verifier directory tree at rest")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 on a mismatch or incomplete inspection")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _format_text(report: dict[str, Any]) -> str:
    findings, errors = report["findings"], report["errors"]
    summary = (
        f"Verifier bytecode: {report['sources_checked']} sources, {report['unchecked_checked']} "
        f"unchecked caches compared, {len(findings)} mismatches, {len(errors)} errors"
    )
    lines = [summary]
    for row in findings:
        lines.append(f"MISMATCH {row['cache']!a}: header={row['header_hash']} "
                     f"source={row['expected_hash']} ({row['source']!a})")
    for row in errors:
        lines.append(f"INCOMPLETE {row['path']!a}: {row['reason']}")
    return "\n".join(lines)


def _write_report(target: Path, text: str) -> None:
    from tempfile import TemporaryDirectory

    if target.suffix.lower() in {".py", ".pyc"}:
        raise ValueError("report output cannot replace Python source or bytecode")
    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=target.parent) as directory:
        temporary = Path(directory) / "report"
        temporary.write_text(text, encoding="utf-8")
        temporary.replace(target)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    report = build_report(args.path)
    try:
        rendered = (json.dumps(report, sort_keys=True, separators=(",", ":"), allow_nan=False)
                    if args.json else _format_text(report)) + "\n"
        if args.out is None:
            sys.stdout.write(rendered)
        else:
            _write_report(args.out, rendered)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _dst_compile(source: Path, mode: str = "UNCHECKED_HASH", optimization: int = 0) -> Path:
    import py_compile

    suffix = f".opt-{optimization}" if optimization else ""
    name = f"{source.stem}.{sys.implementation.cache_tag}{suffix}.pyc"
    cache = source.parent / "__pycache__" / name
    cache.parent.mkdir(exist_ok=True)
    compiled = py_compile.compile(
        str(source), cfile=str(cache), doraise=True,
        invalidation_mode=py_compile.PycInvalidationMode[mode], optimize=optimization,
    )
    assert compiled is not None and Path(compiled) == cache
    return cache


def _dst_clean(target: Path, unchecked: int) -> None:
    report = build_report(target)
    assert report["ok"] and not report["findings"] and not report["errors"]
    assert report["sources_checked"] == 1 and report["unchecked_checked"] == unchecked


def _dst_invoke(args: Sequence[str]) -> tuple[int, str, str]:
    from contextlib import redirect_stderr, redirect_stdout
    from io import StringIO

    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(args)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_cli(source: Path, stale: dict[str, Any]) -> None:
    path = str(source)
    code, output, errors = _dst_invoke([path, "--strict"])
    assert code == 1 and ascii(stale["findings"][0]["cache"]) in output and not errors
    for flags, expected_code in (([], 0), (["--strict"], 1)):
        code, output, errors = _dst_invoke([path, "--json", *flags])
        assert code == expected_code and json.loads(output) == stale and not errors
    destination = source.parent / "report.json"
    code, output, errors = _dst_invoke([path, "--json", "--strict", "--out", str(destination)])
    assert code == 1 and not output and not errors
    assert json.loads(destination.read_bytes()) == stale
    before = source.read_bytes()
    code, _, errors = _dst_invoke([path, "--out", path])
    assert code == 2 and errors and source.read_bytes() == before
    code, output, errors = _dst_invoke(["--help"])
    assert code == 0 and "--strict" in output and not errors


def _dst_lifecycle(source: Path) -> None:
    original = b"raise RuntimeError('never import')\r\nVALUE = 1\r\n"
    current = original.replace(b"VALUE = 1", b"VALUE = 2")
    source.write_bytes(original)
    _dst_clean(source, 0)
    caches = [_dst_compile(source, optimization=n) for n in (0, 1, 2)]
    _dst_clean(source, 3)
    _dst_clean(source.parent, 3)
    source.write_bytes(current)
    stale = build_report(source)
    assert not stale["ok"] and not stale["errors"] and stale == build_report(source.parent)
    assert stale["findings"] == [
        {"cache": str(cache), "source": str(source),
         "expected_hash": importlib.util.source_hash(current).hex(),
         "header_hash": importlib.util.source_hash(original).hex()}
        for cache in sorted(caches)
    ]
    _dst_cli(source, stale)
    for n in (0, 1, 2):
        _dst_compile(source, optimization=n)
    _dst_clean(source, 3)
    assert _dst_invoke([str(source), "--strict"])[0] == 0
    for cache in caches:
        cache.unlink()


def _dst_controls(source: Path) -> None:
    original, current = b"VALUE = 1\n", b"VALUE = 2\n"
    for mode in ("CHECKED_HASH", "TIMESTAMP", "UNCHECKED_HASH"):
        source.write_bytes(original)
        cache = _dst_compile(source, mode)
        source.write_bytes(current)
        if mode == "UNCHECKED_HASH":
            foreign = cache.with_name(f"{source.stem}.foreign-tag.pyc")
            cache.rename(foreign)
            _dst_clean(source, 0)
            cache.write_bytes(b"\x00" * 4 + foreign.read_bytes()[4:16])
        _dst_clean(source, 0)
        cache.unlink()


def _dst_faults(source: Path) -> None:
    cache = _dst_compile(source)
    magic = importlib.util.MAGIC_NUMBER
    for header, reason in ((magic + b"\x01", "short_or_invalid_current_header"),
                           (magic + b"\x04" + bytes(11), "invalid_header_flags")):
        cache.write_bytes(header)
        report = build_report(source)
        assert not report["ok"] and not report["findings"]
        assert report["errors"] == [{"path": str(cache), "reason": reason}]
        assert _dst_invoke([str(source), "--strict"])[0] == 1
    cache.unlink()
    cache.mkdir()
    report = build_report(source)
    assert not report["ok"] and report["errors"][0]["reason"] == "not_a_regular_cache"
    cache.rmdir()


def _dst_scope(root: Path) -> None:
    from unittest.mock import patch

    source = root / "pkg" / "checks.py"
    source.parent.mkdir()
    source.write_bytes(b"VALUE = 1\n")
    with patch.object(sys, "pycache_prefix", str(root / "prefix")):
        cache = Path(importlib.util.cache_from_source(str(source), optimization="custom"))
        cache.parent.mkdir(parents=True)
        cache.write_bytes(importlib.util.MAGIC_NUMBER + (1).to_bytes(4, "little") + bytes(8))
        report = build_report(root)
        assert not report["errors"] and report["sources_checked"] == 2
        assert [row["cache"] for row in report["findings"]] == [str(cache)]
        _dst_clean(root / "verifier.py", 0)
    with patch.object(os, "scandir", side_effect=PermissionError):
        report = build_report(source.parent)
    assert not report["ok"] and report["errors"] and not report["findings"]


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    from tempfile import TemporaryDirectory

    with TemporaryDirectory(dir=root) as temporary:
        scratch = Path(temporary)
        source = scratch / "verifier.py"
        _dst_lifecycle(source)
        _dst_controls(source)
        _dst_faults(source)
        _dst_scope(scratch)


if __name__ == "__main__":
    raise SystemExit(main())
