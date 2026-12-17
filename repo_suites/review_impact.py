from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from collections import Counter
from collections.abc import Sequence
from datetime import datetime
from itertools import islice
from pathlib import Path
from tempfile import TemporaryDirectory

from . import regrade, regrade_at, regrade_diff, replay, replay_prepare
from .rt_common import canon

REVIEWERS = {"review-loop": "reviewer", "falsify-loop": "falsifier", "team-falsify": "falsifier"}
MATCH = ("task", "mode", "base", "orchestration_mode", "image", "runtime", "config_sha256", "current_verifier_sha256")
TRANSITIONS = {(0, 0): "still_failed", (0, 1): "improved", (1, 0): "regressed", (1, 1): "still_passed"}


def _session(run: Path, role: str) -> tuple[float, str]:
    directory = run / f"omp-session-{role}"
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError("missing_session")
    entries = list(islice(directory.iterdir(), 65))
    logs = [path for path in entries if path.suffix == ".jsonl"]
    if len(entries) > 64 or len(logs) != 1 or logs[0].is_symlink() or not logs[0].is_file():
        raise ValueError("ambiguous_session")
    with logs[0].open("rb") as stream:
        for idx in range(2):
            line = stream.readline(8193)
            if len(line) > 8192 or not line.endswith(b"\n"):
                break
            try:
                row = json.loads(line, object_pairs_hook=replay_prepare.unique_fields)
            except (ValueError, RecursionError):
                break
            if not isinstance(row, dict):
                break
            if row.get("type") == "title" and idx == 0:
                continue
            if row.get("type") != "session" or not isinstance(row.get("timestamp"), str):
                break
            try:
                opened = datetime.fromisoformat(row["timestamp"])
                if opened.tzinfo is None:
                    break
                return opened.timestamp(), hashlib.sha256(line).hexdigest()
            except (ValueError, OverflowError, OSError):
                break
    raise ValueError("invalid_session_header")


def _before_review(run: Path, summary: replay.Row, rows: list[replay.Row]) -> replay.Row:
    mode = summary.get("orchestration_mode")
    critic = REVIEWERS.get(mode) if isinstance(mode, str) else None
    seats = summary.get("seats")
    if not critic or not isinstance(seats, dict) or not isinstance(seats.get(critic), dict):
        raise ValueError("unsupported_review")
    if seats[critic].get("timed_out") is not False or seats[critic].get("exit_code") != 0:
        raise ValueError("incomplete_review")
    start, digest = _session(run, critic)
    times = [r["ts"] for r in rows]
    if not times[0] < start < times[-1] or times != sorted(times) or start in times:
        raise ValueError("ambiguous_clock")
    seq = sum(t < start for t in times)
    fixes: dict[str, tuple[float, str]] = {}
    for row in rows[seq:]:
        if row["kind"] != "push":
            continue
        stem = f"{row['seat']}_pass2" if mode == "team-falsify" else "pass2"
        if stem not in seats or "/" in stem or "\\" in stem:
            raise ValueError("missing_revision_session")
        if stem not in fixes:
            if len(fixes) >= 64:
                raise ValueError("too_many_sessions")
            fixes[stem] = _session(run, stem)
        if not start < fixes[stem][0] < row["ts"]:
            raise ValueError("ambiguous_clock")
    return {"through_event": seq, "boundary": "inferred_session_start", "reviewer": critic,
            "review_header_sha256": digest, "revision_header_sha256": {k: v[1] for k, v in fixes.items()}}


def _locate(run: Path, seq: int | None) -> replay.Row:
    with TemporaryDirectory(prefix="review-boundary-") as temp:
        staged = Path(temp) / "trial"
        info = replay_prepare.prepare(run, staged)
        rows = replay._rows(staged)
        summary = replay_prepare._object(staged / "summary.json")
        boundary = (_before_review(run, summary, rows) if seq is None
                    else {"through_event": seq, "boundary": "explicit_event"})
        until = boundary["through_event"]
        if not 1 < until < len(rows):
            raise ValueError("invalid_boundary")
        details = run / "details.json"
        extra = replay_prepare._bounded_read(details, replay_prepare.LIMITS["summary.json"]) if os.path.lexists(details) else None
        return dict(boundary, original_files_sha256=info["source_sha256"], original_event_head=info["event_head"],
                    details_sha256=hashlib.sha256(extra).hexdigest() if extra is not None else None,
                    verifier_sha256=info["current_verifier_sha256"], task_sha256=info["task_sha256"],
                    task=info["task"], orchestration_mode=info["orchestration_mode"], event_kind=rows[until-1]["kind"],
                    final_refs=rows[-1]["data"]["refs"], later_pushes=sum(v["kind"] == "push" for v in rows[until:]))


def _consistent(info: replay.Row, first: replay.Row, last: replay.Row) -> bool:
    files = dict(last["files_sha256"])
    task = files.pop("task.json")
    files["summary.json"] = last["summary_sha256"]
    return (
        info["original_files_sha256"] == first["original_files_sha256"] == files
        and info["original_event_head"] == first["original_event_head"] == last["event_head"]
        and first["prefix_files_sha256"]["task.json"] == task == info["task_sha256"]
        and info["verifier_sha256"] == first["current_verifier_sha256"]
        and first["grader_source_sha256"] == last["source_sha256"]
        and first["original_reward"] == last["stored_reward"]
        and all(first[k] == last[k] for k in MATCH)
    )


def _measure(run: Path, image: str, timeout: int, report: replay.Row, selection: replay.Row) -> None:
    first = regrade_at.regrade_at(run, report["through_event"], image, timeout)
    if first["status"] != "graded":
        report.update(reason="before_" + first["reason"])
        return
    if issue := regrade_diff.grade_problem(first, first["grade"]):
        report.update(reason="before_" + issue)
        return
    last = regrade.regrade(run, image, timeout)
    if last["status"] not in ("match", "mismatch"):
        report.update(reason="final_" + last["reason"])
        return
    if issue := regrade_diff.grade_problem(last, last["replayed_reward"]):
        report.update(reason="final_" + issue)
        return
    if not _consistent(report, first, last):
        report.update(reason="inconsistent_evidence_or_grader")
        return
    if report["boundary"] == "inferred_session_start" and _locate(run, None) != selection:
        report.update(reason="review_boundary_changed")
        return
    grade, final = first["grade"], last["replayed_reward"]
    report.update(status="compared", reason="paired", transition=TRANSITIONS[grade, final], delta=final-grade,
                  before=grade, final=final, original_reward=last["stored_reward"], prefix_refs=first["prefix_refs"],
                  historical_verifier_sha256=last["historical_verifier_sha256"],
                  same_refs=first["prefix_refs"] == report["final_refs"], verifier_sha256=last["current_verifier_sha256"],
                  before_checks=first["checks"], final_checks=last["checks"], image=last["image"], runtime=last["runtime"],
                  before_failures=first["failures"], final_failures=last["failures"], grader_source_sha256=last["source_sha256"],
                  selected_event_hash=first["selected_event_hash"], prefix_event_head=first["prefix_event_head"])


def review_impact(run: Path, image: str, timeout: int, seq: int | None = None) -> replay.Row:
    report: replay.Row = {"schema": "repo_suites.review-impact.v1", "trial": run.name, "status": "unmeasured",
                          "reason": "invalid_record", "counterfactual": True, "before": None, "final": None}
    try:
        selection = _locate(run, seq)
        report.update(selection)
        _measure(run, image, timeout, report, selection)
    except ValueError as exc:
        allowed = {"invalid_boundary", "ambiguous_session", "ambiguous_clock", "missing_session", "invalid_session_header",
                   "unsupported_review", "incomplete_review", "missing_revision_session", "too_many_sessions"}
        report.update(reason=str(exc) if str(exc) in allowed else "invalid_record")
    except (OSError, RuntimeError, TypeError, KeyError, AssertionError, OverflowError, subprocess.SubprocessError) as exc:
        report.update(reason="invalid_record", error_type=type(exc).__name__)
    return report


def _demo(image: str, timeout: int, seq: int | None) -> replay.Row:
    from . import _review_demo

    try:
        with TemporaryDirectory(prefix="review-demo-") as folder:
            trial, push = _review_demo.build(Path(folder))
            report = review_impact(trial, image, timeout, push if seq is None else seq)
    except (OSError, RuntimeError, AssertionError, subprocess.SubprocessError, KeyError, ValueError) as exc:
        report = {"schema": "repo_suites.review-impact.v1", "trial": _review_demo.NAME, "status": "unmeasured",
                  "reason": "demo_setup_failed", "error_type": type(exc).__name__, "counterfactual": True,
                  "before": None, "final": None}
    return dict(report, synthetic_demo=True)


def _batch_summary(args: argparse.Namespace) -> replay.Row:
    from . import review_impact_batch

    statuses = ("compared", "unmeasured")
    counts = {name: 0 for name in (*TRANSITIONS.values(), *statuses, "later_push", "changed_refs")}
    workflows: dict[str, dict[str, int]] = {}
    revised: dict[str, dict[str, int]] = {}
    reasons: Counter[str] = Counter()
    batch_id = None
    size = 0
    resume: replay.Row = {}
    for record in review_impact_batch.records(args, resume):
        batch = record["batch"]
        if batch_id is None:
            batch_id, size = batch["id"], batch["size"]
        assert batch_id == batch["id"] and size == batch["size"]
        assert batch["index"] == counts["compared"] + counts["unmeasured"] + 1
        status = record["status"]
        counts[status] += 1
        if status == "unmeasured":
            reasons[record["reason"]] += 1
            continue
        mode = record["orchestration_mode"]
        assert mode in REVIEWERS and record["boundary"] == "inferred_session_start"
        group = workflows.setdefault(mode, {name: 0 for name in TRANSITIONS.values()})
        outcome = record["transition"]
        group[outcome] += 1
        counts[outcome] += 1
        if record["later_pushes"] > 0:
            revised.setdefault(mode, {name: 0 for name in TRANSITIONS.values()})[outcome] += 1
            counts["later_push"] += 1
        counts["changed_refs"] += int(not record["same_refs"])
    assert batch_id and counts["compared"] + counts["unmeasured"] == size
    assert sum(sum(g.values()) for g in workflows.values()) == counts["compared"]
    assert sum(sum(g.values()) for g in revised.values()) == counts["later_push"]
    assert sum(reasons.values()) == counts["unmeasured"]
    return {"schema": "repo_suites.review-impact-batch.v1", "batch_id": batch_id, "directories": size,
            "counts": counts, "compared_by_workflow": workflows, "revised_by_workflow": revised,
            "unmeasured_reasons": dict(reasons), "resume": resume}


def _batch_main(args: argparse.Namespace) -> int:
    try:
        summary = _batch_summary(args)
    except KeyboardInterrupt:
        print("Interrupted. Completed rows remain in the output file.", file=sys.stderr)
        return 130
    if args.json:
        print(canon(summary))
    else:
        print(f"directories={summary['directories']} " + " ".join(f"{k}={v}" for k, v in summary["counts"].items()))
        for reason, count in sorted(summary["unmeasured_reasons"].items()):
            print(f"unmeasured {reason}={count}")
        if args.resume_from is not None:
            resume = summary["resume"]
            print(f"reused={resume['reused']} retried={canon(resume['retried'])} ignored_tail={resume['ignored_tail']}")
    return 2 if summary["counts"]["unmeasured"] else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites review-impact")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("run", nargs="?", type=Path, help="original recorded directory (read only)")
    source.add_argument("--demo", action="store_true", help="try the scripted ledger handoff at the last push (event 14)")
    source.add_argument("--runs", type=Path, metavar="DIR", help="compare each immediate recorded trial in name order")
    parser.add_argument("--max-runs", type=int, metavar="N", help="required with --runs, reject larger batches before grading")
    parser.add_argument("--out", type=Path, metavar="NEW.jsonl", help="required with --runs, new receipts file outside DIR")
    parser.add_argument("--resume-from", type=Path, metavar="OLD.jsonl",
                        help="read a trusted previous batch, check the completed prefix and write a fresh --out")
    regrade.add_grade_options(parser)
    parser.description = "Compare a submitted revision with the final run using the same offline verifier twice."
    parser.epilog = ("By default, infer the last event before a completed OMP reviewer or falsifier session. "
                     "Keep later messages out of the first grade. A score change does not prove review caused it. "
                     "Exit 0 compared, 2 unmeasured. The timeout applies to each grade. "
                     "For --runs, infer each cutoff separately. --json prints the batch summary to stdout. "
                     "Resume checks trial inputs, session headers, grader, image, timeout and --max-runs. "
                     "It retries unmeasured, stale and old unsealed rows. An unfinished last line is ignored.")
    parser.add_argument("--through-event", type=int, metavar="SEQ", help="choose the inclusive earlier boundary explicitly")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not 1 <= args.timeout <= 300:
        parser.error("--timeout must be in 1..300 seconds")
    if args.runs is not None:
        if args.through_event is not None or args.out is None or args.max_runs is None:
            parser.error("--runs requires --out and --max-runs and cannot use a shared --through-event")
        return _batch_main(args)
    if args.out is not None or args.max_runs is not None or args.resume_from is not None:
        parser.error("--out, --max-runs and --resume-from require --runs")
    r = (_demo(args.image, args.timeout, args.through_event) if args.demo
         else review_impact(args.run, args.image, args.timeout, args.through_event))
    measured = r["status"] == "compared"
    if measured:
        text = (f"{r['transition']} {r['before']} -> {r['final']} trial={r['trial']} through_event={r['through_event']} "
                f"boundary={r['boundary']} later_pushes={r['later_pushes']} same_refs={r['same_refs']}")
    else:
        text = f"unmeasured ({r['reason']}) trial={r['trial']}"
    if args.demo and measured:
        failures = ",".join(r["before_failures"]) or "none"
        text += f" same_checks={r['before_checks'] == r['final_checks']} before_failures={failures}"
    print(canon(r) if args.json else text)
    return 0 if measured else 2


def _dst_session(run: Path, role: str, stamp: str, seed: int) -> Path:
    directory = run / f"omp-session-{role}"
    directory.mkdir()
    log = directory / f"session-{seed}.jsonl"
    records = [{"type": "title"}, {"type": "session", "timestamp": "1970-01-01T00:01:" + stamp + "+00:00"}]
    log.write_text("".join(canon(row) + "\n" for row in records), encoding="utf-8")
    return log


def _dst_case(root: Path, seed: int) -> None:
    from unittest.mock import patch

    from . import replay_checkpoint

    run, rows, refs = regrade_at._dst_history(root, seed, "team")
    image = "sha256:" + "c" * 64
    summary = replay_prepare._object(run / "summary.json")
    stem = rows[3]["seat"] + "_pass2"
    summary.update(orchestration_mode="team-falsify", seats={"falsifier": {"timed_out": False, "exit_code": 0}, stem: {}})
    (run / "summary.json").write_text(canon(summary), encoding="utf-8")
    log = _dst_session(run, "falsifier", "50", seed)
    _dst_session(run, stem, "51", seed)
    original = {p.name: replay_checkpoint.file_sha256(p) for p in run.iterdir() if p.is_file()}
    state: replay.Row = {"grades": (1, 0), "fault": ""}

    def grade(work: Path, digest: str, timeout: int) -> replay.Row:
        trial = work / "trial"
        events = replay._rows(trial)
        earlier = len(events) == 4
        assert digest == image and timeout == 11
        assert events[:-1] == rows[:len(events)-1]
        if earlier:
            assert events[-1]["data"]["refs"] == refs
        if not earlier and state["fault"] == "timeout":
            raise TimeoutError
        if not earlier and state["fault"] == "boundary":
            log.write_text(log.read_text().replace(":50+", ":49.900+"))
        outcome = state["grades"][0 if earlier else 1]
        if earlier and state["fault"] == "contradiction":
            outcome = 0
        return {"reason": "graded", "runtime": ["py", "git"], "stored_reward": 0, "replayed_reward": outcome,
                "checks": {"unit": bool(outcome) or state["fault"] == "contradiction"},
                "failures": ["check_timeout"] if not earlier and state["fault"] == "invalid" else ([] if outcome else ["check_failed:unit"]),
                "source_sha256": regrade.guest.source_digest(work / "repo_suites"),
                "files_sha256": {f: replay_checkpoint.file_sha256(trial / f) for f in regrade.guest.FILES}}

    with patch.object(regrade, "_image", return_value=image), patch.object(regrade, "_run", side_effect=grade) as execute:
        for pair, decision in TRANSITIONS.items():
            state["grades"] = pair
            info = review_impact(run, image, 11)
            assert (info["before"], info["final"]) == pair and info["transition"] == decision, (seed, info)
            assert info["prefix_refs"] == refs and not info["same_refs"] and info["through_event"] == 3
            assert info["later_pushes"] == 1 and info["original_reward"] == 0 and info["counterfactual"]
        count = execute.call_count
        for fault, expected in (("contradiction", "before_inconsistent_checks"), ("invalid", "final_verifier_error")):
            state["fault"] = fault
            rejected = review_impact(run, image, 11)
            assert rejected["reason"] == expected and rejected["status"] == "unmeasured"
            assert rejected["before"] is rejected["final"] is None
        assert execute.call_count == count + 3
        state["fault"] = "timeout"
        assert review_impact(run, image, 11)["reason"] == "final_timeout"
        state["fault"] = "boundary"
        assert review_impact(run, image, 11)["reason"] == "review_boundary_changed"
        count = execute.call_count
        log.with_name("another.jsonl").write_bytes(log.read_bytes())
        assert review_impact(run, image, 11)["reason"] == "ambiguous_session" and execute.call_count == count
        state["fault"] = ""
        assert review_impact(run, image, 11, 3)["status"] == "compared"
        assert review_impact(run, image, 11, 2)["reason"] == "before_missing_seat_push"
        assert review_impact(run, image, 11, 5)["reason"] == "invalid_boundary"
    assert {p.name: replay_checkpoint.file_sha256(p) for p in run.iterdir() if p.is_file()} == original


def _dst_demo(seed: int) -> None:
    from unittest.mock import patch

    from . import replay_checkpoint

    image = f"sha256:{seed:064x}"

    def grade(work: Path, digest: str, timeout: int) -> replay.Row:
        trial = work / "trial"
        events = replay._rows(trial)
        done = events[-2]["kind"] == "task_done"
        assert digest == image and timeout == 14 and events[-2]["seq"] == (15 if done else 14)
        assert events[-2]["seat"] == "settlement" and len(events) in (15, 16)
        return {"reason": "graded", "runtime": ["py", "git"], "stored_reward": 1, "replayed_reward": int(done),
                "checks": {"unit": True, "ledgerskew": True}, "failures": [] if done else ["settlement_done_missing"],
                "source_sha256": regrade.guest.source_digest(work / "repo_suites"),
                "files_sha256": {f: replay_checkpoint.file_sha256(trial / f) for f in regrade.guest.FILES}}

    assert build_parser().parse_args(["--demo", "--image", image]).demo
    with patch.object(regrade, "_image", return_value=image), patch.object(regrade, "_run", side_effect=grade) as run:
        early, late = _demo(image, 14, None), _demo(image, 14, 15)
        assert early["transition"] == "improved" and late["transition"] == "still_passed"
        assert early["original_files_sha256"] == late["original_files_sha256"]
        assert early["before_failures"] == ["settlement_done_missing"] and not late["before_failures"]
        for result in (early, late):
            assert result["synthetic_demo"] and result["same_refs"] and result["later_pushes"] == 0
            assert result["before_checks"] == result["final_checks"] and result["final"] == 1
        assert _demo(image, 14, 13)["reason"] == "before_missing_seat_push" and run.call_count == 4
        run.side_effect = TimeoutError
        assert _demo(image, 14, None)["reason"] == "before_timeout" and run.call_count == 5
    with patch("repo_suites._review_demo.build", side_effect=OSError):
        failed = _demo(image, 14, None)
        assert failed["reason"] == "demo_setup_failed" and failed["before"] is failed["final"] is None


def _dst_batch(root: Path, seed: int) -> None:
    import random
    from contextlib import redirect_stderr, redirect_stdout
    from io import StringIO
    from unittest.mock import patch

    from . import cli, regrade_diff

    folder = root / "saved"
    folder.mkdir(parents=True)
    names = ["a", "b", "c", "d", "e"]
    digest = f"sha256:{seed:064x}"
    pairs = random.Random(seed).sample(list(TRANSITIONS), 4)
    for name in names:
        (folder / name).mkdir()
        (folder / name / "summary.json").write_text("{}", encoding="utf-8")
    command = ["review-impact", "--runs", str(folder), "--image", "tag", "--max-runs", "5", "--json", "--out"]
    for fault in ("none", "incomplete", "interrupted"):
        out = root / (fault + ".jsonl")

        def measure(trial: Path, image: str, timeout: int, out: Path = out, fault: str = fault) -> replay.Row:
            assert (image, timeout) == (digest, 90)
            idx = names.index(trial.name)
            assert len(list(regrade_diff._read(out))) == idx
            if idx == 4 and fault == "incomplete":
                return {"status": "unmeasured", "reason": "incomplete_review"}
            if idx == 4 and fault == "interrupted":
                raise KeyboardInterrupt
            pair = pairs[idx] if idx < 4 else (1, 1)
            return {"status": "compared", "trial": trial.name, "transition": TRANSITIONS[pair],
                    "boundary": "inferred_session_start", "orchestration_mode": "review-loop" if idx < 4 else "team-falsify",
                    "later_pushes": int(idx < 4), "same_refs": idx >= 4}

        with (patch.object(regrade, "_image", return_value=digest) as inspect,
              patch("secrets.token_hex", return_value=digest[7:]),
              patch.object(sys.modules[__name__], "review_impact", measure),
              redirect_stderr(StringIO()), redirect_stdout(StringIO()) as stdout):
            code = cli.main([*command, str(out)])
        inspect.assert_called_once_with("tag")
        rows = list(regrade_diff._read(out))
        assert len(rows) == (4 if fault == "interrupted" else 5)
        assert all(r["batch"] == {"id": rows[0]["batch"]["id"], "size": 5, "index": i} for i, r in enumerate(rows, 1))
        assert code == {"none": 0, "incomplete": 2, "interrupted": 130}[fault]
        if fault == "interrupted":
            assert not stdout.getvalue()
            continue
        summary = json.loads(stdout.getvalue())
        assert summary["batch_id"] == rows[0]["batch"]["id"] and summary["directories"] == 5
        totals = summary["counts"]
        assert totals["compared"] == (5 if fault == "none" else 4)
        assert totals["improved"] == totals["regressed"] == totals["still_failed"] == 1
        assert totals["changed_refs"] == totals["later_push"] == 4
        assert totals["still_passed"] == (2 if fault == "none" else 1)
        assert summary["unmeasured_reasons"] == ({} if fault == "none" else {"incomplete_review": 1})
        assert set(summary["compared_by_workflow"]["review-loop"].values()) == {1}
        assert summary["revised_by_workflow"] == {"review-loop": summary["compared_by_workflow"]["review-loop"]}


def run_dst(root: Path) -> None:
    from . import _sim_review_resume

    _sim_review_resume.run_dst(root / "resume", 132421)
    _dst_batch(root / "batch", 132420)
    _dst_demo(132419)
    for seed in (132417, 132418):
        _dst_case(root / str(seed), seed)
