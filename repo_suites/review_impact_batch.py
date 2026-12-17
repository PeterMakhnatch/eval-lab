from __future__ import annotations

import argparse
import json
import os
import stat
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

from . import regrade, regrade_batch, regrade_diff, replay, replay_prepare, review_impact
from .rt_common import canon, sha256_text

STATUSES = ("compared", "unmeasured")


def _stamp(row: replay.Row, options: str) -> replay.Row:
    return {"schema": 1, "options_sha256": options, "receipt_sha256": sha256_text(canon([options, row]))}


def _decode(line: bytes, index: int, trials: list[Path], identity: str | None) -> replay.Row:
    try:
        row = json.loads(line.decode("utf-8"), object_pairs_hook=replay_prepare.unique_fields)
        if not isinstance(row, dict):
            raise ValueError
        batch = row.pop("batch")
        if not isinstance(batch, dict) or not regrade_diff._digest(batch.get("id")):
            raise ValueError
        expected = {"id": identity or batch["id"], "index": index, "size": len(trials)}
        if canon(batch) != canon(expected) or row.get("trial") != trials[index-1].name:
            raise ValueError
        if (row.get("schema") != "repo_suites.review-impact.v1" or row.get("counterfactual") is not True
                or row.get("status") not in STATUSES):
            raise ValueError
        if "checkpoint" in row:
            stamp = row.pop("checkpoint")
            if not isinstance(stamp, dict) or not regrade_diff._digest(stamp.get("options_sha256")):
                raise ValueError
            if canon(stamp) != canon(_stamp(row, stamp["options_sha256"])):
                raise ValueError
            row["checkpoint"] = stamp
        return dict(row, batch=batch)
    except (KeyError, RecursionError, ValueError) as exc:
        raise ValueError(f"invalid or mismatched --resume-from receipt at line {index}") from exc


def _prefix(path: Path, root: Path, maximum: int) -> tuple[list[replay.Row], bool]:
    path, root = regrade_batch._path(path), regrade_batch._path(root)
    if path.is_relative_to(root) or not path.is_file() or path.stat().st_size > regrade_diff.MAX_BYTES:
        raise ValueError("--resume-from requires a bounded regular file outside --runs")
    trials = regrade_batch._discover(root, maximum)
    prior: list[replay.Row] = []
    with open(path, "rb", opener=regrade_batch._private) as stream:
        for index in range(1, len(trials) + 2):
            line = stream.readline(regrade_diff.MAX_LINE + 1)
            if not line:
                return prior, False
            if index > len(trials) or len(line) > regrade_diff.MAX_LINE or stream.tell() > regrade_diff.MAX_BYTES:
                raise ValueError("--resume-from exceeds receipt or trial limits")
            if not line.endswith(b"\n"):
                return prior, True
            first_id = prior[0]["batch"]["id"] if prior else None
            prior.append(_decode(line, index, trials, first_id))
    raise AssertionError("unbounded review checkpoint")


def _check(row: replay.Row, trial: Path, pinned: str, options: str) -> str:
    from . import review_report

    if row["trial"] != trial.name:
        raise ValueError("trial selection changed during resume")
    if row["status"] == "unmeasured":
        return "unmeasured"
    if "checkpoint" not in row:
        return "legacy"
    if row["checkpoint"]["options_sha256"] != options or row.get("image") != pinned:
        return "options"
    if row.get("grader_source_sha256") != regrade.guest.source_digest(Path(regrade.__file__).parent):
        return "grader"
    try:
        review_report._case(row)
        review_report._runtime(row)
        selection = review_impact._locate(trial, None)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, AssertionError, OverflowError, subprocess.SubprocessError):
        return "evidence"
    if any(key not in row or row[key] != value for key, value in selection.items()):
        return "evidence"
    return "reused"


def _sync(path: Path, first: bool) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("expected regular checkpoint output")
        os.fsync(fd)
    finally:
        os.close(fd)
    if first:
        parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)


def records(args: argparse.Namespace, progress: replay.Row) -> Iterator[replay.Row]:
    if not 1 <= args.max_runs <= regrade_batch.MAX_RUNS:
        raise ValueError(f"--max-runs must be in 1..{regrade_batch.MAX_RUNS}")
    prior, torn = _prefix(args.resume_from, args.runs, args.max_runs) if args.resume_from is not None else ([], False)
    progress.update(previous=len(prior), ignored_tail=torn, reused=0, retried={})
    if args.resume_from is not None:
        print(f"Checking {len(prior)} previous receipts, ignored unfinished line={torn}", file=sys.stderr)
    options = sha256_text(canon([args.image, args.timeout, args.max_runs]))
    cursor = iter(prior)

    def measure(trial: Path, image: str, timeout: int) -> replay.Row:
        previous = next(cursor, None)
        if previous is not None:
            decision = _check(previous, trial, image, options)
            if decision == "reused":
                progress["reused"] += 1
                return {k: v for k, v in previous.items() if k != "batch"}
            retries = progress["retried"]
            retries[decision] = retries.get(decision, 0) + 1
        row = review_impact.review_impact(trial, image, timeout)
        return dict(row, checkpoint=_stamp(row, options))

    batch = regrade_batch.write_batch(args.runs, args.out, args.image, args.max_runs, args.timeout, measure, STATUSES)
    for row in batch:
        _sync(args.out, row["batch"]["index"] == 1)
        yield row
    if next(cursor, None) is not None:
        raise ValueError("trial selection changed during resume")
    assert progress["reused"] + sum(progress["retried"].values()) == len(prior)
