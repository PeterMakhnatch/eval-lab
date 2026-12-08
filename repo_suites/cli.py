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
    "analyze": "analyze",
    "audit": "audit",
    "run": "runner",
    "monitor": "monitor",
    "store": "store",
    "control-room": "control_room",
    "compare": "compare",
    "blame": "blame",
    "econ": "economics",
    "replay": "replay",
    "health": "health",
    "search": "search",
    "harbor-export": "harbor_export",
    "matrix": "matrix",
    "budget": "budget",
    "export-data": "export_data",
    "doctor": "doctor",
    "diff-runs": "diff_runs",
    "drift": "drift",
    "triage": "triage",
    "prune": "prune",
    "compare-models": "compare_models",
    "audit-digest": "audit_digest",
    "seat-stats": "seat_stats",
    "coord-graph": "coord_graph",
    "regressions": "regressions",
    "bundle-stats": "bundle_stats",
    "cli-parity": "cli_parity",
    "outliers": "outliers",
    "flaky": "flaky",
    "wal-verify": "wal_verify",
    "sla-report": "sla_report",
    "prompt-budget": "prompt_budget",
    "cost-forecast": "cost_forecast",
    "trace-diff": "trace_diff",
    "seed-audit": "seed_audit",
    "gate-timing": "gate_timing",
    "coverage-matrix": "coverage_matrix",
    "manifest-diff": "manifest_diff",
    "index-verify": "index_verify",
    "sandbox-audit": "sandbox_audit",
    "failure-taxonomy": "failure_taxonomy",
    "retention-plan": "retention_plan",
    "eval-snapshot": "eval_snapshot",
    "suite-linter": "suite_linter",
    "probe-calibration": "probe_calibration",
    "verify-report": "verify_report",
}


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


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        if not args:
            raise UsageError("expected generate, sim, docker-smoke, analyze, audit, run, monitor, store, or control-room")
        command, rest = args[0], args[1:]
        if command == "generate":
            return _generate(rest)
        if command in MODULES:
            module = importlib.import_module("." + MODULES[command], __package__)
            result = module.main(rest)
            return int(result or 0)
        raise UsageError(f"unknown command: {command}")
    except (UsageError, OSError, ValueError, AssertionError, ImportError) as exc:
        message = " ".join(str(exc).splitlines())
        print(f"error: {message}", file=sys.stderr)
        return 2
