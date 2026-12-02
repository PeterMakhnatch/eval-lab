from __future__ import annotations

import argparse
import stat
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

from campaign._economics_html import render_html
from campaign._economics_io import MAX_NODES, InputError, input_stat, read_object, write_html
from campaign._economics_raw import PASS_THRESHOLD, raw_bundle
from campaign.cost_of_pass import (
    DEFAULT_TOLERANCE,
    MAX_ID_CHARS,
    SOLO_CLASS,
    evaluate_pace_economics,
)
from campaign.sentinel_budget import (
    MAX_SPANS,
    SentinelInput,
    SentinelPolicy,
    SentinelSpan,
    audit_sentinel,
)
from seatcore.chain import canonical_json, parse_strict_json

_SCHEMA = "campaign-economics-report/v1"
_FIELDS = frozenset({"records", "human_costs", "spans", "policy", "campaign_id", "attempt_matrix"})
_VARIANCE_TIMEOUT = 30


def _bundle(path: Path) -> dict[str, Any]:
    bundle = read_object(path)
    if bundle.keys() - _FIELDS:
        raise InputError("unknown economics bundle field")
    if "records" not in bundle:
        raise InputError("economics bundle requires records")
    if ("policy" in bundle) != ("spans" in bundle) or ("campaign_id" in bundle and "spans" not in bundle):
        raise InputError("supply spans and policy together")
    return bundle


def _sentinel(bundle: dict[str, Any]) -> dict[str, Any]:
    spans, policy = bundle["spans"], bundle.get("policy")
    if not isinstance(spans, list) or len(spans) > MAX_SPANS or not isinstance(policy, dict):
        raise InputError("expected a bounded spans list and policy object")
    try:
        parsed = [SentinelSpan(**span) for span in spans]
        data = SentinelInput(bundle.get("campaign_id", "campaign"), parsed, SentinelPolicy(**policy))
    except TypeError as exc:
        raise InputError("invalid sentinel span or policy fields") from exc
    return asdict(audit_sentinel(data))


def _reliability(groups: dict[str, Any]) -> dict[str, Any]:
    request = {"groups": groups, "threshold": PASS_THRESHOLD}
    payload = canonical_json(request, max_nodes=MAX_NODES).encode("utf-8")
    try:
        worker = subprocess.run(
            [sys.executable, "-B", "-m", "tidegauge._matrix_report"], input=payload,
            cwd=Path(__file__).resolve().parent.parent, capture_output=True, timeout=_VARIANCE_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise InputError("attempt analysis timed out") from exc
    if worker.returncode:
        message = worker.stderr[:256].decode("utf-8", errors="replace").strip()
        raise InputError(f"attempt matrix: {message or 'analysis failed'}")
    reports = parse_strict_json(worker.stdout.decode("utf-8"))
    assert isinstance(reports, dict) and reports.keys() <= groups.keys()
    return reports


def _unmeasured(bundle: dict[str, Any], solo_class: str) -> dict[str, Any]:
    groups = bundle.get("_arm_attempts", {})
    tasks = {task for matrix in groups.values() for task in matrix}
    assert bundle["_reasons"] and not bundle["records"]
    if not 1 <= len(solo_class) <= MAX_ID_CHARS or solo_class.strip() != solo_class:
        raise InputError("invalid solo_class")
    return {
        "solo_class": solo_class, "verdict": "INCOMPLETE_EVIDENCE", "reasons": [], "gain_classes": [],
        "tolerance": DEFAULT_TOLERANCE, "incomplete_cost_coverage": True,
        "counts": {"tasks": len(tasks), "arms": len(groups), "records": 0, "unpriced_cells": 0,
                   "infeasible_cells": 0, "missing_cells": len(tasks) * len(groups)},
        "summary": {"solved_tasks": 0, "mean_lm_cost_of_pass_usd": None,
                    "mean_grounded_cost_of_pass_usd": None, "human_savings_usd": 0.0, "beats_human_tasks": 0},
        "cells": [], "classes": [], "frontier": [], "waves": [], "counterfactuals": [],
    }


def build_report(path: Path, solo_class: str = SOLO_CLASS) -> dict[str, Any]:
    directory = stat.S_ISDIR(input_stat(path).st_mode)
    bundle = raw_bundle(path) if directory else _bundle(path)
    if directory and not bundle["records"] and bundle.get("_reasons"):
        report = _unmeasured(bundle, solo_class)
    else:
        report = evaluate_pace_economics(bundle["records"], bundle.get("human_costs"), solo_class=solo_class)
        del report["report_sha256"]
    report["schema"] = _SCHEMA
    if reasons := bundle.get("_reasons"):
        report["reasons"] = sorted(set(report["reasons"]).union(reasons))
        report["verdict"] = "INCOMPLETE_EVIDENCE"
    if "spans" in bundle:
        report["sentinel"] = _sentinel(bundle)
    if "attempt_matrix" in bundle:
        reports = _reliability({"bundle": bundle["attempt_matrix"]})
        if reports:
            report["reliability"] = reports["bundle"]
    elif groups := bundle.get("_arm_attempts"):
        attempted = sum(len(row) for matrix in groups.values() for row in matrix.values())
        measured = sum(cell["trials"] for cell in report["cells"])
        assert 0 <= measured <= attempted
        report["counts"].update(attempts=attempted, unmeasured_attempts=attempted - measured)
        repeated = {arm: matrix for arm, matrix in groups.items() if any(len(row) >= 2 for row in matrix.values())}
        if repeated:
            report["reliability"] = {"by_arm": _reliability(repeated)}
    return report


def _printable(value: str) -> str:
    return "".join(char if char.isprintable() else ascii(char)[1:-1] for char in value)


def _usd(value: float | None) -> str:
    return "n/a" if value is None else format(value, ".6g")


def report_text(report: dict[str, Any]) -> str:
    summary, counts = report["summary"], report["counts"]
    rows = [("Arm class", "Cost-of-Pass USD", "Gain vs solo USD", "Solved", "Relation")]
    for arm in report["classes"]:
        rows.append((_printable(arm["arm_class"]), _usd(arm["mean_cost_of_pass_usd"]),
                     _usd(arm["mean_gain_over_solo_usd"]), f"{arm['solved_tasks']}/{counts['tasks']}", arm["relation"]))
    widths = [max(map(len, column)) for column in zip(*rows, strict=True)]
    lines = [f"Cost-of-Pass: {report['verdict']}",
             f"Solo baseline: {_printable(report['solo_class'])} | Tasks: {counts['tasks']} | "
             f"Mean grounded frontier: {_usd(summary['mean_grounded_cost_of_pass_usd'])} USD"]
    if report["reasons"]:
        lines.append("Reasons: " + ", ".join(report["reasons"]))
    lines.append("")
    for row in rows:
        lines.append("  ".join(col.ljust(width) for col, width in zip(row, widths, strict=True)).rstrip())
    if sentinel := report.get("sentinel"):
        lines.append(f"Budget/latency sentinel: {sentinel['verdict']} ({len(sentinel['anomalies'])} anomalies)")
    return "\n".join(lines)


def report_status(report: dict[str, Any]) -> int:
    halt = report.get("sentinel", {}).get("verdict") == "halt_campaign"
    return int(halt or report["verdict"] not in ("FRONTIER_GAIN", "PARITY"))


def run(args: argparse.Namespace) -> int:
    try:
        report = build_report(args.path, args.solo_class)
        output = canonical_json(report, max_nodes=MAX_NODES) if args.json else report_text(report)
        if args.html is not None:
            write_html(args.html, args.path, render_html(report))
        print(output)
        return report_status(report)
    except (ValueError, OSError) as exc:
        message = _printable(str(exc)[:256])
        print(f"campaign economics: {message}", file=sys.stderr)
        return 3
