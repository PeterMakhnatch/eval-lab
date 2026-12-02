from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from worldwatch import __version__
from worldwatch._cli_audit import (
    _add_audit_options,
    _cmd_audit,
    _cmd_compare,
    _cmd_preflight,
    _configure_sim,
    _iso_moment,
    _nonneg_float,
    _nonneg_int,
    _open_unit_float,
    _pos_float,
    _pos_int,
    _ratio_float,
    audit_parser,
    configure_shakeout,
    normalize_audit_argv,
)
from worldwatch.baselines import run_certify_baselines
from worldwatch.detectors import run_detectors
from worldwatch.eval_audit import run_certify_suite
from worldwatch.model import (
    DEFAULT_MAX_REJECT_RATIO,
    DEFAULT_STALL_SECONDS,
    InputError,
    canonical_json,
)
from worldwatch.render import (
    render_certify_baselines,
    render_certify_suite,
    render_detectors,
    render_step_join,
    render_storyboard,
    render_tail,
    render_validity,
    to_json,
)
from worldwatch.step_join import DEFAULT_STEP_MARGIN_S, run_step_join
from worldwatch.storyboard import DEFAULT_MAX_STORYBOARD_TRIALS, run_storyboard
from worldwatch.stream import TailEngine, run_tail_loop
from worldwatch.validity import run_validity


def _configure_tail(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("target", type=Path, help="Harbor/Muster/Bespoke job or trial directory")
    sub.add_argument("--interval", type=_pos_float, default=2.0, help="poll interval seconds")
    sub.add_argument("--once", action="store_true", help="poll once deterministically and exit")
    sub.add_argument("--follow", action="store_true", help="keep polling across multi-arm gaps until critical/STOP")
    sub.add_argument("--stall-seconds", type=_pos_float, default=DEFAULT_STALL_SECONDS)
    sub.add_argument("--alerts", type=Path, default=None, help="append deduplicated NDJSON alerts")
    sub.add_argument("--html", type=Path, default=None, help="atomic dark-theme HTML dashboard path")
    sub.add_argument("--stop-file", type=Path, default=None, help="atomic JSON halt file on critical tripwires")
    sub.add_argument("--max-reject-ratio", type=_ratio_float, default=DEFAULT_MAX_REJECT_RATIO)
    sub.add_argument("--max-cost-usd", type=_pos_float, default=None)
    sub.add_argument("--now", type=_iso_moment, default=None, help="fixed UTC timestamp for deterministic snapshots")
    sub.add_argument("--fail-on-alert", action="store_true", help="exit 1 on any alert (default exits 1 on critical/stop)")
    sub.add_argument("--json", action="store_true", help="emit JSON report")


def _cmd_tail(args: argparse.Namespace) -> int:
    engine = TailEngine(
        args.target,
        stall_seconds=args.stall_seconds,
        max_reject_ratio=args.max_reject_ratio,
        max_cost_usd=args.max_cost_usd,
        alerts_path=args.alerts,
        html_path=args.html,
        stop_file=args.stop_file,
    )
    report, code = run_tail_loop(
        engine,
        once=args.once,
        interval=args.interval,
        follow=args.follow,
        now=args.now,
        fail_on_alert=args.fail_on_alert,
    )
    sink_errs = report.get("sink_errors") or []
    if sink_errs and not report.get("stopped") and report.get("critical_alerts", 0) == 0:
        raise InputError("; ".join(str(e) for e in sink_errs))
    if sink_errs:
        print(f"worldwatch: {'; '.join(str(e) for e in sink_errs)}", file=sys.stderr)
    print(to_json(report) if args.json else render_tail(report))
    return code


def _cmd_detectors(args: argparse.Namespace) -> int:
    report = run_detectors(args.path)
    print(to_json(report) if args.json else render_detectors(report))
    return 0


def _cmd_compat_check(args: argparse.Namespace) -> int:
    from worldwatch.harbor_compat import check_harbor_compat, render_harbor_compat

    try:
        report = check_harbor_compat(args.path)
        output = canonical_json(report) if args.json else render_harbor_compat(report)
    except (InputError, OSError, ValueError):
        print("worldwatch: invalid or unreadable compatibility target", file=sys.stderr)
        return 3
    print(output)
    if args.strict and report["status"] == "warn":
        return 1
    return int(report["exit_code"])


def _cmd_validity(args: argparse.Namespace) -> int:
    report, code = run_validity(
        list(args.arms),
        max_unmeasured_rate=args.max_unmeasured_rate,
        alpha=args.alpha,
        stall_seconds=args.stall_seconds,
    )
    print(to_json(report) if args.json else render_validity(report))
    return code


def _cmd_certify(args: argparse.Namespace) -> int:
    report, code = run_certify_baselines(args.family_dir)
    if code == 3 and report.get("error"):
        print(f"worldwatch: {report['error']}", file=sys.stderr)
    print(to_json(report) if args.json else render_certify_baselines(report))
    return code


def _cmd_certify_suite(args: argparse.Namespace) -> int:
    report, code = run_certify_suite(args.family_dir)
    if code == 2 and report.get("error"):
        print(f"worldwatch: {report['error']}", file=sys.stderr)
    print(to_json(report) if args.json else render_certify_suite(report))
    return code


def _configure_compare_and_preflight(subs: Any) -> None:
    p_cmp = subs.add_parser("compare", help="paired trial comparison (sign-flip, McNemar, attrition, HTML)")
    p_cmp.add_argument("arms", nargs="+", metavar="ARM", help="arm directory or LABEL=DIR")
    p_cmp.add_argument("--html", type=Path, default=None, help="atomic dark-theme comparison HTML report path")
    p_cmp.add_argument("--alpha", type=_open_unit_float, default=0.05)
    p_cmp.add_argument("--stall-seconds", type=_pos_float, default=DEFAULT_STALL_SECONDS)
    p_cmp.add_argument("--seed", type=_nonneg_int, default=0)
    p_cmp.add_argument("--triad", action="store_true", help="require PACE triad roles (S1, S0k, Sk) and compute decomposition")
    p_cmp.add_argument("--github", action="store_true", help="emit GitHub-flavored Markdown")
    p_cmp.add_argument("--out", type=Path, default=None, help="write the payload or HTML report to PATH")
    p_cmp.add_argument("--json", action="store_true", help="emit JSON report")
    p_cmp.set_defaults(handler=_cmd_compare)

    p_pre = subs.add_parser("preflight", help="static task hygiene and dual OpenRouter budget gate")
    p_pre.add_argument("targets", nargs="*", type=Path, help="task directory, family build root, or task.toml")
    p_pre.add_argument("--policy", choices=("standard", "strict-isolation"), default="standard")
    p_pre.add_argument("--check-openrouter", action="store_true", help="query OpenRouter /key and /credits")
    p_pre.add_argument("--min-key-usd", type=_pos_float, default=1.0)
    p_pre.add_argument("--min-account-usd", type=_pos_float, default=4.50)
    p_pre.add_argument("--json", action="store_true", help="emit JSON report")
    p_pre.set_defaults(handler=_cmd_preflight)


def _cmd_step_join(args: argparse.Namespace) -> int:
    report = run_step_join(args.path, margin_s=args.margin_s)
    print(to_json(report) if args.json else render_step_join(report))
    return 0


def _cmd_storyboard(args: argparse.Namespace) -> int:
    report = run_storyboard(
        args.path,
        html_path=args.html,
        margin_s=args.margin_s,
        max_trials=args.max_trials,
    )
    print(to_json(report) if args.json else render_storyboard(report))
    return 0


def _configure_step_join_and_storyboard(subs: Any) -> None:
    p_sj = subs.add_parser("step-join", help="join world/board events to ATIF agent steps")
    p_sj.add_argument("path", type=Path, help="trial or job directory")
    p_sj.add_argument("--margin-s", type=_nonneg_float, default=DEFAULT_STEP_MARGIN_S)
    p_sj.add_argument("--json", action="store_true", help="emit JSON report")
    p_sj.set_defaults(handler=_cmd_step_join)

    p_sb = subs.add_parser("storyboard", help="render CSP-strict interactive trial step storyboard")
    p_sb.add_argument("path", type=Path, help="trial or job directory")
    p_sb.add_argument("--html", type=Path, default=None, help="atomic dark-theme HTML storyboard path")
    p_sb.add_argument("--margin-s", type=_nonneg_float, default=DEFAULT_STEP_MARGIN_S)
    p_sb.add_argument("--max-trials", type=_pos_int, default=DEFAULT_MAX_STORYBOARD_TRIALS)
    p_sb.add_argument("--json", action="store_true", help="emit JSON report")
    p_sb.set_defaults(handler=_cmd_storyboard)


def _cmd_coop_audit(args: argparse.Namespace) -> int:
    from worldwatch.coop_audit_cli import run_coop_audit_cli

    return run_coop_audit_cli(args.path, html=args.html, as_json=args.json)


def _configure_coop_audit(subs: Any) -> None:
    sub = subs.add_parser(
        "coop-audit",
        help="audit a cooperation task before launch",
        description="Check the seven-item cooperation bar and walk the Golden-Flow graph. "
        "Exit 0 for PASS, 1 for CONDITIONAL_PASS or FAIL, and 3 for invalid input or output.",
        epilog="A JSON file can contain evaluate_coop_audit_bar keyword arguments, a TaskAuditInput "
        "object (graph, signal_diff, noise_diff, ...), or both under coop_audit and golden_flow. "
        "A task directory must contain task.toml. Optional coop_audit.json and golden_flow.json "
        "hold the corresponding objects. Missing experimental bar inputs remain unmeasured. "
        "Bundles do not run filesystem isolation checks. JSON files are limited to 4 MiB.",
    )
    sub.add_argument("path", type=Path, help="JSON evidence bundle or Harbor task directory")
    sub.add_argument("--html", metavar="PATH", type=Path, help="write an offline report outside the input")
    sub.add_argument("--json", action="store_true", help="print canonical JSON instead of the table")
    sub.set_defaults(handler=_cmd_coop_audit)


def _configure_audit(subs: Any) -> None:
    sub = subs.add_parser("audit", help="audit integrity, comparability, health, and behavior")
    _add_audit_options(sub)
    sub.add_argument("--github", action="store_true", help="emit GitHub-flavored Markdown")
    sub.add_argument("--out", type=Path, default=None, help="write the payload or HTML report to PATH")
    sub.set_defaults(handler=_cmd_audit)


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(
        prog="worldwatch",
        description="Live monitoring, behavioral detectors, validity gates, and baseline certification.",
    )
    root.add_argument("--version", action="version", version=f"worldwatch {__version__}")
    subs = root.add_subparsers(dest="command", required=True, metavar="COMMAND")

    p_tail = subs.add_parser(
        "tail",
        help="tail live or finished Olam/Muster and Bespoke runs; exit 0 healthy, 1 critical/stopped",
    )
    _configure_tail(p_tail)
    p_tail.set_defaults(handler=_cmd_tail)

    p_det = subs.add_parser("detectors", help="run deterministic behavioral event-log detectors")
    p_det.add_argument("path", type=Path, help="trial or job directory")
    p_det.add_argument("--json", action="store_true", help="emit JSON report")
    p_det.set_defaults(handler=_cmd_detectors)

    p_compat = subs.add_parser("compat-check", help="check Harbor and ATIF compatibility")
    p_compat.add_argument("path", type=Path, help="Harbor trial or job directory")
    p_compat.add_argument("--strict", action="store_true", help="exit 1 on warnings or errors")
    p_compat.add_argument("--json", action="store_true", help="emit canonical JSON report")
    p_compat.set_defaults(handler=_cmd_compat_check)

    p_val = subs.add_parser("validity", help="dual-source liveness and exact 2x2 Fisher attrition gate")
    p_val.add_argument("arms", nargs="+", metavar="ARM", help="arm directory or LABEL=DIR")
    p_val.add_argument("--max-unmeasured-rate", type=_ratio_float, default=0.10)
    p_val.add_argument("--alpha", type=_open_unit_float, default=0.05)
    p_val.add_argument("--stall-seconds", type=_pos_float, default=DEFAULT_STALL_SECONDS)
    p_val.add_argument("--json", action="store_true", help="emit JSON report")
    p_val.set_defaults(handler=_cmd_validity)

    p_cert = subs.add_parser("certify-baselines", help="certify task family oracle, degenerates, exploits, and controls")
    p_cert.add_argument("family_dir", type=Path, help="task family directory with family.toml and reference.py")
    p_cert.add_argument("--json", action="store_true", help="emit JSON report")
    p_cert.set_defaults(handler=_cmd_certify)

    p_suite = subs.add_parser("certify-suite", help="certify task family replay, hash chain, round-trip score, detectors, triad, and preflight")
    p_suite.add_argument("family_dir", type=Path, help="task family directory with family.toml")
    p_suite.add_argument("--json", action="store_true", help="emit JSON report")
    p_suite.set_defaults(handler=_cmd_certify_suite)

    _configure_coop_audit(subs)
    _configure_audit(subs)
    _configure_compare_and_preflight(subs)
    _configure_step_join_and_storyboard(subs)
    configure_shakeout(subs)
    _configure_sim(subs)
    return root


def main_audit(argv: Sequence[str] | None = None) -> int:
    try:
        args = audit_parser().parse_args(normalize_audit_argv(argv))
        return int(args.handler(args))
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
        return code
    except BrokenPipeError:
        return 0
    except (InputError, FileNotFoundError, OSError) as exc:
        print(f"harbor-audit: {' '.join(str(exc).split())}", file=sys.stderr)
        return 3
    except KeyboardInterrupt:
        print("harbor-audit: interrupted", file=sys.stderr)
        return 130


def main(argv: Sequence[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        return int(args.handler(args))
    except BrokenPipeError:
        return 0
    except (InputError, FileNotFoundError, OSError) as exc:
        print(f"worldwatch: {' '.join(str(exc).split())}", file=sys.stderr)
        return 3
    except KeyboardInterrupt:
        print("worldwatch: interrupted", file=sys.stderr)
        return 130
