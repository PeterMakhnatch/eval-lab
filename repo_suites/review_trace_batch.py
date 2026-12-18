from __future__ import annotations

import argparse
import os
import secrets
import subprocess
import sys
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import (
    regrade,
    regrade_batch,
    replay,
    review_impact,
    review_impact_batch,
    review_trace,
    trace_report,
)
from .rt_common import canon, sha256_text

Row = replay.Row
MAX_RUNS = min(regrade_batch.MAX_RUNS, trace_report.MAX_LINES)
SELECTION_FIELDS = ("boundary", "original_files_sha256", "original_event_head", "verifier_sha256", "task_sha256",
                    "task", "orchestration_mode", "review_header_sha256")


@dataclass(frozen=True)
class Plan:
    command: str
    measured: str
    report: str
    locate: Callable[[Path, Row], str | None]
    validate: Callable[[Row], str | None]
    measure: Callable[[Path, str, argparse.Namespace], Row]
    options: list[object]


def _locate(trial: Path, row: Row) -> str | None:
    try:
        selection = review_impact._locate(trial, None)
        if row["from_event"] != selection["through_event"]:
            return None
        if any(row[key] != selection[key] for key in SELECTION_FIELDS):
            return None
        return sha256_text(canon(selection))
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, AssertionError, OverflowError,
            AttributeError, IndexError, subprocess.SubprocessError):
        return None


def _prior(path: Path | None, root: Path, names: str, size: int, plan: Plan) -> tuple[list[Row], bool]:
    if path is None:
        return [], False
    path = regrade_batch._path(path)
    if path.is_relative_to(root):
        raise ValueError("--resume-from must be outside --runs")
    tail: list[bool] = []
    entries = trace_report._read(path, tail, label=plan.command)
    prior = []
    identity = None
    for line, row in entries:
        batch = trace_report._batch(row, line, identity, measured=plan.measured)
        if not batch or batch["names_sha256"] != names or batch["size"] != size:
            raise ValueError(f"resume requires the same trial list and a {plan.command} batch")
        identity = batch
        plan.validate(row)
        prior.append(dict(row, batch=batch))
    if tail and len(prior) >= size:
        raise ValueError("trailing data after the last trial")
    return prior, bool(tail)


def _reuse(previous: Row, trial: Path, image: str, options: str, plan: Plan) -> str:
    if previous["status"] != plan.measured:
        return "unmeasured"
    if previous["image"] != image or previous["batch"]["options_sha256"] != options:
        return "options"
    if previous["grader_source_sha256"] != regrade.guest.source_digest(Path(regrade.__file__).parent):
        return "grader"
    if plan.locate(trial, previous) != previous["batch"]["selection_sha256"]:
        return "evidence"
    return "reused"


def _trace(trial: Path, image: str, args: argparse.Namespace) -> Row:
    return review_trace.review_trace(trial, image, args.timeout, max_events=args.max_events)


def _measure(trial: Path, image: str, args: argparse.Namespace, plan: Plan) -> tuple[Row, str | None]:
    row = plan.measure(trial, image, args)
    if plan.validate(row) is not None:
        return row, None
    selected = plan.locate(trial, row)
    if selected is None or row["image"] != image:
        raise ValueError("trial or image changed before checkpoint")
    return row, selected


def _record(row: Row, batch: Row, selection: str | None, budget: list[int]) -> bytes:
    meta = dict(batch, selection_sha256=selection)
    meta["receipt_sha256"] = sha256_text(canon([meta, row]))
    data = (canon(dict(row, batch=meta)) + "\n").encode()
    if len(data) > trace_report.MAX_LINE:
        raise ValueError("receipt exceeds the report line limit")
    trace_report._decode(data, budget)
    return data


def _write(args: argparse.Namespace, trials: list[Path], out: Path, prior: list[Row], header: Row,
           image: str, plan: Plan) -> Row:
    counts: Counter[str] = Counter()
    reasons: Counter[str] = Counter()
    retried: Counter[str] = Counter()
    reused = 0
    budget = [trace_report.MAX_OBJECTS]
    with open(regrade_batch._path(out), "xb", opener=regrade_batch._private) as output:
        for index, trial in enumerate(trials, 1):
            previous = prior[index - 1] if index <= len(prior) else None
            decision = _reuse(previous, trial, image, header["options_sha256"], plan) if previous else "new"
            if decision == "reused":
                assert previous
                row = {k: v for k, v in previous.items() if k != "batch"}
                selection = previous["batch"]["selection_sha256"]
                reused += 1
            else:
                if previous:
                    retried[decision] += 1
                row, selection = _measure(trial, image, args, plan)
            data = _record(row, dict(header, index=index), selection, budget)
            if output.tell() + len(data) > trace_report.MAX_BYTES:
                raise ValueError("batch exceeds the report size limit")
            output.write(data)
            output.flush()
            review_impact_batch._sync(out, index == 1)
            counts[row["status"]] += 1
            if row["status"] == "unmeasured":
                reasons[row["reason"]] += 1
            if index in (1, len(trials)) or index % 10 == 0:
                print(f"{index}/{len(trials)} {plan.measured} {counts[plan.measured]} unmeasured {counts['unmeasured']} "
                      f"reused {reused}", file=sys.stderr, flush=True)
    assert counts.total() == len(trials) and reused + retried.total() == len(prior)
    return {plan.measured: counts[plan.measured], "unmeasured": counts["unmeasured"], "reasons": dict(sorted(reasons.items())),
            "previous": len(prior), "reused": reused, "retried": dict(sorted(retried.items()))}


def batch(args: argparse.Namespace, plan: Plan) -> Row:
    if not 1 <= args.max_runs <= MAX_RUNS:
        raise ValueError(f"--max-runs must be in 1..{MAX_RUNS}")
    root, out = regrade_batch._path(args.runs), regrade_batch._path(args.out)
    if out.is_relative_to(root) or os.path.lexists(out) or not out.parent.is_dir():
        raise ValueError("--out must be a new file outside --runs under an existing parent")
    trials = regrade_batch._discover(root, args.max_runs)
    names = sha256_text(canon([p.name for p in trials]))
    prior, torn = _prior(args.resume_from, root, names, len(trials), plan)
    try:
        image = regrade._image(args.image)
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        raise ValueError("trusted local image unavailable") from exc
    if args.image.startswith("sha256:") and args.image != image:
        raise ValueError("image differs from requested digest")
    options = sha256_text(canon(plan.options))
    header = dict(id=secrets.token_hex(32), names_sha256=names, options_sha256=options, size=len(trials))
    result = _write(args, trials, out, prior, header, image, plan)
    return dict(result, ignored_tail=torn, image=image, batch_id=header["id"], size=len(trials))


def main(args: argparse.Namespace) -> int:
    options: list[object] = [args.image, args.timeout, args.max_events, args.max_runs]
    plan = Plan("review-trace", "traced", "trace-report", _locate, trace_report._receipt, _trace, options)
    return execute(args, plan)


def execute(args: argparse.Namespace, plan: Plan) -> int:
    try:
        result = batch(args, plan)
    except KeyboardInterrupt:
        print("Interrupted. Use --resume-from with a new --out file.", file=sys.stderr)
        return 130
    except (OSError, KeyError, TypeError, AttributeError, IndexError, OverflowError):
        print(f"{plan.command}: invalid trial data or checkpoint I/O error", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f"{plan.command}: {exc}", file=sys.stderr)
        return 2
    print(canon(result) if args.json else f"{result[plan.measured]}/{result['size']} {plan.measured}, "
          f"{result['unmeasured']} unmeasured, "
          f"{result['reused']} reused. Run {plan.report} on the output for details.")
    return 2 if result["unmeasured"] else 0
