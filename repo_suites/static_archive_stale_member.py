from __future__ import annotations

import argparse
import io
import json
import os
import random
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

from .rt_common import canon

SCHEMA = 1
DEFAULT_NAMES = ("core.o", "helper.o", "retired.o")
MAX_OBJECTS = 64
MAX_NAME_BYTES = 64
MAX_INPUT_BYTES = 64 * 1024 * 1024
MAX_LISTING_BYTES = MAX_OBJECTS * (MAX_NAME_BYTES + 2)
AR_TIMEOUT_SECONDS = 15.0
SAFE_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_ .+-]*\.o")


def _valid_name(name: str) -> bool:
    return len(name) <= MAX_NAME_BYTES and SAFE_NAME.fullmatch(name) is not None


def _validate_sources(objects: Sequence[Path]) -> tuple[list[Path], list[str]]:
    if not objects:
        return [], list(DEFAULT_NAMES)
    if len(objects) > MAX_OBJECTS:
        raise ValueError(f"expected at most {MAX_OBJECTS} object paths")
    sources: list[Path] = []
    names: list[str] = []
    total_bytes = 0
    for source in objects:
        name = source.name
        if not _valid_name(name):
            raise ValueError(f"unsafe object basename: {name!r}")
        if name in names:
            raise ValueError(f"duplicate object basename: {name!r}")
        metadata = source.stat()
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError(f"not a regular object file: {source}")
        total_bytes += metadata.st_size
        if total_bytes > MAX_INPUT_BYTES:
            raise ValueError(f"object inputs exceed {MAX_INPUT_BYTES} bytes")
        sources.append(source)
        names.append(name)
    return sources, names


def _select_inputs(names: Sequence[str], remove: str | None) -> tuple[str, list[str]]:
    assert 1 <= len(names) <= MAX_OBJECTS
    removed = names[-1] if remove is None else remove
    if removed not in names:
        raise ValueError(f"removed object is not an input: {removed!r}")
    remaining = [name for name in names if name != removed]
    return removed, remaining


def _elf_fixture() -> bytes:
    ident = b"\x7fELF\x02\x01\x01" + bytes(9)
    header = struct.pack("<16sHHIQQQIHHHHHH", ident, 1, 62, 1, 0, 0, 64, 0, 64, 0, 0, 64, 1, 0)
    assert len(header) == 64
    return header + bytes(64)


def _stage_inputs(root: Path, sources: Sequence[Path], names: Sequence[str]) -> None:
    assert 1 <= len(names) <= MAX_OBJECTS
    directory = root / "objects"
    directory.mkdir()
    if not sources:
        fixture = _elf_fixture()
        for name in names:
            (directory / name).write_bytes(fixture)
        return
    for source, name in zip(sources, names, strict=True):
        shutil.copyfile(source, directory / name)


def _run_ar(ar: str, args: Sequence[str], cwd: Path) -> list[str]:
    assert args[0] in ("rcs", "t") and 2 <= len(args) <= MAX_OBJECTS + 2
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
        try:
            process = subprocess.run(
                (ar, *args), cwd=cwd, stdin=subprocess.DEVNULL, stdout=output, stderr=errors,
                env={**os.environ, "LC_ALL": "C"}, timeout=AR_TIMEOUT_SECONDS, check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise OSError(f"{ar} {args[0]} {args[1]} timed out") from exc
        if process.returncode:
            errors.seek(0)
            detail = errors.read(512).decode("utf-8", "replace").strip()
            raise OSError(f"{ar} {args[0]} {args[1]} exited {process.returncode}: {detail}")
        if args[0] != "t":
            return []
        output.seek(0)
        raw = output.read(MAX_LISTING_BYTES + 1)
    if len(raw) > MAX_LISTING_BYTES:
        raise ValueError(f"{args[1]}: archive listing exceeds size limit")
    return raw.decode("utf-8").splitlines()


def _members(
    ar: str, archive: str, cwd: Path, required: Sequence[str], optional: Sequence[str] = (),
) -> list[str]:
    observed = _run_ar(ar, ("t", archive), cwd)
    observed_set = set(observed)
    required_set = set(required)
    optional_set = set(optional)
    if len(observed_set) != len(observed):
        raise ValueError(f"{archive}: listing contains duplicate members")
    missing = required_set - observed_set
    unexpected = observed_set - required_set - optional_set
    if missing or unexpected:
        raise ValueError(
            f"{archive}: inconsistent archive evidence: missing={sorted(missing)}, "
            f"unexpected={sorted(unexpected)}"
        )
    return sorted(observed)


def _measure(
    root: Path,
    ar: str,
    strategy: str,
    sources: Sequence[Path],
    names: Sequence[str],
    removed: str,
    remaining: Sequence[str],
) -> dict[str, Any]:
    _stage_inputs(root, sources, names)
    objects = root / "objects"
    _run_ar(ar, ("rcs", "incremental.a", *names), objects)
    baseline = _members(ar, "incremental.a", objects, names)
    incremental_path = objects / "incremental.a"
    if strategy == "recreate":
        incremental_path.unlink()
    _run_ar(ar, ("rcs", "incremental.a", *remaining), objects)
    incremental = _members(ar, "incremental.a", objects, remaining, (removed,))
    _run_ar(ar, ("rcs", "clean.a", *remaining), objects)
    clean = _members(ar, "clean.a", objects, remaining)
    stale = sorted(set(incremental) - set(clean))
    return {
        "schema": SCHEMA,
        "strategy": strategy,
        "removed": removed,
        "ok": not stale,
        "inputs_before": sorted(names),
        "inputs_after": sorted(remaining),
        "baseline_members": baseline,
        "incremental_members": incremental,
        "clean_members": clean,
        "stale_members": stale,
    }


def build_report(
    objects: Sequence[Path] = (),
    *,
    remove: str | None = None,
    strategy: str = "update",
    ar: str = "ar",
    scratch: Path | None = None,
) -> dict[str, Any]:
    if strategy not in ("update", "recreate"):
        raise ValueError("strategy must be 'update' or 'recreate'")
    if not isinstance(ar, str) or not ar or "\x00" in ar:
        raise ValueError("ar must be a nonempty executable name")
    sources, names = _validate_sources(objects)
    removed, remaining = _select_inputs(names, remove)
    executable = os.path.abspath(ar) if os.path.dirname(ar) else ar
    with tempfile.TemporaryDirectory(prefix="rs-static-archive-", dir=scratch) as raw:
        return _measure(Path(raw), executable, strategy, sources, names, removed, remaining)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.static_archive_stale_member",
        description="Remove a declared object and compare incremental and clean archive member tables.",
    )
    parser.add_argument("objects", nargs="*", type=Path, metavar="OBJECT",
                        help="object files (default: three built-in relocatable objects)")
    parser.add_argument("--remove", metavar="NAME", help="basename to remove (default: last input)")
    parser.add_argument("--strategy", choices=("update", "recreate"), default="update",
                        help="update the existing archive in place or recreate it first")
    parser.add_argument("--ar", default="ar", metavar="EXE", help="archiver executable (default: ar)")
    parser.add_argument("--strict", action="store_true", help="exit 1 for a measured stale member")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def format_text(report: dict[str, Any]) -> str:
    lines = [f"Removed {report['removed']} (strategy: {report['strategy']})"]
    for key in ("baseline_members", "incremental_members", "clean_members", "stale_members"):
        lines.append(f"{key.replace('_', ' ')}: {', '.join(report[key]) or '(none)'}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.objects, remove=args.remove, strategy=args.strategy, ar=args.ar)
        text = (canon(report) if args.json else format_text(report)) + "\n"
        if args.out is not None:
            if args.out.exists() and any(args.out.samefile(path) for path in args.objects):
                raise ValueError("--out must not overwrite an object input")
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    sys.stdout.write(text)
    return int(args.strict and not report["ok"])


class _FakeAr:
    def __init__(self, seed: int, *, prune: bool = False, drop_from_clean: bool = False) -> None:
        self.rng = random.Random(seed)
        self.prune = prune
        self.drop_from_clean = drop_from_clean

    def __call__(self, ar: str, args: Sequence[str], cwd: Path) -> list[str]:
        assert 2 <= len(args) <= MAX_OBJECTS + 2
        archive = cwd / args[1]
        members = archive.read_text(encoding="utf-8").splitlines() if archive.exists() else []
        assert len(members) <= MAX_OBJECTS
        if args[0] == "rcs":
            members = list(dict.fromkeys([*([] if self.prune else members), *args[2:]]))
            archive.write_text("\n".join(members), encoding="utf-8")
            return []
        assert args[0] == "t" and archive.is_file()
        if self.drop_from_clean and archive.name == "clean.a":
            members.pop()
        self.rng.shuffle(members)
        return members


def _capture_cli(*args: str) -> tuple[int, str, str]:
    output, errors = io.StringIO(), io.StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(args)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_measure(scratch: Path) -> None:
    module = sys.modules[__name__]
    for seed, strategy, prune, stale in (
        (17, "update", False, ["retired.o"]),
        (19, "recreate", False, []),
        (23, "update", True, []),
    ):
        with patch.object(module, "_run_ar", _FakeAr(seed, prune=prune)):
            report = build_report(strategy=strategy, scratch=scratch)
        assert report["removed"] == "retired.o"
        assert report["inputs_before"] == report["baseline_members"] == list(DEFAULT_NAMES)
        assert report["inputs_after"] == report["clean_members"] == ["core.o", "helper.o"]
        assert report["incremental_members"] == ["core.o", "helper.o", *stale]
        assert report["stale_members"] == stale and report["ok"] == (not stale)
    with patch.object(module, "_run_ar", _FakeAr(31, drop_from_clean=True)):
        code, output, errors = _capture_cli("--strict", "--json")
    assert code == 2 and not output and "clean.a" in errors and "missing=" in errors
    code, output, errors = _capture_cli("--ar", str(scratch / "missing-archiver"))
    assert code == 2 and not output and "missing-archiver" in errors


def _dst_cli(root: Path) -> None:
    code, output, errors = _capture_cli("--help")
    assert code == 0 and not errors
    assert all(flag in output for flag in ("--remove", "--strategy", "--ar", "--json", "--strict", "--out"))
    first, last = root / "first.o", root / "last.o"
    payload = _elf_fixture()
    first.write_bytes(payload)
    last.write_bytes(payload)
    argv = (str(first), str(last), "--remove", first.name, "--json")
    target = root / "nested" / "report.json"
    with patch.object(sys.modules[__name__], "_run_ar", _FakeAr(41)):
        code, output, errors = _capture_cli(*argv, "--strict", "--out", str(target))
        report = json.loads(output)
        assert code == 1 and not errors and report["stale_members"] == [first.name]
        assert target.read_text(encoding="utf-8") == output == canon(report) + "\n"
        assert _capture_cli(*argv) == (0, output, "")
        code, output, errors = _capture_cli(*argv, "--strategy", "recreate", "--strict")
        assert code == 0 and not errors and json.loads(output)["incremental_members"] == [last.name]
        code, output, errors = _capture_cli(str(first))
        assert code == 0 and not errors and "clean members: (none)\nstale members: first.o\n" in output
        for invalid in (("--remove", "absent.o"), (str(first), str(first)), (*argv, "--out", str(first))):
            code, output, errors = _capture_cli(*invalid)
            assert code == 2 and not output and "error:" in errors
    assert first.read_bytes() == last.read_bytes() == payload


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="rs-static-archive-dst-", dir=root) as raw:
        scratch = Path(raw)
        _dst_measure(scratch)
        _dst_cli(scratch)
        if ar := shutil.which("ar"):
            for strategy, stale in (("update", ["retired.o"]), ("recreate", [])):
                report = build_report(ar=ar, strategy=strategy, scratch=scratch)
                assert report["stale_members"] == stale and report["ok"] == (not stale)


if __name__ == "__main__":
    raise SystemExit(main())
