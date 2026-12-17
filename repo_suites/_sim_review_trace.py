from __future__ import annotations

import json
import random
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from . import (
    regrade,
    regrade_at,
    replay,
    replay_checkpoint,
    replay_prepare,
    review_impact,
    review_trace,
)
from .rt_common import canon

SEED = 2026121703
IMAGE = f"sha256:{SEED:064x}"
PRIVATE = "PRIVATE-TRIAL-MESSAGE"


def _history(root: Path) -> tuple[Path, list[replay.Row], Path]:
    trial, rows, _ = regrade_at._dst_history(root, SEED, "team")
    seat, peer = rows[2]["seat"], rows[3]["seat"]
    entries = [(r["seq"], r["ts"], r["kind"], r["seat"], r["data"]) for r in rows]
    entries.insert(3, (None, 111.5, "send", seat, {"id": "m1", "to": peer, "kind": "notes", "text": PRIVATE}))
    rows = replay_checkpoint.chain_rows(entries)
    replay_checkpoint.write_rows(trial / "events.jsonl", rows)
    summary = replay_prepare._object(trial / "summary.json")
    stem = peer + "_pass2"
    summary.update(orchestration_mode="team-falsify", seats={"falsifier": {"timed_out": False, "exit_code": 0}, stem: {}})
    (trial / "summary.json").write_text(canon(summary), encoding="utf-8")
    log = review_impact._dst_session(trial, "falsifier", "50", SEED)
    review_impact._dst_session(trial, stem, "51", SEED)
    return trial, rows, log


def _cli(*args: str) -> tuple[int, replay.Row]:
    output = StringIO()
    with redirect_stdout(output):
        code = review_trace.main([*args, "--timeout", "12", "--image", IMAGE, "--json"])
    data = output.getvalue()
    assert PRIVATE not in data and "/tmp/" not in data
    return code, json.loads(data)


def _inject(trial: Path) -> None:
    rng = random.Random(SEED)
    receive = regrade_at.regrade_at
    cases = [
        ("runtime", ["other", "git"], "inconsistent_evidence_or_grader"),
        ("image", "sha256:" + "f" * 64, "inconsistent_evidence_or_grader"),
        ("original_event_head", "a" * 64, "inconsistent_evidence_or_grader"),
        ("current_verifier_sha256", "e" * 64, "inconsistent_evidence_or_grader"),
        ("grader_source_sha256", "e" * 64, "inconsistent_evidence_or_grader"),
        ("selected_event_hash", "a" * 64, "wrong_event_or_refs"),
        ("prefix_event_head", "a" * 64, "invalid_prefix_fingerprint"),
        ("grade", True, "invalid_reward"),
        ("grade", 1, "inconsistent_checks"),
        ("failures", ["check_timeout"], "verifier_error"),
        ("checks", {"unit": True}, "inconsistent_checks"),
        ("checks", {PRIVATE: True, "unit": False}, "unknown_check"),
    ]
    rng.shuffle(cases)
    fault: replay.Row = {}

    def corrupted(run: Path, seq: int, image: str, timeout: int) -> replay.Row:
        original = receive(run, seq, image, timeout)
        return {**original, **fault} if seq == 4 else original

    with patch.object(regrade_at, "regrade_at", side_effect=corrupted):
        for key, change, reason in cases:
            fault = {key: change}
            code, result = _cli(str(trial))
            assert code == 2 and result["reason"] == reason, (key, result)
            assert result["failed_event"] == 4 and not result["events"] and "transition" not in result


def _demo() -> None:
    def grade(work: Path, image: str, timeout: int) -> replay.Row:
        assert image == IMAGE and timeout == 12
        events = replay._rows(work / "trial")
        done = events[-2]["kind"] == "task_done"
        receipt = regrade_at._dst_grade(work, done)
        return dict(receipt, checks={"unit": True, "ledgerskew": True}, stored_reward=1)

    with patch.object(regrade, "_run", side_effect=grade):
        code, demo = _cli("--demo")
        assert code == 0 and demo["synthetic_demo"] and demo["grade_changes"] == [15]
        assert all(not point["changed_checks"] for point in demo["events"])
        handoff = demo["events"][1]
        assert handoff["kind"] == "task_done" and handoff["failures_cleared"] == 1
        assert "checks unchanged" in review_trace._text(demo) and handoff["refs_changed"] is False
        code, missing = _cli("--demo", "--from-event", "13")
        assert code == 2 and missing["failed_event"] == 13 and missing["reason"] == "missing_seat_push"


def simulate(root: Path) -> None:
    trial, rows, log = _history(root)
    recorded = replay_checkpoint.load_run(trial)["source"]
    state = {"fault": ""}

    def grade(work: Path, image: str, timeout: int) -> replay.Row:
        assert image == IMAGE and timeout == 12
        events = replay._rows(work / "trial")
        assert events[:-1] == rows[:len(events) - 1]
        seq = len(rows) if events[-1] == rows[-1] else events[-2]["seq"]
        if seq == 4 and state["fault"] == "timeout":
            raise TimeoutError
        if seq == 5 and state["fault"] == "boundary":
            log.write_text(log.read_text().replace(":50+", ":49.900+"))
        passed = seq != 4
        receipt = regrade_at._dst_grade(work, passed)
        if seq == 6 and state["fault"] == "inconsistent_close":
            return dict(receipt, checks={"unit": False})
        return dict(receipt, checks={"unit": passed}, failures=[] if passed else ["check_failed:unit"])

    with patch.object(regrade, "_image", return_value=IMAGE), patch.object(regrade, "_run", side_effect=grade) as run:
        code, capped = _cli(str(trial), "--max-events", "3")
        assert code == 2 and capped["reason"] == "event_limit_exceeded" and capped["required_events"] == 4
        assert not run.called
        code, report = _cli(str(trial), "--max-events", "4")
        assert code == 0 and run.call_count == 4, report
        assert report["grade_changes"] == [4, 5] and report["reversals"] == [5] and report["first_grade_change"] == 4
        assert report["transition"] == "still_passed" and report["original_reward"] == 0
        assert [p["kind"] for p in report["events"]] == ["push", "send", "push", "world_closed"]
        assert report["events"][1]["changed_checks"] == {"unit": {"before": True, "after": False}}
        assert [p["refs_changed"] for p in report["events"]] == [None, False, True, False]
        text = review_trace._text(report)
        assert "grade reversed" in text and PRIVATE not in text and str(trial) not in text
        code, late = _cli(str(trial), "--from-event", "5")
        assert code == 0 and not late["grade_changes"] and late["first_grade_change"] is None
        assert late["boundary"] == "explicit_event" and len(late["events"]) == 2
        _inject(trial)
        for fault, event in (("timeout", 4), ("inconsistent_close", 6)):
            state["fault"] = fault
            code, error = _cli(str(trial))
            assert code == 2 and not error["events"] and error["failed_event"] == event
        assert replay_checkpoint.load_run(trial)["source"] == recorded
        state["fault"] = "boundary"
        code, changed = _cli(str(trial))
        assert code == 2 and not changed["events"] and changed["reason"] == "boundary_or_evidence_changed"
        _demo()
