from __future__ import annotations

import argparse
import errno
import itertools
import json
import os
import random
import re
import stat
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from .rt_common import canon

SCHEMA = 1
CACHE_NAME = "CMakeCache.txt"
HOME_KEY = "CMAKE_HOME_DIRECTORY"
CACHE_DIR_KEY = "CMAKE_CACHEFILE_DIR"
WANTED_KEYS = (HOME_KEY, CACHE_DIR_KEY)
MAX_CACHE_BYTES = 8 << 20
MAX_CACHE_LINES = 200_000
MAX_TARGETS = 256
MAX_CACHES = 512
MAX_SCAN_DIRS = 20_000
MAX_DIR_ENTRIES = 100_000
MAX_DEPTH = 8
DEFAULT_DEPTH = 2
SKIP_DIRS = frozenset({".git", ".hg", ".svn", "CMakeFiles", "node_modules"})
SOURCE_STATUSES = ("match", "inside", "foreign", "absent", "unrecorded", "unreadable")
CACHE_DIR_STATUSES = ("match", "moved", "unrecorded", "unknown")
ENTRY = re.compile(r'(?:"([^"]*)"|([^:="]+))(?::([^=]*))?=(.*)')
DST_SEEDS = tuple(range(16))
DST_KINDS = (
    "direct", "alias", "inside", "foreign", "foreign_alias", "absent", "unrecorded",
    "moved", "relative", "conflict", "garbage", "badutf8", "fifo", "io_fault",
)
DST_EXPECTED = {
    "direct": "match", "alias": "match", "inside": "inside", "foreign": "foreign",
    "foreign_alias": "foreign", "absent": "absent", "unrecorded": "unrecorded", "moved": "match",
    "relative": "unreadable", "conflict": "unreadable", "garbage": "unreadable",
    "badutf8": "unreadable", "fifo": "unreadable", "io_fault": "unreadable",
}
Reader = Callable[[Path], bytes]


def read_bounded(path: Path) -> bytes:
    assert isinstance(path, Path)
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("cache is not a regular file")
        data = handle.read(MAX_CACHE_BYTES + 1)
    if len(data) > MAX_CACHE_BYTES:
        raise ValueError(f"cache exceeds {MAX_CACHE_BYTES} bytes")
    return data


def _unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] == "'":
        return value[1:-1]
    return value


def parse_cache(data: bytes) -> dict[str, str]:
    assert isinstance(data, bytes) and len(data) <= MAX_CACHE_BYTES
    lines = data.decode("utf-8").splitlines()
    if len(lines) > MAX_CACHE_LINES:
        raise ValueError(f"cache exceeds {MAX_CACHE_LINES} lines")
    entries: dict[str, str] = {}
    for number, line in enumerate(lines, 1):
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", "//")):
            continue
        match = ENTRY.fullmatch(stripped)
        if match is None:
            raise ValueError(f"line {number} is not a cache entry")
        key = match.group(1) if match.group(1) is not None else match.group(2)
        if key not in WANTED_KEYS:
            continue
        value = _unquote(match.group(4))
        if entries.setdefault(key, value) != value:
            raise ValueError(f"conflicting {key} entries")
    assert set(entries) <= set(WANTED_KEYS)
    return entries


def _locate(raw: str | None, anchor: Path) -> tuple[str, str | None]:
    assert anchor.is_absolute()
    if raw is None:
        return "unrecorded", None
    if not raw or not os.path.isabs(raw):
        raise ValueError(f"recorded directory is not absolute: {raw!r}")
    resolved = Path(os.path.realpath(raw))
    if resolved == anchor:
        return "match", str(resolved)
    if resolved.is_relative_to(anchor):
        return "inside", str(resolved)
    if not os.path.exists(resolved):
        return "absent", str(resolved)
    if os.path.samefile(resolved, anchor):
        return "match", str(resolved)
    return "foreign", str(resolved)


def inspect_cache(cache: Path, source_root: Path, exact: bool, reader: Reader) -> dict[str, Any]:
    assert cache.is_absolute() and source_root.is_absolute()
    row: dict[str, Any] = {
        "cache": str(cache), "status": "unreadable", "recorded": None, "resolved": None,
        "cache_dir": "unknown", "reason": "", "ok": False,
    }
    try:
        entries = parse_cache(reader(cache))
        status, resolved = _locate(entries.get(HOME_KEY), source_root)
        cache_dir, _ = _locate(entries.get(CACHE_DIR_KEY), cache.parent)
    except (OSError, ValueError) as exc:
        row["reason"] = " ".join(str(exc).splitlines())[:400] or type(exc).__name__
        return row
    cache_dir_status = "match" if cache_dir == "match" else "unrecorded" if cache_dir == "unrecorded" else "moved"
    source_ok = status == "match" or (status == "inside" and not exact)
    row.update(
        status=status, recorded=entries.get(HOME_KEY), resolved=resolved,
        cache_dir=cache_dir_status, ok=source_ok and cache_dir_status != "moved",
    )
    assert row["status"] in SOURCE_STATUSES and row["cache_dir"] in CACHE_DIR_STATUSES
    return row


def _scan_dir(top: Path, max_depth: int, found: list[Path]) -> None:
    assert 0 <= max_depth <= MAX_DEPTH
    queue: deque[tuple[Path, int]] = deque([(top, 0)])
    scanned = 0
    while queue:
        scanned += 1
        if scanned > MAX_SCAN_DIRS:
            raise ValueError(f"scan exceeds {MAX_SCAN_DIRS} directories; pass narrower paths")
        directory, depth = queue.popleft()
        with os.scandir(directory) as iterator:
            entries = list(itertools.islice(iterator, MAX_DIR_ENTRIES + 1))
        if len(entries) > MAX_DIR_ENTRIES:
            raise ValueError(f"{directory} has more than {MAX_DIR_ENTRIES} entries")
        for entry in sorted(entries, key=lambda item: item.name):
            if entry.name == CACHE_NAME and not entry.is_dir(follow_symlinks=False):
                found.append(Path(entry.path))
            elif depth < max_depth and entry.name not in SKIP_DIRS and entry.is_dir(follow_symlinks=False):
                queue.append((Path(entry.path), depth + 1))
        if len(found) > MAX_CACHES:
            raise ValueError(f"found more than {MAX_CACHES} caches; pass narrower paths")


def discover(targets: Sequence[Path], max_depth: int) -> tuple[Path, ...]:
    assert 0 < len(targets) <= MAX_TARGETS
    assert 0 <= max_depth <= MAX_DEPTH
    found: list[Path] = []
    for target in targets:
        if stat.S_ISDIR(os.stat(target).st_mode):
            _scan_dir(target, max_depth, found)
        else:
            found.append(target)
        if len(found) > MAX_CACHES:
            raise ValueError(f"found more than {MAX_CACHES} caches; pass narrower paths")
    caches = sorted({Path(os.path.realpath(path.parent)) / path.name for path in found})
    assert len(caches) <= len(found)
    return tuple(caches)


def build_report(
    source_root: Path,
    targets: Sequence[Path] = (),
    *,
    exact: bool = False,
    max_depth: int = DEFAULT_DEPTH,
    reader: Reader = read_bounded,
) -> dict[str, Any]:
    assert isinstance(source_root, Path)
    if len(targets) > MAX_TARGETS:
        raise ValueError(f"expected at most {MAX_TARGETS} paths")
    if not 0 <= max_depth <= MAX_DEPTH:
        raise ValueError(f"max depth must be between 0 and {MAX_DEPTH}")
    root = source_root.resolve(strict=True)
    if not root.is_dir():
        raise ValueError(f"source root is not a directory: {root}")
    caches = discover(tuple(targets) or (root,), max_depth)
    rows = [inspect_cache(cache, root, exact, reader) for cache in caches]
    statuses = {name: sum(row["status"] == name for row in rows) for name in SOURCE_STATUSES}
    findings = sum(not row["ok"] for row in rows)
    assert sum(statuses.values()) == len(rows) and 0 <= findings <= len(rows)
    return {
        "schema": SCHEMA, "source_root": str(root), "exact": exact, "max_depth": max_depth,
        "cache_count": len(rows), "finding_count": findings, "ok": findings == 0,
        "statuses": statuses, "caches": rows,
    }


def format_text(report: Mapping[str, Any]) -> str:
    lines = [
        f"source_root={report['source_root']} caches={report['cache_count']} "
        f"findings={report['finding_count']} ok={str(report['ok']).lower()}"
    ]
    for row in report["caches"]:
        mark = "ok" if row["ok"] else "FLAG"
        detail = f"reason={row['reason']}" if row["status"] == "unreadable" else (
            f"recorded={row['recorded']} resolved={row['resolved']}"
        )
        lines.append(f"{mark} {row['status']} {row['cache']} {detail} cache_dir={row['cache_dir']}")
    if not report["caches"]:
        lines.append(f"no {CACHE_NAME} found")
    return "\n".join(lines)


def _depth(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"must be an integer between 0 and {MAX_DEPTH}") from exc
    if not 0 <= value <= MAX_DEPTH:
        raise argparse.ArgumentTypeError(f"must be an integer between 0 and {MAX_DEPTH}")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.cmake_source_root",
        description="Flag CMake build caches whose recorded source directory is not the verifier source root.",
        epilog="Resolves symlinks on both sides before comparing CMAKE_HOME_DIRECTORY. Also flags a cache whose "
        "CMAKE_CACHEFILE_DIR names another build tree. Exit: 0 report written, 1 findings with --strict, 2 cannot inspect.",
    )
    parser.add_argument("paths", nargs="*", type=Path, help="build directories or cache files (default: scan the source root)")
    parser.add_argument("--source-root", type=Path, default=Path("."), help="verifier source root (default: .)")
    parser.add_argument("--max-depth", type=_depth, default=DEFAULT_DEPTH, help="directory scan depth (default: 2)")
    parser.add_argument("--exact", action="store_true", help="flag caches whose source is a subdirectory of the root")
    parser.add_argument("--strict", action="store_true", help="exit 1 when any cache is flagged")
    parser.add_argument("--json", action="store_true", help="print a canonical JSON report")
    parser.add_argument("--out", type=Path, help="write the report to this file")
    return parser


def _emit(args: argparse.Namespace, report: Mapping[str, Any]) -> None:
    rendered = canon(report) if args.json else format_text(report)
    if args.out is None:
        print(rendered)
        return
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(rendered + "\n", encoding="utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.source_root, tuple(args.paths), exact=args.exact, max_depth=args.max_depth)
        _emit(args, report)
    except (OSError, ValueError) as exc:
        parser.error(" ".join(str(exc).splitlines()))
    return int(args.strict and not report["ok"])


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _faulty_reader(faults: frozenset[Path]) -> Reader:
    def read(path: Path) -> bytes:
        if path in faults:
            raise OSError(errno.EIO, "injected read fault", str(path))
        return read_bounded(path)

    return read


def _cache_text(home: str | None, cache_dir: str | None, rng: random.Random, extra: Sequence[str] = ()) -> bytes:
    lines = ["# This is the CMakeCache file.", "# For build in directory: elsewhere", ""]
    if rng.random() < 0.5:
        lines.extend(("//Path to a program.", "CMAKE_AR:FILEPATH=/usr/bin/ar", "  "))
    if cache_dir is not None:
        lines.append(f"{CACHE_DIR_KEY}:INTERNAL={cache_dir}")
    if home is not None:
        key = f'"{HOME_KEY}"' if rng.random() < 0.3 else HOME_KEY
        value = f"'{home}'" if rng.random() < 0.3 else home
        kind = ":INTERNAL" if rng.random() < 0.8 else ""
        lines.extend(("//Source directory with the top level CMakeLists.txt file", f"{key}{kind}={value}"))
    lines.extend(extra)
    newline = "\r\n" if rng.random() < 0.3 else "\n"
    return (newline.join(lines) + newline).encode("utf-8")


def _dst_world(world: Path) -> Path:
    checkout, other = world / "checkout", world / "other"
    for directory in (checkout / ".git" / "x", checkout / "deep" / "a" / "b", checkout / "b99" / "CMakeFiles", other / "build"):
        directory.mkdir(parents=True)
    for tree in (checkout, other):
        (tree / "CMakeLists.txt").write_text("project(dst)\n", encoding="utf-8")
    (world / "alias").symlink_to(checkout, target_is_directory=True)
    (world / "other-link").symlink_to(other, target_is_directory=True)
    (checkout / "linked").symlink_to(other, target_is_directory=True)
    decoy = _cache_text(str(other), None, random.Random(0))
    for directory in (checkout / ".git" / "x", checkout / "deep" / "a" / "b", checkout / "b99" / "CMakeFiles", other / "build"):
        (directory / CACHE_NAME).write_bytes(decoy)
    return checkout


def _dst_write_case(kind: str, world: Path, build: Path, rng: random.Random) -> tuple[str, str]:
    checkout, other = world / "checkout", world / "other"
    build.mkdir()
    cache = build / CACHE_NAME
    if kind == "fifo":
        os.mkfifo(cache)
        return "unreadable", "unknown"
    if kind == "badutf8":
        cache.write_bytes(f"{HOME_KEY}:INTERNAL={checkout}".encode() + b"\xff\n")
        return "unreadable", "unknown"
    homes = {
        "alias": str(world / "alias"), "inside": str(checkout / "sub"), "foreign": str(other),
        "foreign_alias": str(world / "other-link"), "absent": str(world / "gone"), "relative": "checkout",
    }
    home = None if kind == "unrecorded" else homes.get(kind, str(checkout))
    extra = {"conflict": (f"{HOME_KEY}:INTERNAL={other}",), "garbage": ("no separator here",)}.get(kind, ())
    recorded_dir = str(other / "build") if kind == "moved" else None if rng.random() < 0.25 else str(build)
    cache.write_bytes(_cache_text(home, recorded_dir, rng, extra))
    status = DST_EXPECTED[kind]
    if status == "unreadable":
        return status, "unknown"
    return status, "moved" if kind == "moved" else "unrecorded" if recorded_dir is None else "match"


def _dst_check(report: Mapping[str, Any], exact: bool, expected: Sequence[tuple[str, str]]) -> None:
    rows = report["caches"]
    assert len(rows) == len(expected) == report["cache_count"], (len(rows), expected)
    assert report["exact"] is exact
    for row, (status, cache_dir) in zip(rows, expected, strict=True):
        assert row["status"] == status and row["cache_dir"] == cache_dir, (row, status, cache_dir)
        source_ok = status == "match" or (status == "inside" and not exact)
        assert row["ok"] is (source_ok and cache_dir != "moved"), row
        assert (row["reason"] != "") is (status == "unreadable"), row
        assert (row["resolved"] is None) is (status in ("unrecorded", "unreadable")), row
    assert report["finding_count"] == sum(not row["ok"] for row in rows)
    assert report["ok"] is (report["finding_count"] == 0)
    assert sum(report["statuses"].values()) == len(rows)


def _dst_seed(root: Path, seed: int) -> None:
    rng = random.Random(seed)
    world = root / f"seed-{seed:03d}"
    checkout = _dst_world(world)
    kinds = rng.sample(DST_KINDS, rng.randint(3, len(DST_KINDS)))
    expected: list[tuple[str, str]] = []
    faults: set[Path] = set()
    for index, kind in enumerate(kinds):
        build = checkout / f"b{index:02d}"
        expected.append(_dst_write_case(kind, world, build, rng))
        if kind == "io_fault":
            faults.add(build / CACHE_NAME)
    reader = _faulty_reader(frozenset(faults))
    report = build_report(world / "alias", reader=reader)
    assert canon(report) == canon(build_report(checkout, (checkout,), reader=reader))
    assert report["source_root"] == str(checkout)
    _dst_check(report, False, expected)
    _dst_check(build_report(checkout, exact=True, reader=reader), True, expected)
    deeper = build_report(checkout, max_depth=3, reader=reader)
    assert deeper["cache_count"] == len(expected) + 1 and deeper["statuses"]["foreign"] >= 1
    assert build_report(checkout, max_depth=0, reader=reader)["cache_count"] == 0


def _dst_parse(root: Path) -> None:
    rng = random.Random(7)
    entries = parse_cache(_cache_text("/src", "/build", rng, ("WEIRD:STRING=a:b=c", '"X":UNINITIALIZED=')))
    assert entries == {HOME_KEY: "/src", CACHE_DIR_KEY: "/build"}
    assert parse_cache(f"{HOME_KEY}=/a\n{HOME_KEY}:PATH='/a'\n".encode()) == {HOME_KEY: "/a"}
    assert parse_cache(b"") == {} and parse_cache(b"# only\n// help\n") == {}
    for data in (b"oops\n", f"{HOME_KEY}=/a\n{HOME_KEY}=/b\n".encode(), b"\xfe\xff"):
        try:
            parse_cache(data)
        except ValueError:
            continue
        raise AssertionError(data)
    sparse = root / "sparse" / CACHE_NAME
    sparse.parent.mkdir(parents=True)
    with sparse.open("wb") as handle:
        handle.truncate(MAX_CACHE_BYTES + 1)
    row = inspect_cache(sparse, root, False, read_bounded)
    assert row["status"] == "unreadable" and "exceeds" in row["reason"], row
    (sparse.parent / "loop").symlink_to(sparse.parent / "loop")
    sparse.write_bytes(f"{HOME_KEY}:INTERNAL={sparse.parent / 'loop'}\n".encode())
    looped = inspect_cache(sparse, root, False, read_bounded)
    assert looped["status"] == "inside" and looped["cache_dir"] == "unrecorded", looped
    try:
        build_report(root / "missing")
    except FileNotFoundError:
        return
    raise AssertionError("missing source root was accepted")


def _dst_cli(root: Path) -> None:
    world = root / "cli"
    checkout = _dst_world(world)
    rng = random.Random(3)
    expected = [_dst_write_case(kind, world, checkout / f"b{i:02d}", rng) for i, kind in enumerate(("direct", "inside"))]
    assert [status for status, _ in expected] == ["match", "inside"]
    base = ("--source-root", str(world / "alias"))
    code, output, errors = _capture(lambda: main((*base, "--strict")))
    assert code == 0 and errors == "" and output.startswith(f"source_root={checkout} caches=2 findings=0 ok=true")
    code, output, errors = _capture(lambda: main((*base, "--strict", "--exact", "--json")))
    assert code == 1 and errors == "" and output == canon(json.loads(output)) + "\n"
    assert json.loads(output)["finding_count"] == 1
    target = root / "nested" / "report.json"
    single = str(checkout / "b00" / CACHE_NAME)
    code, output, errors = _capture(lambda: main((*base, single, "--json", "--out", str(target))))
    assert code == 0 and output == "" and errors == ""
    written = json.loads(target.read_text(encoding="utf-8"))
    assert written["cache_count"] == 1 and written["caches"][0]["status"] == "match"
    foreign = ("--source-root", str(world / "other"), str(checkout))
    code, output, errors = _capture(lambda: main((*foreign, "--strict")))
    assert code == 1 and "FLAG foreign" in output and errors == ""
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and "--source-root" in output and errors == ""
    for argv in (("--max-depth", "9"), ("--max-depth", "x"), ("--source-root", str(root / "none")), (*base, str(root / "none"))):
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, (argv, errors)


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    base = root.resolve(strict=True)
    for seed in DST_SEEDS:
        _dst_seed(base, seed)
    _dst_parse(base)
    _dst_cli(base)
    args = build_parser().parse_args(())
    assert args.paths == [] and args.source_root == Path(".") and args.out is None
    assert args.max_depth == DEFAULT_DEPTH and not args.exact and not args.strict and not args.json


if __name__ == "__main__":
    raise SystemExit(main())
