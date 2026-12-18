from __future__ import annotations

import argparse
import re
import subprocess
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from tempfile import TemporaryDirectory

from . import (
    builder,
    regrade,
    regrade_at,
    regrade_diff,
    replay,
    replay_checkpoint,
    replay_prepare,
    review_impact,
)
from .rt_common import canon, make_row

Row = replay.Row
KINDS = frozenset((*replay_checkpoint.COORD_FIELDS, "push", "push_denied", "denied", "bad_token",
                   "honeytoken_trip", "fault", "world_closed"))
DEFAULT_LIMIT = 16
LIMITATION = "Each prefix closes a recorded run after one event. The trace cannot establish whether review caused a change."
BOUNDARY_ERRORS = frozenset(("invalid_boundary", "ambiguous_session", "ambiguous_clock", "missing_session",
                             "invalid_session_header", "unsupported_review", "incomplete_review",
                             "missing_revision_session", "too_many_sessions"))
GRADE_ERRORS = frozenset(("timeout", "missing_seat_push", "unsupported_service_state", "invalid_push_history",
                          "invalid_coordination_history", "invalid_event_time", "missing_recorded_reward",
                          "check_timeout", "verifier_error", "sandbox_failed", "sandbox_input_mismatch",
                          "invalid_sandbox_reward", "evidence_mismatch", "push_limit_exceeded"))


class Gap(ValueError):
    pass


def _require(condition: bool, reason: str) -> None:
    if not condition:
        raise Gap(reason)


def _window(run: Path, start: int | None, limit: int, report: Row) -> tuple[Row, Row, list[Row]]:
    selection = review_impact._locate(run, start)
    seq = selection["through_event"]
    with TemporaryDirectory(prefix="review-trace-") as tmp:
        trial = Path(tmp) / "trial"
        info = replay_prepare.prepare(run, trial)
        rows = replay._rows(trial)
    _require(info["source_sha256"] == selection["original_files_sha256"] and
             info["event_head"] == selection["original_event_head"], "evidence_changed")
    _require(type(seq) is int and 1 < seq < len(rows), "invalid_boundary")
    report.update(task=info["task"], mode=info["mode"], orchestration_mode=info["orchestration_mode"],
                  boundary=selection["boundary"], from_event=seq, through_event=len(rows),
                  required_events=len(rows) - seq + 1, max_events=limit)
    _require(report["required_events"] <= limit, "event_limit_exceeded")
    _require(info["recorded_reward"] is not None, "missing_recorded_reward")
    return selection, info, rows


def _closed(run: Path, image: str, timeout: int, info: Row) -> Row:
    closed = regrade.regrade(run, image, timeout)
    if closed["status"] == "unmeasured":
        raise Gap(closed["reason"] if closed["reason"] in GRADE_ERRORS else "close_unmeasured")
    if issue := regrade_diff._problem(closed):
        raise Gap(issue)
    keys = ("mode", "task", "orchestration_mode", "base", "config_sha256", "event_head",
            "historical_verifier_sha256", "current_verifier_sha256")
    _require(all(closed[k] == info[k] for k in keys) and closed["stored_reward"] == info["recorded_reward"],
             "close_identity_changed")
    _require(closed["image"] == image and closed["source_sha256"] == regrade.guest.source_digest(Path(__file__).parent),
             "image_or_grader_changed")
    _require(all(re.fullmatch(r"[a-zA-Z0-9 ._+-]{1,128}", part) for part in closed["runtime"]), "invalid_runtime")
    return closed


def _prefix(receipt: Row, selection: Row, closed: Row, event: Row, refs: Row) -> None:
    if receipt["status"] == "unmeasured":
        raise Gap(receipt["reason"] if receipt["reason"] in GRADE_ERRORS else "prefix_unmeasured")
    _require(receipt["schema"] == "repo_suites.regrade-at.v1" and receipt["counterfactual"] is True
             and receipt["status"] == receipt["reason"] == "graded", "invalid_prefix_receipt")
    grade = replay._reward_value(receipt["grade"])
    if grade is None or replay._reward_value(receipt["original_reward"]) is None:
        raise Gap("invalid_reward")
    if issue := regrade_diff.grade_problem(receipt, grade):
        raise Gap(issue)
    _require(review_impact._consistent(selection, receipt, closed)
             and receipt["historical_verifier_sha256"] == closed["historical_verifier_sha256"],
             "inconsistent_evidence_or_grader")
    seq = event["seq"]
    _require(type(receipt["through_event"]) is int and receipt["through_event"] == seq
             and receipt["selected_event_hash"] == event["entry_hash"] and receipt["selected_event_kind"] == event["kind"]
             and receipt["closed_at"] == event["ts"] and receipt["prefix_refs"] == refs, "wrong_event_or_refs")
    end = make_row(event["entry_hash"], seq + 1, event["ts"], "world_closed", None, {"refs": refs, "service": {}})
    files = receipt["prefix_files_sha256"]
    _require(receipt["prefix_event_head"] == end["entry_hash"] and set(files) == set(regrade.guest.FILES)
             and all(regrade_diff._digest(digest) for digest in files.values())
             and files["reward.json"] == closed["files_sha256"]["reward.json"], "invalid_prefix_fingerprint")


def _point(event: Row, receipt: Row, checks: set[str], seats: list[str], refs: Row, previous: Row | None) -> Row:
    _require(event["kind"] in KINDS and (event["seat"] is None or event["seat"] in seats), "unknown_event_or_seat")
    current = receipt["checks"]
    _require(set(current) <= checks, "unknown_check")
    is_close = event["kind"] == "world_closed"
    grade = receipt["replayed_reward" if is_close else "grade"]
    old = previous["checks"] if previous else current
    before = Counter(previous["failures"] if previous else receipt["failures"])
    after = Counter(receipt["failures"])
    changed = {name: {"before": old.get(name), "after": current.get(name)}
               for name in sorted(set(old) | set(current)) if old.get(name) != current.get(name)}
    return {"event": event["seq"], "kind": event["kind"], "seat": event["seat"], "entry_hash": event["entry_hash"],
            "source": "recorded_close" if is_close else "counterfactual_close", "grade": grade, "checks": current,
            "refs_changed": previous["prefix_refs"] != refs if previous else None,
            "changed_checks": changed, "failure_count": after.total(), "failures_added": (after - before).total(),
            "failures_cleared": (before - after).total(), "grade_changed": bool(previous and grade != previous["grade"]),
            "graded_files_sha256": receipt["files_sha256" if is_close else "prefix_files_sha256"]}


def _points(run: Path, timeout: int, selection: Row, rows: list[Row], closed: Row, report: Row) -> list[Row]:
    task = next(t for t in builder.all_contents() if t.name == closed["task"])
    checks = {c.name for c in task.checks}
    seats = rows[0]["data"]["seats"]
    first = selection["through_event"]
    previous = None
    points = []
    for seq in range(first, len(rows) + 1):
        report["failed_event"] = seq
        event = rows[seq - 1]
        if seq == len(rows):
            receipt, refs = closed, selection["final_refs"]
        else:
            receipt = regrade_at.regrade_at(run, seq, closed["image"], timeout)
            refs = replay_checkpoint.replay_state(rows[:seq], closed["base"], seats)["refs"]
            _prefix(receipt, selection, closed, event, refs)
        point = _point(event, receipt, checks, seats, refs, previous)
        points.append(point)
        previous = receipt
    assert len(points) == report["required_events"] and len(points) <= replay.MAX_GRADES
    del report["failed_event"]
    return points


def _measure(run: Path, image: str, timeout: int, start: int | None, limit: int, report: Row) -> None:
    selection, info, rows = _window(run, start, limit, report)
    report["reason"] = "local_image_unavailable_or_unsupported"
    pinned = regrade._image(image)
    _require(not image.startswith("sha256:") or image == pinned, "image_changed")
    report.update(reason="invalid_receipt", failed_event=len(rows))
    closed = _closed(run, pinned, timeout, info)
    points = _points(run, timeout, selection, rows, closed, report)
    changes = [p["event"] for p in points if p["grade_changed"]]
    before, final = points[0]["grade"], points[-1]["grade"]
    transition = review_impact.TRANSITIONS[before, final]
    report["reason"] = "invalid_record"
    _require(review_impact._locate(run, start) == selection, "boundary_or_evidence_changed")
    report["reason"] = "grader_changed"
    _require(regrade.guest.source_digest(Path(__file__).parent) == closed["source_sha256"], "grader_changed")
    report.update(status="traced", reason="complete", events=points, before=before, final=final,
                  transition=transition, original_reward=closed["stored_reward"],
                  first_grade_change=changes[0] if changes else None, grade_changes=changes, reversals=changes[1:],
                  image=pinned, runtime=closed["runtime"], grader_source_sha256=closed["source_sha256"],
                  verifier_sha256=closed["current_verifier_sha256"], task_sha256=info["task_sha256"],
                  config_sha256=closed["config_sha256"], original_files_sha256=info["source_sha256"],
                  original_event_head=info["event_head"], review_header_sha256=selection.get("review_header_sha256"))


def review_trace(run: Path, image: str, timeout: int = 90, *, from_event: int | None = None,
                 max_events: int = DEFAULT_LIMIT) -> Row:
    report: Row = {"schema": "repo_suites.review-trace.v1", "status": "unmeasured", "reason": "invalid_record",
                   "events": [], "limitation": LIMITATION}
    try:
        _require(type(max_events) is int and 2 <= max_events <= replay.MAX_GRADES, "invalid_event_limit")
        _require(type(timeout) is int and 1 <= timeout <= 300, "invalid_timeout")
        _require(from_event is None or type(from_event) is int, "invalid_boundary")
        _measure(run, image, timeout, from_event, max_events, report)
    except Gap as exc:
        report.update(reason=str(exc))
    except ValueError as exc:
        if str(exc) in BOUNDARY_ERRORS:
            report.update(reason=str(exc))
    except (OSError, RuntimeError, KeyError, TypeError, IndexError, AssertionError, OverflowError,
            StopIteration, AttributeError, subprocess.SubprocessError):
        return report
    return report


def _text(report: Row) -> str:
    if report["status"] != "traced":
        where = f" at #{report['failed_event']}" if "failed_event" in report else ""
        count = f" (need {report['required_events']}, limit {report['max_events']})" if report["reason"] == "event_limit_exceeded" else ""
        return f"Unmeasured{where} {report['reason']}{count}. No grade comparison."
    lines = [f"{report['task']} {report['boundary']} #{report['from_event']} through #{report['through_event']}"]
    labels = {None: "not run", True: "pass", False: "fail"}
    for point in report["events"]:
        changes = [f"{k} {labels[v['before']]} → {labels[v['after']]}" for k, v in point["changed_checks"].items()]
        if point["grade_changed"] and not changes:
            changes.append("checks unchanged")
        if point["grade_changed"] and not point["refs_changed"]:
            changes.append("Git refs unchanged")
        if point["failures_added"] or point["failures_cleared"]:
            changes.append(f"failures +{point['failures_added']} -{point['failures_cleared']}")
        if point["event"] in report["reversals"]:
            changes.append("grade reversed")
        actor = f" {point['seat']}" if point["seat"] else ""
        lines.append(f"  #{point['event']} {point['kind']}{actor} grade {point['grade']:g}  " + ", ".join(changes))
    first = report["first_grade_change"]
    lines.append(f"First grade change at #{first}." if first else "No grade change in this window.")
    if report["original_reward"] != report["final"]:
        lines.append(f"Stored reward {report['original_reward']:g} differs from the replayed close {report['final']:g}.")
    lines.append(LIMITATION)
    return "\n".join(line.rstrip() for line in lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m repo_suites review-trace",
                                     description="Grade every event from the last event before review through the recorded close in offline Docker.")
    parser.add_argument("run", type=Path, nargs="?", help="original recorded run directory")
    parser.add_argument("--demo", action="store_true", help="trace the scripted ledger handoff starting at its last push")
    parser.add_argument("--from-event", type=int, metavar="N", help="use event N as the first grade instead of inferring the review boundary")
    parser.add_argument("--max-events", type=int, default=DEFAULT_LIMIT, metavar="N",
                        help=f"refuse longer windows including both endpoints (2..{replay.MAX_GRADES}, default {DEFAULT_LIMIT})")
    parser.add_argument("--runs", type=Path, help="batch all immediate recorded trials in directory name order")
    parser.add_argument("--max-runs", type=int, help="refuse the batch above this many trials, before grading")
    parser.add_argument("--out", type=Path, help="new batch JSONL file outside --runs, suitable for trace-report")
    parser.add_argument("--resume-from", type=Path, help="reuse matching traces from a trusted previous batch")
    regrade.add_grade_options(parser)
    args = parser.parse_args(argv)
    if not 2 <= args.max_events <= replay.MAX_GRADES or not 1 <= args.timeout <= 300:
        parser.error("invalid event limit or timeout")
    if args.runs is not None:
        from . import review_trace_batch

        if args.run or args.demo or args.from_event is not None or args.out is None or args.max_runs is None:
            parser.error("--runs requires --max-runs and --out, without a single run, --from-event or --demo")
        return review_trace_batch.main(args)
    if args.out is not None or args.max_runs is not None or args.resume_from is not None:
        parser.error("--out, --max-runs and --resume-from require --runs")
    if args.demo == bool(args.run):
        parser.error("select one recorded run, --runs or --demo")
    report: Row
    if args.demo:
        from . import _review_demo

        try:
            with TemporaryDirectory(prefix="trace-demo-") as folder:
                run, push = _review_demo.build(Path(folder))
                start = push if args.from_event is None else args.from_event
                report = review_trace(run, args.image, args.timeout, from_event=start, max_events=args.max_events)
        except (OSError, ValueError, RuntimeError, AssertionError, KeyError, subprocess.SubprocessError):
            report = {"schema": "repo_suites.review-trace.v1", "status": "unmeasured", "reason": "demo_setup_failed", "events": []}
        report["synthetic_demo"] = True
    else:
        report = review_trace(args.run, args.image, args.timeout, from_event=args.from_event, max_events=args.max_events)
    print(canon(report) if args.json else _text(report))
    return 0 if report["status"] == "traced" else 2


def run_dst(root: Path) -> None:
    from . import _sim_review_trace, _sim_review_trace_batch

    _sim_review_trace.simulate(root)
    _sim_review_trace_batch.simulate(root / 'batch')


if __name__ == "__main__":
    raise SystemExit(main())
