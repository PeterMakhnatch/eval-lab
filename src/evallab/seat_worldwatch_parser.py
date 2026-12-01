from __future__ import annotations

import argparse
import sys
from collections.abc import Mapping
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from evallab._seat_cli_common import (
    nonneg_int,
    positive_float,
    range_float,
    resolve_arm_targets,
)

if TYPE_CHECKING:
    from evallab.fetch import HarborBackend


def _clean_error(exc: Exception) -> int:
    print(f"harbor-audit: {' '.join(str(exc).split())}", file=sys.stderr)
    return 3


def _seat_audit_command(
    args: argparse.Namespace, root: Path, *, harbor: HarborBackend | None = None
) -> int:
    from worldwatch._audit_html import write_audit_html
    from worldwatch._cli_audit import _audit_exit_code
    from worldwatch.audit import audit_json, render_audit, run_audit
    from worldwatch.model import InputError

    try:
        report = run_audit(
            resolve_arm_targets(args.arms, root),
            split=args.split,
            stall_seconds=args.stall_seconds,
            max_unmeasured_rate=args.max_unmeasured_rate,
            alpha=args.alpha,
            margin_s=args.margin_s,
            skip_detectors=args.skip_detectors,
            skip_step_join=args.skip_step_join,
            pack=args.pack,
        )
        if args.html is not None:
            write_audit_html(args.html, report)
        print(audit_json(report) if args.json else render_audit(report, notes=args.notes))
    except (InputError, FileNotFoundError, OSError) as exc:
        return _clean_error(exc)
    except KeyboardInterrupt:
        print("harbor-audit: interrupted", file=sys.stderr)
        return 130
    return _audit_exit_code(report, args.fail_on, args.strict)


def _compare_payload(args: argparse.Namespace, report: Mapping[str, Any]) -> str:
    from worldwatch.render import render_compare, to_json

    if args.json:
        return to_json(report)
    if args.github:
        from worldwatch._render_github import render_compare_github

        return render_compare_github(report)
    return render_compare(report)


def _seat_diff_command(
    args: argparse.Namespace, root: Path, *, harbor: HarborBackend | None = None
) -> int:
    from worldwatch._cli_audit import _emit_payload, _payload_paths
    from worldwatch.compare import run_diff
    from worldwatch.model import InputError

    try:
        html_path, out = _payload_paths(args)
        report, code = run_diff(
            resolve_arm_targets(args.arms, root),
            split=args.split or len(args.arms) == 1,
            html_path=html_path,
            alpha=args.alpha,
            stall_seconds=args.stall_seconds,
            seed=args.seed,
            triad=args.triad,
        )
        _emit_payload(_compare_payload(args, report), out)
        return code
    except (InputError, FileNotFoundError, OSError) as exc:
        return _clean_error(exc)
    except KeyboardInterrupt:
        print("harbor-audit: interrupted", file=sys.stderr)
        return 130


def _seat_pace_command(
    args: argparse.Namespace, root: Path, *, harbor: HarborBackend | None = None
) -> int:
    from worldwatch._cli_audit import _emit_payload, _payload_paths
    from worldwatch._render_github import render_pace, render_pace_github
    from worldwatch.compare import run_pace
    from worldwatch.model import InputError
    from worldwatch.render import to_json

    try:
        html_path, out = _payload_paths(args)
        report, code = run_pace(
            resolve_arm_targets(args.arms, root),
            split=args.split or len(args.arms) == 1,
            html_path=html_path,
            alpha=args.alpha,
            stall_seconds=args.stall_seconds,
            seed=args.seed,
        )
        payload = to_json(report) if args.json else (
            render_pace_github(report) if args.github else render_pace(report)
        )
        _emit_payload(payload, out)
        return code
    except (InputError, FileNotFoundError, OSError) as exc:
        return _clean_error(exc)
    except KeyboardInterrupt:
        print("harbor-audit: interrupted", file=sys.stderr)
        return 130


def _register_audit_parser(seat_commands: argparse._SubParsersAction) -> None:
    audit = seat_commands.add_parser(
        "audit", help="audit integrity, comparability, health, and behavior"
    )
    audit.add_argument("arms", nargs="+", metavar="TARGET", help="trial, job, job directory, or LABEL=DIR")
    audit.add_argument("--split", action="store_true", help="make each sub-job an independently labeled arm")
    audit.add_argument("--fail-on", choices=("error", "warn", "none"), default="error")
    audit.add_argument("--strict", action="store_true", help="exit 1 for warnings unless --fail-on none")
    audit.add_argument("--notes", action="store_true", help="expand note-level findings in terminal output")
    audit.add_argument("--stall-seconds", type=positive_float, default=300.0)
    audit.add_argument("--max-unmeasured-rate", type=partial(range_float, mode="ratio"), default=0.10)
    audit.add_argument("--alpha", type=partial(range_float, mode="alpha"), default=0.05)
    audit.add_argument("--margin-s", type=partial(range_float, mode="nonnegative"), default=0.5)
    audit.add_argument("--skip-detectors", action="store_true")
    audit.add_argument("--skip-step-join", action="store_true")
    audit.add_argument("--pack", choices=("all", "core", "muster"), default="all")
    audit.add_argument("--json", action="store_true", help="emit deterministic harbor-audit/v1 JSON")
    audit.add_argument("--html", type=Path, default=None, help="write an atomic CSP-strict offline HTML report")
    audit.set_defaults(func=_seat_audit_command)


def _register_compare_parser(
    seat_commands: argparse._SubParsersAction, name: str, *, pace: bool
) -> None:
    help_text = "PACE coordination and cost decomposition" if pace else "paired trial comparison and optional PACE triad"
    sub = seat_commands.add_parser(name, help=help_text)
    sub.add_argument("arms", nargs="+", metavar="TARGET", help="job/parent directory or arm LABEL=DIR")
    sub.add_argument("--split", action="store_true", help="discover independent arms below one directory")
    sub.add_argument("--html", type=Path, default=None)
    sub.add_argument("--out", type=Path, default=None, help="write the payload or HTML report to PATH")
    sub.add_argument("--alpha", type=partial(range_float, mode="alpha"), default=0.05)
    sub.add_argument("--stall-seconds", type=positive_float, default=300.0)
    sub.add_argument("--seed", type=nonneg_int, default=0)
    sub.add_argument("--github", action="store_true", help="emit GitHub-flavored Markdown")
    sub.add_argument("--json", action="store_true", help="emit JSON report")
    if not pace:
        sub.add_argument("--triad", action="store_true", help="require PACE triad roles")
    sub.set_defaults(func=_seat_pace_command if pace else _seat_diff_command)


def register_worldwatch_seat_parsers(seat_commands: argparse._SubParsersAction) -> None:
    _register_audit_parser(seat_commands)
    _register_compare_parser(seat_commands, "diff", pace=False)
    _register_compare_parser(seat_commands, "pace", pace=True)
