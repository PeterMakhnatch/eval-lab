from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout, suppress
from functools import partial
from io import StringIO
from pathlib import Path
from typing import Any, NamedTuple
from unittest.mock import patch

from .rt_common import canon

SCHEMA = 1
DEFAULT_TARGETS = ("check", "lint", "test", "tests", "verify")
DEFAULT_TIMEOUT = 10.0
MAX_TIMEOUT = 300.0
MAX_TARGETS = 16
MAX_NAME_CHARS = 128
MAX_PLANTS = 256
MAX_RULES = 20_000
MAX_ENTRIES = 20_000
MAX_BYTES = 256 * 1024 * 1024
MAX_OUTPUT_BYTES = 8 * 1024 * 1024
TARGET_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.+-]*(?:/[A-Za-z0-9_][A-Za-z0-9_.+-]*)*")
REMAKE_LINE = re.compile(r"\s*Must remake target [`'](.+)'\.")
RECIPE_LINE = re.compile(r"#\s+(?:recipe|commands) to execute ")
DATABASE_END = ("# files hash-table stats", "# VPATH Search Paths", "# Finished Make data base")
VERDICTS = {("runs", "runs"): "ok", ("runs", "skips"): "shadowable", ("error", "skips"): "shadowable"}
Runner = Callable[[Sequence[str], Path], tuple[int, str]]


class Rule(NamedTuple):
    phony: bool
    recipe: bool
    prerequisites: tuple[str, ...]


class ProbeFault(Exception):
    def __init__(self, subject: str, reason: str) -> None:
        assert subject and reason and reason == reason.lower()
        super().__init__(f"{subject}: {reason}")
        self.subject = subject
        self.reason = reason


def make_runner(make: str = "make", timeout: float = DEFAULT_TIMEOUT) -> Runner:
    assert make and math.isfinite(timeout) and 0 < timeout <= MAX_TIMEOUT
    executable = str(Path(make).resolve()) if os.sep in make else make
    label = Path(make).name

    def run(args: Sequence[str], cwd: Path) -> tuple[int, str]:
        env = {"PATH": os.environ.get("PATH", os.defpath), "LC_ALL": "C", "HOME": str(cwd)}
        with tempfile.TemporaryFile() as output:
            try:
                process = subprocess.Popen(
                    [executable, *args], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                    stdout=output, stderr=subprocess.DEVNULL, start_new_session=True,
                )
            except OSError as exc:
                raise ProbeFault(label, "make_not_runnable") from exc
            try:
                code = process.wait(timeout)
            except subprocess.TimeoutExpired as exc:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait()
                raise ProbeFault(label, "make_timeout") from exc
            output.seek(0)
            raw = output.read(MAX_OUTPUT_BYTES + 1)
        if len(raw) > MAX_OUTPUT_BYTES:
            raise ProbeFault(label, "make_output_limit")
        return code, raw.decode("utf-8", errors="replace")

    return run


def _copy_workspace(source: Path, target: Path, errors: list[dict[str, str]]) -> None:
    pending = [(source, target)]
    directories: list[tuple[Path, os.stat_result]] = []
    seen = copied = 0
    try:
        while pending:
            origin, copy = pending.pop()
            copy.mkdir()
            directories.append((copy, origin.stat()))
            with os.scandir(origin) as entries:
                for entry in entries:
                    seen += 1
                    if seen > MAX_ENTRIES:
                        raise ProbeFault(".", "workspace_entry_limit")
                    if entry.name == ".git":
                        continue
                    info = entry.stat(follow_symlinks=False)
                    if stat.S_ISDIR(info.st_mode):
                        pending.append((Path(entry.path), copy / entry.name))
                    elif stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
                        copied += info.st_size
                        if copied > MAX_BYTES:
                            raise ProbeFault(".", "workspace_byte_limit")
                        shutil.copy2(entry.path, copy / entry.name, follow_symlinks=False)
                    else:
                        relative = Path(entry.path).relative_to(source).as_posix()
                        errors.append({"subject": relative, "reason": "special_file_not_copied"})
        for copy, info in reversed(directories):
            os.utime(copy, ns=(info.st_atime_ns, info.st_mtime_ns))
    except OSError as exc:
        raise ProbeFault(".", f"workspace_{type(exc).__name__.lower()}") from exc


def _parse_database(text: str) -> dict[str, Rule]:
    lines = text.split("\n")
    if "# Files" not in lines:
        raise ProbeFault("make", "make_database_unreadable")
    rules: dict[str, Rule] = {}
    name: str | None = None
    claimed = False
    for line in lines[len(lines) - lines[::-1].index("# Files"):]:
        if line.startswith(DATABASE_END):
            break
        if line.startswith("\t"):
            continue
        if not line:
            name, claimed = None, False
        elif line == "# Not a target:":
            claimed = True
        elif line.startswith("#") and name is not None:
            rule = rules[name]
            phony = rule.phony or line.startswith("#  Phony target")
            recipe = rule.recipe or RECIPE_LINE.match(line) is not None
            rules[name] = Rule(phony, recipe, rule.prerequisites)
        elif not line.startswith("#") and not claimed:
            claimed = True
            head, separator, tail = line.partition(":")
            if separator and TARGET_NAME.fullmatch(head.strip()):
                name = head.strip()
                words = tail.lstrip(":").replace("|", " ").split()
                known = rules.get(name, Rule(False, False, ()))
                found = tuple(word for word in words if TARGET_NAME.fullmatch(word))
                rules[name] = Rule(known.phony, known.recipe, (*known.prerequisites, *found))
                if len(rules) > MAX_RULES:
                    raise ProbeFault("make", "make_database_limit")
    return rules


def _prerequisite_targets(rules: Mapping[str, Rule], root: str) -> list[str]:
    seen = {root}
    pending = [root]
    while pending:
        rule = rules.get(pending.pop())
        for name in rule.prerequisites if rule is not None else ():
            if name not in seen:
                seen.add(name)
                pending.append(name)
    assert len(seen) <= MAX_RULES * 2
    return sorted(name for name in seen - {root} if name in rules)


def _statuses(runner: Runner, workspace: Path, args: Sequence[str], names: Sequence[str]) -> dict[str, str]:
    code, output = runner(args, workspace)
    matches = (REMAKE_LINE.fullmatch(line) for line in output.split("\n"))
    remade = {match[1] for match in matches if match is not None}
    return {name: "error" if code != 0 else "runs" if name in remade else "skips" for name in names}


@contextmanager
def _shadow(workspace: Path, target: str, moment: int) -> Iterator[None]:
    path = workspace / target
    dangling = path.is_symlink() and not path.exists()
    if dangling or not path.resolve().is_relative_to(workspace):
        raise ProbeFault(target, "shadow_path_unsafe")
    missing = [
        parent for parent in path.parents
        if parent != workspace and parent.is_relative_to(workspace) and not parent.exists()
    ]
    anchor = (missing[-1] if missing else path).parent
    kept = anchor.stat()
    previous = path.stat() if path.exists() else None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if previous is None:
            path.touch()
        os.utime(path, ns=(moment, moment))
        yield
    finally:
        if previous is None:
            path.unlink(missing_ok=True)
            for parent in missing:
                if parent.is_dir():
                    parent.rmdir()
        else:
            os.utime(path, ns=(previous.st_atime_ns, previous.st_mtime_ns))
        os.utime(anchor, ns=(kept.st_atime_ns, kept.st_mtime_ns))


def _probe_root(
    runner: Runner, workspace: Path, base: Sequence[str], root: str, rules: Mapping[str, Rule],
    allowed: frozenset[str], moment: int,
) -> list[dict[str, Any]]:
    linked = _prerequisite_targets(rules, root)
    if len(linked) >= MAX_PLANTS:
        raise ProbeFault(root, "prerequisite_limit")
    members = [root, *(name for name in linked if rules[name].recipe)]
    plants = sorted({root, *linked} - allowed, key=lambda item: (-item.count("/"), item))
    args = (*base, "-n", "--debug=b", root)
    exists = {name: os.path.lexists(workspace / name) for name in members}
    before = _statuses(runner, workspace, args, members)
    try:
        with ExitStack() as stack:
            for name in plants:
                stack.enter_context(_shadow(workspace, name, moment))
            after = _statuses(runner, workspace, args, members)
    except OSError as exc:
        raise ProbeFault(root, "shadow_not_plantable") from exc
    rows = []
    for name in members:
        rule = rules.get(name)
        if rule is not None and not rule.recipe:
            verdict = "no_recipe"
        elif name in allowed:
            verdict = "file_target"
        elif before[name] == "skips":
            verdict = "shadowed" if exists[name] else "inert"
        else:
            verdict = VERDICTS.get((before[name], after[name]), "error")
        rows.append({
            "root": root, "target": name, "role": "requested" if name == root else "prerequisite",
            "declared": rule is not None, "phony": rule is not None and rule.phony,
            "recipe": rule is not None and rule.recipe, "exists": exists[name],
            "baseline": before[name], "shadow": after[name], "verdict": verdict,
            "finding": verdict in ("shadowed", "shadowable"),
        })
    return rows


def build_report(
    workspace: Path, runner: Runner, targets: Sequence[str] = (), makefile: str | None = None,
    *, file_targets: Sequence[str] = (), scratch: Path | None = None, moment: int | None = None,
) -> dict[str, Any]:
    assert isinstance(workspace, Path)
    if not workspace.is_dir():
        raise ValueError(f"workspace is not a directory: {workspace}")
    if len(targets) > MAX_TARGETS or len(file_targets) > MAX_PLANTS:
        raise ValueError(f"at most {MAX_TARGETS} targets and {MAX_PLANTS} file targets")
    for target in (*targets, *file_targets):
        if len(target) > MAX_NAME_CHARS or not TARGET_NAME.fullmatch(target):
            raise ValueError(f"unsupported target name: {target!a}")
    if makefile is not None and not (TARGET_NAME.fullmatch(makefile) and (workspace / makefile).is_file()):
        raise ValueError(f"makefile is not a file inside the workspace: {makefile!a}")
    allowed = frozenset(file_targets)
    base = ("MAKE=true", *(("-f", makefile) if makefile is not None else ()))
    errors: list[dict[str, str]] = []
    rows: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="rs-make-shadow-", dir=scratch) as raw:
        copy = Path(raw).resolve() / "workspace"
        if copy.is_relative_to(workspace.resolve()):
            raise ValueError("the temporary directory must be outside the workspace")
        try:
            _copy_workspace(workspace, copy, errors)
            rules = _parse_database(runner((*base, "-p", "-q"), copy)[1])
            roots = list(dict.fromkeys(targets)) or [name for name in DEFAULT_TARGETS if name in rules]
            if not roots:
                raise ProbeFault(makefile or "Makefile", "no_verifier_targets")
            for root in roots:
                stamp = time.time_ns() if moment is None else moment
                rows.extend(_probe_root(runner, copy, base, root, rules, allowed, stamp))
        except ProbeFault as fault:
            errors.append({"subject": fault.subject, "reason": fault.reason})
    errors.extend({"subject": row["target"], "reason": "make_failed"} for row in rows if row["verdict"] == "error")
    errors.sort(key=lambda item: (item["subject"], item["reason"]))
    findings = sum(row["finding"] for row in rows)
    assert (rows or errors) and len(rows) <= MAX_TARGETS * MAX_PLANTS
    return {
        "schema": SCHEMA, "ok": bool(rows) and not findings and not errors,
        "targets_checked": len(rows), "findings": findings, "targets": rows, "errors": errors,
    }


def format_text(report: Mapping[str, Any]) -> str:
    counts = (report["targets_checked"], report["findings"], len(report["errors"]))
    lines = ["Make target shadow: {} targets, {} findings, {} errors".format(*counts)]
    lines.extend(
        f"{row['verdict'].upper()} {row['target']} root={row['root']} role={row['role']} "
        f"declared={row['declared']} phony={row['phony']} exists={row['exists']} "
        f"baseline={row['baseline']} shadow={row['shadow']}"
        for row in report["targets"]
    )
    lines.extend(f"INCOMPLETE {item['subject']!a}: {item['reason']}" for item in report["errors"])
    return "\n".join(lines)


def _timeout(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not 0 < value <= MAX_TIMEOUT:
        raise argparse.ArgumentTypeError(f"must be above 0 and at most {MAX_TIMEOUT:g} seconds")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.make_target_shadow",
        description=(
            "Copy a workspace to a disposable directory, create a file with the name of each Make "
            "verifier target and of each target it depends on, and ask make in dry-run mode which "
            "recipes still run. A target that is not .PHONY can skip its recipe and exit 0 when "
            "such a file exists. Make runs no recipe, but it does evaluate shell functions and "
            "recipe lines that start with + in the copy. The .git directory is not copied."
        ),
    )
    parser.add_argument("workspace", type=Path, help="directory that holds the verifier makefile")
    parser.add_argument("--target", action="append", default=[], metavar="NAME",
                        help="target the verifier invokes, repeatable; default: the defined targets of "
                             + ", ".join(DEFAULT_TARGETS))
    parser.add_argument("--file-target", action="append", default=[], metavar="NAME",
                        help="target that builds a file of its own name, repeatable: no file is created "
                             "for it and it is not a finding")
    parser.add_argument("--makefile", metavar="PATH", help="makefile path relative to the workspace")
    parser.add_argument("--make", default="make", help="GNU make executable")
    parser.add_argument("--timeout", type=_timeout, default=DEFAULT_TIMEOUT, help="seconds for each make call")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 on a finding or an incomplete inspection")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def main(
    argv: Sequence[str] | None = None, *, runner: Runner | None = None,
    scratch: Path | None = None, moment: int | None = None,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(
            args.workspace, runner or make_runner(args.make, args.timeout), args.target,
            args.makefile, file_targets=args.file_target, scratch=scratch, moment=moment,
        )
        text = (canon(report) if args.json else format_text(report)) + "\n"
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    sys.stdout.write(text)
    return int(args.strict and not report["ok"])


DST_TIME_NS = 1_700_000_000 * 10**9
DST_RULES = {
    "check": Rule(False, False, ("lint", "test")), "lint": Rule(True, True, ()),
    "test": Rule(False, True, ("build",)), "build": Rule(False, True, ()),
    "stamp": Rule(False, True, ("src/app.py",)), "verify": Rule(False, True, ("stamp",)),
}
DST_MAKEFILE = (
    ".PHONY: lint\nlint: forced\n\truff check\nforced: FORCE\n\techo forced\nFORCE:\n"
    "test: build\n\tpytest -q\nbuild: | out\n\tpip install .\nout:\n\tmkdir -p $@\nsub:\n\t$(MAKE) -C missing test\n"
)


def _dst_database(rules: Mapping[str, Rule]) -> str:
    recipe = "#  commands to execute (from `Makefile', line 1):"
    lines = [
        "# Variables", "", "define DECOY", "# Files", "", "decoy:", recipe, "endef", "", "# Files", "",
        "# Not a target:", ".c.o:", "#  commands to execute (built-in):", "\t$(COMPILE.c) $<", "",
    ]
    for name, rule in rules.items():
        lines.append(f"{name}: {' '.join(rule.prerequisites)}".rstrip())
        lines.extend(["#  Phony target (prerequisite of .PHONY)."] if rule.phony else [])
        lines.extend([recipe, f"\techo {name}", "\t", "\tfake: line"] if rule.recipe else [])
        lines.append("")
    lines.extend(("# files hash-table stats:", "", "late: decoy", recipe, "\techo late"))
    return "\n".join(lines)


def _dst_fake(
    rules: Mapping[str, Rule], call: int = 0, fault: tuple[int, str] | ProbeFault | None = None
) -> Runner:
    calls = [0]

    def newer(left: Path, right: Path) -> bool:
        return left.exists() and right.exists() and left.stat().st_mtime_ns > right.stat().st_mtime_ns

    def run(args: Sequence[str], cwd: Path) -> tuple[int, str]:
        calls[0] += 1
        assert args[0] == "MAKE=true" and not (cwd / ".git").exists()
        if fault is not None and calls[0] == call:
            if isinstance(fault, ProbeFault):
                raise fault
            return fault
        if "-p" in args:
            return 1, _dst_database(rules)
        goal = args[-1]
        assert tuple(args[-3:-1]) == ("-n", "--debug=b") and (cwd / "latest").is_symlink()
        if goal not in rules:
            return (0 if (cwd / goal).exists() else 2), "make: Nothing to be done."
        names = [goal, *_prerequisite_targets(rules, goal)]
        remade: set[str] = set()
        for _ in names:
            for name in names:
                needs = rules[name].prerequisites
                stale = remade & set(needs) or any(newer(cwd / item, cwd / name) for item in needs)
                if rules[name].phony or stale or not (cwd / name).exists():
                    remade.add(name)
        return 0, "\n".join(f"  Must remake target `{name}'." for name in sorted(remade))

    return run


def _dst_workspace(root: Path, name: str, makefile: str = "test:\n\tpytest -q\n") -> Path:
    workspace = root / name
    files = {".git/HEAD": "ref: refs/heads/main\n", "Makefile": makefile, "src/app.py": "VALUE = 1\n", "stamp": ""}
    (workspace / "build").mkdir(parents=True)
    for relative, text in files.items():
        (workspace / relative).parent.mkdir(exist_ok=True)
        (workspace / relative).write_text(text, encoding="utf-8")
    (workspace / "latest").symlink_to("src/app.py")
    os.utime(workspace / "stamp", ns=(DST_TIME_NS, DST_TIME_NS - 10**10))
    for path in (workspace / "src" / "app.py", workspace / "build", workspace / "src", workspace):
        os.utime(path, ns=(DST_TIME_NS, DST_TIME_NS))
    return workspace


def _dst_snapshot(workspace: Path) -> list[tuple[str, int, int]]:
    paths = [workspace, *sorted(workspace.rglob("*"))]
    assert len(paths) <= 64
    return [(str(path), path.lstat().st_mode, path.lstat().st_mtime_ns) for path in paths]


def _dst_verdicts(report: Mapping[str, Any]) -> list[tuple[str, str, str]]:
    return [(row["root"], row["target"], row["verdict"]) for row in report["targets"]]


def _dst_main(argv: Sequence[str], **options: Any) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv, **options)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_simulated(root: Path, scratch: Path) -> None:
    workspace = _dst_workspace(root, "simulated")
    before = _dst_snapshot(workspace)
    probe = partial(build_report, workspace, _dst_fake(DST_RULES), scratch=scratch, moment=DST_TIME_NS + 1)
    report = probe()
    assert canon(report) == canon(probe())
    assert _dst_verdicts(report) == [
        ("check", "check", "no_recipe"), ("check", "build", "shadowed"), ("check", "lint", "ok"),
        ("check", "test", "shadowable"), ("lint", "lint", "ok"), ("test", "test", "shadowable"),
        ("test", "build", "shadowed"), ("verify", "verify", "shadowable"), ("verify", "stamp", "shadowable"),
    ]
    assert not report["ok"] and report["findings"] == 6 and not report["errors"]
    assert report["targets"][4]["phony"] and report["targets"][3]["shadow"] == "skips"
    again = probe(("stamp", "verify"))["targets"][2]
    assert again["exists"] and again["baseline"] == "runs" and again["role"] == "prerequisite"
    allowed = probe(("verify", "test", "verify"), file_targets=("stamp", "build"))
    assert allowed["findings"] == 1 and _dst_verdicts(allowed) == [
        ("verify", "verify", "ok"), ("verify", "stamp", "file_target"),
        ("test", "test", "shadowable"), ("test", "build", "file_target"),
    ]
    missing = probe(("deploy", "docs/site"))["targets"]
    assert [(row["declared"], row["baseline"], row["verdict"]) for row in missing] == [
        (False, "error", "shadowable"), (False, "error", "shadowable"),
    ]
    phony = {name: Rule(True, rule.recipe, rule.prerequisites) for name, rule in DST_RULES.items()}
    fixed = build_report(workspace, _dst_fake(phony), scratch=scratch, moment=DST_TIME_NS + 1)
    assert fixed["ok"] and fixed["findings"] == 0 and fixed["targets_checked"] == 9
    assert {row["verdict"] for row in fixed["targets"]} == {"ok", "no_recipe"}
    assert _dst_snapshot(workspace) == before and not any(scratch.iterdir())


def _dst_faults(root: Path, scratch: Path) -> None:
    workspace = _dst_workspace(root, "faults")
    fake = _dst_fake(DST_RULES)
    cases = (
        (1, (0, "garbage"), (), ("make", "make_database_unreadable"), 0),
        (2, ProbeFault("make", "make_timeout"), (), ("make", "make_timeout"), 0),
        (3, (2, ""), ("lint",), ("lint", "make_failed"), 1),
        (5, ProbeFault("make", "make_output_limit"), ("lint", "test"), ("make", "make_output_limit"), 1),
    )
    for call, fault, targets, expected, rows in cases:
        report = build_report(workspace, _dst_fake(DST_RULES, call, fault), targets, scratch=scratch)
        assert [(item["subject"], item["reason"]) for item in report["errors"]] == [expected]
        assert not report["ok"] and report["targets_checked"] == rows
    empty = build_report(workspace, _dst_fake({"all": Rule(True, True, ())}), scratch=scratch)
    assert empty["errors"] == [{"subject": "Makefile", "reason": "no_verifier_targets"}]
    with patch.object(sys.modules[__name__], "MAX_ENTRIES", 2):
        capped = build_report(workspace, fake, scratch=scratch)
    assert capped["errors"] == [{"subject": ".", "reason": "workspace_entry_limit"}]
    outside = root / "outside.txt"
    outside.write_text("keep\n", encoding="utf-8")
    os.utime(outside, ns=(DST_TIME_NS, DST_TIME_NS - 10**10))
    (workspace / "stamp").unlink()
    (workspace / "stamp").symlink_to(outside)
    os.mkfifo(workspace / "pipe")
    unsafe = build_report(workspace, fake, ("stamp",), scratch=scratch)
    assert [(item["subject"], item["reason"]) for item in unsafe["errors"]] == [
        ("pipe", "special_file_not_copied"), ("stamp", "shadow_path_unsafe"),
    ]
    assert outside.stat().st_mtime_ns == DST_TIME_NS - 10**10 and not any(scratch.iterdir())
    blocked = build_report(workspace, fake, ("src/app.py/x",), scratch=scratch)
    assert {"subject": "src/app.py/x", "reason": "shadow_not_plantable"} in blocked["errors"]
    bad = ((("-B",), None), (("a=b",), None), (("../x",), None), (("x",) * 17, None), ((), "../Makefile"), ((), "absent.mk"))
    for targets, makefile in bad:
        with suppress(ValueError):
            build_report(workspace, fake, targets, makefile, scratch=scratch)
            raise AssertionError((targets, makefile))


def _dst_cli(root: Path, scratch: Path) -> None:
    workspace = str(_dst_workspace(root, "cli"))
    run = partial(_dst_main, runner=_dst_fake(DST_RULES), scratch=scratch, moment=DST_TIME_NS + 1)
    code, output, errors = _dst_main(("--help",))
    assert code == 0 and errors == "" and "--file-target" in output and "--strict" in output
    target = root / "nested" / "report.json"
    code, output, errors = run((workspace, "--json", "--strict", "--out", str(target)))
    assert code == 1 and errors == "" and output == target.read_text(encoding="utf-8")
    assert output == canon(json.loads(output)) + "\n" and json.loads(output)["findings"] == 6
    code, output, errors = run((workspace, "--makefile", "Makefile"))
    assert code == 0 and output.startswith("Make target shadow: 9 targets, 6 findings, 0 errors\n")
    assert "SHADOWABLE test root=test role=requested" in output
    assert run((workspace, "--target", "verify", "--file-target", "stamp", "--strict"))[0] == 0
    for argv in ((), (str(root / "absent"),), (workspace, "--timeout", "nan"), (workspace, "--timeout", "0"),
                 (workspace, "--target", "a=b"), (workspace, "--makefile", "../Makefile")):
        code, output, errors = run(argv)
        assert code == 2 and output == "" and "error:" in errors
    for name, body in (("sleeper", "exec sleep 5\n"), ("noisy", "echo 0123456789\n")):
        (root / name).write_text("#!/bin/sh\n" + body, encoding="utf-8")
        (root / name).chmod(0o755)
    with patch.object(sys.modules[__name__], "MAX_OUTPUT_BYTES", 4):
        faults = (("sleeper", "0.05", "make_timeout"), ("noisy", "5", "make_output_limit"), ("absent", "5", "make_not_runnable"))
        for name, timeout, reason in faults:
            argv = (workspace, "--make", str(root / name), "--timeout", timeout, "--json", "--strict")
            code, output, errors = _dst_main(argv)
            assert code == 1 and errors == ""
            assert json.loads(output)["errors"] == [{"subject": name, "reason": reason}]


def _dst_real(root: Path) -> None:
    try:
        code, version = make_runner("make", 5.0)(("--version",), root)
    except ProbeFault:
        return
    if code != 0 or not version.startswith("GNU Make 4."):
        return
    workspace = _dst_workspace(root, "real", DST_MAKEFILE)
    before = _dst_snapshot(workspace)
    argv = (str(workspace), "--json", "--target", "test", "--target", "lint")
    code, output, errors = _dst_main((*argv, "--target", "nosuch", "--strict"))
    report = json.loads(output)
    assert code == 1 and errors == "" and not report["errors"] and report["findings"] == 5
    assert _dst_verdicts(report) == [
        ("test", "test", "shadowable"), ("test", "build", "shadowed"), ("test", "out", "shadowable"),
        ("lint", "lint", "ok"), ("lint", "forced", "shadowable"), ("nosuch", "nosuch", "shadowable"),
    ]
    assert report["targets"][3]["phony"] and not report["targets"][5]["declared"]
    code, output, errors = _dst_main((*argv, "--file-target", "out", "--file-target", "FORCE"))
    assert code == 0 and errors == "" and _dst_verdicts(json.loads(output)) == [
        ("test", "test", "shadowable"), ("test", "build", "shadowed"), ("test", "out", "file_target"),
        ("lint", "lint", "ok"), ("lint", "forced", "ok"),
    ]
    assert _dst_snapshot(workspace) == before


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="rs-make-shadow-dst-", dir=root) as raw:
        base = Path(raw).resolve()
        scratch = base / "scratch"
        scratch.mkdir()
        _dst_simulated(base, scratch)
        _dst_faults(base, scratch)
        _dst_cli(base, scratch)
        _dst_real(base)
    args = build_parser().parse_args(("workspace",))
    assert (args.target, args.file_target, args.makefile, args.out) == ([], [], None, None)
    assert args.make == "make" and args.timeout == DEFAULT_TIMEOUT and not (args.strict or args.json)


if __name__ == "__main__":
    raise SystemExit(main())
