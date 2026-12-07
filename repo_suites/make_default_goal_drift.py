from __future__ import annotations

import argparse
import json
import os
import re
import tempfile
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict, dataclass
from io import StringIO
from pathlib import Path
from typing import Any

from . import make_target_shadow as probe
from .make_target_shadow import ProbeFault, Runner, make_runner
from .rt_common import canon

SCHEMA = 1
MAX_MAKEFILES = 128
MAX_PARSE_EVENTS = 4_096
MAX_SOURCE_BYTES = 4 << 20
FLAGS = ("--debug=v,j", "--print-data-base")
GOALS = "\nUpdating goal targets....\n"
CONSIDER = re.compile(r"^ *Considering target file '([^'\n]+)'\.$", re.MULTILINE)
CHILD = re.compile(r"^Putting child \S+ \(([^)\n]+)\) PID [0-9]+ on the chain\.$", re.MULTILINE)
LOAD = re.compile(r"^Reading makefile '([^'\n]+)'", re.MULTILINE)
SOURCE = re.compile(r"# (?:override|makefile) \(from '([^'\n]+)', line [0-9]+\)")
EVENT = re.compile(r"^rs-default-goal:(enter|leave):([0-9]{1,3}):([^\n]*)$", re.MULTILINE)


@dataclass(frozen=True)
class Invocation:
    exit_code: int | None = None
    target_reached: bool = False
    recipe_ran: bool = False


@dataclass(frozen=True)
class Selection:
    goal: str
    files: tuple[str, ...]
    source: str | None


def _name(value: str) -> str:
    if len(value) > probe.MAX_NAME_CHARS or not probe.TARGET_NAME.fullmatch(value):
        raise argparse.ArgumentTypeError(f"expected a relative make name, got {value!a}")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.make_default_goal_drift",
        description="Compare GNU make with no goal against an explicit verifier target. "
        "Recipes execute in separate disposable workspace copies without .git. This is not a sandbox; "
        "use trusted makefiles and recipes only. Recursive goal traces are not attributed.",
    )
    parser.add_argument("workspace", type=Path, help="directory containing the makefile")
    parser.add_argument("--target", type=_name, default="verify", help="declared verifier target (default: verify)")
    parser.add_argument("--recipe-target", type=_name, help="target that starts the verifier process if --target is an alias")
    parser.add_argument("--makefile", type=_name, help="makefile path relative to the workspace (GNU make -f)")
    parser.add_argument("--make", default="make", help="GNU make executable")
    parser.add_argument("--timeout", type=probe._timeout, default=probe.DEFAULT_TIMEOUT, help="seconds per make call")
    parser.add_argument("--strict", action="store_true", help="exit 1 for drift or incomplete evidence")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="also write the report to this path")
    return parser


def _fresh(workspace: Path, copy: Path) -> None:
    errors: list[dict[str, str]] = []
    probe._copy_workspace(workspace, copy, errors)
    if errors:
        raise ProbeFault(errors[0]["subject"], errors[0]["reason"])


def _variable(database: str, name: str) -> tuple[str, str]:
    match = re.search(rf"^(#[^\n]*)\n{re.escape(name)}\s*[:+?]?= ([^\n]*)$", database, re.MULTILINE)
    if match is None:
        raise ProbeFault(name, "missing_make_variable")
    return match[1], match[2]


def _selection(output: str, goal: str) -> Selection:
    start = output.rfind("\n# Make data base, printed on ")
    variables = output.find("\n# Variables\n", start)
    end = output.find("\n# variable set hash-table stats:", variables)
    if not 0 <= start < variables < end:
        raise ProbeFault("bare", "missing_make_database")
    database = output[variables:end]
    origin, _ = _variable(database, ".DEFAULT_GOAL")
    _, loaded = _variable(database, "MAKEFILE_LIST")
    names = loaded.split(maxsplit=MAX_MAKEFILES)
    if not 0 < len(names) <= MAX_MAKEFILES:
        raise ProbeFault("bare", "makefile_list_limit")
    read_names = {Path(m[1]).as_posix() for m in LOAD.finditer(output, 0, output.index(GOALS))}
    files = tuple(dict.fromkeys(Path(name).as_posix() for name in names))
    if not all(name in read_names and probe.TARGET_NAME.fullmatch(name) for name in files):
        raise ProbeFault("bare", "unsupported_makefile_list")
    explicit = SOURCE.fullmatch(origin)
    source = Path(explicit[1]).as_posix() if explicit else None
    if source is not None and source not in files or source is None and origin != "# makefile":
        raise ProbeFault("bare", "unresolved_default_origin")
    return Selection(goal, files, source or (files[0] if len(files) == 1 else None))


def _invoke(
    runner: Runner, cwd: Path, options: tuple[str, ...], target: str, recipe: str, bare: bool,
) -> tuple[Invocation, Selection | None]:
    args = options if bare else (*options, target)
    code, output = runner(args, cwd)
    if len(output) > probe.MAX_OUTPUT_BYTES:
        raise ProbeFault("make", "make_output_limit")
    trace = output.partition("\n# GNU Make ")[0]
    if GOALS not in trace:
        if code:
            return Invocation(code), None
        raise ProbeFault("make", "missing_goal_trace")
    if output.count(GOALS) != 1:
        raise ProbeFault("make", "ambiguous_goal_trace")
    start = trace.index(GOALS) + len(GOALS)
    goal = CONSIDER.match(trace, start)
    if goal is None or not bare and goal[1] != target:
        raise ProbeFault("make", "unexpected_goal_trace")
    reached = any(m[1] == target for m in CONSIDER.finditer(trace, start))
    ran = any(m[1] == recipe for m in CHILD.finditer(trace, start))
    result = Invocation(code, reached, ran)
    return result, _selection(output, goal[1]) if bare and code == 0 else None


def _instrument(cwd: Path, selection: Selection) -> None:
    assert 0 < len(selection.files) <= MAX_MAKEFILES
    seen: set[Path] = set()
    for index, name in enumerate(selection.files):
        path = (cwd / name).resolve()
        if not path.is_relative_to(cwd) or not path.is_file() or path in seen:
            raise ProbeFault(name, "makefile_not_local_or_not_unique")
        seen.add(path)
        info = path.stat()
        if info.st_size > MAX_SOURCE_BYTES:
            raise ProbeFault(name, "makefile_byte_limit")
        source = path.read_bytes()
        begin = f"$(info rs-default-goal:enter:{index}:$(.DEFAULT_GOAL))\n".encode()
        end = f"\n$(info rs-default-goal:leave:{index}:$(.DEFAULT_GOAL))\n".encode()
        if index == 0:
            end += b"$(error rs-default-goal parse complete)\n"
        path.write_bytes(begin + source + end)
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))


def _parse_owner(output: str, selection: Selection) -> str:
    stack: list[int] = []
    visited: set[int] = set()
    previous, owner = "", None
    for count, event in enumerate(EVENT.finditer(output), 1):
        kind, number, value = event.groups()
        index = int(number)
        if count > MAX_PARSE_EVENTS or index >= len(selection.files):
            raise ProbeFault("bare", "parse_event_limit")
        if value != previous:
            owner = stack[-1] if stack else None
            previous = value
        if kind == "enter":
            if not stack and (index != 0 or visited):
                raise ProbeFault("bare", "ambiguous_parse_root")
            visited.add(index)
            stack.append(index)
        elif not stack or stack.pop() != index:
            raise ProbeFault("bare", "unpaired_parse_events")
    if stack or owner is None or previous != selection.goal or len(visited) != len(selection.files):
        raise ProbeFault("bare", "unresolved_default_origin")
    return selection.files[owner]


def _goal_source(
    workspace: Path, copy: Path, runner: Runner, options: tuple[str, ...], selection: Selection,
) -> str:
    if selection.source is not None:
        return selection.source
    _fresh(workspace, copy)
    _instrument(copy, selection)
    code, output = runner(options, copy)
    if code != 2 or len(output) > probe.MAX_OUTPUT_BYTES:
        raise ProbeFault("bare", "incomplete_origin_probe")
    return _parse_owner(output, selection)


def build_report(
    workspace: Path, target: str = "verify", *, recipe_target: str | None = None,
    makefile: str | None = None, runner: Runner | None = None, scratch: Path | None = None,
) -> dict[str, Any]:
    workspace = workspace.resolve()
    if not workspace.is_dir():
        raise ValueError(f"workspace is not a directory: {workspace}")
    recipe = target if recipe_target is None else recipe_target
    _name(target)
    _name(recipe)
    if makefile is not None and not (workspace / _name(makefile)).is_file():
        raise ValueError(f"missing makefile: {makefile!a}")
    options = (*FLAGS, "-f", makefile) if makefile is not None else FLAGS
    run = make_runner() if runner is None else runner
    bare = explicit = Invocation()
    selection, source = None, None
    status = "incomplete"
    errors: list[str] = []
    with tempfile.TemporaryDirectory(prefix="rs-default-goal-", dir=scratch) as raw:
        root = Path(raw).resolve()
        if root.is_relative_to(workspace):
            raise ValueError("temporary directory must be outside the workspace")
        try:
            _fresh(workspace, root / "bare")
            bare, selection = _invoke(run, root / "bare", options, target, recipe, True)
            _fresh(workspace, root / "explicit")
            explicit, _ = _invoke(run, root / "explicit", options, target, recipe, False)
            if bare.exit_code != 0:
                raise ProbeFault("bare", "make_failed")
            if explicit.exit_code != 0 or not (explicit.target_reached and explicit.recipe_ran):
                raise ProbeFault("explicit", "verifier_execution_not_confirmed")
            assert selection is not None
            source = _goal_source(workspace, root / "origin", run, options, selection)
            if bare.target_reached or bare.recipe_ran:
                status = "verifier_reached"
            elif source == selection.files[0]:
                status = "other_default"
            else:
                status = "default_goal_drift"
        except ProbeFault as exc:
            errors.append(str(exc))
    return {
        "schema": SCHEMA, "status": status, "ok": status in ("verifier_reached", "other_default"),
        "target": target, "recipe_target": recipe, "default_goal": selection.goal if selection else None,
        "goal_source": source, "bare": asdict(bare), "explicit": asdict(explicit), "errors": errors,
    }


def format_text(report: dict[str, Any]) -> str:
    evidence = [f"{name}: exit={report[name]['exit_code']} target_reached={report[name]['target_reached']} "
                f"recipe_ran={report[name]['recipe_ran']}" for name in ("bare", "explicit")]
    return "\n".join((f"{report['status']}: target={report['target']} default={report['default_goal']} "
                      f"source={report['goal_source']}", *evidence, *report["errors"]))


def main(argv: Sequence[str] | None = None, *, scratch: Path | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.make:
        parser.error("--make cannot be empty")
    try:
        report = build_report(args.workspace, args.target, recipe_target=args.recipe_target, makefile=args.makefile,
                              runner=make_runner(args.make, args.timeout), scratch=scratch)
        text = canon(report) if args.json else format_text(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
        print(text)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _dst_workspace(root: Path, name: str, makefile: str, files: dict[str, str] | None = None) -> Path:
    workspace = root / name
    workspace.mkdir()
    (workspace / "Makefile").write_text(makefile, encoding="utf-8")
    extra = files or {}
    assert len(extra) <= 8
    for relative, text in extra.items():
        path = workspace / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return workspace


def _dst_main(argv: Sequence[str], scratch: Path) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv, scratch=scratch)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    assert not any(scratch.iterdir())
    return code, output.getvalue(), errors.getvalue()


def _dst_json(workspace: Path, scratch: Path, *options: str) -> tuple[int, dict[str, Any], str]:
    code, output, errors = _dst_main((str(workspace), "--json", *options), scratch)
    assert errors == "" and output == canon(json.loads(output)) + "\n"
    assert not (workspace / "receipt").exists()
    return code, json.loads(output), output


def _dst_selection(root: Path) -> None:
    included = {"goals.mk": "build:\n\t@:\n"}
    verify = "verify:\n\t@printf verify > receipt\n"
    cases = (
        ("drift", "include goals.mk\n" + verify, included, "default_goal_drift", "build", "goals.mk", False),
        ("variable", ".DEFAULT_GOAL := verify\ninclude goals.mk\n" + verify, included,
         "verifier_reached", "verify", "Makefile", True),
        ("transitive", "all: verify\n" + verify, None, "verifier_reached", "all", "Makefile", True),
        ("earlier", verify + "include goals.mk\n", included, "verifier_reached", "verify", "Makefile", True),
        ("include-alias", "include loader.mk\n" + verify,
         {"loader.mk": "include mk/alias.mk\n", "mk/alias.mk": "all: build\nbuild:\n\t@:\n"},
         "default_goal_drift", "all", "mk/alias.mk", False),
        ("primary-other", "build:\n\t@:\n" + verify, None, "other_default", "build", "Makefile", False),
        ("incidental", "build:\ninclude goals.mk\n" + verify, included, "other_default", "build", "Makefile", False),
        ("override", "include goals.mk\n.DEFAULT_GOAL := build\n" + verify, included,
         "other_default", "build", "Makefile", False),
        ("separate", "include goals.mk\n" + verify, {"goals.mk": "build:\n\t@touch verify\n"},
         "default_goal_drift", "build", "goals.mk", False),
        ("included-var", "build:; @:\ninclude goals.mk\n" + verify, {"goals.mk": ".DEFAULT_GOAL := tools\ntools:;\n"},
         "default_goal_drift", "tools", "goals.mk", False),
    )
    for name, makefile, files, status, goal, source, reached in cases:
        workspace = _dst_workspace(root, name, makefile, files)
        report = build_report(workspace)
        assert report["schema"] == 1 and report["target"] == "verify"
        assert (report["status"], report["ok"]) == (status, status != "default_goal_drift"), report
        assert (report["default_goal"], report["goal_source"]) == (goal, source), report
        assert report["bare"] == {"exit_code": 0, "target_reached": reached, "recipe_ran": reached}
        assert report["explicit"] == {"exit_code": 0, "target_reached": True, "recipe_ran": True}
        assert report["errors"] == [] and not (workspace / "receipt").exists()
        assert (workspace / "Makefile").read_text(encoding="utf-8") == makefile
        assert not (workspace / "verify").exists()


def _dst_raise(args: Sequence[str], cwd: Path) -> tuple[int, str]:
    raise ProbeFault("make", "make_timeout")


def _dst_failures(root: Path) -> None:
    workspace = _dst_workspace(root, "fault", "verify:;\n")
    report = build_report(workspace, runner=_dst_raise)
    assert report["status"] == "incomplete" and not report["ok"] and report["errors"]
    assert report == build_report(workspace, runner=_dst_raise)
    cases = (
        ("explicit-failure", "include goals.mk\nverify:\n\t@exit 7\n", "build:\n\t@:\n"),
        ("bare-failure", "include goals.mk\nverify:\n\t@printf verify > receipt\n", "build:\n\t@exit 9\n"),
        ("missing-recipe", "include goals.mk\nverify:\n", "build:\n\t@:\n"),
        ("dry-run", "MAKEFLAGS += -n\ninclude goals.mk\nverify:\n\t@echo verify\n", "build:;\n"),
    )
    for name, makefile, include in cases:
        workspace = _dst_workspace(root, name, makefile, {"goals.mk": include})
        report = build_report(workspace)
        assert report["status"] == "incomplete" and not report["ok"] and report["errors"]
        assert not (workspace / "receipt").exists()
        if name == "explicit-failure":
            assert report["explicit"]["exit_code"] != 0 and report["bare"]["exit_code"] == 0
        elif name == "bare-failure":
            assert report["bare"]["exit_code"] != 0 and report["explicit"]["exit_code"] == 0
        else:
            assert report["explicit"]["exit_code"] == 0
            assert report["explicit"]["target_reached"] and not report["explicit"]["recipe_ran"]


def _dst_cli(root: Path, scratch: Path) -> None:
    workspace = _dst_workspace(root, "cli", "verify:;\n", {
        "Checks.mk": "include goals.mk\ncheck: tests\ntests:\n\t@printf verify > receipt\n",
        "goals.mk": "setup:;\n",
    })
    args = ("--makefile", "Checks.mk", "--target", "check", "--recipe-target", "tests")
    code, output, errors = _dst_main(("--help",), scratch)
    assert code == 0 and errors == "" and "--strict" in output and "--out" in output
    code, output, errors = _dst_main((), scratch)
    assert code == 2 and output == "" and "error:" in errors
    destination = root / "nested" / "report.json"
    code, report, output = _dst_json(workspace, scratch, *args, "--strict", "--out", str(destination))
    assert code == 1 and report["status"] == "default_goal_drift" and report["goal_source"] == "goals.mk"
    assert output == destination.read_text(encoding="utf-8")
    assert _dst_json(workspace, scratch, *args) == (0, report, output)
    code, text, errors = _dst_main((str(workspace), *args), scratch)
    assert code == 0 and not errors and "default_goal_drift" in text and "source=goals.mk" in text
    other = _dst_workspace(root, "other", "build:;\nverify:\n\t@printf verify > receipt\n")
    reached = _dst_workspace(root, "reached", "all: verify\nverify:\n\t@printf verify > receipt\n")
    assert _dst_json(other, scratch, "--strict")[0] == 0
    assert _dst_json(reached, scratch, "--strict")[0] == 0
    absent = str(root / "absent-make")
    code, report, _ = _dst_json(workspace, scratch, "--make", absent, "--strict")
    assert code == 1 and report["status"] == "incomplete" and report["errors"]


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="rs-default-goal-dst-", dir=root) as raw:
        base = Path(raw).resolve()
        scratch = base / "scratch"
        scratch.mkdir()
        _dst_selection(base)
        _dst_failures(base)
        _dst_cli(base, scratch)


if __name__ == "__main__":
    raise SystemExit(main())
