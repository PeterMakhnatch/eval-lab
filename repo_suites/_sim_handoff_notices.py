from __future__ import annotations

import random
from copy import deepcopy
from pathlib import Path

from . import _handoff_demo, _handoff_notices, handoff_audit, replay

SEEDS = (2026121905, 2026121906)
Row = replay.Row


def _edit(source: list[Row], fault: str) -> list[Row]:
    rows = deepcopy(source)
    push, send, done, read = rows[5], rows[6], rows[7], rows[11]
    assert [r["kind"] for r in (push, send, done, read)] == ["push", "send", "task_done", "recv"]
    digest = done["data"]["result"]["sha256"]
    rev = push["data"]["new"]
    send["data"]["text"] = f"file {digest.upper()} revision {rev}."
    if fault == "before_source":
        rows[5], rows[6] = send, push
    elif fault == "digest":
        send["data"]["text"] = digest
    elif fault == "prefix":
        send["data"]["text"] = f"{digest}a {rev}"
    elif fault == "short":
        send["data"]["text"] = f"{digest} {rev[:8]}"
    elif fault == "different_messages":
        send["data"]["text"] = digest
        other = deepcopy(send)
        other["data"].update(id="m2", text=rev)
        rows.insert(7, other)
        read["data"]["ids"].append("m2")
    elif fault == "other_first":
        other = deepcopy(send)
        send["data"]["text"] = "earlier work"
        other["data"]["id"] = "m2"
        rows.insert(12, other)
    elif fault == "pending":
        rows.remove(read)
    elif fault == "late":
        rows.remove(read)
        rows.insert(-1, read)
    elif fault == "bad_reader":
        read["seat"] = push["seat"]
    elif fault == "repeat":
        rows.insert(12, deepcopy(read))
    elif fault == "unknown":
        done["data"]["result"] = {}
    elif fault == "open":
        del rows[14]
    else:
        assert fault == "ok"
    return rows


def _invariant(trial: Path, source: list[Row], fault: str, seed: int) -> None:
    rows = _edit(source, fault)
    _handoff_demo._rewrite(trial, rows)
    result = handoff_audit.audit(trial, notices=True)
    if fault in ("bad_reader", "repeat"):
        assert result["status"] == "unmeasured" and "notices" not in result, (seed, fault, result)
        return
    link, = result["notices"]
    assert link["file_at_push"] == ("unmeasured" if fault in ("unknown", "open") else "match"), (seed, fault)
    state = {"late": "after_push", "pending": "not_received", "other_first": "not_received",
             "before_source": "not_sent", "prefix": "not_sent", "unknown": "unmeasured", "open": "unmeasured"}
    expected = state.get(fault, "before_push")
    assert link["digest"]["timing"] == expected, (seed, fault, link)
    both = "not_sent" if fault in ("digest", "short", "different_messages") else expected
    assert link["revision_and_digest"]["timing"] == both, (seed, fault, link)
    if fault == "other_first":
        assert link["any_message"]["receipt"] == 12 and link["digest"]["send"] == 13
        assert link["digest"]["receipt"] is None
    summary = _handoff_notices.summary([result])
    assert summary["links"] == summary["digest"][expected] == 1 and summary["revision_and_digest"][both] == 1
    assert summary["matching_file_without_early_digest"] == int(expected not in ("before_push", "unmeasured"))


def _task_history(trial: Path, source: list[Row]) -> None:
    seed = 2026122301
    rng = random.Random(seed)
    faults = ("missing_claim", "early_claim", "wrong_owner", "missing_need", "wrong_claimant",
              "duplicate_claim", "unknown_author", "unknown_reader", "system_owned", "unassigned")
    for fault in rng.sample(faults, len(faults)):
        rows = deepcopy(source)
        producer, add, claim, done = rows[7], rows[10], rows[12], rows[14]
        assert [r["kind"] for r in (producer, add, claim, done)] == ["task_done", "task_add", "task_claim", "task_done"]
        if fault == "missing_claim":
            rows.remove(claim)
        elif fault == "early_claim":
            rows.insert(12, rows.pop(7))
            assert rows.index(claim) < rows.index(producer) < rows.index(done)
        elif fault == "wrong_owner":
            add["data"]["owner"] = producer["seat"]
        elif fault == "missing_need":
            add["data"]["needs"] = ["missing"]
        elif fault == "wrong_claimant":
            add["data"]["owner"] = None
            claim["seat"] = producer["seat"]
        elif fault == "duplicate_claim":
            rows.insert(13, deepcopy(claim))
        elif fault == "unknown_author":
            add["seat"] = "outsider"
        elif fault == "unknown_reader":
            add["data"]["owner"] = None
            claim["seat"] = "outsider"
            rows.remove(done)
        elif fault == "system_owned":
            add["seat"] = None
        else:
            assert fault == "unassigned"
            add["data"]["owner"] = None
        _handoff_demo._rewrite(trial, rows)
        for notices in (False, True):
            result = handoff_audit.audit(trial, notices=notices)
            if fault in ("system_owned", "unassigned"):
                assert result["status"] == "audited" and len(result["receipts"]) == 2, (seed, fault, notices)
                assert ("notices" in result) == notices
            else:
                assert result["status"] == "unmeasured" and not result["receipts"], (seed, fault, notices)
                assert result["reason"] == "invalid_coordination_history" and "notices" not in result, (seed, fault, notices)


def simulate(root: Path) -> None:
    faults = ("ok", "digest", "prefix", "short", "different_messages", "other_first", "pending",
              "late", "bad_reader", "repeat", "unknown", "open", "before_source")
    root.mkdir()
    trial = _handoff_demo.build(root)
    source = replay._rows(trial)
    original = handoff_audit.audit(trial)
    assert "notices" not in original and original["status"] == "audited"
    _task_history(trial, source)
    for seed in SEEDS:
        rng = random.Random(seed)
        for fault in rng.sample(faults, len(faults)):
            _invariant(trial, source, fault, seed)
    _handoff_demo._rewrite(trial, source)
    code, report = _handoff_demo._command(str(trial), "--notices", "--through-event", "8")
    assert code == 0 and report["completions"] == 1 and report["notices"]["links"] == 1
    assert report["notices"]["digest"]["before_push"] == 1 and report["notices"]["revision_and_digest"]["not_sent"] == 1
    assert "Cross-seat prerequisites 1" in handoff_audit._text(report)
    code, empty = _handoff_demo._command(str(trial), "--notices", "--through-event", "7")
    assert code == 0 and empty["notices"]["links"] == 0
    assert handoff_audit.audit(trial) == original
