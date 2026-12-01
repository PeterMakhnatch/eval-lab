from __future__ import annotations

import argparse
import math
import sys
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from worldwatch import __version__
from worldwatch._io import atomic_write_text
from worldwatch.model import DEFAULT_STALL_SECONDS, InputError, parse_iso_utc
from worldwatch.render import render_compare, render_preflight, render_storyboard, to_json
from worldwatch.step_join import DEFAULT_STEP_MARGIN_S
from worldwatch.storyboard import DEFAULT_MAX_STORYBOARD_TRIALS

_AUDIT_SUBCOMMANDS = frozenset({"audit", "diff", "pace", "view", "preflight", "shakeout", "sim"})
_HTML_SUFFIXES = frozenset({".html", ".htm"})


def _pos_float(text: str) -> float:
    try:
        val = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a float: {text!r}") from None
    if not math.isfinite(val) or val <= 0.0:
        raise argparse.ArgumentTypeError(f"must be a positive finite float: {text!r}")
    return val


def _open_unit_float(text: str) -> float:
    try:
        val = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a float: {text!r}") from None
    if not math.isfinite(val) or not (0.0 < val < 1.0):
        raise argparse.ArgumentTypeError(f"must be strictly between 0.0 and 1.0: {text!r}")
    return val


def _ratio_float(text: str) -> float:
    try:
        val = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a float: {text!r}") from None
    if not math.isfinite(val) or not 0.0 <= val <= 1.0:
        raise argparse.ArgumentTypeError(f"must be between 0.0 and 1.0: {text!r}")
    return val


def _nonneg_float(text: str) -> float:
    try:
        val = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a float: {text!r}") from None
    if not math.isfinite(val) or val < 0.0:
        raise argparse.ArgumentTypeError(f"must be a non-negative finite float: {text!r}")
    return val


def _pos_int(text: str) -> int:
    try:
        val = int(text, 10)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not an integer: {text!r}") from None
    if val < 1:
        raise argparse.ArgumentTypeError(f"must be >= 1: {text!r}")
    return val


def _nonneg_int(text: str) -> int:
    try:
        val = int(text, 10)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not an integer: {text!r}") from None
    if val < 0:
        raise argparse.ArgumentTypeError(f"must be non-negative: {text!r}")
    return val


def _iso_moment(text: str) -> datetime:
    parsed = parse_iso_utc(text)
    if parsed is None:
        raise argparse.ArgumentTypeError(f"not a valid ISO-8601 timestamp: {text!r}")
    return parsed


def normalize_audit_argv(argv: Sequence[str] | None) -> list[str]:
    raw = list(sys.argv[1:] if argv is None else argv)
    if not raw or raw[0] in ("-h", "--help", "--version") or raw[0] in _AUDIT_SUBCOMMANDS:
        return raw
    return ["audit", *raw]


def _add_audit_options(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("arms", nargs="+", metavar="TARGET", help="trial, job, job directory, or LABEL=DIR")
    sub.add_argument("--split", action="store_true", help="make each sub-job an independently labeled arm")
    sub.add_argument("--fail-on", choices=("error", "warn", "none"), default="error")
    sub.add_argument("--strict", action="store_true", help="exit 1 for warnings unless --fail-on none")
    sub.add_argument("--notes", action="store_true", help="expand note-level findings in terminal output")
    sub.add_argument("--stall-seconds", type=_pos_float, default=DEFAULT_STALL_SECONDS)
    sub.add_argument("--max-unmeasured-rate", type=_ratio_float, default=0.10)
    sub.add_argument("--alpha", type=_open_unit_float, default=0.05)
    sub.add_argument("--margin-s", type=_nonneg_float, default=DEFAULT_STEP_MARGIN_S)
    sub.add_argument("--skip-detectors", action="store_true")
    sub.add_argument("--skip-step-join", action="store_true")
    sub.add_argument("--pack", choices=("all", "core", "muster"), default="all")
    sub.add_argument("--json", action="store_true", help="emit deterministic harbor-audit/v1 JSON")
    sub.add_argument("--html", type=Path, default=None, help="write an atomic CSP-strict offline HTML report")


def _add_payload_options(sub: argparse.ArgumentParser, *, github: bool = True) -> None:
    if github:
        sub.add_argument("--github", action="store_true", help="emit GitHub-flavored Markdown")
    sub.add_argument("--out", type=Path, default=None, help="write the payload or HTML report to PATH")
    sub.add_argument("--json", action="store_true", help="emit JSON report")


def _validate_payload_args(args: argparse.Namespace) -> None:
    if getattr(args, "github", False) and args.json:
        raise InputError("--github and --json are mutually exclusive")
    html_path, out = getattr(args, "html", None), getattr(args, "out", None)
    if html_path is not None and out is not None and html_path.resolve() == out.resolve():
        raise InputError("--html and --out must not resolve to the same path")


def _payload_paths(args: argparse.Namespace, *, html_suffix: bool = True) -> tuple[Path | None, Path | None]:
    _validate_payload_args(args)
    html_path, out = getattr(args, "html", None), getattr(args, "out", None)
    if html_suffix and html_path is None and out is not None and out.suffix.lower() in _HTML_SUFFIXES:
        return out, None
    return html_path, out


def _emit_payload(payload: str, out: Path | None) -> None:
    text = payload if payload.endswith("\n") else payload + "\n"
    if out is None:
        sys.stdout.write(text)
        return
    atomic_write_text(out, text)
    print(f"harbor-audit: wrote {out}", file=sys.stderr)


def _audit_exit_code(report: Mapping[str, Any], fail_on: str, strict: bool) -> int:
    worst = report.get("worst")
    if fail_on == "none":
        return 0
    if worst == "error":
        return 1
    return int(worst == "warn" and (strict or fail_on == "warn"))


def _cmd_audit(args: argparse.Namespace) -> int:
    from worldwatch._audit_html import write_audit_html
    from worldwatch.audit import audit_json, render_audit, run_audit

    html_path, out = _payload_paths(args)
    report = run_audit(
        list(args.arms), split=args.split, stall_seconds=args.stall_seconds,
        max_unmeasured_rate=args.max_unmeasured_rate, alpha=args.alpha,
        margin_s=args.margin_s, skip_detectors=args.skip_detectors,
        skip_step_join=args.skip_step_join, pack=args.pack,
    )
    if html_path is not None:
        write_audit_html(html_path, report)
    if args.json:
        payload = audit_json(report)
    elif args.github:
        from worldwatch._render_github import render_audit_github

        payload = render_audit_github(report)
    else:
        payload = render_audit(report, notes=args.notes)
    _emit_payload(payload, out)
    return _audit_exit_code(report, args.fail_on, args.strict)


def _compare_payload(args: argparse.Namespace, report: Mapping[str, Any]) -> str:
    if args.json:
        return to_json(report)
    if args.github:
        from worldwatch._render_github import render_compare_github

        return render_compare_github(report)
    return render_compare(report)


def _cmd_compare(args: argparse.Namespace) -> int:
    from worldwatch.compare import run_compare

    html_path, out = _payload_paths(args)
    report, code = run_compare(
        list(args.arms), html_path=html_path, alpha=args.alpha,
        stall_seconds=args.stall_seconds, seed=args.seed, triad=args.triad,
    )
    _emit_payload(_compare_payload(args, report), out)
    return code


def _cmd_diff(args: argparse.Namespace) -> int:
    from worldwatch.compare import run_diff

    html_path, out = _payload_paths(args)
    report, code = run_diff(
        list(args.targets), split=args.split, html_path=html_path, alpha=args.alpha,
        stall_seconds=args.stall_seconds, seed=args.seed, triad=args.triad,
    )
    _emit_payload(_compare_payload(args, report), out)
    return code


def _cmd_pace(args: argparse.Namespace) -> int:
    from worldwatch._render_github import render_pace, render_pace_github
    from worldwatch.compare import run_pace

    html_path, out = _payload_paths(args)
    report, code = run_pace(
        list(args.targets), split=args.split, html_path=html_path, alpha=args.alpha,
        stall_seconds=args.stall_seconds, seed=args.seed,
    )
    payload = to_json(report) if args.json else (
        render_pace_github(report) if args.github else render_pace(report)
    )
    _emit_payload(payload, out)
    return code


def _cmd_preflight(args: argparse.Namespace) -> int:
    from worldwatch.preflight import run_preflight

    _, out = _payload_paths(args, html_suffix=False)
    report, code = run_preflight(
        [str(t) for t in args.targets], check_openrouter=args.check_openrouter,
        min_key_usd=args.min_key_usd, min_account_usd=args.min_account_usd,
        policy=args.policy,
    )
    _emit_payload(to_json(report) if args.json else render_preflight(report), out)
    return code


def _view_paths(args: argparse.Namespace) -> tuple[Path | None, Path | None]:
    html_path, out = args.html, args.out
    if out is not None and args.json and out.suffix.lower() == ".json":
        if html_path is not None and html_path.resolve() == out.resolve():
            raise InputError("--html and --out must name different paths for JSON output")
        return html_path, out
    if html_path is not None and out is not None and html_path.resolve() != out.resolve():
        raise InputError("--html and --out must name the same path unless --json writes --out PATH.json")
    return html_path or out, None


def _cmd_view(args: argparse.Namespace) -> int:
    from worldwatch.storyboard import run_storyboard, write_storyboard_html

    html_path, out = _view_paths(args)
    report = run_storyboard(args.path, margin_s=args.margin_s, max_trials=args.max_trials)
    if html_path is not None:
        report["html_path"] = str(html_path)
        write_storyboard_html(html_path, report)
    _emit_payload(to_json(report) if args.json else render_storyboard(report), out)
    return 0


def _cmd_sim(args: argparse.Namespace) -> int:
    from worldwatch import sim

    return sim.dispatch_parsed(args)


def _cmd_shakeout(args: argparse.Namespace) -> int:
    from worldwatch.shakeout import render_shakeout, render_shakeout_github, run_shakeout

    _, out = _payload_paths(args, html_suffix=False)
    report, code = run_shakeout(
        list(args.targets), split=args.split, alpha=args.alpha, stall_seconds=args.stall_seconds,
        max_reward_gap=args.max_reward_gap, seed=args.seed,
    )
    payload = to_json(report) if args.json else (
        render_shakeout_github(report) if args.github else render_shakeout(report)
    )
    _emit_payload(payload, out)
    return code


def configure_shakeout(subs: Any) -> None:
    sub = subs.add_parser("shakeout", help="A/A calibration gate: fail on drift between two same-condition arms")
    sub.add_argument("targets", nargs="+", help="two arm directories (DIR or LABEL=DIR), or one job with --split")
    sub.add_argument("--split", action="store_true", help="split one job directory into two seeded pseudo-arms")
    sub.add_argument("--alpha", type=_open_unit_float, default=0.05)
    sub.add_argument("--stall-seconds", type=_pos_float, default=DEFAULT_STALL_SECONDS)
    sub.add_argument("--max-reward-gap", type=_nonneg_float, default=0.10)
    sub.add_argument("--seed", type=_nonneg_int, default=0)
    _add_payload_options(sub)
    sub.set_defaults(handler=_cmd_shakeout)


def _configure_sim(subs: Any) -> None:
    p_sim = subs.add_parser("sim", help="deterministic simulation testing (check, hunt, replay)")
    sim_subs = p_sim.add_subparsers(dest="sim_command", required=True)
    sim_subs.add_parser("check", help="replay fixed and regression seeds")
    p_hunt = sim_subs.add_parser("hunt", help="hunt for new failing seeds")
    p_hunt.add_argument("--seconds", type=int, required=True)
    p_hunt.add_argument("--start-seed", type=int, default=20261124)
    p_rep = sim_subs.add_parser("replay", help="replay one seed")
    p_rep.add_argument("seed", type=int)
    p_sim.set_defaults(handler=_cmd_sim)


def _add_diff_options(sub: argparse.ArgumentParser, *, pace: bool = False) -> None:
    sub.add_argument("targets", nargs="+", help="job/parent directory or arm LABEL=DIR")
    sub.add_argument("--split", action="store_true", help="discover independent arms below one directory")
    sub.add_argument("--html", type=Path, default=None)
    sub.add_argument("--alpha", type=_open_unit_float, default=0.05)
    sub.add_argument("--stall-seconds", type=_pos_float, default=DEFAULT_STALL_SECONDS)
    sub.add_argument("--seed", type=_nonneg_int, default=0)
    if not pace:
        sub.add_argument("--triad", action="store_true", help="require PACE triad roles")
    _add_payload_options(sub)


def audit_parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(
        prog="harbor-audit",
        description="Audit Harbor, Muster, Bespoke, and CooperBench trial directories.",
        epilog="Omitting COMMAND defaults to 'audit'.",
    )
    root.add_argument("--version", action="version", version=f"harbor-audit {__version__}")
    subs = root.add_subparsers(dest="command", required=True, metavar="COMMAND")
    p_audit = subs.add_parser("audit", help="audit integrity, comparability, health, and behavior")
    _add_audit_options(p_audit)
    p_audit.add_argument("--github", action="store_true", help="emit GitHub-flavored Markdown")
    p_audit.add_argument("--out", type=Path, default=None, help="write the payload or HTML report to PATH")
    p_audit.set_defaults(handler=_cmd_audit)
    p_diff = subs.add_parser("diff", help="paired trial comparison and optional PACE triad")
    _add_diff_options(p_diff)
    p_diff.set_defaults(handler=_cmd_diff)
    p_pace = subs.add_parser("pace", help="PACE coordination and cost decomposition")
    _add_diff_options(p_pace, pace=True)
    p_pace.set_defaults(handler=_cmd_pace)
    p_view = subs.add_parser("view", help="render an interactive trial storyboard")
    p_view.add_argument("path", type=Path)
    p_view.add_argument("--out", type=Path, default=None)
    p_view.add_argument("--html", type=Path, default=None)
    p_view.add_argument("--margin-s", type=_nonneg_float, default=DEFAULT_STEP_MARGIN_S)
    p_view.add_argument("--max-trials", type=_pos_int, default=DEFAULT_MAX_STORYBOARD_TRIALS)
    p_view.add_argument("--json", action="store_true")
    p_view.set_defaults(handler=_cmd_view)
    p_pre = subs.add_parser("preflight", help="static task hygiene and budget gate")
    p_pre.add_argument("targets", nargs="*", type=Path)
    p_pre.add_argument("--policy", choices=("standard", "strict-isolation"), default="standard")
    p_pre.add_argument("--check-openrouter", action="store_true")
    p_pre.add_argument("--min-key-usd", type=_pos_float, default=1.0)
    p_pre.add_argument("--min-account-usd", type=_pos_float, default=4.50)
    p_pre.add_argument("--out", type=Path, default=None)
    p_pre.add_argument("--json", action="store_true")
    p_pre.set_defaults(handler=_cmd_preflight)
    configure_shakeout(subs)
    _configure_sim(subs)
    return root
