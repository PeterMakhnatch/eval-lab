from __future__ import annotations

import json
import random
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from . import (
    _review_demo,
    message_impact,
    message_report,
    regrade,
    regrade_at,
    replay,
    replay_checkpoint,
)
from .rt_common import canon

Row = replay.Row
SEEDS = (2026121825, 2026121826)
IMAGE = "sha256:" + "7" * 64
PRIVATE = "private-control-text"


def _cli(trial: Path, *options: str) -> tuple[int, Row]:
    buf = StringIO()
    with redirect_stdout(buf):
        code = message_impact.main([str(trial), "--image", IMAGE, "--json", "--timeout", "11", *options])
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


def _text_control(trial: Path, seed: int) -> None:
    source = replay_checkpoint.load_run(trial)["source"]
    observed: list[list[str]] = []
    rows = replay._rows(trial)
    original = [e["data"]["text"] for e in rows if e["kind"] == "send"]
    marker = message_impact.REDACTED
    assert len(original) == 1 and original != [marker]
    changed = message_impact._redacted(rows, message_impact._state(rows))
    for a, b in zip(rows, changed, strict=True):
        assert [a[k] for k in ("seq", "ts", "kind", "seat")] == [b[k] for k in ("seq", "ts", "kind", "seat")]
        if a["kind"] == "send":
            assert b["data"] == {**a["data"], "text": marker}
        else:
            assert a["data"] == b["data"]

    def grade(work: Path, image: str, timeout: int) -> Row:
        assert image == IMAGE and timeout == 90
        events = replay._rows(work / "trial")
        texts = [e["data"]["text"] for e in events if e["kind"] == "send"]
        observed.append(texts)
        passed = bool(texts) and (texts != [marker] or seed % 2 == 0)
        return dict(regrade_at._dst_grade(work, passed), stored_reward=1, checks={"ledgerskew": True, "unit": True})

    with patch.object(regrade, "_image", return_value=IMAGE), patch.object(regrade, "_run", side_effect=grade):
        result = message_impact.message_impact(trial, IMAGE, redact_text=True)
    assert observed == [original, original, [], [marker], original], result
    assert result["status"] == "compared" and result["schema"] == "repo_suites.message-impact.v2"
    control = result["grades"]["redacted_text"]
    assert control["grade_changed"] == bool(seed % 2) and control["removed_events"] == 0
    assert control["event_head"] == changed[-1]["entry_hash"] and result["redaction_marker"] == marker
    assert original[0] not in canon(result) and "Scripted demonstration" in message_impact._text(dict(result, synthetic_demo=True))
    replay_checkpoint.write_rows(trial / "events.jsonl", changed)
    with patch.object(regrade, "_image") as resolve:
        refused = message_impact.message_impact(trial, IMAGE, redact_text=True)
        assert refused["reason"] == "placeholder_already_present" and not resolve.called and "grades" not in refused
    replay_checkpoint.write_rows(trial / "events.jsonl", rows)
    assert replay_checkpoint.load_run(trial)["source"] == source


def _tag_history(rows: list[Row], rng: random.Random) -> list[Row]:
    items: list[replay_checkpoint.Entry] = []
    send = next(e for e in rows if e["kind"] == "send")
    others = ["ordinary", "Contract", "contract ", "note"]
    rng.shuffle(others)
    for row in rows:
        data, kind, ts = row["data"], row["kind"], row["ts"]
        if kind == "recv":
            data = {"ids": [f"m{i}" for i in range(1, 6)]}
        items.append((None, ts, kind, row["seat"], data))
        if kind == "send":
            for i, label in enumerate(others, 2):
                extra = dict(data, id=f"m{i}", text=f"{PRIVATE} contract {i}", kind=label)
                items.append((None, ts, kind, row["seat"], extra))
        if kind == "recv":
            pending = dict(send["data"], id="m6", text=PRIVATE)
            items.append((None, ts, "send", send["seat"], pending))
    return replay_checkpoint.chain_rows(items)


def _tag_control(trial: Path, rng: random.Random) -> None:
    path = trial / "events.jsonl"
    original = replay._rows(trial)
    rows = _tag_history(original, rng)
    replay_checkpoint.write_rows(path, rows)
    state = message_impact._state(rows)
    assert len(state["delivered"]) == 5 and len(state["pending"]) == 1
    edited = message_impact._retagged(rows, state)
    for a, b in zip(rows, edited, strict=True):
        data = a["data"]
        if a["kind"] == "send" and data["id"] in ("m1", "m6"):
            data = dict(data, kind="ordinary")
        assert b == dict(a, data=data, prev_hash=b["prev_hash"], entry_hash=b["entry_hash"])
    staged: list[list[Row]] = []
    fault = False

    def grade(work: Path, image: str, timeout: int) -> Row:
        assert image == IMAGE and timeout == 11 and len(staged) < 6
        events = replay._rows(work / "trial")
        staged.append(events)
        if fault and events == edited:
            raise TimeoutError
        passed = any(e["kind"] == "send" and e["data"]["kind"] == "contract" for e in events)
        return dict(regrade_at._dst_grade(work, passed), stored_reward=1, checks={"ledgerskew": True, "unit": True})

    with patch.object(regrade, "_image", return_value=IMAGE), patch.object(regrade, "_run", side_effect=grade):
        for options in ([], ["--redact-text"]):
            staged.clear()
            code, receipt = _cli(trial, "--retag", *options)
            assert code == 0 and receipt["schema"] == message_impact.V3
            assert receipt["retag"] == {"from": "contract", "to": "ordinary", "count": 2,
                                        "status": "compared", "reason": "complete"}
            assert staged[0] == staged[-1] == replay._rows(trial) == rows and staged[-2] == edited
            assert len(staged) == 5 + len(options)
            if options:
                assert staged[-3] == message_impact._redacted(rows, state)
            point = receipt["grades"]["retagged"]
            assert point["grade"] == 0 and point["grade_changed"] and point["removed_events"] == 0
            assert point["event_head"] == edited[-1]["entry_hash"] and "Changed 2 contract" in message_impact._text(receipt)
        staged.clear()
        fault = True
        code, failed = _cli(trial, "--retag")
        assert code == 2 and failed["failed_arm"] == "retagged" and failed["reason"] == "timeout" and "grades" not in failed
        assert "retag" not in failed and len(staged) == 4 and replay._rows(trial) == rows
        staged.clear()
        fault = False
        replay_checkpoint.write_rows(path, edited)
        code, skipped = _cli(trial, "--retag")
        assert code == 0 and len(staged) == 4 and "retagged" not in skipped["grades"]
        assert skipped["retag"] == {"from": "contract", "to": "ordinary", "count": 0,
                                    "status": "unmeasured", "reason": "no_contract_sends"}
        assert "Tag edit unmeasured" in message_impact._text(skipped) and replay._rows(trial) == edited
    replay_checkpoint.write_rows(path, original)


def _delay_history(original: list[Row], rng: random.Random) -> list[Row]:
    a, b = original[0]["data"]["seats"]
    entries: list[replay_checkpoint.Entry] = []
    label = rng.choice(["note", "contract"])

    def note(i: int, to: str) -> Row:
        return {"id": f"m{i}", "kind": label, "text": PRIVATE, "to": to}

    for r in original:
        ts, kind, data = r["ts"], r["kind"], r["data"]
        if kind == "send":
            data = note(3, b)
        if kind == "recv":
            data = {"ids": ["m3"]}
        entries.append((None, ts, kind, r["seat"], data))
        if kind == "world_started":
            entries.extend([(None, ts, "send", b, note(1, a)), (None, ts, "send", b, note(2, a)),
                            (None, ts, "recv", a, {"ids": ["m1", "m2"]})])
        if kind == "recv":
            entries.extend([(None, ts, "send", b, note(4, a)), (None, ts, "recv", a, {"ids": ["m4"]}),
                            (None, ts, "send", b, note(5, a)), (None, ts, "push_denied", a, {})])
    return replay_checkpoint.chain_rows(entries)


def _delay_grades(trial: Path, rows: list[Row], rng: random.Random) -> None:
    source = replay_checkpoint.load_run(trial)["source"]
    arms = message_impact.DELAY_ORDER
    calls: list[list[Row]] = []

    def grade(work: Path, image: str, timeout: int) -> Row:
        assert timeout == 11 and image == IMAGE and len(calls) < 3
        calls.append(replay._rows(work / "trial"))
        if fault == "timeout" and len(calls) == 2:
            raise TimeoutError
        passed = not ((fault == "change" and len(calls) == 2) or (fault == "unstable" and len(calls) == 3))
        return dict(regrade_at._dst_grade(work, passed), stored_reward=1, checks={"ledgerskew": True, "unit": True})

    reads = [r for r in rows if r["kind"] == "recv"]
    scenarios = [(reads[0], "stable"), (reads[1], "change"), (reads[0], "timeout"), (reads[1], "unstable")]
    rng.shuffle(scenarios)
    with patch.object(regrade, "_image", return_value=IMAGE), patch.object(regrade, "_run", side_effect=grade):
        for read, fault in scenarios:
            calls.clear()
            seq, size = read["seq"], len(read["data"]["ids"])
            cutoff = max(r["seq"] for r in rows if r["kind"] == "push" and r["seat"] == read["seat"])
            code, result = _cli(trial, "--delay-receipt", str(seq))
            assert result["schema"] == message_impact.V4 and replay_checkpoint.load_run(trial)["source"] == source
            assert calls[0] == rows and len(calls) == (2 if fault == "timeout" else 3)
            edited = calls[1]
            expected = rows[:seq - 1] + rows[seq:cutoff] + [dict(read, ts=rows[cutoff - 1]["ts"])] + rows[cutoff:]
            for seen, want in zip(edited, expected, strict=True):
                assert all(seen[k] == want[k] for k in ("kind", "seat", "ts", "data"))
            if fault in ("timeout", "unstable"):
                assert code == 2 and result["reason"] == ("timeout" if fault == "timeout" else "unstable_original_grade")
                assert "grades" not in result and "delay_receipt" not in result
                continue
            assert code == 0 and calls[-1] == rows and set(result["grades"]) == set(arms)
            assert [result["grades"][k]["grade"] for k in arms] == [1, int(fault == "stable"), 1]
            assert all(result["grades"][k]["removed_events"] == 0 for k in arms)
            assert result["sends"] == 5 and result["deliveries"] == 4 and result["receives"] == 3
            assert result["delay_receipt"] == {
                "messages": size, "original": dict(receipt_seq=seq, recipient_last_push_seq=cutoff, timely_deliveries=3),
                "delayed_receipt": dict(receipt_seq=cutoff, recipient_last_push_seq=cutoff - 1, timely_deliveries=3 - size)}
            assert "recipient's last push" in message_impact._text(result) and message_impact.DELAY_LIMIT in result["limitation"]


def _delay_rejections(trial: Path, rows: list[Row], rng: random.Random) -> None:
    path = trial / "events.jsonl"
    first, second, last = [r["seq"] for r in rows if r["kind"] == "recv"]
    a, b = rows[0]["data"]["seats"]
    pending = next(r for r in rows if r["kind"] == "send" and r["data"]["id"] == "m5")
    push = next(r for r in rows if r["kind"] == "push")
    wrong = dict(pending, seat=a, data=dict(pending["data"], to=b))
    bad = dict(push, data=dict(push["data"], old=push["data"]["new"]))
    faults: list[tuple[int, Row | None, str]] = [
        (first - 1, None, "expected_receipt_event"), (last, None, "receipt_already_after_last_push"),
        (second, wrong, "inbox_would_change"), (first, bad, "invalid_push_history"),
        (first, dict(push, seat=b), "no_recipient_push"), (first, dict(push, ts=0.0), "invalid_event_time"),
    ]
    rng.shuffle(faults)
    with patch.object(regrade, "_image") as image, patch.object(regrade, "_run") as run:
        for seq, change, reason in faults:
            altered = list(rows)
            if change:
                altered[change["seq"] - 1] = change
            events = replay_checkpoint.chain_rows([(None, r["ts"], r["kind"], r["seat"], r["data"]) for r in altered])
            replay_checkpoint.write_rows(path, events)
            code, result = _cli(trial, "--delay-receipt", str(seq))
            assert code == 2 and result["reason"] == reason and "grades" not in result, (reason, result)
        broken = list(rows)
        broken[first - 1] = dict(broken[first - 1], seq=first - 1)
        replay_checkpoint.write_rows(path, broken)
        code, refused = _cli(trial, "--delay-receipt", str(first))
        assert code == 2 and refused["reason"] == "invalid_record"
        replay_checkpoint.write_rows(path, rows)
        assert message_impact.message_impact(trial, IMAGE, delay_receipt=True)["reason"] == "invalid_receipt_sequence"
        for extra in (["--demo"], ["--runs", str(trial)], ["--redact-text"], ["--retag"], ["--delay-receipt", "2"]):
            with redirect_stderr(StringIO()):
                try:
                    _cli(trial, "--delay-receipt", str(first), *extra)
                except SystemExit as error:
                    assert error.code == 2
                else:
                    raise AssertionError(extra)
        assert not image.called and not run.called


def _post_checks(trial: Path) -> None:
    before = message_impact._original(trial)
    calls = 0

    def grade(work: Path, image: str, timeout: int) -> Row:
        nonlocal calls
        calls += 1
        return _result(work, "neither", calls)

    with (patch.object(regrade, "_image", return_value=IMAGE), patch.object(regrade, "_run", side_effect=grade),
          patch.object(message_impact, "_original", side_effect=[before, OSError()])):
        report = message_impact.message_impact(trial, IMAGE)
    assert calls == 4 and report["reason"] == "original_changed" and "failed_arm" not in report and "grades" not in report
    assert "No grade comparison" in message_impact._text(report)
    original = before[1]
    kept = [e for e in original if e["kind"] in ("world_started", "send", "recv", "world_closed")]
    end = kept[-1]
    end["data"]["refs"] = {replay_checkpoint.MAIN: kept[0]["data"]["base"]}
    minimal = replay_checkpoint.chain_rows([(e["seq"], e["ts"], e["kind"], e["seat"], e["data"]) for e in kept])
    changed = message_impact._variant(minimal, message_impact._state(minimal), ("recv", "send"))
    assert len(changed) == 2 and changed[-1]["data"] == end["data"]


def _choices(trial: Path, rows: list[Row], rng: random.Random) -> None:
    reads = [r for r in rows if r["kind"] == "recv"]
    a, b = rows[0]["data"]["seats"]
    fault = next(r for r in rows if r["kind"] == "send" and r["data"]["id"] == "m5")
    path = trial / "events.jsonl"
    order = ["changed", "complete", "missing", "late", "broken", "limit"]
    rng.shuffle(order)
    for scenario in order:
        events = list(rows)
        if scenario == "changed":
            events[fault["seq"] - 1] = dict(fault, seat=a, data=dict(fault["data"], to=b))
        if scenario == "missing":
            first = next(e for e in events if e["kind"] == "push")
            events[first["seq"] - 1] = dict(first, seat=b)
        if scenario == "late":
            events, _ = message_impact._delayed(rows, message_impact._state(rows), reads[1]["seq"])
        if scenario == "limit":
            events.extend([reads[0]] * 65)
        events = replay_checkpoint.chain_rows([(None, e["ts"], e["kind"], e["seat"], e["data"]) for e in events])
        if scenario == "broken":
            events[2] = dict(events[2], seq=5)
        replay_checkpoint.write_rows(path, events)
        buf = StringIO()
        with patch.object(regrade, "_image") as image, patch.object(regrade, "_run") as run, redirect_stdout(buf):
            code = message_report.main(["--delay-candidates", str(trial), "--json"])
        assert not image.called and not run.called and path.read_bytes() == b"".join((canon(e) + "\n").encode() for e in events)
        output = buf.getvalue()
        assert PRIVATE not in output and str(trial) not in output
        report = json.loads(output)
        assert report["schema"] == "repo_suites.delay-candidates.v1"
        if scenario in ("broken", "limit"):
            assert code == 2 and "error" in report and "reads" not in report
            continue
        assert code == 0 and report["events_sha256"] == message_impact._events_sha256(events)
        assert len(report["reads"]) == 3
        reasons = [r["reason"] for r in report["reads"]]
        text = message_report._candidate_text(report)
        assert PRIVATE not in text and text.count("--delay-receipt ") == report["eligible"]
        if scenario == "complete":
            assert report["eligible"] == 2 and report["timely_deliveries"] == 3
            assert [r["remaining"] for r in report["reads"]] == [1, 2, None]
        if scenario == "changed":
            assert reasons[1] == "inbox_would_change" and report["eligible"] == 1
        if scenario == "missing":
            assert "no_recipient_push" in reasons
        if scenario == "late":
            assert reasons.count("receipt_already_after_last_push") == 2
    replay_checkpoint.write_rows(path, rows)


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
        _text_control(trial, seed)
        _tag_control(trial, rng)
        _post_checks(trial)
        original = replay._rows(trial)
        recipient = next(r["seat"] for r in original if r["kind"] == "recv")
        twice = replay_checkpoint.chain_rows([
            (None, e["ts"], e["kind"], recipient if e["kind"] == "push" else e["seat"], e["data"]) for e in original])
        seq = next(e["seq"] for e in twice if e["kind"] == "recv")
        _, delay = message_impact._delayed(twice, message_impact._state(twice), seq)
        assert delay["original"]["recipient_last_push_seq"] == len(twice) - 2
        rows = _delay_history(original, rng)
        replay_checkpoint.write_rows(trial / "events.jsonl", rows)
        _delay_grades(trial, rows, rng)
        _delay_rejections(trial, rows, rng)
        _choices(trial, rows, rng)
        replay_checkpoint.write_rows(trial / "events.jsonl", original)
        assert replay_checkpoint.load_run(trial)["source"] == source
