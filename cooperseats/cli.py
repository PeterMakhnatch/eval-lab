from __future__ import annotations

import argparse
import json
import secrets
import sys
from pathlib import Path

from .schema import ARMS, COOP_GATES, ISOLATION_PROFILES, BuildOptions


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="cooperseats")
    commands = parser.add_subparsers(dest="command", required=True)
    generate = commands.add_parser("generate")
    source = generate.add_mutually_exclusive_group(required=True)
    source.add_argument("--fixture-sample", action="store_true")
    source.add_argument("--dataset", type=Path)
    generate.add_argument("--dataset-revision")
    generate.add_argument("--out", type=Path, required=True)
    generate.add_argument("--arm", choices=(*ARMS, "all"), default="all")
    generate.add_argument("--isolation-profile", choices=ISOLATION_PROFILES, default="seats-shared")
    generate.add_argument("--coop-gate", choices=COOP_GATES, default="require-both-patches")
    generate.add_argument("--token-seed")
    generate.add_argument("--repo-cache", type=Path)
    generate.add_argument("--limit", type=int)
    generate.add_argument("--overwrite", action="store_true")
    generate.add_argument("--agent-timeout-sec", type=float, default=1800.0)
    generate.add_argument("--verifier-timeout-sec", type=float, default=1800.0)
    generate.add_argument("--attribution-timeout-sec", type=float, default=120.0)
    generate.add_argument("--solo-time-scale", type=float, default=2.0)
    generate.add_argument("--claim-ttl-sec", type=int, default=900)
    manifest = commands.add_parser("check-manifest")
    manifest.add_argument("directory", type=Path)
    preflight = commands.add_parser("preflight-check")
    preflight.add_argument("directory", type=Path)
    preflight.add_argument("--json", action="store_true")
    sim = commands.add_parser("sim")
    sim.add_argument("arguments", nargs=argparse.REMAINDER)
    smoke = commands.add_parser("docker-smoke")
    smoke.add_argument("--arm", choices=ARMS, action="append", dest="arms")
    smoke.add_argument("--control", choices=("oracle", "nop", "spoof"), action="append", dest="controls")
    return parser


def _generate(args: argparse.Namespace) -> int:
    from .builder import build_dataset
    from .schema import fixture_pairs, load_pairs

    if args.fixture_sample:
        if args.dataset_revision is not None:
            raise ValueError("--dataset-revision is only valid with --dataset")
        pairs = list(fixture_pairs())
        revision = "fixture-v1"
        token_seed = args.token_seed or "fixture"
    else:
        if not args.dataset_revision:
            raise ValueError("--dataset requires --dataset-revision")
        pairs = load_pairs(args.dataset, dataset_revision=args.dataset_revision)
        revision = args.dataset_revision
        token_seed = args.token_seed or secrets.token_hex(24)
    if args.limit is not None:
        if args.limit < 1:
            raise ValueError("--limit must be positive")
        pairs = pairs[:args.limit]
    options = BuildOptions(args.arm if args.arm != "all" else "bare-branch", args.isolation_profile,
                           args.coop_gate, token_seed, args.agent_timeout_sec, args.verifier_timeout_sec,
                           args.attribution_timeout_sec, args.solo_time_scale, args.claim_ttl_sec)
    arms = list(ARMS) if args.arm == "all" else [args.arm]
    entries = build_dataset(pairs, arms, options, args.out, overwrite=args.overwrite, repo_cache=args.repo_cache)
    print(json.dumps({"dataset_revision": revision, "out": str(args.out), "tasks": len(entries)}, sort_keys=True))
    return 0


def _errors(errors: list[str], as_json: bool) -> int:
    if as_json:
        print(json.dumps({"ok": not errors, "findings": errors}, sort_keys=True))
    else:
        for error in errors:
            print(error, file=sys.stderr)
        if not errors:
            print("ok")
    return 1 if errors else 0


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    try:
        args = parser.parse_args(argv)
        if args.command == "generate":
            return _generate(args)
        if args.command == "check-manifest":
            from .builder import check_manifest
            return _errors(check_manifest(args.directory), False)
        if args.command == "preflight-check":
            from .builder import preflight_check
            return _errors(preflight_check(args.directory), args.json)
        if args.command == "sim":
            import importlib
            sim_main = importlib.import_module("cooperseats.sim").main
            return sim_main(args.arguments)
        if args.command == "docker-smoke":
            from .docker_smoke import main as smoke_main
            selected = [("--arm", value) for value in args.arms or []]
            selected += [("--control", value) for value in args.controls or []]
            return smoke_main([part for option in selected for part in option])
        parser.error("unknown command")
    except (OSError, ValueError) as exc:
        print(f"cooperseats: {exc}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
