from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import random
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any, NamedTuple, TypedDict

from .rt_common import canon

SCHEMA = 1
DEFAULT_TIMEOUT = 300.0
MIN_TIMEOUT = 0.05
MAX_TIMEOUT = 3600.0
MAX_OUTPUT = 8 << 20
MAX_DETAIL = 200
MAX_TREE_ENTRIES = 20_000
MAX_LISTED = 200_000
WORK_PREFIX = ".ts-typecheck-sentinel-"
SCRATCH_NAME = "project"
SCRATCH_MARK = "<scratch>"
DEFAULT_TSC = "tsc"
DEFAULT_TSCONFIG = "tsconfig.json"
SOURCE_SUFFIXES = (".ts", ".tsx", ".mts", ".cts")
DECLARATION_SUFFIXES = (".d.ts", ".d.mts", ".d.cts")
LINKED_DIRS = frozenset({"node_modules"})
SKIPPED_DIRS = frozenset({".git"})
EXCLUDED_DIRS = LINKED_DIRS | SKIPPED_DIRS
TYPE_ERROR_CODE = "TS2322"
SENTINEL_PREFIX = "__tsTypecheckSentinel"
INVALID_VALUE = '"typecheck-sentinel"'
PHASES = ("baseline", "valid", "invalid")
RUN_STATUSES = ("passed", "failed", "timeout", "launch_failed")
PROGRAM_STATUSES = ("skipped", "listed", "failed", "timeout", "launch_failed")
STATUSES = (
    "ok", "type_error_ignored", "source_not_compiled", "valid_assignment_rejected",
    "baseline_failure", "timeout", "launch_failed",
)
Runner = Callable[[Sequence[str], Path, float], tuple[int | None, str]]


class Run(TypedDict):
    phase: str
    exit: int | None
    status: str
    diagnosed: bool
    detail: str


class Program(TypedDict):
    status: str
    exit: int | None
    compiled: bool | None
    listed: int


class Config(NamedTuple):
    project: Path
    source: str | None
    gate: tuple[str, ...]
    tsc: tuple[str, ...]
    tsconfig: str
    work: Path
    timeout: float


def _timeout(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"must be a number in [{MIN_TIMEOUT}, {MAX_TIMEOUT}]") from exc
    if not MIN_TIMEOUT <= value <= MAX_TIMEOUT:
        raise argparse.ArgumentTypeError(f"must be a number in [{MIN_TIMEOUT}, {MAX_TIMEOUT}]")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.typescript_typecheck_sentinel",
        description="Copy a TypeScript project to a scratch directory, append a valid assignment to a "
        "compiled source file, change it to a type error, and flag a gate that still succeeds.",
        epilog="Exit codes: 0 report written, 1 finding with --strict, 2 usage or probe error.",
    )
    parser.add_argument("--project", type=Path, default=Path("."), metavar="DIR",
                        help="TypeScript project root; it is never modified (default: .)")
    parser.add_argument("--source", metavar="REL",
                        help="project-relative source file to mutate (default: first .ts file, src/ first)")
    parser.add_argument("--tsconfig", default=DEFAULT_TSCONFIG, metavar="REL",
                        help=f"project file for the default gate and the program listing (default: {DEFAULT_TSCONFIG})")
    parser.add_argument("--tsc", default=DEFAULT_TSC, metavar="CMD",
                        help=f"TypeScript compiler command (default: {DEFAULT_TSC})")
    parser.add_argument("--gate", metavar="CMD",
                        help="gate command run in the scratch copy (default: TSC --noEmit -p TSCONFIG)")
    parser.add_argument("--timeout", type=_timeout, default=DEFAULT_TIMEOUT, metavar="SECONDS",
                        help=f"limit for each command, in [{MIN_TIMEOUT}, {MAX_TIMEOUT}] (default: {DEFAULT_TIMEOUT})")
    parser.add_argument("--work", type=Path, default=Path(tempfile.gettempdir()), metavar="DIR",
                        help="existing directory outside the project for the scratch copy (default: system temp)")
    parser.add_argument("--strict", action="store_true", help="exit 1 when the status is not ok")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file, not stdout")
    return parser


def _command(raw: str, label: str) -> tuple[str, ...]:
    try:
        argv = tuple(shlex.split(raw))
    except ValueError as exc:
        raise ValueError(f"{label} is not a valid command: {exc}") from exc
    if not argv:
        raise ValueError(f"{label} must not be empty")
    return argv


def config_from_args(args: argparse.Namespace) -> Config:
    tsc = _command(args.tsc, "--tsc")
    gate = _command(args.gate, "--gate") if args.gate is not None else (*tsc, "--noEmit", "-p", args.tsconfig)
    return Config(args.project, args.source, gate, tsc, args.tsconfig, args.work, args.timeout)


def _is_source(name: str) -> bool:
    return name.endswith(SOURCE_SUFFIXES) and not name.endswith(DECLARATION_SUFFIXES)


def _validate_source(project: Path, raw: str) -> str:
    rel = Path(raw)
    if not raw or rel.is_absolute() or ".." in rel.parts:
        raise ValueError(f"--source must be a relative path inside the project: {raw}")
    if any(part in EXCLUDED_DIRS for part in rel.parts):
        raise ValueError(f"--source must not be inside {', '.join(sorted(EXCLUDED_DIRS))}: {raw}")
    if not _is_source(rel.name):
        raise ValueError(f"--source must be a non-declaration {'/'.join(SOURCE_SUFFIXES)} file: {raw}")
    target = project / rel
    if target.is_symlink() or not target.is_file():
        raise ValueError(f"--source is not a regular file: {raw}")
    return rel.as_posix()


def _discover_source(project: Path) -> str:
    candidates: list[str] = []
    seen = 0
    for directory, dirs, files in os.walk(project):
        dirs[:] = sorted(name for name in dirs if name not in EXCLUDED_DIRS)
        seen += len(dirs) + len(files)
        if seen > MAX_TREE_ENTRIES:
            raise ValueError(f"project has more than {MAX_TREE_ENTRIES} entries")
        base = Path(directory)
        candidates.extend(
            (base / name).relative_to(project).as_posix()
            for name in files if _is_source(name) and not (base / name).is_symlink()
        )
    if not candidates:
        raise ValueError(f"no TypeScript source found under {project}; pass --source")
    return min(candidates, key=lambda rel: (not rel.startswith("src/"), rel.count("/"), rel))


def _copy_tree(project: Path, target: Path) -> None:
    links: list[tuple[Path, Path]] = []
    counted = [0]

    def ignore(directory: str, names: list[str]) -> set[str]:
        counted[0] += len(names)
        if counted[0] > MAX_TREE_ENTRIES:
            raise ValueError(f"project has more than {MAX_TREE_ENTRIES} entries")
        rel = Path(directory).relative_to(project)
        links.extend((target / rel / name, Path(directory) / name) for name in names if name in LINKED_DIRS)
        return {name for name in names if name in EXCLUDED_DIRS}

    shutil.copytree(project, target, symlinks=True, ignore=ignore)
    assert len(links) <= MAX_TREE_ENTRIES
    for link, original in links:
        link.symlink_to(original.resolve(), target_is_directory=True)


def _run_real(argv: Sequence[str], cwd: Path, timeout: float) -> tuple[int | None, str]:
    try:
        done = subprocess.run(list(argv), cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as exc:
        raw = exc.output if isinstance(exc.output, bytes) else b""
        return None, raw[-MAX_OUTPUT:].decode("utf-8", "replace")
    return done.returncode, done.stdout[-MAX_OUTPUT:].decode("utf-8", "replace")


def _scrub(output: str, cwd: Path) -> str:
    return output.replace(str(cwd.resolve()), SCRATCH_MARK).replace(str(cwd), SCRATCH_MARK)


def _detail(output: str) -> str:
    lines = [line.strip() for line in output[-MAX_DETAIL * 8:].splitlines() if line.strip()]
    return ascii(lines[-1])[1:-1][:MAX_DETAIL] if lines else ""


def _errno_name(exc: OSError) -> str:
    return errno.errorcode.get(exc.errno or 0, "UNKNOWN")


def sentinel_text(source: str, valid: bool) -> str:
    name = SENTINEL_PREFIX + hashlib.sha256(source.encode("utf-8")).hexdigest()[:8]
    value = "1" if valid else INVALID_VALUE
    return f"\n{{\n  const {name}: number = {value};\n  void {name};\n}}\n"


def _run_gate(config: Config, runner: Runner, cwd: Path, phase: str, source: str) -> Run:
    assert phase in PHASES
    try:
        code, output = runner(config.gate, cwd, config.timeout)
    except OSError as exc:
        name = _errno_name(exc)
        return {"phase": phase, "exit": None, "status": "launch_failed", "diagnosed": False, "detail": name}
    status = "timeout" if code is None else "passed" if code == 0 else "failed"
    text = _scrub(output, cwd)
    diagnosed = TYPE_ERROR_CODE in text and Path(source).name in text
    return {"phase": phase, "exit": code, "status": status, "diagnosed": diagnosed, "detail": _detail(text)}


def _listed(output: str, cwd: Path, source: str) -> tuple[bool, int]:
    lines = [line.strip() for line in output.splitlines()[:MAX_LISTED] if line.strip()]
    target = (cwd / source).resolve()
    return any((cwd / line).resolve() == target for line in lines), len(lines)


def _program(config: Config, runner: Runner, cwd: Path, source: str) -> Program:
    argv = (*config.tsc, "--listFilesOnly", "-p", config.tsconfig)
    try:
        code, output = runner(argv, cwd, config.timeout)
    except OSError:
        return {"status": "launch_failed", "exit": None, "compiled": None, "listed": 0}
    if code is None:
        return {"status": "timeout", "exit": None, "compiled": None, "listed": 0}
    if code != 0:
        return {"status": "failed", "exit": code, "compiled": None, "listed": 0}
    compiled, listed = _listed(output, cwd, source)
    return {"status": "listed", "exit": 0, "compiled": compiled, "listed": listed}


def _probe(config: Config, runner: Runner, scratch: Path, source: str) -> tuple[list[Run], Program]:
    target = scratch / source
    original = target.read_bytes()
    runs: list[Run] = []
    for phase in PHASES:
        if phase != "baseline":
            target.write_bytes(original + sentinel_text(source, phase == "valid").encode("utf-8"))
        run = _run_gate(config, runner, scratch, phase, source)
        runs.append(run)
        if phase != "invalid" and run["status"] != "passed":
            break
    skipped: Program = {"status": "skipped", "exit": None, "compiled": None, "listed": 0}
    if len(runs) == len(PHASES) and runs[-1]["status"] == "passed":
        return runs, _program(config, runner, scratch, source)
    return runs, skipped


def verdict(runs: Sequence[Run], program: Program) -> tuple[str, str | None]:
    assert 0 < len(runs) <= len(PHASES)
    assert [row["phase"] for row in runs] == list(PHASES[: len(runs)])
    assert all(row["status"] == "passed" for row in runs[:-1])
    last = runs[-1]
    if last["status"] == "launch_failed":
        return "launch_failed", last["detail"]
    if last["status"] == "timeout":
        return "timeout", last["phase"]
    if last["phase"] == "baseline":
        return "baseline_failure", f"exit_{last['exit']}"
    if last["phase"] == "valid":
        return "valid_assignment_rejected", f"exit_{last['exit']}"
    if last["status"] == "failed":
        return "ok", None
    if program["compiled"] is False:
        return "source_not_compiled", "not_in_program"
    return "type_error_ignored", "in_program" if program["compiled"] else "program_unknown"


def _check_config(config: Config) -> Path:
    if not MIN_TIMEOUT <= config.timeout <= MAX_TIMEOUT:
        raise ValueError(f"timeout must be in [{MIN_TIMEOUT}, {MAX_TIMEOUT}]: {config.timeout}")
    if not config.gate or not config.tsc or not config.tsconfig:
        raise ValueError("gate, tsc, and tsconfig must not be empty")
    if not config.project.is_dir():
        raise ValueError(f"project directory does not exist: {config.project}")
    if not config.work.is_dir():
        raise ValueError(f"work directory does not exist: {config.work}")
    project = config.project.resolve()
    if config.work.resolve().is_relative_to(project):
        raise ValueError(f"work directory must be outside the project: {config.work}")
    return project


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build_report(config: Config, runner: Runner = _run_real) -> dict[str, Any]:
    project = _check_config(config)
    source = _discover_source(project) if config.source is None else _validate_source(project, config.source)
    before = _digest(project / source)
    base = Path(tempfile.mkdtemp(prefix=WORK_PREFIX, dir=config.work))
    try:
        scratch = base / SCRATCH_NAME
        _copy_tree(project, scratch)
        runs, program = _probe(config, runner, scratch, source)
    finally:
        shutil.rmtree(base, ignore_errors=True)
    status, cause = verdict(runs, program)
    assert status in STATUSES and program["status"] in PROGRAM_STATUSES
    assert all(row["status"] in RUN_STATUSES for row in runs)
    unchanged = _digest(project / source) == before
    return {
        "schema": SCHEMA, "project": str(project), "source": source, "tsconfig": config.tsconfig,
        "gate": list(config.gate), "tsc": list(config.tsc), "timeout_seconds": config.timeout,
        "runs": runs, "program": program, "status": status, "cause": cause,
        "diagnosed": runs[-1]["phase"] == "invalid" and runs[-1]["diagnosed"],
        "original_unchanged": unchanged, "cleaned": not base.exists(),
        "ok": status == "ok" and unchanged,
    }


def format_text(report: Mapping[str, Any]) -> str:
    program = report["program"]
    lines = [
        f"TypeScript typecheck sentinel: source={report['source']} status={report['status']} "
        f"cause={report['cause'] or '-'} {'PASS' if report['ok'] else 'FAIL'}",
        f"project={ascii(report['project'])} gate={ascii(shlex.join(report['gate']))} "
        f"diagnosed={report['diagnosed']} original_unchanged={report['original_unchanged']} "
        f"cleaned={report['cleaned']}",
        f"program: status={program['status']} exit={program['exit']} compiled={program['compiled']} "
        f"listed={program['listed']}",
    ]
    for row in report["runs"]:
        lines.append(
            f"phase={row['phase']}: {row['status']} exit={row['exit']} diagnosed={row['diagnosed']} "
            f"detail={row['detail'] or '-'}"
        )
    return "\n".join(lines)


def _emit(args: argparse.Namespace, report: Mapping[str, Any]) -> int:
    rendered = canon(report) if args.json else format_text(report)
    if args.out is None:
        print(rendered)
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    return int(args.strict and not report["ok"])


def _execute(args: argparse.Namespace, runner: Runner) -> int:
    return _emit(args, build_report(config_from_args(args), runner))


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _execute(args, _run_real)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


DST_SEEDS = (3, 11, 2026)
DST_STEPS = 14
DST_SOURCES = (None, "src/index.ts", "lib/util.ts")
DST_EXPECTED: dict[str, tuple[str, str | None]] = {
    "none": ("ok", None), "undiagnosed": ("ok", None),
    "swallow": ("type_error_ignored", "in_program"),
    "excluded": ("source_not_compiled", "not_in_program"),
    "listing_broken": ("type_error_ignored", "program_unknown"),
    "listing_hang": ("type_error_ignored", "program_unknown"),
    "listing_launch": ("type_error_ignored", "program_unknown"),
    "baseline_broken": ("baseline_failure", "exit_2"),
    "rejects_valid": ("valid_assignment_rejected", "exit_2"),
    "hang_invalid": ("timeout", "invalid"),
    "launch_failed": ("launch_failed", "ENOENT"),
}
DST_FAULTS = tuple(sorted(DST_EXPECTED))
DST_SWALLOW = frozenset({"swallow", "excluded", "listing_broken", "listing_hang", "listing_launch"})
DST_RUNS = {"baseline_broken": 1, "launch_failed": 1, "rejects_valid": 2}
FAKE_TSC = (
    "import os, sys, time\n"
    "mode = sys.argv[1]\n"
    "path = os.path.join(os.getcwd(), 'src', 'index.ts')\n"
    "if '--listFilesOnly' in sys.argv:\n"
    "    print(path)\n"
    "    sys.exit(0)\n"
    "if 'typecheck-sentinel' in open(path, encoding='utf-8').read():\n"
    "    if mode == 'hang':\n"
    "        time.sleep(5)\n"
    "    print(path + '(3,9): error TS2322: Type string is not assignable to type number.')\n"
    "    sys.exit(0 if mode == 'swallow' else 2)\n"
    "print('no errors')\n"
)


class _FakeWorld:
    def __init__(self, fault: str, seed: int, project: Path, source: str) -> None:
        assert fault in DST_EXPECTED
        self.fault, self.rng, self.project, self.source = fault, random.Random(seed), project, source
        self.calls = 0

    def run(self, argv: Sequence[str], cwd: Path, timeout: float) -> tuple[int | None, str]:
        assert cwd.name == SCRATCH_NAME and cwd.resolve() != self.project and timeout >= MIN_TIMEOUT
        assert (cwd / "node_modules").is_symlink() and not (cwd / ".git").exists()
        self.calls += 1
        assert self.calls <= len(PHASES) + 1
        if self.fault == "launch_failed":
            raise FileNotFoundError(errno.ENOENT, "No such file or directory", argv[0])
        if "--listFilesOnly" in argv:
            return self._listing(cwd)
        text = (cwd / self.source).read_text(encoding="utf-8")
        phase = "invalid" if INVALID_VALUE in text else "valid" if SENTINEL_PREFIX in text else "baseline"
        return self._gate(phase, cwd)

    def _listing(self, cwd: Path) -> tuple[int | None, str]:
        if self.fault == "listing_launch":
            raise PermissionError(errno.EACCES, "Permission denied", "tsc")
        if self.fault == "listing_hang":
            return None, ""
        if self.fault == "listing_broken":
            return 1, "error TS5083: Cannot read file 'tsconfig.json'."
        names = ("node_modules/typescript/lib.d.ts",) if self.fault == "excluded" else (
            "node_modules/typescript/lib.d.ts", "src/index.ts", "lib/util.ts")
        return 0, "\n".join(str(cwd / name) for name in names) + "\n"

    def _gate(self, phase: str, cwd: Path) -> tuple[int | None, str]:
        noise = f"seed={self.rng.randrange(1000)}"
        error = f"{cwd / self.source}(3,9): error {TYPE_ERROR_CODE}: Type 'string' is not assignable {noise}"
        if phase == "baseline" and self.fault == "baseline_broken":
            return 2, f"{cwd / self.source}(1,1): error TS2304: Cannot find name {noise}"
        if phase == "valid" and self.fault == "rejects_valid":
            return 2, f"error TS6133: declared but never read {noise}"
        if phase != "invalid":
            return 0, f"no errors {noise}"
        if self.fault == "hang_invalid":
            return None, ""
        if self.fault == "undiagnosed":
            return 1, f"gate failed {noise}"
        return (0 if self.fault in DST_SWALLOW else 2), error


def _make_project(root: Path) -> Path:
    project = root / "app"
    files = {
        "tsconfig.json": '{"compilerOptions": {"strict": true, "noEmit": true}}\n',
        "src/index.ts": "export const answer: number = 42;\n",
        "src/types.d.ts": "declare const injected: string;\n",
        "lib/util.ts": "export const util = 1",
        "node_modules/typescript/lib.d.ts": "interface Array<T> { length: number }\n",
        ".git/HEAD": "ref: refs/heads/main\n",
    }
    for rel, text in files.items():
        (project / rel).parent.mkdir(parents=True, exist_ok=True)
        (project / rel).write_text(text, encoding="utf-8")
    return project.resolve()


def _dst_check(report: Mapping[str, Any], fault: str, work: Path) -> None:
    status, cause = DST_EXPECTED[fault]
    assert (report["status"], report["cause"]) == (status, cause), (fault, report["status"], report["cause"])
    assert report["ok"] == (status == "ok") and report["cleaned"] and report["original_unchanged"]
    assert len(report["runs"]) == DST_RUNS.get(fault, len(PHASES)) and not any(work.iterdir())
    assert report["diagnosed"] == (fault in DST_SWALLOW or fault == "none")
    assert (report["program"]["status"] == "skipped") == (fault not in DST_SWALLOW)
    assert json.loads(canon(report)) == report and str(work) not in canon(report)
    text = format_text(report)
    assert text.count("\n") == len(report["runs"]) + 2 and report["status"] in text


def _dst_seed(root: Path, project: Path, seed: int) -> set[str]:
    rng = random.Random(seed)
    work = root / f"seed-{seed}"
    work.mkdir(parents=True)
    seen: set[str] = set()
    for step in range(DST_STEPS):
        fault = DST_FAULTS[(seed + step) % len(DST_FAULTS)] if step < len(DST_FAULTS) else rng.choice(DST_FAULTS)
        source = rng.choice(DST_SOURCES)
        config = Config(project, source, ("tsc", "--noEmit"), ("tsc",), DEFAULT_TSCONFIG, work,
                        rng.choice((MIN_TIMEOUT, 1.0, DEFAULT_TIMEOUT)))
        expected_source = source or "src/index.ts"
        world = _FakeWorld(fault, seed * 1000 + step, project, expected_source)
        first = build_report(config, world.run)
        assert first["source"] == expected_source
        _dst_check(first, fault, work)
        replay = _FakeWorld(fault, seed * 1000 + step, project, expected_source)
        assert canon(build_report(config, replay.run)) == canon(first)
        assert world.calls == replay.calls
        seen.add(fault)
    return seen


def _dst_real(root: Path, project: Path) -> None:
    work = root / "real"
    work.mkdir()
    script = root / "fake_tsc.py"
    script.write_text(FAKE_TSC, encoding="utf-8")
    tsc = (sys.executable, str(script), "strict")
    cases = (("strict", 5.0, "ok", None), ("swallow", 5.0, "type_error_ignored", "in_program"),
             ("hang", 0.3, "timeout", "invalid"))
    for mode, timeout, status, cause in cases:
        config = Config(project, None, (sys.executable, str(script), mode), tsc, DEFAULT_TSCONFIG, work, timeout)
        report = build_report(config)
        assert (report["status"], report["cause"]) == (status, cause), (mode, report)
        assert report["cleaned"] and report["original_unchanged"] and not any(work.iterdir())
        assert report["diagnosed"] == (mode != "hang")
        assert SCRATCH_MARK in report["runs"][-1]["detail"] or mode == "hang"
    missing = (str(root / "missing-tsc"),)
    report = build_report(Config(project, None, missing, missing, DEFAULT_TSCONFIG, work, 5.0))
    assert (report["status"], report["cause"]) == ("launch_failed", "ENOENT") and not any(work.iterdir())
    argv = ("--project", str(project), "--work", str(work), "--json", "--strict",
            "--gate", shlex.join((sys.executable, str(script), "swallow")), "--tsc", shlex.join(tsc))
    code, output, errors = _capture(lambda: main(argv))
    assert code == 1 and errors == "" and json.loads(output)["status"] == "type_error_ignored"


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_usage(root: Path, project: Path) -> None:
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and "--gate" in output and "--strict" in output and errors == ""
    work = root / "usage"
    work.mkdir()
    base = ("--project", str(project), "--work", str(work))
    invalid = (("--timeout", "0"), ("--timeout", "x"), ("--project", str(root / "missing")),
               ("--source", "../escape.ts"), ("--source", "src/types.d.ts"), ("--source", "src/missing.ts"),
               ("--source", "node_modules/typescript/lib.d.ts"), ("--source", "tsconfig.json"),
               ("--gate", ""), ("--tsc", "'unterminated"), ("--work", str(root / "missing")),
               ("--work", str(project / "src")), ("--bogus",))
    for extra in invalid:
        code, output, errors = _capture(lambda extra=extra: main((*base, *extra)))
        assert code == 2 and output == "" and "error:" in errors, extra
    assert not any(work.iterdir())
    args = build_parser().parse_args(())
    assert args.out is None and args.gate is None and args.source is None and not args.strict and not args.json
    assert args.timeout == DEFAULT_TIMEOUT and args.tsc == DEFAULT_TSC and args.tsconfig == DEFAULT_TSCONFIG
    assert config_from_args(args).gate == (DEFAULT_TSC, "--noEmit", "-p", DEFAULT_TSCONFIG)


def _dst_cli(root: Path, project: Path) -> None:
    work = root / "cli"
    work.mkdir()
    base = ("--project", str(project), "--work", str(work), "--timeout", "2")
    for fault, flags, expected in (("none", ("--strict", "--json"), 0), ("swallow", (), 0),
                                   ("swallow", ("--strict",), 1), ("excluded", ("--strict", "--json"), 1)):
        args = build_parser().parse_args((*base, *flags))
        world = _FakeWorld(fault, 7, project, "src/index.ts")
        code, output, errors = _capture(lambda args=args, world=world: _execute(args, world.run))
        assert code == expected and errors == "" and DST_EXPECTED[fault][0] in output
        if args.json:
            assert output == canon(json.loads(output)) + "\n"
    target = root / "nested" / "sentinel.json"
    args = build_parser().parse_args((*base, "--json", "--out", str(target)))
    world = _FakeWorld("listing_hang", 3, project, "src/index.ts")
    code, output, errors = _capture(lambda: _execute(args, world.run))
    written = target.read_text(encoding="utf-8")
    assert code == 0 and output == "" and errors == "" and written == canon(json.loads(written)) + "\n"
    assert json.loads(written)["cause"] == "program_unknown" and not any(work.iterdir())


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="rs-ts-typecheck-dst-", dir=root) as raw:
        scratch = Path(raw).resolve()
        project = _make_project(scratch)
        snapshot = {path: path.read_bytes() for path in project.rglob("*") if path.is_file()}
        seen: set[str] = set()
        for seed in DST_SEEDS:
            seen.update(_dst_seed(scratch / "sim", project, seed))
        assert seen == set(DST_FAULTS), sorted(set(DST_FAULTS) - seen)
        _dst_real(scratch, project)
        _dst_usage(scratch, project)
        _dst_cli(scratch, project)
        assert snapshot == {path: path.read_bytes() for path in project.rglob("*") if path.is_file()}


if __name__ == "__main__":
    raise SystemExit(main())
