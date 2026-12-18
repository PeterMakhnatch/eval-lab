from __future__ import annotations

import argparse
from functools import partial
from pathlib import Path

from . import message_impact, message_report, review_trace_batch
from .rt_common import canon, sha256_text

Row = message_impact.Row


def _matches(rows: list[Row], row: Row, *, redact_text: bool, retag: bool) -> bool:
    if row["schema"] != message_impact._schema(redact_text, retag):
        return False
    grades = row["grades"]
    if (message_impact.TEXT_ARM in grades) != redact_text:
        return False
    if retag:
        tags = message_impact._tag_summary(rows)
        if row["retag"] != tags or (message_impact.TAG_ARM in grades) != bool(tags["count"]):
            return False
        if tags["count"]:
            edited = message_impact._retagged(rows, message_impact._state(rows))
            point = grades[message_impact.TAG_ARM]
            if point["event_head"] != edited[-1]["entry_hash"] or point["events_sha256"] != message_impact._events_sha256(edited):
                return False
    return True


def _locate(trial: Path, row: Row, *, redact_text: bool, retag: bool) -> str | None:
    try:
        info, rows = message_impact._original(trial)
        if not _matches(rows, row, redact_text=redact_text, retag=retag):
            return None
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
    return message_impact.message_impact(trial, image, args.timeout, redact_text=args.redact_text, retag=args.retag)


def main(args: argparse.Namespace) -> int:
    options: list[object] = ["message-impact", args.image, args.timeout, args.max_runs, args.redact_text]
    if args.retag:
        options.extend(["retag", message_impact.TAG_FROM, message_impact.TAG_TO])
    locate = partial(_locate, redact_text=args.redact_text, retag=args.retag)
    plan = review_trace_batch.Plan("message-impact", "compared", "message-report", locate, message_report._validate,
                                   _compare, options)
    return review_trace_batch.execute(args, plan)
