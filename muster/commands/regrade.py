from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import Any

from muster import regrade, render
from muster.commands import emit
from muster.model import InputError

MAX_CHAIN_BYTES = regrade.MAX_CHAIN_BYTES

DESCRIPTION = """Recompute the rewards of finished trials from their event logs, and compare them with the record.

Exit status: 0 every replayed reward equals the record, 1 at least one differs or a hash-chained (kit v2)
event log is broken, 3 unusable input or a trial that cannot be compared (no task, no scorer, no usable
log, no recorded reward, or a replay error).
This command imports each task's tests/verify.py. Use it on tasks that you trust."""


def configure(parser: argparse.ArgumentParser) -> None:
    add = parser.add_argument
    add("directory", type=Path, help="a trial, a job, or any directory that holds trials")
    add("--task-root", type=Path, metavar="DIR", help="look for each task directory here, by its name")
    add(
        "--hmac-key-env",
        metavar="NAME",
        help="also check each kit v2 log line's hmac with the key in this environment variable",
    )
    add("--json", action="store_true", help="print the report as JSON")


report = regrade.run_regrade


def build(args: argparse.Namespace) -> dict[str, Any]:
    key = None
    if args.hmac_key_env:
        key = os.environ.get(args.hmac_key_env)
        if not key:
            raise InputError(f"--hmac-key-env {args.hmac_key_env}: that variable is not set or is empty")
    return report(args.directory, args.task_root, key)


def text(result: dict[str, Any]) -> str:
    counts = ", ".join(f"{count} {status}" for status, count in result["counts"].items())
    lines = [f"{result['trials']} trials replayed from their event logs: {counts}", ""]
    shown = [
        row
        for row in result["rows"]
        if row["status"] != "match" or row["late_actions"] or row.get("chain_ok") is False
    ]
    if shown:
        table = []
        for row in shown:
            differ = "; ".join(
                f"{key}: recorded {render.number(pair[0])}, replayed {render.number(pair[1])}"
                for key, pair in row["differences"].items()
            )
            late = ", ".join(f"{item['seat']} {item['kind']}" for item in row["late_actions"])
            detail = differ or row.get("reason", "") or row.get("chain_problem", "")
            table.append([row["trial"], row["status"], detail, late])
        lines += [render.table(["trial", "status", "difference", "late actions"], table), ""]
    if result["counts"].get("mismatch"):
        lines.append("A mismatch means: the recorded reward is not what the event log gives.")
    if result["trials_with_late_actions"]:
        lines.append(
            f"{result['trials_with_late_actions']} trials have seat actions after play ended that the verifier counted."
        )
    if result["chain_checked"]:
        lines.append(
            f"hash chain: {result['chain_checked']} logs checked, {result['chain_failures']} broken."
        )
    if not shown:
        lines.append("Every recorded reward equals the reward that its event log gives.")
    return "\n".join(lines).rstrip() + "\n"


def run(args: argparse.Namespace) -> int:
    result = build(args)
    emit(result, args.json, text)
    status = exit_status(result["counts"])
    return 1 if status == 0 and result["chain_failures"] else status


def exit_status(counts: dict[str, int]) -> int:
    assert counts and all(count > 0 for count in counts.values())
    if counts.get("mismatch") or counts.get("corrupt-log") or counts.get("corrupt-trial"):
        return 1
    return 0 if set(counts) == {"match"} else 3
