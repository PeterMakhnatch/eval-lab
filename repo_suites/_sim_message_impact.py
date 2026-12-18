from __future__ import annotations

import json
import random
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from . import _review_demo, message_impact, regrade, regrade_at, replay, replay_checkpoint
from .rt_common import canon

Row = replay.Row
SEEDS = (2026121825, 2026121826)
IMAGE = "sha256:" + "7" * 64
PRIVATE = "private-control-text"


def _cli(trial: Path) -> tuple[int, Row]:
    buf = StringIO()
    with redirect_stdout(buf):
        code = message_impact.main([str(trial), "--image", IMAGE, "--json", "--timeout", "11"])
    output = buf.getvalue()
    assert str(trial) not in output and PRIVATE not in output and trial.name not in output
    return code, json.loads(output)


def _result(work: Path, kind: str, call: int) -> Row:
    rows = replay._rows(work / "trial")
    sends = [r for r in rows if r["kind"] == "send"]
    reads = [r for r in rows if r["kind"] == "recv"]
    assert bool(sends) is (call != 3) and bool(reads) is (call in (1, 4))
    failed = {"send": not sends, "read": not reads, "neither": False, "failed": True,
              "unstable": call == 4}.get(kind, False)
    checks = {"ledgerskew": True, "unit": True}
    failures = [PRIVATE + (":missing" if not reads else ":delivered")] if failed else []
    if call == 2:
        if kind == "timeout":
            raise TimeoutError
        if kind == "check":
            failed, failures = True, ["check_failed:unit"]
            checks["unit"] = False
        if kind == "inconsistent":
            failures = ["unexpected"]
        if kind == "truncated":
            failed, failures = True, [PRIVATE] * 24
    receipt = dict(regrade_at._dst_grade(work, not failed), stored_reward=1, checks=checks, failures=failures)
    if kind == "runtime" and call == 2:
        receipt["runtime"] = ["other", "git"]
    if kind == "digest" and call == 2:
        receipt["source_sha256"] = "0" * 64
    return receipt


def _measure(trial: Path, kind: str, rng: random.Random) -> None:
    calls = []
    prior = replay_checkpoint.load_run(trial)["source"]

    def grade(work: Path, image: str, timeout: int) -> Row:
        assert image == IMAGE and timeout == 11 and work / "trial" != trial
        calls.append(replay_checkpoint.file_sha256(work / "trial" / "events.jsonl"))
        assert len(calls) <= 4
        return _result(work, kind, len(calls))

    with patch.object(regrade, "_image", return_value=IMAGE), patch.object(regrade, "_run", side_effect=grade):
        status, receipt = _cli(trial)
    assert replay_checkpoint.load_run(trial)["source"] == prior
    expected = {"read": [1, 0, 0, 1], "send": [1, 1, 0, 1], "neither": [1, 1, 1, 1], "failed": [0, 0, 0, 0]}
    if kind in expected:
        assert status == 0 and receipt["status"] == "compared"
        assert len(calls) == 4 and calls[0] == calls[3] and len(set(calls)) == 3
        grades = [receipt["grades"][k] for k in message_impact.ARMS]
        assert [g["grade"] for g in grades] == expected[kind]
        assert [g["events_sha256"] for g in grades] == calls
        assert [g["removed_events"] for g in grades] == [0, 1, 2, 0]
        if kind == "failed":
            changed = grades[rng.choice([1, 2])]
            assert changed["added"] == changed["cleared"] == 1 and not changed["grade_changed"]
        assert "Executable checks stayed fixed" in message_impact._text(receipt)
        return
    reasons = {"timeout": "timeout", "inconsistent": "inconsistent_checks", "truncated": "possibly_truncated",
               "unstable": "unstable_original_grade", "check": "executable_checks_changed",
               "runtime": "different_grader_or_runtime", "digest": "sandbox_input_mismatch"}
    assert status == 2 and receipt["status"] == "unmeasured" and receipt["reason"] == reasons[kind], (kind, receipt)
    assert "grades" not in receipt and "No grade comparison" in message_impact._text(receipt)


def _history(trial: Path) -> None:
    original = replay._rows(trial)
    path = trial / "events.jsonl"
    send = next(r for r in original if r["kind"] == "send")
    other = send["data"]["to"]
    second = {**send, "data": dict(send["data"], id="m2", text=PRIVATE)}
    expanded = []
    for entry in original:
        modified = dict(entry, data={"ids": ["m1", "m2"]}) if entry["kind"] == "recv" else entry
        expanded.append(modified)
        if entry == send:
            expanded.append(second)
    state = message_impact._state(expanded)
    assert len(state["delivered"]) == 2
    unread = message_impact._variant(expanded, state, ("recv",))
    assert len(message_impact._state(unread)["pending"]) == 2
    for kind in ("wrong_id", "self", "empty", "out_of_order", "unknown", "no_receives"):
        rows = json.loads(canon(expanded))
        sent = next(r for r in rows if r["kind"] == "send")
        received = next(r for r in rows if r["kind"] == "recv")
        if kind == "self":
            sent["seat"] = other
        elif kind == "wrong_id":
            sent["data"]["id"] = "m17"
        elif kind == "empty":
            received["data"]["ids"] = []
        elif kind == "out_of_order":
            received["data"]["ids"].reverse()
        elif kind == "unknown":
            received["kind"] = "mystery"
        else:
            rows.remove(received)
        entries = [(r["seq"], r["ts"], r["kind"], r["seat"], r["data"]) for r in rows]
        replay_checkpoint.write_rows(path, replay_checkpoint.chain_rows(entries))
        with patch.object(regrade, "_image") as image, patch.object(regrade, "_run") as run:
            status, receipt = _cli(trial)
        assert status == 2 and "grades" not in receipt and not run.called and not image.called, kind
    replay_checkpoint.write_rows(path, original)


def simulate(root: Path) -> None:
    for seed in SEEDS:
        rng = random.Random(seed)
        folder = root / str(seed)
        folder.mkdir(parents=True)
        trial, _ = _review_demo.build(folder)
        source = replay_checkpoint.load_run(trial)["source"]
        kinds = ["read", "send", "neither", "failed", "unstable", "timeout", "inconsistent",
                 "truncated", "runtime", "check", "digest"]
        rng.shuffle(kinds)
        for kind in kinds:
            _measure(trial, kind, rng)
        _history(trial)
        assert replay_checkpoint.load_run(trial)["source"] == source
