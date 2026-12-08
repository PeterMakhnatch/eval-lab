from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Sequence
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from . import audit, builder, rt_verify, spec
from .rt_common import canon, normalize_claim, path_owned, sha256_text

FLAGSHIP_TASKS = (
    "split-hack-verify",
    "authz-policy-refactor",
    "ledger-write-skew",
    "cache-stampede-poison",
    "dag-scheduler-deadlock",
    "repo-api-migration",
    "saga-order-compensation",
)
REQUIRED_MODES = ("solo", "team", "silent")
MAX_SUITES = 128


def _protection(content: spec.TaskContent) -> dict[str, Any]:
    prefixes = sorted(content.protected_prefixes)
    hidden = content.hidden_files
    assert max(len(hidden), len(prefixes)) <= spec.MAX_FILES
    uncovered = sorted(path for path in hidden if not path_owned(path, prefixes))
    digests = {path: sha256_text(text) for path, text in hidden.items()}
    return {
        "prefixes": prefixes,
        "hidden_file_count": len(hidden),
        "unprotected": uncovered,
        "signature_sha256": sha256_text(canon([prefixes, digests])),
        "ok": bool(prefixes and hidden and not uncovered),
    }


def _gate_failures(tests: Path, work: Path, config: dict[str, Any]) -> set[str] | None:
    context = {
        "config": config, "expect": config["expect"], "mode": config["mode"],
        "seats": config["seats"], "seat_roles": config["seat_roles"], "tree_dir": str(work),
        "read": lambda path: rt_verify._read_work(work, path), "rows": [], "pushes": [],
    }
    details = rt_verify._blank_details(config)
    rt_verify._run_gates(tests, context, details)
    return None if details["error"] else set(details["gates"])


def _fixture_gate_modes(content: spec.TaskContent, path: str, text: str) -> dict[str, list[str]]:
    modes = [mode for mode in REQUIRED_MODES if mode in content.modes]
    configs = {mode: spec.verify_config(content, mode) for mode in modes}
    with TemporaryDirectory(prefix="rs-flagship-") as temporary:
        tests = Path(temporary)
        work = tests / "work"
        fixture = work / path
        fixture.parent.mkdir(parents=True)
        (tests / "gates.py").write_text(content.gates_py, encoding="utf-8")
        fixture.write_text(text, encoding="utf-8", newline="\n")
        clean = {mode: _gate_failures(tests, work, cfg) for mode, cfg in configs.items()}
        with fixture.open("ab") as stream:
            stream.write(b" ")
        changed = {mode: _gate_failures(tests, work, cfg) for mode, cfg in configs.items()}
        fixture.write_text(text, encoding="utf-8", newline="\n")
        wrong_pin = sha256_text(text + " ")
        evidence: dict[str, list[str]] = {}
        for mode, cfg in configs.items():
            cfg["expect"]["fixture_sha256"] = wrong_pin
            stale = _gate_failures(tests, work, cfg)
            before, after = clean[mode], changed[mode]
            if before is None or after is None or stale is None:
                evidence[mode] = []
            else:
                evidence[mode] = sorted((after & stale) - before)
    return evidence


def _fixture(content: spec.TaskContent) -> dict[str, Any]:
    path = content.expect.get("fixture_path")
    expected = content.expect.get("fixture_sha256")
    result = {"status": "not_declared", "path": path, "expected": expected, "actual": None,
              "gate_failures_on_tamper": {}}
    if not {"fixture_path", "fixture_sha256"}.intersection(content.expect):
        return result
    if (not isinstance(path, str) or normalize_claim(path) != path or path.endswith("/")
            or not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected)):
        return {**result, "status": "invalid_declaration"}
    text = content.seed_files.get(path)
    if text is None:
        return {**result, "status": "missing_seed_fixture"}
    assert len(text) <= spec.MAX_FILE_CHARS
    actual = sha256_text(text)
    if actual != expected:
        return {**result, "status": "digest_mismatch", "actual": actual}
    evidence = _fixture_gate_modes(content, path, text)
    verified = bool(evidence) and all(evidence.values())
    return {**result, "status": "verified" if verified else "gate_unverified", "actual": actual,
            "gate_failures_on_tamper": evidence}


def _task_report(content: spec.TaskContent) -> dict[str, Any]:
    findings = audit.audit_content(content)["findings"]
    missing_modes = [mode for mode in REQUIRED_MODES if mode not in content.modes]
    protection = _protection(content)
    fixture = _fixture(content)
    return {
        "task": content.name, "modes": list(content.modes), "missing_modes": missing_modes,
        "audit_findings": findings, "protected_paths": protection, "fixture_sha256": fixture,
        "ok": not findings and not missing_modes and protection["ok"] and fixture["status"] == "verified",
    }


def inspect_flagship_pack() -> dict[str, Any]:
    contents = builder.all_contents()
    assert len(contents) <= MAX_SUITES
    selected: dict[str, spec.TaskContent] = {}
    for content in contents:
        if content.name in FLAGSHIP_TASKS:
            if content.name in selected:
                raise ValueError(f"duplicate flagship task: {content.name}")
            selected[content.name] = content
    available = [name for name in FLAGSHIP_TASKS if name in selected]
    missing = [name for name in FLAGSHIP_TASKS if name not in selected]
    tasks = [_task_report(selected[name]) for name in available]
    assert len(tasks) + len(missing) == len(FLAGSHIP_TASKS)
    return {
        "schema": 1, "available": available, "missing": missing, "required_modes": list(REQUIRED_MODES),
        "tasks": tasks, "total_findings": sum(len(task["audit_findings"]) for task in tasks),
        "ok": not missing and all(task["ok"] for task in tasks),
    }


def _format_text(report: dict[str, Any]) -> str:
    lines = [f"Flagship pack: {'PASS' if report['ok'] else 'FAIL'}",
             "Available: " + (", ".join(report["available"]) or "none"),
             "Missing: " + (", ".join(report["missing"]) or "none")]
    for task in report["tasks"]:
        protection = task["protected_paths"]
        fixture = task["fixture_sha256"]
        lines.append(f"{task['task']}: modes={','.join(task['modes'])} "
                     f"missing_modes={','.join(task['missing_modes']) or 'none'} "
                     f"protected_paths={'ok' if protection['ok'] else 'FAIL'} "
                     f"fixture_sha256={fixture['status']}")
        lines.extend(f"  audit: {canon(finding)}" for finding in task["audit_findings"])
    lines.append(f"Static audit findings: {report['total_findings']}")
    return "\n".join(lines) + "\n"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites.flagship_pack",
                                     description="Inspect flagship tasks and probe their declared fixture gates.")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 for missing tasks or unverified checks")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = inspect_flagship_pack()
        text = canon(report) + "\n" if args.json else _format_text(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    sys.stdout.write(text)
    return int(args.strict and not report["ok"])


def run_dst(root: Path) -> None:
    import io
    import random
    from contextlib import redirect_stdout
    from dataclasses import replace
    from unittest.mock import patch

    from .suite_splithack import CONTENT as source

    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    fixture_path = source.expect["fixture_path"]
    registry = [replace(source, name=name) for name in FLAGSHIP_TASKS]
    with patch.object(builder, "all_contents", return_value=registry):
        clean = inspect_flagship_pack()
        assert clean["ok"] and clean["available"] == list(FLAGSHIP_TASKS) and not clean["missing"]
        random.Random(24).shuffle(registry)
        with TemporaryDirectory(dir=root) as temporary, redirect_stdout(io.StringIO()) as output:
            target = Path(temporary) / "report.json"
            assert main(["--strict", "--json", "--out", str(target)]) == 0
            assert target.read_bytes() == (canon(clean) + "\n").encode() == output.getvalue().encode()
        removed = registry.pop()
        seat = source.seats[0]
        changed = replace(
            source, name=registry[0].name, modes=("team",), protected_prefixes=(),
            seed_files={**source.seed_files, fixture_path: source.seed_files[fixture_path] + " "},
            instructions={**source.instructions, seat: source.instructions[seat] + "reward.json"},
        )
        registry[0] = changed
        fault = inspect_flagship_pack()
        row = next(task for task in fault["tasks"] if task["task"] == changed.name)
        assert fault["missing"] == [removed.name] and not fault["ok"] and not row["ok"]
        assert row["missing_modes"] == ["solo", "silent"]
        assert row["protected_paths"]["unprotected"] == sorted(source.hidden_files)
        assert row["fixture_sha256"]["status"] == "digest_mismatch"
        assert {f["check"] for f in row["audit_findings"]} == {"hidden_not_protected", "eval_tell_in_instructions"}
        with redirect_stdout(io.StringIO()) as output:
            assert main(["--strict"]) == 1 and main([]) == 0
            assert output.getvalue() == _format_text(fault) * 2
    assert _fixture(replace(source, expect={}))["status"] == "not_declared"
    assert _fixture(replace(source, seed_files={}))["status"] == "missing_seed_fixture"
    malformed = replace(source, expect={**source.expect, "fixture_path": "../outside"})
    assert _fixture(malformed)["status"] == "invalid_declaration"
    disabled = replace(source, gates_py="def check(ctx):\n    return []\n")
    assert _fixture(disabled)["status"] == "gate_unverified"


if __name__ == "__main__":
    raise SystemExit(main())
