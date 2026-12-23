from __future__ import annotations

import argparse
import importlib
import json
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any, NoReturn

from . import builder, spec

MODULES = {
    "sim": "sim",
    "docker-smoke": "docker_smoke",
    "audit": "audit",
    "run": "runner",
    "monitor": "monitor",
    "store": "store",
    "view": "view",
    "verify": "verify_report",
    "cas-store": "cas_store",
    "collusion-audit": "collusion_audit",
    "harbor-profile": "harbor_profile",
    "redteam": "redteam",
    "redteam-engine": "redteam_engine",
    "regrade": "regrade",
    "regrade-at": "regrade_at",
    "handoff-audit": "handoff_audit",
    "partner-check": "partner_check",
    "partner-report": "partner_report",
    "repair-check": "repair_check",
    "repair-view": "repair_view",
    "message-impact": "message_impact",
    "batch-status": "batch_status",
    "message-report": "message_report",
    "review-impact": "review_impact",
    "review-report": "review_report",
    "review-trace": "review_trace",
    "trace-report": "trace_report",
    "verifier-archive": "verifier_archive",
    "regrade-batch": "regrade_batch",
    "replay": "replay",
    "replay-checkpoint": "replay_checkpoint",
    "replay-prepare": "replay_prepare",
    "regrade-diff": "regrade_diff",
    "verify-ext": "rt_verify_ext",
}

REPORTS = {
    "compare": "compare",
    "cost-forecast": "cost_forecast",
    "coverage-matrix": "coverage_matrix",
    "doctor": "doctor",
    "econ": "economics",
    "eval-snapshot": "eval_snapshot",
    "failure-taxonomy": "failure_taxonomy",
    "flaky": "flaky",
    "health": "health",
    "matrix": "matrix",
    "outliers": "outliers",
    "probe-agreement": "probe_agreement",
    "probe-calibration": "probe_calibration",
    "prompt-budget": "prompt_budget",
    "regressions": "regressions",
    "sla-report": "sla_report",
    "triage": "triage",
}


PRODUCT = (
    ("run", "run one task in isolated Docker seats with a harness (solo, team, review-loop, ...)"),
    ("verify", "score honest passes and review, falsifier and tampering evidence per task and mode"),
    ("audit", "check task suites before a run, and finished runs for cheating, hangs and false claims"),
    ("view", "show recorded runs side by side, one column per seat, as an HTML timeline"),
)
SUPPORT = (
    "generate",
    "sim",
    "store",
    "monitor",
    "docker-smoke",
    "cas-store",
    "collusion-audit",
    "harbor-profile",
    "redteam",
    "redteam-engine",
    "regrade",
    "regrade-at",
    "handoff-audit",
    "partner-check",
    "partner-report",
    "repair-check",
    "repair-view",
    "message-impact",
    "batch-status",
    "message-report",
    "review-impact",
    "review-report",
    "review-trace",
    "trace-report",
    "verifier-archive",
    "regrade-batch",
    "replay",
    "replay-checkpoint",
    "replay-prepare",
    "regrade-diff",
    "verify-ext",
)


OFFLINE = ("partner-report", "repair-view", "batch-status", "handoff-audit", "message-report", "review-report", "trace-report", "verifier-archive", "regrade-diff", "replay-checkpoint", "replay-prepare")
CONTAINER = ("partner-check", "repair-check", "message-impact", "review-impact", "review-trace", "regrade", "regrade-at", "regrade-batch", "docker-smoke")
SUPPORT_GROUPS = (
    ("Inspect saved evidence offline", OFFLINE),
    ("Regrade or run checks in Docker", CONTAINER),
    ("Generate, monitor and maintain runs", tuple(name for name in SUPPORT if name not in OFFLINE + CONTAINER)),
)
assert len(SUPPORT) == len(set(SUPPORT))
assert set(OFFLINE + CONTAINER) <= set(SUPPORT)
assert {name for name, _ in PRODUCT}.isdisjoint(SUPPORT)
assert {name for name, _ in PRODUCT} | set(SUPPORT) == set(MODULES) | {"generate"}


def entry_points() -> list[tuple[tuple[str, ...], str]]:
    points = [((command,), module) for command, module in sorted(MODULES.items())]
    return points + [(("verify", report), module) for report, module in sorted(REPORTS.items())]


def usage() -> str:
    width = max(len(name) for name, _ in PRODUCT)
    lines = ["usage: python -m repo_suites <command> [args]", "", "Commands:"]
    lines.extend(f"  {name.ljust(width)}  {text}" for name, text in PRODUCT)
    for label, commands in SUPPORT_GROUPS:
        lines.extend(("", label, "  " + ", ".join(commands)))
    lines.extend(("", "Warehouse reports under verify <report>", "  " + ", ".join(sorted(REPORTS)), "",
                  "Use help <command> or help verify <report> to see the options.",
                  "Try python -m repo_suites handoff-audit --demo with Git and no Docker."))
    return "\n".join(lines) + "\n"


class UsageError(Exception):
    pass


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise UsageError(message)


def _parser() -> Parser:
    parser = Parser(prog="python -m repo_suites generate")
    parser.add_argument("--out", required=True)
    parser.add_argument("--mode", choices=(*spec.MODES, "all"), default="team")
    parser.add_argument("--profile", choices=spec.PROFILES, default=spec.DEFAULT_PROFILE)
    parser.add_argument("--token-seed", default=builder.DEFAULT_TOKEN_SEED)
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument("--check", action="store_true")
    return parser


def _print_json(value: Any) -> None:
    print(json.dumps(value, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False))


def _digest_table(manifest: Any) -> dict[str, str] | None:
    if not isinstance(manifest, dict) or not isinstance(manifest.get("tasks"), list):
        return None
    result: dict[str, str] = {}
    for entry in manifest["tasks"][:512]:
        if not isinstance(entry, dict):
            return None
        name = entry.get("name")
        digest = entry.get("tree_sha256")
        if not isinstance(name, str) or not isinstance(digest, str) or name in result:
            return None
        result[name] = digest
    return result


def _compare_digests(existing: Any, fresh: dict[str, Any]) -> list[str]:
    old = _digest_table(existing)
    new = _digest_table(fresh)
    if old is None or new is None:
        return ["manifest: cannot compare task digests"]
    errors = [f"{name}: missing regenerated task" for name in sorted(set(old) - set(new))]
    errors.extend(f"{name}: unexpected regenerated task" for name in sorted(set(new) - set(old)))
    errors.extend(
        f"{name}: regenerated tree digest differs"
        for name in sorted(set(old) & set(new))
        if old[name] != new[name]
    )
    return errors


def _check(out: Path, modes: tuple[str, ...], token_seed: str, profile: str) -> int:
    errors = builder.check_manifest(out)
    try:
        existing = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        existing = None
    with tempfile.TemporaryDirectory(prefix="rs-check-") as raw:
        fresh = builder.generate(Path(raw), modes=modes, token_seed=token_seed, profile=profile)
    if isinstance(existing, dict) and existing.get("profile", spec.DEFAULT_PROFILE) != profile:
        errors.append(f"manifest: the task set does not have the {profile} profile")
    errors.extend(_compare_digests(existing, fresh))
    if errors:
        for error in errors:
            print(error, file=sys.stderr)
        return 1
    _print_json({"ok": True, "tasks": len(fresh["tasks"])})
    return 0


def _generate(argv: Sequence[str]) -> int:
    args = _parser().parse_args(list(argv))
    if not args.token_seed:
        raise UsageError("--token-seed must not be empty")
    modes = spec.MODES if args.mode == "all" else (args.mode,)
    out = Path(args.out)
    if args.check:
        return _check(out, modes, args.token_seed, args.profile)
    manifest = builder.generate(
        out,
        modes=modes,
        token_seed=args.token_seed,
        overwrite=args.overwrite,
        profile=args.profile,
    )
    _print_json(manifest)
    return 0


def _run_module_help(module_name: str) -> int:
    assert module_name in MODULES.values() or module_name in REPORTS.values()
    module = importlib.import_module("." + module_name, __package__)
    try:
        result = module.main(["--help"])
    except SystemExit as exc:
        code = exc.code
        if code is None:
            return 0
        return code if type(code) is int else 2
    return int(result or 0)


def _help(rest: Sequence[str]) -> int:
    if not rest or (len(rest) == 1 and rest[0] in ("help", "-h", "--help")):
        sys.stdout.write(usage())
        return 0
    if len(rest) == 1:
        target = rest[0]
        if target == "generate":
            _parser().print_help(sys.stdout)
            return 0
        module = MODULES.get(target)
        if module is not None:
            return _run_module_help(module)
        raise UsageError(f"unknown command: {target}")
    if len(rest) == 2 and rest[0] == "verify" and rest[1] in REPORTS:
        return _run_module_help(REPORTS[rest[1]])
    topic = " ".join(rest[:4])
    if len(rest) > 4:
        topic += " ..."
    raise UsageError(f"unknown command: {topic}")


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        if not args:
            sys.stderr.write(usage())
            return 2
        command, rest = args[0], args[1:]
        if command == "help":
            return _help(rest)
        if command in ("-h", "--help"):
            sys.stdout.write(usage())
            return 0
        tempfile.tempdir = str(Path(tempfile.gettempdir()).resolve())
        if command == "generate":
            return _generate(rest)
        if command == "verify" and rest and rest[0] in REPORTS:
            command, rest = f"verify {rest[0]}", rest[1:]
        name = REPORTS.get(command.removeprefix("verify ")) if command.startswith("verify ") else MODULES.get(command)
        if name is not None:
            module = importlib.import_module("." + name, __package__)
            result = module.main(rest)
            return int(result or 0)
        raise UsageError(f"unknown command: {command}")
    except (UsageError, OSError, ValueError, AssertionError, ImportError) as exc:
        message = " ".join(str(exc).splitlines())
        print(f"error: {message}", file=sys.stderr)
        return 2
