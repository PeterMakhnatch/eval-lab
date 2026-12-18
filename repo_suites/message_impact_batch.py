from __future__ import annotations

import argparse
from pathlib import Path

from . import message_impact, message_report, review_trace_batch
from .rt_common import canon, sha256_text

Row = message_impact.Row


def _locate(trial: Path, row: Row) -> str | None:
    try:
        info, _ = message_impact._original(trial)
        fields = ("task", "mode", "orchestration_mode", "current_verifier_sha256",
                  "historical_verifier_sha256", "config_sha256", "task_sha256")
        if any(info[key] != row[key] for key in fields):
            return None
        if info["recorded_reward"] != row["stored_reward"] or info["source_sha256"] != row["original_files_sha256"]:
            return None
        if info["event_head"] != row["grades"]["original"]["event_head"]:
            return None
        return sha256_text(canon(info))
    except message_impact.ERRORS:
        return None


def _compare(trial: Path, image: str, args: argparse.Namespace) -> Row:
    return message_impact.message_impact(trial, image, args.timeout, redact_text=args.redact_text)


def main(args: argparse.Namespace) -> int:
    options: list[object] = ["message-impact", args.image, args.timeout, args.max_runs, args.redact_text]
    plan = review_trace_batch.Plan("message-impact", "compared", "message-report", _locate, message_report._validate,
                                   _compare, options)
    return review_trace_batch.execute(args, plan)
