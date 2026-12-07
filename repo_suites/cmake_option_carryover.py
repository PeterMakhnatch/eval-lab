from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import random
import re
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from unittest.mock import patch

from .cmake_source_root import CACHE_NAME, ENTRY, HOME_KEY, MAX_CACHE_LINES, read_bounded
from .rt_common import canon

NAME_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_.+-]*")
MAX_OPTIONS = 128
MAX_NAME_LENGTH = 256
COMPAT_KEYS = (
    HOME_KEY, "CMAKE_GENERATOR", "CMAKE_EXTRA_GENERATOR",
    "CMAKE_GENERATOR_PLATFORM", "CMAKE_GENERATOR_TOOLSET",
)
OFF_CONSTANTS = frozenset({"", "0", "N", "NO", "OFF", "FALSE", "IGNORE"})
FINDING_STATUSES = frozenset({"override", "retained"})

CacheEntries = dict[str, tuple[str, str]]


def _option_names(options: Sequence[str]) -> tuple[str, ...]:
    if isinstance(options, (str, bytes)) or not 0 < len(options) <= MAX_OPTIONS:
        raise ValueError(f"expected 1 to {MAX_OPTIONS} option names")
    for name in options:
        if not isinstance(name, str) or not 0 < len(name) <= MAX_NAME_LENGTH:
            raise ValueError(f"option name must be a string of 1 to {MAX_NAME_LENGTH} characters")
        if NAME_PATTERN.fullmatch(name) is None:
            raise ValueError(f"invalid option name: {name!r}")
    names = tuple(sorted(options))
    if len(set(names)) != len(names):
        raise ValueError("duplicate option names")
    assert names and len(names) <= MAX_OPTIONS
    return names


def _cache_value(raw: str) -> str:
    value = raw.rstrip(" \t") or raw
    if len(value) >= 2 and value[0] == value[-1] == "'":
        return value[1:-1]
    return value


def _parse_wanted(data: bytes, wanted: frozenset[str]) -> CacheEntries:
    lines = data.decode("utf-8").split("\n", MAX_CACHE_LINES)
    if lines[-1] == "":
        lines.pop()
    if len(lines) > MAX_CACHE_LINES:
        raise ValueError(f"cache exceeds {MAX_CACHE_LINES} lines")
    entries: CacheEntries = {}
    seen = 0
    for number, line in enumerate(lines, 1):
        text = line.removesuffix("\r").lstrip()
        if not text or text.startswith(("#", "//")):
            continue
        match = ENTRY.fullmatch(text)
        if match is None:
            raise ValueError(f"line {number} is not a cache entry")
        seen += 1
        key = match.group(1) if match.group(1) is not None else match.group(2)
        if key not in wanted:
            continue
        found = (match.group(3) or "", _cache_value(match.group(4)))
        if entries.setdefault(key, found) != found:
            raise ValueError(f"conflicting {key} entries")
    if seen == 0:
        raise ValueError("no cache entries")
    return entries


def _load(cache: Path, wanted: frozenset[str], label: str) -> CacheEntries:
    try:
        return _parse_wanted(read_bounded(cache), wanted)
    except (OSError, ValueError) as exc:
        raise ValueError(f"{label} cache {cache}: {exc}") from exc


def _check_compatible(fresh: CacheEntries, reused: CacheEntries) -> None:
    for key in COMPAT_KEYS:
        if key not in fresh or key not in reused:
            continue
        left, right = fresh[key][1], reused[key][1]
        if key == HOME_KEY:
            left, right = os.path.realpath(left), os.path.realpath(right)
        if left != right:
            raise ValueError(f"caches disagree on {key}")


def _is_off(value: str) -> bool:
    return (len(value) <= 6 and value.upper() in OFF_CONSTANTS) or value == "NOTFOUND" or value.endswith("-NOTFOUND")


def _status(fresh: tuple[str, str] | None, reused: tuple[str, str] | None) -> str:
    if fresh is None:
        return "absent" if reused is None else "retained"
    if reused is None:
        return "removed"
    if fresh[1] == reused[1]:
        return "default"
    if fresh[0] == "BOOL" and _is_off(fresh[1]) == _is_off(reused[1]):
        return "default"
    return "override"


def build_report(fresh: Path, reused: Path, options: Sequence[str]) -> dict[str, Any]:
    names = _option_names(options)
    fresh_cache, reused_cache = fresh / CACHE_NAME, reused / CACHE_NAME
    try:
        same = os.path.samefile(fresh_cache, reused_cache)
    except OSError as exc:
        raise ValueError(f"cannot compare cache files: {exc}") from exc
    if same:
        raise ValueError("fresh and reused caches are the same file")
    wanted = frozenset(names) | frozenset(COMPAT_KEYS)
    fresh_entries = _load(fresh_cache, wanted, "fresh")
    reused_entries = _load(reused_cache, wanted, "reused")
    _check_compatible(fresh_entries, reused_entries)
    rows = []
    for name in names:
        left, right = fresh_entries.get(name), reused_entries.get(name)
        rows.append({
            "name": name,
            "fresh": None if left is None else left[1],
            "reused": None if right is None else right[1],
            "status": _status(left, right),
        })
    findings = sum(row["status"] in FINDING_STATUSES for row in rows)
    return {"schema": 1, "ok": findings == 0, "finding_count": findings, "options": rows}


CONFIGURE_SECONDS = 60
MAX_DEFINITION_CHARS = 32_768
CACHE_TYPES = frozenset(("BOOL", "FILEPATH", "PATH", "STRING", "INTERNAL"))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.cmake_option_carryover",
        description="Check whether omitting a CMake -D option leaves a cached override.",
        epilog=("Example: --source . -D FEATURE:BOOL=ON --strict. To inspect existing trees, "
                "configure both from the same project with the same settings. Omit the named "
                "options in both final configures; only the reused tree should have seen them "
                "earlier. Example: --fresh build-clean --reused build-old --option FEATURE."),
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--fresh", type=Path, help="inspect this fresh build tree as the project default")
    mode.add_argument("--source", type=Path, help="run CMake on this trusted project in temporary build trees")
    parser.add_argument("--reused", type=Path, help="with --fresh: tree reconfigured without the option")
    parser.add_argument("--option", action="append", metavar="NAME", help="with --fresh: removed option (repeatable)")
    parser.add_argument("-D", "--define", action="append", metavar="NAME[:TYPE]=VALUE",
                        help="with --source: set on the first configure only (repeatable)")
    parser.add_argument("--strict", action="store_true", help="exit 1 for an override or reused-only entry")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON instead of text")
    parser.add_argument("--out", type=Path, help="write the report here instead of stdout")
    return parser


def _definition_names(definitions: Sequence[str]) -> tuple[str, ...]:
    if not 1 <= len(definitions) <= MAX_OPTIONS:
        raise ValueError(f"expected 1 to {MAX_OPTIONS} definitions with --source")
    names = []
    for definition in definitions:
        if len(definition) > MAX_DEFINITION_CHARS or any(c in definition for c in "\r\n\x00"):
            raise ValueError("CMake definition is too long or contains a line break or NUL")
        key, equals, _ = definition.partition("=")
        name, colon, kind = key.partition(":")
        if not equals or (colon and kind not in CACHE_TYPES):
            raise ValueError("expected a CMake definition NAME[:TYPE]=VALUE")
        names.append(name)
    return _option_names(names)


def _configure(source: Path, build: Path, definitions: Sequence[str]) -> None:
    assert source.is_absolute() and build.is_absolute() and len(definitions) <= MAX_OPTIONS
    command = ["cmake", "-S", str(source), "-B", str(build), *(f"-D{item}" for item in definitions)]
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                timeout=CONFIGURE_SECONDS, check=False)
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"CMake configure ({build.name}) exceeded {CONFIGURE_SECONDS} s") from exc
    if result.returncode:
        raise ValueError(f"CMake configure ({build.name}) exited {result.returncode}")


def _protect_inputs(output: Path | None, *inputs: Path) -> None:
    assert 0 < len(inputs) <= 2
    if output is not None and output.exists() and any(output.samefile(path) for path in inputs):
        raise ValueError("--out must not overwrite an input file")


def _report(args: argparse.Namespace) -> dict[str, Any]:
    if args.source is None:
        if args.reused is None or not args.option or args.define:
            raise ValueError("--fresh requires --reused and --option, without --define")
        _protect_inputs(args.out, args.fresh / CACHE_NAME, args.reused / CACHE_NAME)
        return build_report(args.fresh, args.reused, args.option)
    if args.reused is not None or args.option:
        raise ValueError("--reused and --option require --fresh")
    definitions = args.define or ()
    names = _definition_names(definitions)
    source = args.source.resolve(strict=True)
    if not (source / "CMakeLists.txt").is_file():
        raise ValueError(f"no CMakeLists.txt in {source}")
    _protect_inputs(args.out, source / "CMakeLists.txt")
    with tempfile.TemporaryDirectory(prefix="cmake-carryover-") as temp:
        fresh, reused = Path(temp) / "fresh", Path(temp) / "reused"
        _configure(source, reused, definitions)
        _configure(source, reused, ())
        _configure(source, fresh, ())
        return build_report(fresh, reused, names)


def format_text(report: Mapping[str, Any]) -> str:
    rows = report["options"]
    assert 0 < len(rows) <= MAX_OPTIONS
    lines = [f"options={len(rows)} findings={report['finding_count']}"]
    for row in rows:
        lines.append(f"{row['status']} {row['name']} fresh={canon(row['fresh'])} reused={canon(row['reused'])}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = _report(args)
        text = canon(report) if args.json else format_text(report)
        if args.out is None:
            print(text)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _dst_cli(*args: str) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        try:
            code = main(list(args))
        except SystemExit as exc:
            code = exc.code
    assert isinstance(code, int)
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_offline(root: Path, seed: int) -> None:
    rng = random.Random(seed)
    yes = ("1", "on", "YES", "true", "Y")[seed % 5]
    no = ("0", "off", "NO", "false", "N", "IGNORE", "NOTFOUND", "missing-NOTFOUND")[seed % 8]
    value = f"key={rng.randrange(65536)}"
    rows = [
        ("ABSENT", "STRING", None, None, "absent"),
        ("BOOL_CHANGED", "BOOL", no, yes, "override"),
        ("BOOL_FALSE", "BOOL", "OFF", no, "default"),
        ("BOOL_TRUE", "BOOL", "ON", yes, "default"),
        ("REMOVED", "STRING", value, None, "removed"),
        ("RETAINED", "STRING", None, value, "retained"),
        ("STRING_CHANGED", "STRING", "key=default", value, "override"),
        ("STRING_SAME", "STRING", value, value, "default"),
    ]
    fresh, reused = root / "fresh", root / "reused"
    for tree, column, unrelated in ((fresh, 2, "a"), (reused, 3, "b")):
        tree.mkdir(parents=True)
        lines = [f"{row[0]}:{row[1]}={row[column]}" for row in rows if row[column] is not None]
        lines.append(f"UNRELATED:STRING={unrelated}")
        (tree / "CMakeCache.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    base = ("--fresh", str(fresh), "--reused", str(reused))
    options = tuple(arg for row in reversed(rows) for arg in ("--option", row[0]))
    expected: dict[str, Any] = {
        "schema": 1,
        "ok": False,
        "finding_count": 3,
        "options": [{"name": name, "fresh": a, "reused": b, "status": status} for name, _, a, b, status in rows],
    }
    code, stdout, _ = _dst_cli(*base, *options, "--json")
    assert code == 0 and stdout == canon(expected) + "\n", seed
    code, strict, _ = _dst_cli(*base, *options, "--json", "--strict")
    assert code == 1 and strict == stdout, seed
    clean = ("--option", "BOOL_TRUE", "--option", "BOOL_FALSE", "--option", "STRING_SAME")
    code, stdout, _ = _dst_cli(*base, *clean, "--json", "--strict")
    report = json.loads(stdout)
    assert code == 0 and report["ok"] and report["finding_count"] == 0, seed
    assert report["options"] == [row for row in expected["options"] if row["name"] in clean], seed
    code, stdout, _ = _dst_cli(*base, *options)
    assert code == 0 and "RETAINED" in stdout, seed
    out = root / "nested" / "report.json"
    code, stdout, _ = _dst_cli(*base, *options, "--json", "--out", str(out), "--strict")
    assert code == 1 and not stdout and json.loads(out.read_text(encoding="utf-8")) == expected, seed
    assert _dst_cli(*base, "--json")[0] == 2, seed


def _dst_live(root: Path, fault_seed: int | None) -> None:
    source = root / "source"
    source.mkdir(parents=True)
    (source / "CMakeLists.txt").write_text('cmake_minimum_required(VERSION 3.15)\nproject(dst NONE)\noption(OVERRIDE "" OFF)\n', encoding="utf-8")
    definitions = ("OVERRIDE=ON", "RETAINED=key=value")
    explicit = "OVERRIDE:BOOL=ON\nRETAINED:UNINITIALIZED=key=value\n"
    default = "OVERRIDE:BOOL=OFF\n"
    calls: list[Path] = []

    def configure(src: Path, build: Path, requested: Sequence[str]) -> None:
        index = len(calls)
        assert index < 3 and src.resolve() == source.resolve()
        build = build.resolve()
        assert build != source.resolve()
        cache = build / "CMakeCache.txt"
        if index == 0:
            assert set(requested) == set(definitions) and len(requested) == len(definitions)
            assert not cache.exists()
            content = explicit
        elif index == 1:
            assert build == calls[0] and not requested
            assert cache.read_text(encoding="utf-8") == explicit
            content = explicit
        else:
            assert build != calls[0] and not requested and not cache.exists()
            content = default
        calls.append(build)
        build.mkdir(parents=True, exist_ok=True)
        cache.write_text(content, encoding="utf-8")
        if fault_seed is not None and index == fault_seed // 2:
            error = OSError if fault_seed % 2 else ValueError
            raise error(f"injected configure fault seed {fault_seed}")

    args = ("--source", str(source), "--define", definitions[0], "--define", definitions[1], "--json")
    with patch.object(sys.modules[__name__], "_configure", side_effect=configure):
        code, stdout, stderr = _dst_cli(*args)
    if fault_seed is not None:
        assert len(calls) == fault_seed // 2 + 1, fault_seed
        assert code == 2 and not stdout and stderr, fault_seed
        return
    assert len(calls) == 3 and code == 0
    assert json.loads(stdout) == {
        "schema": 1,
        "ok": False,
        "finding_count": 2,
        "options": [
            {"name": "OVERRIDE", "fresh": "OFF", "reused": "ON", "status": "override"},
            {"name": "RETAINED", "fresh": None, "reused": "key=value", "status": "retained"},
        ],
    }


def _dst_cache_evidence(root: Path) -> None:
    fresh, reused = root / "clean", root / "old"
    fresh.mkdir()
    reused.mkdir()
    cache = reused / CACHE_NAME
    base = ("--fresh", str(fresh), "--reused", str(reused), "--option", "MODE")
    (fresh / CACHE_NAME).write_bytes(b"CMAKE_GENERATOR:INTERNAL=Ninja\nMODE:STRING='a=b '\n")
    for bad in (b"", b"// incomplete\n", b"bad line", b"MODE:STRING=\xff",
                b"MODE:STRING=a\nMODE:STRING=b", b"CMAKE_GENERATOR:INTERNAL=Xcode"):
        cache.write_bytes(bad)
        code, stdout, stderr = _dst_cli(*base, "--json")
        assert code == 2 and not stdout and stderr
    cache.write_bytes(b'"MODE":STRING=a=b\r\n')
    code, stdout, _ = _dst_cli(*base, "--json", "--strict")
    assert code == 1 and json.loads(stdout)["options"] == [
        {"name": "MODE", "fresh": "a=b ", "reused": "a=b", "status": "override"},
    ]
    assert _dst_cli(*base, "--out", str(cache))[0] == 2
    assert cache.read_bytes() == b'"MODE":STRING=a=b\r\n'
    assert _dst_cli("--fresh", str(fresh), "--reused", str(fresh), "--option", "MODE")[0] == 2


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="cmake-carryover-dst-", dir=root) as raw:
        work = Path(raw)
        _dst_cache_evidence(work)
        for seed in range(8):
            _dst_offline(work / f"offline-{seed}", seed)
        _dst_live(work / "live", None)
        for seed in range(6):
            _dst_live(work / f"fault-{seed}", seed)
        code, stdout, _ = _dst_cli("--help")
        assert code == 0 and stdout
        assert _dst_cli()[0] == 2


if __name__ == "__main__":
    raise SystemExit(main())
