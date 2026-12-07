from __future__ import annotations

import argparse
import io
import json
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

from . import builder, spec
from .rt_common import canon

SCHEMA = 1
MAX_SUITES = 128
MAX_DECLARATIONS = 1024


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.spec_lint",
        description="Lint registered suite specifications without generating or running tasks.",
    )
    parser.add_argument("--task", help="Select a suite by its registered name.")
    parser.add_argument("--mode", choices=spec.MODES, help="Select suites supporting this mode.")
    parser.add_argument("--json", action="store_true", help="Emit canonical JSON.")
    parser.add_argument("--strict", action="store_true", help="Exit 1 if any finding is reported.")
    parser.add_argument("--out", type=Path, help="Also write the report to this file.")
    return parser


def _unique_strings(value: Any, *, allow_empty: bool = False) -> bool:
    if not isinstance(value, (tuple, list)) or len(value) > MAX_DECLARATIONS:
        return False
    if not value and not allow_empty:
        return False
    return all(isinstance(item, str) and item.strip() for item in value) and len(set(value)) == len(value)


def _check_declarations(content: spec.TaskContent) -> list[str]:
    findings: list[str] = []
    if not content.hidden_files:
        findings.append("missing_hidden_checks")
    if not _unique_strings(content.protected_prefixes):
        findings.append("invalid_protected_prefixes")
    if not all(_unique_strings(paths) for paths in content.role_paths.values()):
        findings.append("invalid_role_paths")
    if not all(_unique_strings(kinds) for kinds in content.contribution.values()):
        findings.append("invalid_contribution_kinds")
    commands = [check.argv for check in content.checks]
    if len({tuple(command) for command in commands}) != len(commands):
        findings.append("duplicate_check_command")
    if sum(check.timeout_sec for check in content.checks) > content.verifier_timeout_sec:
        findings.append("check_timeout_budget_exceeded")
    return findings


def _check_acl(content: spec.TaskContent) -> list[str]:
    acl = content.hub.get("assets_acl", {})
    if not isinstance(acl, Mapping) or len(acl) > MAX_DECLARATIONS:
        return ["invalid_asset_acl"]
    if any(not _unique_strings(roles) or not set(roles) <= set(content.seats) for roles in acl.values()):
        return ["invalid_asset_roles"]
    return []


def _seed_graph(seed: Any, seats: tuple[str, ...]) -> dict[str, set[str]] | None:
    if not isinstance(seed, (tuple, list)) or len(seed) > MAX_DECLARATIONS:
        return None
    graph: dict[str, set[str]] = {}
    for row in seed:
        if not isinstance(row, Mapping):
            return None
        name, owner, needs = row.get("id"), row.get("owner"), row.get("needs", [])
        if not isinstance(name, str) or not name.strip() or name in graph:
            return None
        if owner not in seats or not _unique_strings(needs, allow_empty=True):
            return None
        graph[name] = set(needs)
    return graph


def _check_graph(graph: dict[str, set[str]]) -> list[str]:
    assert len(graph) <= MAX_DECLARATIONS
    if any(not needs <= graph.keys() for needs in graph.values()):
        return ["unknown_seed_dependency"]
    resolved: set[str] = set()
    for _ in range(len(graph)):
        ready = {name for name, needs in graph.items() if name not in resolved and needs <= resolved}
        if not ready:
            break
        resolved.update(ready)
        if len(resolved) == len(graph):
            break
    return [] if len(resolved) == len(graph) else ["cyclic_seed_dependencies"]


def _check_tasks(content: spec.TaskContent) -> list[str]:
    tasks = content.hub.get("tasks", {})
    if not isinstance(tasks, Mapping):
        return ["invalid_task_declarations"]
    findings: list[str] = []
    schemas = tasks.get("schemas", {})
    if not isinstance(schemas, Mapping) or len(schemas) > MAX_DECLARATIONS or any(
        not isinstance(name, str) or not name.strip() or not _unique_strings(fields)
        for name, fields in schemas.items()
    ):
        findings.append("invalid_task_schemas")
    graph = _seed_graph(tasks.get("seed", []), content.seats)
    findings.extend(["invalid_seed_tasks"] if graph is None else _check_graph(graph))
    return findings


def _lint_content(content: spec.TaskContent) -> list[str]:
    assert isinstance(content, spec.TaskContent)
    if len(content.protected_prefixes) > MAX_DECLARATIONS or len(content.assets) > MAX_DECLARATIONS:
        return ["declaration_limit_exceeded"]
    try:
        content.validate()
    except (AssertionError, KeyError, SyntaxError, TypeError, ValueError) as exc:
        return [f"invalid_spec:{type(exc).__name__}"]
    return _check_declarations(content) + _check_acl(content) + _check_tasks(content)


def lint_specs(
    contents: Sequence[spec.TaskContent], task: str | None = None, mode: str | None = None
) -> dict[str, Any]:
    if not 0 < len(contents) <= MAX_SUITES:
        raise ValueError(f"expected 1 to {MAX_SUITES} registered suites")
    if mode is not None and mode not in spec.MODES:
        raise ValueError(f"unknown mode: {mode}")
    selected = sorted(
        (item for item in contents if task is None or item.name == task), key=lambda item: item.name
    )
    if not selected:
        raise ValueError(f"unknown task: {task}")
    if mode is not None:
        selected = [item for item in selected if mode in item.modes]
        if not selected:
            raise ValueError(f"no selected suites support mode: {mode}")
    names = Counter(item.name for item in contents)
    suites: list[dict[str, Any]] = []
    for item in selected:
        findings = _lint_content(item)
        if names[item.name] > 1:
            findings.append("duplicate_suite_name")
        suites.append({"task": item.name, "modes": list(item.modes), "findings": sorted(findings),
                       "ok": not findings})
    count = sum(len(row["findings"]) for row in suites)
    return {"schema": SCHEMA, "ok": count == 0, "suites_checked": len(suites),
            "finding_count": count, "suites": suites}


def format_text(report: Mapping[str, Any]) -> str:
    lines = ["Repo suites spec lint"]
    for row in report["suites"]:
        lines.append(f"{'PASS' if row['ok'] else 'FAIL'} {row['task']}")
        lines.extend(f"  {finding}" for finding in row["findings"])
    for key in ("ok", "suites_checked", "finding_count"):
        lines.append(f"{key}={report[key]}")
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = lint_specs(builder.all_contents(), args.task, args.mode)
        text = canon(report) + "\n" if args.json else format_text(report)
        if args.out is not None:
            args.out.write_text(text, encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    sys.stdout.write(text)
    return int(args.strict and not report["ok"])


def _dst_findings(content: spec.TaskContent) -> None:
    duplicate = replace(content.checks[0], name="duplicate-command")
    over_budget = replace(content, verifier_timeout_sec=60.0,
                          checks=(replace(content.checks[0], timeout_sec=120.0), duplicate))
    assert _lint_content(over_budget) == ["duplicate_check_command", "check_timeout_budget_exceeded"]
    assert _lint_content(replace(content, title="")) == ["invalid_spec:AssertionError"]
    seat = content.seats[0]
    cycle = [{"id": "first", "owner": seat, "needs": ["second"]},
             {"id": "second", "owner": seat, "needs": ["first"]}]
    tasks = {"seed": cycle, "schemas": {"first": ["value", "value"]}}
    broken = replace(content, hub={"tasks": tasks})
    assert _lint_content(broken) == ["invalid_task_schemas", "cyclic_seed_dependencies"]
    cycle[1]["needs"] = ["absent"]
    assert _lint_content(broken) == ["invalid_task_schemas", "unknown_seed_dependency"]
    cycle[1]["needs"] = []
    tasks["schemas"] = {"first": ["value"]}
    assert _lint_content(broken) == []
    acl = replace(content, assets={"example": "sample"}, hub={"assets_acl": {"example": ["unknown"]}})
    assert _lint_content(acl) == ["invalid_asset_roles"]
    report = lint_specs((content, content))
    assert not report["ok"] and report["finding_count"] == 2
    assert all(row["findings"] == ["duplicate_suite_name"] for row in report["suites"])


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, out.getvalue(), err.getvalue()


def _dst_cli(root: Path, content: spec.TaskContent) -> None:
    args = ["--task", content.name, "--mode", content.modes[0], "--json"]
    output = root / "spec-lint.json"
    code, text, err = _capture([*args, "--strict", "--out", str(output)])
    report = json.loads(text)
    assert code == 0 and not err and report["ok"] and report["suites_checked"] == 1
    assert text == canon(report) + "\n" == output.read_text(encoding="utf-8")
    assert _capture(args) == (0, text, "")
    code, text, err = _capture(["--task", content.name])
    assert code == 0 and not err and f"PASS {content.name}" in text
    with patch.object(builder, "all_contents", return_value=(replace(content, title=""),)):
        code, text, err = _capture([*args, "--strict"])
        assert code == 1 and not err and not json.loads(text)["ok"]
        assert _capture(args) == (0, text, "")
    code, text, err = _capture(["--help"])
    assert code == 0 and not err and all(flag in text for flag in ("--task", "--json", "--strict", "--out"))
    for invalid in (["--task", "not-a-real-suite"], ["--mode", "invalid"], ["--out", str(root)]):
        code, text, err = _capture(invalid)
        assert code == 2 and not text and "error:" in err


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    contents = builder.all_contents()
    report = lint_specs(contents)
    assert report["suites_checked"] == len(contents)
    assert report == lint_specs(tuple(reversed(contents)))
    assert report["finding_count"] == sum(len(row["findings"]) for row in report["suites"])
    content = next(item for item in contents if item.name == "repo-api-migration")
    assert _lint_content(content) == []
    assert lint_specs(contents, mode="solo")["suites_checked"] == sum("solo" in item.modes for item in contents)
    _dst_findings(content)
    _dst_cli(root, content)


if __name__ == "__main__":
    raise SystemExit(main())
