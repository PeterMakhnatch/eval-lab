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


def _header_cases(original: bytes) -> list[tuple[str, bytes, str]]:
    lines = original.splitlines(keepends=True)
    assert len(lines) == 2 and lines[0].endswith(b"\n") and lines[1].endswith(b"\n")
    title, session = lines
    same_instant = title + canon({"type": "session", "timestamp": "1970-01-01T00:01:50.000+00:00"}).encode("utf-8") + b"\n"
    extra_field = title + canon({"type": "session", "timestamp": "1970-01-01T00:01:50+00:00", "rev": 2}).encode("utf-8") + b"\n"
    shifted = title + canon({"type": "session", "timestamp": "1970-01-01T00:01:50.500+00:00"}).encode("utf-8") + b"\n"
    naive = title + canon({"type": "session", "timestamp": "1970-01-01T00:01:50"}).encode("utf-8") + b"\n"
    ambiguous = title + canon({"type": "session", "timestamp": "1970-01-01T00:01:51.500+00:00"}).encode("utf-8") + b"\n"
    oversized = title + b'{"type":"session","pad":"' + b"x" * 8200 + b'"}\n'
    cases = [
        ("same_instant", same_instant, "boundary_or_evidence_changed"),
        ("extra_field", extra_field, "boundary_or_evidence_changed"),
        ("shifted", shifted, "boundary_or_evidence_changed"),
        ("torn_session_line", title + session[:len(session) // 2], "invalid_session_header"),
        ("torn_no_newline", original[:-1], "invalid_session_header"),
        ("torn_title_line", title[:len(title) // 2], "invalid_session_header"),
        ("truncated_after_title", title, "invalid_session_header"),
        ("torn_json", title + b'{"type":"session","timestamp":\n', "invalid_session_header"),
        ("bad_clock", title + b'{"type":"session","timestamp":"invalid"}\n', "invalid_session_header"),
        ("duplicate_key", title + b'{"type":"session","type":"session"}\n', "invalid_session_header"),
        ("empty_header", b"", "invalid_session_header"),
        ("oversized_header", oversized, "invalid_session_header"),
        ("naive_timestamp", naive, "invalid_session_header"),
        ("ambiguous_clock", ambiguous, "ambiguous_clock"),
    ]
    assert all(payload != original for _, payload, _ in cases)
    random.Random(SEED).shuffle(cases)
    return cases


def _assert_no_partial_grades(result: replay.Row, reason: str, name: str) -> None:
    grade_fields = (
        "before", "final", "transition", "original_reward", "first_grade_change",
        "grade_changes", "reversals", "image", "runtime", "grader_source_sha256",
        "verifier_sha256", "review_header_sha256", "failed_event",
    )
    assert result["schema"] == "repo_suites.review-trace.v1", (name, result)
    assert result["status"] == "unmeasured" and result["reason"] == reason, (name, result)
    assert result["events"] == [], (name, result)
    assert result["boundary"] == "inferred_session_start", (name, result)
    assert result["from_event"] == 3 and result["through_event"] == 6 and result["required_events"] == 4, (name, result)
    assert all(field not in result for field in grade_fields), (name, result)
    assert review_trace._text(result) == f"Unmeasured {reason}. No grade comparison.", (name, result)


def _post_header_mutations(root: Path) -> None:
    trial, rows, log = _history(root / "header-mutation")
    recorded = replay_checkpoint.load_run(trial)["source"]
    original = log.read_bytes()
    cases = _header_cases(original)
    pending: dict[str, bytes | None] = {"payload": None}
    measured = {"points": 0, "mutations": 0}
    measure_points = review_trace._points

    def grade(work: Path, image: str, timeout: int) -> replay.Row:
        assert image == IMAGE and timeout == 12
        events = replay._rows(work / "trial")
        assert events[:-1] == rows[:len(events) - 1]
        seq = len(rows) if events[-1] == rows[-1] else events[-2]["seq"]
        passed = seq != 4
        receipt = regrade_at._dst_grade(work, passed)
        return dict(receipt, checks={"unit": passed}, failures=[] if passed else ["check_failed:unit"])

    def mutate_after_points(
        run_dir: Path, timeout: int, selection: replay.Row, trace_rows: list[replay.Row],
        closed: replay.Row, report: replay.Row,
    ) -> list[replay.Row]:
        points = measure_points(run_dir, timeout, selection, trace_rows, closed, report)
        assert len(points) == 4 and [p["grade"] for p in points] == [1, 0, 1, 1]
        assert not report["events"] and "failed_event" not in report
        measured["points"] = len(points)
        payload = pending["payload"]
        if payload is not None:
            log.write_bytes(payload)
            measured["mutations"] += 1
        return points

    with (patch.object(regrade, "_image", return_value=IMAGE),
          patch.object(regrade, "_run", side_effect=grade) as run,
          patch.object(review_trace, "_points", side_effect=mutate_after_points)):
        baseline = review_trace.review_trace(trial, IMAGE, 12)
        assert baseline["status"] == "traced" and len(baseline["events"]) == 4
        assert run.call_count == 4 and measured["mutations"] == 0
        for name, payload, reason in cases:
            log.write_bytes(original)
            pending["payload"] = payload
            measured["points"] = 0
            before_calls = run.call_count
            before_mutations = measured["mutations"]
            code, result = _cli(str(trial))
            assert code == 2, (name, result)
            assert run.call_count == before_calls + 4, (name, run.call_count, before_calls)
            assert measured["points"] == 4 and measured["mutations"] == before_mutations + 1, name
            _assert_no_partial_grades(result, reason, name)
            if name == "torn_session_line":
                log.write_bytes(original)
                measured["points"] = 0
                direct = review_trace.review_trace(trial, IMAGE, 12)
                assert run.call_count == before_calls + 8 and measured["points"] == 4
                assert measured["mutations"] == before_mutations + 2 and direct == result
                _assert_no_partial_grades(direct, reason, name)
            assert replay_checkpoint.load_run(trial)["source"] == recorded, name
        log.write_bytes(original)
        pending["payload"] = None
        recovered = review_trace.review_trace(trial, IMAGE, 12)
        assert recovered["status"] == "traced" and recovered["events"] == baseline["events"]
        assert recovered["review_header_sha256"] == baseline["review_header_sha256"]


def _denials(root: Path) -> None:
    trial, rows, _ = _history(root / "denied")
    seat = rows[3]["seat"]
    denied = {"old": rows[2]["data"]["new"], "new": "f" * 40, "ref": "refs/heads/main",
              "reason": "protected_path", "path": PRIVATE}
    cases = [("push_denied", seat), ("unknown_kind", seat), ("push_denied", "absent_actor")]
    random.Random(SEED).shuffle(cases)

    def grade(work: Path, image: str, timeout: int) -> replay.Row:
        assert image == IMAGE and timeout == 12
        receipt = regrade_at._dst_grade(work, True)
        return dict(receipt, checks={"unit": True}, failures=[])

    with patch.object(regrade, "_image", return_value=IMAGE), patch.object(regrade, "_run", side_effect=grade):
        for kind, actor in cases:
            entries = [(r["seq"], r["ts"], r["kind"], r["seat"], r["data"]) for r in rows]
            entries[3] = (4, rows[3]["ts"], kind, actor, denied)
            events = replay_checkpoint.chain_rows(entries)
            replay_checkpoint.write_rows(trial / "events.jsonl", events)
            code, result = _cli(str(trial))
            if kind != "push_denied" or actor != seat:
                assert code == 2 and result["status"] == "unmeasured" and not result["events"], result
                continue
            assert code == 0 and result["transition"] == "still_passed", result
            point = result["events"][1]
            assert point["entry_hash"] == events[3]["entry_hash"] and point["kind"] == "push_denied"
            assert point["refs_changed"] is False and not point["grade_changed"]
            assert not result["grade_changes"] and result["events"][2]["refs_changed"]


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
    _post_header_mutations(root)
    _denials(root)
