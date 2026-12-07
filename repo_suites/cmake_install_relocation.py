from __future__ import annotations

import argparse
import errno
import hashlib
import itertools
import json
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import Any

from .rt_common import canon

SCHEMA = 1
NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.+-]{0,63}")
TARGET = re.compile(r"[A-Za-z_][A-Za-z0-9_.+-]{0,63}(?:::[A-Za-z_][A-Za-z0-9_.+-]{0,63})?")
CANDIDATE = re.compile(r"(?<![\w}.\-])/[^\s\"';$<>()]+")
UNSAFE_PATH_CHARS = frozenset(';"$\\\n\r')
EXPORT_SUFFIXES = (".cmake", ".pc")
LANGUAGES = {"CXX": "main.cpp", "C": "main.c"}
SCRUB_PREFIXES = ("CMAKE_", "PKG_CONFIG_")
SCRUB_KEYS = frozenset({"CPATH", "C_INCLUDE_PATH", "CPLUS_INCLUDE_PATH", "LIBRARY_PATH"})
PACKAGE_STATUSES = ("relocated", "escaped", "unrecorded", "skipped")
HIDDEN_MARK = ".relocation-hidden-"
DEFAULT_MAIN = "int main(void) { return 0; }\n"
MAX_TREES, MAX_FILES, MAX_DIRS, MAX_COPY_BYTES = 32, 50_000, 20_000, 2 << 30
MAX_SCAN_BYTES, MAX_SOURCE_BYTES, MAX_CACHE_BYTES = 4 << 20, 1 << 20, 8 << 20
MAX_LEAKS, MAX_CANDIDATES, MAX_TAIL = 200, 64, 2_000
MAX_TIMEOUT, DEFAULT_TIMEOUT, TIMEOUT_CODE = 3_600.0, 600.0, 124
DST_SEEDS = tuple(range(8))
DST_KINDS = ("clean", "leak_include", "leak_location", "leak_symlink", "missing_target", "escape",
             "timeout", "fail_run", "crash", "hide_fault", "restore_fault")
DST_LEAKS = {"leak_include": "source", "leak_location": "build", "leak_symlink": "prefix"}
Runner = Callable[[tuple[str, ...], Path, Mapping[str, str], float, Path], int]
Mover = Callable[[Path, Path], None]


@dataclass(frozen=True)
class Options:
    prefix: Path
    package: str
    target: str
    builds: tuple[Path, ...] = ()
    sources: tuple[Path, ...] = ()
    work: Path | None = None
    cmake: str = "cmake"
    language: str = "CXX"
    run: bool = False
    static_only: bool = False
    timeout: float = DEFAULT_TIMEOUT
    consumer_source: Path | None = None


def run_command(argv: tuple[str, ...], cwd: Path, env: Mapping[str, str], timeout: float, log: Path) -> int:
    assert argv and cwd.is_dir() and 0 < timeout <= MAX_TIMEOUT
    with log.open("wb") as handle, subprocess.Popen(argv, cwd=cwd, env=dict(env), stdin=subprocess.DEVNULL, stdout=handle,
                                                    stderr=subprocess.STDOUT, start_new_session=True) as proc:
        try:
            return proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
            handle.write(b"\ntimed out\n")
            return TIMEOUT_CODE


def walk_tree(root: Path) -> list[Path]:
    assert root.is_absolute()
    queue: deque[Path] = deque([root])
    entries: list[Path] = []
    total = 0
    for _ in range(MAX_DIRS):
        if not queue:
            return entries
        with os.scandir(queue.popleft()) as iterator:
            items = sorted(itertools.islice(iterator, MAX_FILES + 1), key=lambda item: item.name)
        for item in items:
            if item.is_dir(follow_symlinks=False):
                queue.append(Path(item.path))
            elif item.is_symlink() or item.is_file(follow_symlinks=False):
                entries.append(Path(item.path))
                total += item.stat(follow_symlinks=False).st_size
            else:
                raise ValueError(f"special file in install tree: {item.path}")
        if len(entries) > MAX_FILES or total > MAX_COPY_BYTES:
            raise ValueError(f"{root} exceeds {MAX_FILES} files or {MAX_COPY_BYTES} bytes")
    raise ValueError(f"{root} has more than {MAX_DIRS} directories")


def scan_leaks(relocated: Path, trees: Sequence[tuple[str, Path]]) -> list[dict[str, Any]]:
    assert all(tree.is_absolute() for _, tree in trees)
    ordered = sorted(trees, key=lambda item: -len(item[1].parts))
    leaks: list[dict[str, Any]] = []
    for path in walk_tree(relocated):
        if path.is_symlink():
            lines = [(0, os.readlink(path))]
        elif path.name.endswith(EXPORT_SUFFIXES):
            with path.open("rb") as handle:
                lines = list(enumerate(handle.read(MAX_SCAN_BYTES).decode("utf-8", "replace").splitlines(), 1))
        else:
            continue
        for number, line in lines:
            for match in itertools.islice(CANDIDATE.finditer(line), MAX_CANDIDATES):
                real = Path(os.path.realpath(match.group(0)))
                kind = next((name for name, tree in ordered if real.is_relative_to(tree)), None)
                if kind is not None:
                    leaks.append({"file": path.relative_to(relocated).as_posix(), "line": number, "kind": kind})
                    break
            if len(leaks) >= MAX_LEAKS:
                return leaks
    return leaks


def plan_hides(trees: Sequence[Path], work: Path) -> tuple[Path, ...]:
    assert 0 < len(trees) <= MAX_TREES and work.is_absolute()
    roots: list[Path] = []
    for tree in sorted(set(trees), key=lambda path: (len(path.parts), str(path))):
        if len(tree.parts) < 2:
            raise ValueError("refusing to hide the filesystem root")
        if work.is_relative_to(tree) or tree.is_relative_to(work):
            raise ValueError(f"work directory {work} overlaps tree {tree}")
        if not any(tree.is_relative_to(root) for root in roots):
            roots.append(tree)
    assert roots
    return tuple(roots)


def hide(roots: Sequence[Path], token: str, mover: Mover, moves: list[tuple[Path, Path]]) -> None:
    assert roots and token and not moves
    for root in roots:
        hidden = root.with_name(f"{root.name}{HIDDEN_MARK}{token}")
        if os.path.lexists(hidden):
            raise FileExistsError(errno.EEXIST, "hidden path exists", str(hidden))
        mover(root, hidden)
        moves.append((root, hidden))
    assert len(moves) == len(roots)


def restore(moves: Sequence[tuple[Path, Path]], mover: Mover) -> list[str]:
    errors: list[str] = []
    for original, hidden in reversed(moves):
        try:
            if os.path.lexists(original):
                raise FileExistsError(errno.EEXIST, "original path reappeared", str(original))
            mover(hidden, original)
        except OSError as exc:
            errors.append(f"{hidden} -> {original}: {exc.strerror or exc}")
    return errors


def write_consumer(src: Path, options: Options, source_text: str) -> None:
    src.mkdir(parents=True)
    main_name = LANGUAGES[options.language]
    (src / main_name).write_text(source_text, encoding="utf-8")
    body = (f"cmake_minimum_required(VERSION 3.16)\nproject(relocation_consumer LANGUAGES {options.language})\n"
            f"find_package({options.package} CONFIG REQUIRED)\nif(NOT TARGET {options.target})\n"
            f'  message(FATAL_ERROR "{options.package} did not define {options.target}")\nendif()\n'
            f"add_executable(consumer {main_name})\ntarget_link_libraries(consumer PRIVATE {options.target})\n")
    (src / "CMakeLists.txt").write_text(body, encoding="utf-8")


def run_steps(commands: Sequence[tuple[str, tuple[str, ...]]], work: Path, env: Mapping[str, str], timeout: float, runner: Runner) -> list[dict[str, Any]]:
    (work / "logs").mkdir(exist_ok=True)
    steps: list[dict[str, Any]] = []
    for name, argv in commands:
        log = work / "logs" / f"{name}.log"
        code = runner(argv, work, env, timeout, log)
        assert type(code) is int
        with log.open("rb") as handle:
            handle.seek(max(0, os.fstat(handle.fileno()).st_size - MAX_TAIL))
            tail = "" if code == 0 else handle.read(MAX_TAIL).decode("utf-8", "replace")
        steps.append({"name": name, "returncode": code, "ok": code == 0, "tail": tail})
        if code != 0:
            break
    return steps


def package_dir(build: Path, package: str, relocated: Path) -> tuple[str, str | None]:
    cache = build / "CMakeCache.txt"
    if not cache.is_file():
        return "unrecorded", None
    with cache.open("rb") as handle:
        text = handle.read(MAX_CACHE_BYTES).decode("utf-8", "replace")
    for line in text.splitlines():
        if line.startswith(f"{package}_DIR:") and "=" in line:
            value = line.split("=", 1)[1]
            if not value or value.endswith("-NOTFOUND"):
                return "unrecorded", value or None
            real = Path(os.path.realpath(value))
            return ("relocated" if real.is_relative_to(relocated) else "escaped"), str(real)
    return "unrecorded", None


def _validate(options: Options) -> tuple[Path, tuple[Path, ...], tuple[Path, ...]]:
    if NAME.fullmatch(options.package) is None or TARGET.fullmatch(options.target) is None:
        raise ValueError(f"invalid package or target name: {options.package!r} {options.target!r}")
    if options.language not in LANGUAGES or not 0 < options.timeout <= MAX_TIMEOUT:
        raise ValueError(f"invalid language or timeout (0, {MAX_TIMEOUT:g}]: {options.language} {options.timeout}")
    if len(options.builds) + len(options.sources) >= MAX_TREES:
        raise ValueError(f"expected fewer than {MAX_TREES} build and source trees")
    if not options.static_only and shutil.which(options.cmake) is None:
        raise ValueError(f"cmake executable not found: {options.cmake}")
    resolved = [path.resolve(strict=True) for path in (options.prefix, *options.builds, *options.sources)]
    for path in resolved:
        if not path.is_dir() or UNSAFE_PATH_CHARS & set(str(path)):
            raise ValueError(f"not a usable directory: {path}")
    count = len(options.builds)
    return resolved[0], tuple(resolved[1 : 1 + count]), tuple(resolved[1 + count :])


def _consumer(options: Options, prefix: Path, relocated: Path, work: Path, runner: Runner, mover: Mover,
              roots: Sequence[Path], base_env: Mapping[str, str]) -> tuple[list[dict[str, Any]], list[str]]:
    source_text = DEFAULT_MAIN
    if options.consumer_source is not None:
        with options.consumer_source.open("rb") as handle:
            source_text = handle.read(MAX_SOURCE_BYTES).decode("utf-8")
    src, build = work / "consumer", work / "consumer-build"
    write_consumer(src, options, source_text)
    (work / "home").mkdir()
    scrub = SCRUB_KEYS | {f"{options.package}_DIR", f"{options.package}_ROOT", f"{options.package.upper()}_ROOT"}
    env = {key: value for key, value in base_env.items() if not key.startswith(SCRUB_PREFIXES) and key not in scrub}
    env["HOME"] = str(work / "home")
    configure = (options.cmake, "-S", str(src), "-B", str(build), f"-DCMAKE_PREFIX_PATH={relocated}",
                 "-DCMAKE_FIND_USE_PACKAGE_REGISTRY=OFF", "-DCMAKE_FIND_USE_SYSTEM_PACKAGE_REGISTRY=OFF",
                 "-DCMAKE_FIND_PACKAGE_PREFER_CONFIG=ON", "-DCMAKE_BUILD_TYPE=Release")
    build_argv = (options.cmake, "--build", str(build), "--config", "Release")
    commands: list[tuple[str, tuple[str, ...]]] = [("configure", configure), ("build", build_argv)]
    commands += [("run", (str(build / "consumer"),))] if options.run else []
    token = hashlib.sha256(canon([str(work), str(prefix)]).encode("utf-8")).hexdigest()[:12]
    moves: list[tuple[Path, Path]] = []
    try:
        hide(roots, token, mover, moves)
        steps = run_steps(commands, work, env, options.timeout, runner)
    except BaseException as exc:
        errors = restore(moves, mover)
        if errors:
            raise OSError(errno.EIO, f"consumer run failed and restore failed: {'; '.join(errors)}") from exc
        raise
    return steps, restore(moves, mover)


def _relocate_in(options: Options, work: Path, runner: Runner, mover: Mover, base_env: Mapping[str, str]) -> dict[str, Any]:
    prefix, builds, sources = _validate(options)
    roots = plan_hides((prefix, *builds, *sources), work)
    relocated = work / "prefix" / prefix.name
    if UNSAFE_PATH_CHARS & set(str(relocated)):
        raise ValueError(f"work directory has unsafe characters: {work}")
    if options.work is not None:
        work.mkdir(parents=True)
    walk_tree(prefix)
    relocated.parent.mkdir()
    shutil.copytree(prefix, relocated, symlinks=True)
    trees = [("prefix", prefix), *(("build", path) for path in builds), *(("source", path) for path in sources)]
    report: dict[str, Any] = {
        "schema": SCHEMA, "package": options.package, "target": options.target, "language": options.language,
        "prefix": str(prefix), "relocated": str(relocated), "static_only": options.static_only, "run": options.run,
        "leaks": scan_leaks(relocated, trees), "hidden": [], "steps": [], "package_dir": None, "package_dir_status": "skipped",
    }
    restore_errors: list[str] = []
    if not options.static_only:
        report["hidden"] = [str(root) for root in roots]
        report["steps"], restore_errors = _consumer(options, prefix, relocated, work, runner, mover, roots, base_env)
        status, found = package_dir(work / "consumer-build", options.package, relocated)
        report.update(package_dir=found, package_dir_status=status)
    findings = [f"leak:{leak['kind']}:{leak['file']}:{leak['line']}" for leak in report["leaks"]]
    findings += [f"step:{step['name']}:{step['returncode']}" for step in report["steps"] if not step["ok"]]
    if report["steps"] and report["steps"][0]["ok"] and report["package_dir_status"] != "relocated":
        findings.append(f"package:{report['package_dir_status']}")
    findings += [f"restore:{error}" for error in restore_errors]
    report.update(restored=not restore_errors, findings=findings, finding_count=len(findings), ok=not findings)
    assert report["package_dir_status"] in PACKAGE_STATUSES
    return report


def relocate(options: Options, *, runner: Runner = run_command, mover: Mover = os.rename,
             base_env: Mapping[str, str] | None = None) -> dict[str, Any]:
    assert isinstance(options, Options)
    work = Path(os.path.realpath(tempfile.mkdtemp(prefix="cmake-relocation-") if options.work is None else options.work))
    try:
        return _relocate_in(options, work, runner, mover, os.environ if base_env is None else base_env)
    finally:
        if options.work is None:
            shutil.rmtree(work, ignore_errors=True)


def format_text(report: Mapping[str, Any]) -> str:
    lines = [f"package={report['package']} target={report['target']} relocated={report['relocated']} "
             f"findings={report['finding_count']} ok={str(report['ok']).lower()}"]
    lines += [f"FLAG leak {leak['kind']} {leak['file']}:{leak['line']}" for leak in report["leaks"]]
    for step in report["steps"]:
        lines.append(f"{'ok' if step['ok'] else 'FLAG'} step {step['name']} rc={step['returncode']}")
        lines += [f"  | {line}" for line in step["tail"].splitlines()[-10:]]
    lines.append(f"package_dir {report['package_dir_status']} {report['package_dir'] or '-'}")
    return "\n".join(lines + [f"FLAG {item}" for item in report["findings"] if item.startswith("restore:")])


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.cmake_install_relocation",
        description="Copy a CMake install prefix to a new path, hide the original prefix, build and source trees, and "
        "require a clean consumer project to find the package and link its exported target.",
        epilog="Also flags exported .cmake/.pc files and symlinks that resolve into the original trees, and a package "
        "found outside the moved prefix. Hidden trees are renamed back. Exit: 0 report, 1 findings with --strict, 2 cannot run.",
    )
    parser.add_argument("--prefix", type=Path, required=True, help="installed prefix to move")
    parser.add_argument("--package", required=True, help="find_package name")
    parser.add_argument("--target", help="exported target to link (default: PACKAGE::PACKAGE)")
    parser.add_argument("--build-dir", type=Path, action="append", default=[], help="build tree to hide (repeatable)")
    parser.add_argument("--source-dir", type=Path, action="append", default=[], help="source tree to hide (repeatable)")
    parser.add_argument("--work", type=Path, help="new work directory to keep (default: temporary, removed)")
    parser.add_argument("--cmake", default="cmake", help="cmake executable (default: cmake)")
    parser.add_argument("--language", choices=sorted(LANGUAGES), default="CXX", help="consumer language")
    parser.add_argument("--consumer-source", type=Path, help="consumer main source file")
    parser.add_argument("--run", action="store_true", help="also run the linked consumer")
    parser.add_argument("--static-only", action="store_true", help="only scan the moved prefix for leaked paths")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="seconds per step (default: 600)")
    parser.add_argument("--strict", action="store_true", help="exit 1 when any finding exists")
    parser.add_argument("--json", action="store_true", help="print a canonical JSON report")
    parser.add_argument("--out", type=Path, help="write the report to this file")
    return parser


def main(argv: Sequence[str] | None = None, *, runner: Runner = run_command, mover: Mover = os.rename) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    options = Options(
        prefix=args.prefix, package=args.package, target=args.target or f"{args.package}::{args.package}",
        builds=tuple(args.build_dir), sources=tuple(args.source_dir), work=args.work, cmake=args.cmake,
        language=args.language, run=args.run, static_only=args.static_only, timeout=args.timeout,
        consumer_source=args.consumer_source,
    )
    try:
        report = relocate(options, runner=runner, mover=mover)
        rendered = canon(report) if args.json else format_text(report)
        if args.out is None:
            print(rendered)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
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


def _raises(action: Callable[[], object], kind: type[BaseException]) -> str:
    try:
        action()
    except kind as exc:
        return str(exc)
    raise AssertionError(f"expected {kind.__name__}")


class _FakeCmake:
    def __init__(self, system: Path, hidden: Sequence[Path], faults: Mapping[str, str]) -> None:
        self.system, self.hidden, self.faults = system, tuple(hidden), dict(faults)
        self.location: Path | None = None
        self.calls: list[str] = []

    def __call__(self, argv: tuple[str, ...], cwd: Path, env: Mapping[str, str], timeout: float, log: Path) -> int:
        assert argv and cwd.is_dir() and 0 < timeout <= MAX_TIMEOUT
        assert "CMAKE_PREFIX_PATH" not in env and "Demo_DIR" not in env and Path(env["HOME"]).is_relative_to(cwd)
        assert not any(os.path.lexists(path) for path in self.hidden), self.hidden
        name = "configure" if "-S" in argv else "build" if "--build" in argv else "run"
        self.calls.append(name)
        fault = self.faults.get(name)
        if fault == "crash":
            raise OSError(errno.ENOEXEC, "injected exec fault", argv[0])
        if fault is not None:
            code, message = TIMEOUT_CODE if fault == "timeout" else 1, f"injected {fault}"
        elif name == "configure":
            code, message = self._configure(argv)
        elif name == "build" and self.location is not None and self.location.exists():
            (Path(argv[argv.index("--build") + 1]) / "consumer").write_bytes(b"\x7fELF")
            code, message = 0, "Built target consumer"
        else:
            code, message = (0, "") if name == "run" and Path(argv[0]).is_file() else (2, "No rule to make target")
        log.write_text(message + "\n", encoding="utf-8")
        return code

    def _configure(self, argv: tuple[str, ...]) -> tuple[int, str]:
        src, build = Path(argv[argv.index("-S") + 1]), Path(argv[argv.index("-B") + 1])
        prefix = Path(next(arg for arg in argv if arg.startswith("-DCMAKE_PREFIX_PATH=")).split("=", 1)[1])
        assert "-DCMAKE_FIND_USE_PACKAGE_REGISTRY=OFF" in argv
        lists = (src / "CMakeLists.txt").read_text(encoding="utf-8")
        package_match = re.search(r"find_package\((\S+) CONFIG REQUIRED\)", lists)
        target_match = re.search(r"target_link_libraries\(consumer PRIVATE (\S+)\)", lists)
        assert package_match is not None and target_match is not None
        package, target = package_match.group(1), target_match.group(1)
        config = f"lib/cmake/{package}/{package}Config.cmake"
        found = next((base for base in (prefix, self.system) if (base / config).is_file()), None)
        if found is None:
            return 1, f"Could not find a package configuration file provided by {package}"
        config_dir = found / "lib" / "cmake" / package
        text = (config_dir / f"{package}Targets.cmake").read_text(encoding="utf-8")
        if f"add_library({target} " not in text:
            return 1, f"Target links to target {target} but the target was not found"
        values = re.findall(r'(?:INTERFACE_INCLUDE_DIRECTORIES|IMPORTED_LOCATION_RELEASE) "([^"]*)"', text)
        paths = [Path(value.replace("${_IMPORT_PREFIX}", str(found))) for value in values]
        missing = [path for path in paths if not os.path.exists(path)]
        if missing:
            return 1, f"Imported target {target} includes non-existent path {missing[0]}"
        build.mkdir(parents=True, exist_ok=True)
        (build / "CMakeCache.txt").write_text(f"{package}_DIR:PATH={config_dir}\n", encoding="utf-8")
        self.location = paths[-1]
        return 0, "-- Generating done"


def _faulty_mover(fail_at: int | None) -> Mover:
    calls = itertools.count(1)

    def move(source: Path, target: Path) -> None:
        if next(calls) == fail_at:
            raise OSError(errno.EIO, "injected rename fault", str(source))
        os.rename(source, target)

    return move


def _dst_export(config: Path, target: str, include: str, location: str) -> None:
    config.mkdir(parents=True, exist_ok=True)
    (config / "DemoConfig.cmake").write_text('include("${CMAKE_CURRENT_LIST_DIR}/DemoTargets.cmake")\n', encoding="utf-8")
    text = (f'get_filename_component(_IMPORT_PREFIX "${{CMAKE_CURRENT_LIST_FILE}}/../../../.." ABSOLUTE)\n'
            f'add_library({target} STATIC IMPORTED)\nset_target_properties({target} PROPERTIES\n'
            f'  INTERFACE_INCLUDE_DIRECTORIES "{include}"\n  IMPORTED_LOCATION_RELEASE "{location}")\n')
    (config / "DemoTargets.cmake").write_text(text, encoding="utf-8")


def _dst_world(world: Path, kind: str, rng: random.Random) -> tuple[Options, Path, tuple[Path, ...]]:
    src, build, system = world / "src", world / "build", world / "system"
    prefix = build / "install" if rng.random() < 0.5 else world / "inst"
    for base in (src, prefix, system):
        (base / "include").mkdir(parents=True)
        (base / "include" / "demo.h").write_text("int demo(void);\n", encoding="utf-8")
    for lib in (build / "libdemo.a", prefix / "lib" / "libdemo.a", system / "lib" / "libdemo.a", world / "bin" / "cmake"):
        lib.parent.mkdir(parents=True, exist_ok=True)
        lib.write_bytes(b"#!/bin/sh\nexit 1\n")
    (world / "bin" / "cmake").chmod(0o755)
    named: dict[str, Path] = {}
    for name, path in (("src", src), ("build", build), ("prefix", prefix)):
        (world / f"{name}-link").symlink_to(path, target_is_directory=True)
        named[name] = world / f"{name}-link" if rng.random() < 0.4 else path
    include, location, target = "${_IMPORT_PREFIX}/include", "${_IMPORT_PREFIX}/lib/libdemo.a", "Demo::demo"
    if kind == "leak_include":
        include = f"${{_IMPORT_PREFIX}}/include;{rng.choice((src, world / 'src-link'))}/include"
    if kind == "leak_location":
        location = str(rng.choice((build, world / "build-link")) / "libdemo.a")
    if kind == "missing_target":
        target = "Demo::other"
    if kind == "leak_symlink":
        (prefix / "lib" / "libdemo.a").rename(prefix / "lib" / "libdemo.real.a")
        (prefix / "lib" / "libdemo.a").symlink_to(prefix / "lib" / "libdemo.real.a")
    _dst_export((system if kind == "escape" else prefix) / "lib" / "cmake" / "Demo", target, include, location)
    options = Options(prefix=named["prefix"], package="Demo", target="Demo::demo", builds=(named["build"],),
                      sources=(named["src"],), cmake=str(world / "bin" / "cmake"), language=rng.choice(sorted(LANGUAGES)),
                      run=kind == "fail_run" or rng.random() < 0.5)
    return options, system, (build, src) if prefix.is_relative_to(build) else (build, prefix, src)


def _fingerprint(world: Path) -> str:
    digest = hashlib.sha256()
    for path in walk_tree(world):
        body = os.readlink(path).encode() if path.is_symlink() else path.read_bytes()
        digest.update(canon([path.relative_to(world).as_posix(), body.hex()]).encode())
    return digest.hexdigest()


def _dst_expect(kind: str, options: Options, report: Mapping[str, Any]) -> None:
    leak = DST_LEAKS.get(kind)
    assert {item["kind"] for item in report["leaks"]} == ({leak} if leak else set()), (kind, report["leaks"])
    full = [("configure", 0), ("build", 0)] + ([("run", 0)] if options.run else [])
    special = {"timeout": [("configure", 0), ("build", TIMEOUT_CODE)], "fail_run": [("configure", 0), ("build", 0), ("run", 1)]}
    expected = special.get(kind, [("configure", 1)] if leak or kind == "missing_target" else full)
    assert [(step["name"], step["returncode"]) for step in report["steps"]] == expected, (kind, report["steps"])
    assert all((step["tail"] == "") is step["ok"] is (step["returncode"] == 0) for step in report["steps"])
    status = "escaped" if kind == "escape" else "relocated" if expected[0][1] == 0 else "unrecorded"
    assert report["package_dir_status"] == status and report["restored"] is (kind != "restore_fault"), report
    assert report["ok"] is (kind == "clean") and report["finding_count"] == len(report["findings"]), report
    assert len(report["hidden"]) in (2, 3) and not Path(report["relocated"]).exists()


def _dst_case(root: Path, seed: int, kind: str) -> None:
    world = root / f"s{seed:02d}-{kind}"
    options, system, hidden = _dst_world(world, kind, random.Random(seed * 1009 + DST_KINDS.index(kind)))
    before = _fingerprint(world)
    faults = {"timeout": {"build": "timeout"}, "fail_run": {"run": "fail"}, "crash": {"configure": "crash"}}.get(kind, {})
    fake = _FakeCmake(system, hidden, faults)
    mover = _faulty_mover({"hide_fault": 2, "restore_fault": len(hidden) + 1}.get(kind))
    env = {"PATH": "/usr/bin", "CMAKE_PREFIX_PATH": "/leak", "Demo_DIR": "/leak", "PKG_CONFIG_PATH": "/leak", "HOME": "/none"}
    if kind in ("crash", "hide_fault"):
        assert "injected" in _raises(lambda: relocate(options, runner=fake, mover=mover, base_env=env), OSError)
        assert fake.calls == (["configure"] if kind == "crash" else [])
    else:
        _dst_expect(kind, options, relocate(options, runner=fake, mover=mover, base_env=env))
    stranded = sorted(path for path in world.iterdir() if HIDDEN_MARK in path.name)
    assert len(stranded) == (kind == "restore_fault"), stranded
    for path in stranded:
        path.rename(path.with_name(path.name.split(HIDDEN_MARK)[0]))
    assert _fingerprint(world) == before, kind


def _dst_cli(root: Path) -> None:
    options, system, hidden = _dst_world(root / "cli", "clean", random.Random(5))
    leaky, _, _ = _dst_world(root / "cli-leak", "leak_include", random.Random(6))
    before = _fingerprint(root / "cli")
    base = ("--prefix", str(options.prefix), "--package", "Demo", "--target", "Demo::demo", "--build-dir",
            str(options.builds[0]), "--source-dir", str(options.sources[0]), "--cmake", options.cmake)

    def run(*argv: str) -> tuple[int, str, str]:
        return _capture(lambda: main(argv, runner=_FakeCmake(system, hidden, {})))

    code, output, errors = run(*base, "--strict", "--run")
    assert code == 0 and errors == "" and output.startswith("package=Demo target=Demo::demo") and "ok step run rc=0" in output
    code, output, errors = run(*base, "--strict", "--json", "--target", "Demo::other")
    assert code == 1 and errors == "" and output == canon(json.loads(output)) + "\n"
    assert json.loads(output)["findings"] == ["step:configure:1"]
    reports = []
    for name in ("work-a", "work-b"):
        code, output, errors = run(*base, "--json", "--work", str(root / name))
        assert code == 0 and errors == "" and (root / name / "prefix").is_dir()
        reports.append(output.replace(str(root / name), "<work>"))
    assert reports[0] == reports[1] and json.loads(reports[0])["ok"] is True
    out = root / "nested" / "static.json"
    static = ("--prefix", str(leaky.prefix), "--package", "Demo", "--source-dir", str(leaky.sources[0]), "--static-only")
    code, output, errors = run(*static, "--json", "--out", str(out))
    written = json.loads(out.read_text(encoding="utf-8"))
    assert code == 0 and output == errors == "" and written["steps"] == [] and written["package_dir_status"] == "skipped"
    assert {leak["kind"] for leak in written["leaks"]} == {"source"} and written["ok"] is False
    assert run(*static, "--strict")[0] == 1 and run(*base, "--work", str(root / "work-a"))[0] == 2
    code, output, errors = run("--help")
    assert code == 0 and "--prefix" in output and errors == ""
    bad = (("--package", "Demo"), (*base, "--package", "bad name"), (*base, "--target", "a b"), (*base, "--timeout", "0"),
           (*base, "--timeout", "x"), (*base, "--cmake", str(root / "nope")), (*base, "--work", str(options.sources[0] / "w")),
           ("--prefix", str(root / "missing"), "--package", "Demo", "--static-only"), (*base, "--language", "Go"))
    for argv in bad:
        code, output, errors = run(*argv)
        assert code == 2 and output == "" and "error:" in errors, (argv, errors)
    assert _fingerprint(root / "cli") == before and not (options.sources[0] / "w").exists()


def _dst_units(root: Path) -> None:
    log, env = root / "logs" / "cmd.log", dict(os.environ)
    log.parent.mkdir()
    assert run_command((sys.executable, "-c", "import sys; print('x' * 5000); sys.exit(3)"), root, env, 30.0, log) == 3
    assert run_command((sys.executable, "-c", "import time; time.sleep(30)"), root, env, 0.2, log) == TIMEOUT_CODE
    assert log.read_text(encoding="utf-8").endswith("timed out\n")
    script = (sys.executable, "-c", "print('y' * 5000); raise SystemExit(4)")
    steps = run_steps((("cmd", script), ("never", script)), root, env, 30.0, run_command)
    assert len(steps) == 1 and steps[0]["returncode"] == 4 and steps[0]["tail"] == "y" * (MAX_TAIL - 1) + "\n"
    assert plan_hides((root / "a" / "b", root / "a", root / "c"), root / "w") == (root / "a", root / "c")
    assert "filesystem root" in _raises(lambda: plan_hides((Path("/"),), root / "w"), ValueError)
    assert "overlaps" in _raises(lambda: plan_hides((root,), root / "w"), ValueError)


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    base = root.resolve(strict=True)
    for seed in DST_SEEDS:
        for kind in DST_KINDS:
            _dst_case(base, seed, kind)
    _dst_cli(base)
    _dst_units(base)
    args = build_parser().parse_args(("--prefix", "p", "--package", "Demo"))
    assert args.target is None and args.timeout == DEFAULT_TIMEOUT and args.language == "CXX" and args.out is None
    assert not (args.json or args.strict or args.run or args.static_only) and args.build_dir == args.source_dir == []


if __name__ == "__main__":
    raise SystemExit(main())
