from __future__ import annotations

import argparse
import ast
import io
import json
import re
import sys
import tomllib
from collections.abc import Mapping, Sequence
from contextlib import redirect_stdout
from dataclasses import replace
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
from typing import Any, TypedDict
from unittest.mock import patch

from . import builder, spec
from .rt_common import canon, normalize_claim, path_owned, paths_overlap

SCHEMA = 1
MAX_SUITES = 128
MAX_PROMPT_CHARS = 200_000
OUTPUT_TEST = "tests/test_outputs.py"
TOKEN_PATTERN = re.compile(r"st-[0-9a-f]{40}\Z")
PROMPT_TOKEN = re.compile(r"\b(?:SEAT_TOKENS?|RS_SEAT_TOKEN)\b|\bst-[0-9a-f]{40}\b", re.I)
HANDOFF_KEYS = ("contract", "contract_path", "event_path", "schema", "pin")


class Finding(TypedDict):
    task: str
    code: str
    location: str


class Report(TypedDict):
    schema: int
    ok: bool
    suites_checked: int
    findings_count: int
    findings: list[Finding]


class SuiteLint:
    def __init__(self, task: str, findings: list[Finding]) -> None:
        self.task = task
        self.findings = findings

    def require(self, passed: bool, code: str, location: str) -> None:
        if not passed:
            self.findings.append({"task": self.task, "code": code, "location": location})


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites.suite_linter")
    parser.add_argument("--task", help="lint only the named suite")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 if lint findings exist")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _roles(lint: SuiteLint, content: spec.TaskContent) -> None:
    seats = set(content.seats)
    lint.require(set(content.instructions) == seats, "prompt-roles", "instructions")
    lint.require(set(content.role_paths) == seats, "ownership-roles", "role_paths")
    lint.require(set(content.contribution) == seats, "contribution-roles", "contribution")
    for seat in content.seats:
        prompt = content.instructions.get(seat, "")
        location = f"instructions/{seat}.md"
        lint.require(0 < len(prompt.strip()) <= MAX_PROMPT_CHARS, "prompt-empty-or-large", location)
        lint.require(not PROMPT_TOKEN.search(prompt), "prompt-token", location)
        paths = content.role_paths.get(seat, ())
        lint.require(bool(paths), "ownership-empty", seat)
        lint.require(all(path in prompt for path in paths), "prompt-owned-paths", location)
        lint.require(bool(content.contribution.get(seat)), "contribution-empty", seat)


def _ownership(lint: SuiteLint, content: spec.TaskContent) -> None:
    owned: list[tuple[str, str]] = []
    for seat in content.seats:
        paths = content.role_paths.get(seat, ())
        lint.require(len(set(paths)) == len(paths), "ownership-duplicate", seat)
        for path in paths:
            if normalize_claim(path) != path:
                lint.require(False, "ownership-path", seat)
                continue
            lint.require(not any(paths_overlap(path, other) for _, other in owned), "ownership-overlap", path)
            lint.require(
                not any(paths_overlap(path, p) for p in content.protected_prefixes if p),
                "ownership-protected", path,
            )
            owned.append((seat, path))
    for key in HANDOFF_KEYS:
        if key not in content.expect:
            continue
        path = content.expect[key]
        valid = isinstance(path, str) and normalize_claim(path) == path and not path.endswith("/")
        if not valid:
            lint.require(False, "handoff-path", f"expect.{key}")
            continue
        owners = [seat for seat, prefix in owned if path_owned(path, (prefix,))]
        lint.require(len(owners) == 1, "handoff-owner", f"expect.{key}")
        lint.require(
            path in content.seed_files or any(path in files for files in content.gold_files.values()),
            "handoff-missing", f"expect.{key}",
        )
        lint.require(
            bool(owners) and all(path in content.instructions.get(seat, "") for seat in owners),
            "handoff-prompt", f"expect.{key}",
        )
        if key == "contract_path":
            lint.require(
                all(path in content.instructions.get(seat, "") for seat in content.seats),
                "handoff-peer-prompt", f"expect.{key}",
            )


def _has_code(nodes: Sequence[ast.stmt]) -> bool:
    return any(
        not isinstance(node, ast.Pass)
        and not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant))
        for node in nodes
    )


def _test_source(text: str, discovery: bool) -> bool:
    if not text.strip() or len(text) > spec.MAX_FILE_CHARS:
        return False
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return False
    if not discovery:
        return _has_code(tree.body)
    return any(
        isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name.startswith("test") and _has_code(node.body)
        for node in ast.walk(tree)
    )


def _option(argv: tuple[str, ...], flag: str, default: str) -> str:
    if flag not in argv:
        return default
    index = argv.index(flag) + 1
    return argv[index] if index < len(argv) else ""


def _targets(check: spec.Check, files: Mapping[str, str]) -> tuple[bool, tuple[str, ...]]:
    argv = check.argv
    if argv[1:4] == ("-m", "unittest", "discover"):
        directory = _option(argv, "-s", ".").rstrip("/")
        pattern = _option(argv, "-p", "test*.py")
        return True, tuple(sorted(
            path for path in files
            if (directory == "." or path.startswith(directory + "/"))
            and fnmatchcase(PurePosixPath(path).name, pattern)
        ))
    return False, tuple(arg for arg in argv[1:] if arg.endswith(".py") and arg in files)


def _hidden(lint: SuiteLint, content: spec.TaskContent) -> None:
    hidden = content.hidden_files
    files = dict(content.seed_files)
    for gold in content.gold_files.values():
        files.update(gold)
    files.update(hidden)
    lint.require(bool(hidden), "hidden-files-empty", "hidden_files")
    lint.require(bool(content.checks), "hidden-checks-empty", "checks")
    covered: set[str] = set()
    checked: set[tuple[str, bool]] = set()
    for check in content.checks:
        discovery, targets = _targets(check, files)
        location = f"checks.{check.name}"
        lint.require(bool(targets), "check-target-missing", location)
        for path in targets:
            if path not in hidden:
                continue
            covered.add(path)
            if (path, discovery) not in checked:
                lint.require(_test_source(hidden[path], discovery), "hidden-test-empty-or-invalid", path)
                checked.add((path, discovery))
    lint.require(bool(covered), "hidden-check-uncovered", "checks")
    for path in hidden:
        if PurePosixPath(path).name.startswith("test") and path.endswith(".py"):
            lint.require(path in covered, "hidden-test-uncovered", path)
    if OUTPUT_TEST in files:
        lint.require(_test_source(files[OUTPUT_TEST], True), "output-test-empty-or-invalid", OUTPUT_TEST)
    lint.require(_test_source(content.gates_py, False), "gate-empty-or-invalid", "tests/gates.py")


def _metadata_matches(content: spec.TaskContent, mode: str, profile: str, data: dict[str, Any]) -> bool:
    seats = spec.seats_for(content, mode)
    network = spec.NETWORK_MODES[profile]
    metadata = {
        "suite": "repo-suites", "task": content.name, "mode": mode,
        "comms_mode": spec.COMMS_MODES[mode], "seats": len(seats),
    }
    if mode == "silent":
        metadata["allow_push"] = False
    if profile != spec.DEFAULT_PROFILE:
        metadata["profile"] = profile
    return (
        data.get("schema_version") == "1.4"
        and data.get("task") == {"name": f"repo-suites/{spec.task_dir_name(content, mode)}", "description": content.title}
        and data.get("metadata") == metadata
        and type(data["metadata"]["seats"]) is int
        and data.get("agents") == {seat: {} for seat in seats}
        and data.get("artifacts") == ["/logs/world/events.jsonl", "/logs/world/repo.bundle", "/logs/world/state.json"]
        and data.get("verifier") == {
            "timeout_sec": content.verifier_timeout_sec,
            "environment_mode": spec.VERIFIER_MODES[profile], "network_mode": network,
            "collect": [{"command": "python3 -m repo_suites.rt_hub close", "service": "main", "timeout_sec": 60.0}],
        }
        and data.get("agent") == {"timeout_sec": content.agent_timeout_sec, "network_mode": network}
        and data.get("environment") == {"network_mode": network, "env": {"COMPOSE_BAKE": "false"}}
    )


def _metadata(lint: SuiteLint, content: spec.TaskContent, mode: str) -> None:
    for profile in spec.PROFILES:
        location = f"{mode}/{profile}/task.toml"
        try:
            data = tomllib.loads(builder._render_toml(content, mode, profile))
            valid = _metadata_matches(content, mode, profile, data)
        except (AssertionError, KeyError, ValueError, TypeError):
            valid = False
        lint.require(valid, "metadata-schema", location)


def _tokens(lint: SuiteLint, content: spec.TaskContent, mode: str, seen: set[str]) -> None:
    seats = spec.seats_for(content, mode)
    tokens = builder.seat_tokens(content, mode, builder.DEFAULT_TOKEN_SEED)
    lint.require(set(tokens) == set(seats), "token-seats", mode)
    for seat in seats:
        token = tokens.get(seat, "")
        location = f"{mode}/{seat}"
        lint.require(bool(TOKEN_PATTERN.fullmatch(token)), "token-format", location)
        lint.require(token not in seen, "token-collision", location)
        seen.add(token)
    if set(tokens) == set(seats):
        compose = builder._compose_with_tokens(seats, mode, tokens)
        for seat in seats:
            token = tokens[seat]
            lint.require(
                compose.count(f'SEAT_TOKEN: "{token}"') == 1,
                "token-assignment", f"{mode}/{seat}",
            )


def _bounded(content: spec.TaskContent) -> bool:
    return (
        len(content.seats) <= 8 and len(content.modes) <= len(spec.MODES)
        and len(content.checks) <= 16 and len(content.protected_prefixes) <= spec.MAX_FILES
        and all(len(table) <= 8 for table in (content.instructions, content.role_paths, content.gold_files, content.contribution))
        and all(len(paths) <= 32 for paths in content.role_paths.values())
        and all(len(table) <= spec.MAX_FILES for table in (content.seed_files, content.hidden_files, *content.gold_files.values()))
        and all(len(prompt) <= MAX_PROMPT_CHARS for prompt in content.instructions.values())
    )


def _lint_content(lint: SuiteLint, content: spec.TaskContent, tokens: set[str]) -> None:
    if not _bounded(content):
        lint.require(False, "content-bound", "task")
        return
    _roles(lint, content)
    _ownership(lint, content)
    _hidden(lint, content)
    try:
        content.validate()
    except (AssertionError, ValueError, SyntaxError, KeyError, TypeError):
        lint.require(False, "content-contract", "task")
    for mode in content.modes:
        if mode in spec.MODES:
            _tokens(lint, content, mode, tokens)
            _metadata(lint, content, mode)


def lint_all(task: str | None = None, *, contents: Sequence[spec.TaskContent] | None = None) -> Report:
    source = builder.all_contents() if contents is None else contents
    assert 0 < len(source) <= MAX_SUITES
    selected = sorted((c for c in source if task is None or c.name == task), key=lambda c: c.name)
    if not selected:
        raise ValueError(f"unknown suite: {task}")
    findings: list[Finding] = []
    names: set[str] = set()
    tokens: set[str] = set()
    for content in selected:
        lint = SuiteLint(content.name, findings)
        lint.require(content.name not in names, "duplicate-suite", "task")
        names.add(content.name)
        _lint_content(lint, content, tokens)
    findings.sort(key=lambda row: (row["task"], row["code"], row["location"]))
    return {"schema": SCHEMA, "ok": not findings, "suites_checked": len(selected),
            "findings_count": len(findings), "findings": findings}


def format_text(report: Report) -> str:
    lines = ["Repo suites static linter"]
    for finding in report["findings"]:
        lines.append(f"FAIL {finding['task']} {finding['code']} {finding['location']}")
    lines.append(f"ok={report['ok']} suites_checked={report['suites_checked']} findings_count={report['findings_count']}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = lint_all(args.task)
        text = (canon(report) if args.json else format_text(report)) + "\n"
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    sys.stdout.write(text)
    return int(args.strict and not report["ok"])


def _capture(argv: Sequence[str]) -> tuple[int, str]:
    stream = io.StringIO()
    with redirect_stdout(stream):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, stream.getvalue()


def _assert_fault(content: spec.TaskContent, expected_code: str) -> None:
    report = lint_all(contents=(content,))
    assert not report["ok"] and report["findings_count"] == len(report["findings"])
    assert expected_code in {finding["code"] for finding in report["findings"]}
    assert report == lint_all(contents=(content,))


def _dst_faults(content: spec.TaskContent) -> spec.TaskContent:
    missing = replace(content, hidden_files={})
    _assert_fault(missing, "check-target-missing")
    _assert_fault(replace(content, checks=()), "hidden-checks-empty")
    empty = replace(content, hidden_files={**content.hidden_files, OUTPUT_TEST: "\n"})
    _assert_fault(empty, "output-test-empty-or-invalid")
    seat, peer = content.seats[:2]
    prompt = replace(content, instructions={**content.instructions, seat: content.instructions[seat] + "\n{{SEAT_TOKEN}}\n"})
    _assert_fault(prompt, "prompt-token")
    broken = replace(content, expect={**content.expect, "contract_path": "missing/handoff.py"})
    _assert_fault(broken, "handoff-owner")
    overlap = replace(content, role_paths={**content.role_paths, peer: content.role_paths[seat]})
    _assert_fault(overlap, "ownership-overlap")
    with patch.object(builder, "seat_tokens", side_effect=lambda c, m, s: dict.fromkeys(spec.seats_for(c, m), "st-" + "0" * 40)):
        _assert_fault(content, "token-collision")
    with patch.object(builder, "_render_toml", return_value="schema_version = 'invalid'\n"):
        _assert_fault(content, "metadata-schema")
    return prompt


def _dst_cli(root: Path, content: spec.TaskContent, fault: spec.TaskContent) -> None:
    code, help_text = _capture(["--help"])
    assert code == 0 and all(flag in help_text for flag in ("--task", "--json", "--strict", "--out"))
    args = ["--task", content.name, "--json"]
    output = root / "suite-linter.json"
    code, text = _capture([*args, "--strict", "--out", str(output)])
    report = json.loads(text)
    assert code == 0 and report["ok"] and report["suites_checked"] == 1
    assert text == canon(report) + "\n" == output.read_text(encoding="utf-8")
    assert _capture(args) == (0, text)
    with patch.object(builder, "all_contents", return_value=(fault,)):
        code, faulty = _capture([*args, "--strict"])
        assert code == 1 and not json.loads(faulty)["ok"]
        assert _capture(args) == (0, faulty)


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    contents = builder.all_contents()
    clean = lint_all(contents=contents)
    assert clean["ok"] and clean["suites_checked"] == len(contents) > 1, clean
    assert clean["findings_count"] == 0 and not clean["findings"]
    assert clean == lint_all(contents=tuple(reversed(contents)))
    content = next(c for c in contents if "contract_path" in c.expect)
    fault = _dst_faults(content)
    _dst_cli(root, content, fault)


if __name__ == "__main__":
    raise SystemExit(main())
