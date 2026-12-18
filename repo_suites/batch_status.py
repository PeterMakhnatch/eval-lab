from __future__ import annotations

import argparse
import re
import sys
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from . import (
    message_report,
    regrade_diff,
    review_duplicates,
    review_impact_batch,
    review_report,
    review_trace,
    trace_report,
)
from .rt_common import canon

Row = dict[str, Any]
REVIEW = "repo_suites.review-impact.v1"
MESSAGES = (message_report.V1, message_report.V2, message_report.V3)
KNOWN = review_trace.BOUNDARY_ERRORS | review_trace.GRADE_ERRORS | regrade_diff.ERROR_CODES | frozenset((
    "invalid_record", "incomplete_run", "expected_team", "no_recorded_delivery", "message_limit",
    "invalid_sender_or_recipient", "invalid_message_history", "unsupported_event", "invalid_final_refs",
    "unknown_event_or_seat", "event_limit_exceeded", "local_image_unavailable_or_unsupported",
    "invalid_receipt", "grader_changed", "image_changed", "invalid_grader_source", "invalid_checks",
    "inconsistent_checks", "invalid_failures", "invalid_reward", "invalid_runtime", "review_boundary_changed",
    "inconsistent_evidence_or_grader", "regrade_exception", "no_replay_reward", "input_read_error",
    "sandbox_preflight", "prefix_unmeasured", "close_unmeasured", "unchanged_edit", "coordination_changed",
    "unexpected_delivery", "other_action_changed", "noncanonical_log", "placeholder_already_present",
    "boundary_or_evidence_changed", "unknown_check", "invalid_prefix_receipt", "close_identity_changed",
    "evidence_changed", "image_or_grader_changed", "invalid_event_limit", "invalid_prefix_fingerprint",
    "invalid_timeout", "wrong_event_or_refs", "different_grader_or_runtime", "executable_checks_changed",
    "incomplete_checks", "invalid_grader_result", "invalid_option", "original_changed", "possibly_truncated",
    "unstable_original_grade", "wrong_evidence",
))
REASONS = KNOWN | {prefix + reason for prefix in ("before_", "final_") for reason in KNOWN}


def _legacy(row: Row, line: int, previous: Row | None) -> Row:
    meta = row["batch"]
    if (not isinstance(meta, dict) or set(meta) != {"id", "size", "index"}
            or not regrade_diff._digest(meta["id"]) or not trace_report._int(meta["index"], line, line)
            or not trace_report._int(meta["size"], line, regrade_diff.MAX_BATCH_RUNS)
            or "synthetic_demo" in row or len(canon(row).encode()) + 1 > regrade_diff.MAX_LINE):
        raise ValueError
    name = row["trial"]
    if not isinstance(name, str) or not name.isprintable() or not name or "/" in name or name in (".", ".."):
        raise ValueError
    options = None
    if "checkpoint" in row:
        stamp = row["checkpoint"]
        options = stamp["options_sha256"]
        if row["schema"] != REVIEW or not regrade_diff._digest(options):
            raise ValueError
        payload = {k: v for k, v in row.items() if k not in ("batch", "checkpoint")}
        if canon(stamp) != canon(review_impact_batch._stamp(payload, options)):
            raise ValueError
    identity = {"id": meta["id"], "size": meta["size"], "options_sha256": options}
    if previous is not None and previous != identity:
        raise ValueError
    return identity


def _review(row: Row, builds: set[str], verifiers: dict[tuple[str, str], str]) -> str | None:
    if row.get("counterfactual") is not True:
        raise ValueError
    pair = review_duplicates.evidence(row)
    if row["status"] == "compared":
        review_report._case(row)
        builds.add(review_report._runtime(row))
        group = row["task"], row["orchestration_mode"]
        if pair is None or len(builds) != 1 or verifiers.setdefault(group, row["verifier_sha256"]) != row["verifier_sha256"]:
            raise ValueError
        return None
    if (row["status"] != "unmeasured" or row["before"] is not None or row["final"] is not None
            or row.get("original_reward") is not None):
        raise ValueError
    return row["reason"]


def _regrade(row: Row) -> str | None:
    if type(row["schema"]) is not int or row["schema"] != 1 or "counterfactual" in row:
        raise ValueError
    problem = regrade_diff._problem(row)
    if problem == "unmeasured" and row["replayed_reward"] is None:
        if row.get("stored_reward") is not None:
            trace_report._grade(row["stored_reward"])
        return row["reason"]
    if problem or regrade_diff._key(row) is None:
        raise ValueError
    return None


def _inspect(rows: list[tuple[int, Row]], torn: bool) -> Row:
    source = rows[0][1].get("schema") if rows else None
    previous: Row | None = None
    reasons: Counter[str] = Counter()
    names: set[str] = set()
    builds: set[str] = set()
    verifiers: dict[tuple[str, str], str] = {}
    checked = edited = 0
    for line, row in rows:
        if "batch" not in row:
            raise ValueError(f"line {line}: expected a batch receipt with an index and size")
        if row.get("schema") != source:
            raise ValueError(f"line {line}: mixed receipt schemas")
        try:
            if source in (*MESSAGES, trace_report.SOURCE_SCHEMA):
                trace = source == trace_report.SOURCE_SCHEMA
                previous = trace_report._batch(row, line, previous, measured="traced" if trace else "compared")
                reason = trace_report._receipt(row) if trace else message_report._validate(row)
                checked += 1
                if source == message_report.V3 and reason is None:
                    edited += int(row["retag"]["status"] == "compared")
            else:
                previous = _legacy(row, line, previous)
                if row["trial"] in names:
                    raise ValueError
                names.add(row["trial"])
                checked += int("checkpoint" in row)
                reason = _review(row, builds, verifiers) if source == REVIEW else _regrade(row)
            if previous is None or previous["size"] > regrade_diff.MAX_BATCH_RUNS:
                raise ValueError
            if row["status"] == "unmeasured":
                if (not isinstance(reason, str) or not re.fullmatch("[a-z_0-9]{1,128}", reason)
                        or reason in ("complete", "paired", "graded", "equal_rewards", "different_rewards")):
                    raise ValueError
                reasons[reason if reason in REASONS else "other"] += 1
        except (ValueError, TypeError, KeyError, AttributeError, IndexError, RuntimeError, AssertionError, OverflowError):
            raise ValueError(f"line {line}: invalid receipt, batch identity, position or digest") from None
    size = previous["size"] if previous else None
    pending = size - len(rows) if size is not None else None
    if torn and pending == 0:
        raise ValueError("extra data after the last batch position")
    measured = len(rows) - reasons.total()
    assert 0 <= edited <= measured <= len(rows) and checked in (0, len(rows))
    report = {"schema": "repo_suites.batch-status.v1", "source_schema": source,
              "state": "waiting" if not rows else "partial" if pending else "complete",
              "received": len(rows), "size": size, "pending": pending, "measured": measured,
              "unmeasured": reasons.total(), "reasons": dict(reasons), "receipt_digests_checked": checked,
              "truncated_final_line": torn}
    if source == message_report.V3:
        report["retag"] = {"compared": edited, "no_contract_sends": measured - edited}
    return report


def snapshot(path: Path) -> Row:
    torn: list[bool] = []
    rows = trace_report._read(path, torn, label="batch")
    return _inspect(rows, bool(torn))


def _text(report: Row) -> str:
    if report["state"] == "waiting":
        first = "waiting for the first newline-terminated receipt. Batch size unknown."
    else:
        schema = "regrade-batch" if report["source_schema"] == 1 else report["source_schema"].removeprefix("repo_suites.")
        first = (f"{schema} {report['state']}  {report['received']}/{report['size']} positions  "
                 f"{report['measured']} measured  {report['unmeasured']} unmeasured  {report['pending']} pending")
    lines = [first]
    if report["reasons"]:
        lines.append("unmeasured  " + "  ".join(f"{k}={v}" for k, v in sorted(report["reasons"].items())))
    if tag := report.get("retag"):
        lines.append(f"retag among measured  {tag['compared']} compared  {tag['no_contract_sends']} without contract sends")
    if report["truncated_final_line"]:
        lines.append("Ignored the last line until its newline arrives.")
    if report["received"] and not report["receipt_digests_checked"]:
        lines.append("No receipt digests in this batch.")
    lines.append("This snapshot counts recorded positions only. It cannot confirm job activity or a final score.")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites batch-status",
        description="Read one offline progress snapshot of a message-impact, review-trace, review-impact or regrade batch.",
        epilog="Exit 0 includes empty and partial batches. Exit 2 means invalid or unreadable input. "
               "Only newline-terminated positions count. Unknown exclusion reasons appear as other.",
    )
    parser.add_argument("file", type=Path, metavar="FILE", help="batch JSONL file (up to 16 MiB and 2048 positions)")
    parser.add_argument("--json", action="store_true", help="print aggregate counts as JSON")
    args = parser.parse_args(argv)
    try:
        report = snapshot(args.file)
    except ValueError as exc:
        print(f"batch-status: {exc}", file=sys.stderr)
        return 2
    except OSError:
        print("batch-status: cannot read the batch file", file=sys.stderr)
        return 2
    print(canon(report) if args.json else _text(report))
    return 0
