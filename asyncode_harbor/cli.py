from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence

from .schema import ISOLATION_PROFILES, PROTOCOLS, catalog_summary, load_catalog, load_source


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="asyncode_harbor")
    commands = parser.add_subparsers(dest="command", required=True)
    inspect = commands.add_parser("inspect")
    inspect.add_argument("--source", required=True)
    inspect.add_argument("--json", action="store_true")
    generate = commands.add_parser("generate")
    source = generate.add_mutually_exclusive_group(required=True)
    source.add_argument("--source")
    source.add_argument("--fixture-sample", action="store_true")
    generate.add_argument("--protocol", choices=PROTOCOLS, required=True)
    generate.add_argument("--isolation-profile", choices=ISOLATION_PROFILES, required=True)
    generate.add_argument("--task-id")
    generate.add_argument("--out", required=True)
    smoke = commands.add_parser("docker-smoke")
    smoke.add_argument("--protocol", action="append", choices=PROTOCOLS)
    smoke.add_argument("--control", action="append", choices=("oracle", "nop", "spoof"))
    commands.add_parser("sim")
    return parser


def _inspect(source: str, as_json: bool) -> int:
    summary = catalog_summary(load_source(source))
    if as_json:
        print(json.dumps(summary, indent=2, sort_keys=True))
        return 0
    print(f"release: {summary['release']}")
    print(f"tasks: {summary['task_count']}")
    print(f"scenarios: {summary['scenario_count']}")
    print(f"protocols: {', '.join(summary['protocols'])}")
    for task in summary["tasks"]:
        print(f"{task['task_id']}\t{task['repository']}")
    return 0


def _generate(args: argparse.Namespace) -> int:
    from .builder import generate_bundle

    catalog = load_catalog(args.source, fixture_sample=args.fixture_sample)
    task = catalog.select(args.task_id)
    result = generate_bundle(task, args.protocol, args.isolation_profile, args.out)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "inspect":
            return _inspect(args.source, args.json)
        if args.command == "generate":
            return _generate(args)
        if args.command == "docker-smoke":
            from .docker_smoke import main as smoke_main
            flags = [flag for protocol in args.protocol or [] for flag in ("--protocol", protocol)]
            flags += [flag for control in args.control or [] for flag in ("--control", control)]
            return smoke_main(flags)
        if args.command == "sim":
            from .sim import main as sim_main
            return sim_main()
        parser.error(f"unsupported command: {args.command}")
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    return 2
