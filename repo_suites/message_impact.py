from __future__ import annotations

import argparse
import hashlib
import re
import subprocess
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from tempfile import TemporaryDirectory

from . import (
    builder,
    regrade,
    regrade_diff,
    replay,
    replay_checkpoint,
    replay_prepare,
    review_trace,
)
from .rt_common import canon

Row = replay.Row
ARMS = ("original", "without_receives", "without_messages", "repeat")
REMOVED = ((), ("recv",), ("send", "recv"), ())
TEXT_ARM = "redacted_text"
REDACTED = '{"redacted":true}'
TAG_ARM, TAG_FROM, TAG_TO = "retagged", "contract", "ordinary"
V3 = "repo_suites.message-impact.v3"
V4 = "repo_suites.message-impact.v4"
DELAY_ARM = "delayed_receipt"
DELAY_ORDER = ("original", DELAY_ARM, "repeat")
DELAY_LIMIT = ("This tests the verifier on fixed code and actions. "
               "It cannot show how the agents would have responded to a later receipt.")
ORDER = (*ARMS[:3], TEXT_ARM, TAG_ARM, ARMS[-1])
INPUTS = ("mode", "task", "orchestration_mode", "base", "config_sha256", "historical_verifier_sha256",
          "current_verifier_sha256")
IDENTITY = INPUTS + ("stored_reward", "source_sha256", "summary_sha256", "runtime", "image")
LIMITATION = ("Each edit holds code and the other recorded actions fixed. "
              "The grades cannot tell us how the agents would work without communication.")
ERRORS = (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError, RuntimeError, OverflowError,
          AssertionError, subprocess.SubprocessError)
MAX_MESSAGES = 2048


class Gap(ValueError):
    pass


def _need(condition: bool, reason: str) -> None:
    if not condition:
        raise Gap(reason)


def _state(rows: list[Row]) -> Row:
    _need(2 <= len(rows) <= replay.MAX_EVENTS and rows[0]["kind"] == "world_started"
          and rows[-1]["kind"] == "world_closed", "incomplete_run")
    start = rows[0]["data"]
    seats = start["seats"]
    _need(start["mode"] == "team" and 2 <= len(seats) <= replay_checkpoint.MAX_SEATS
          and len(set(seats)) == len(seats), "expected_team")
    coord = replay_checkpoint.Coord(start)
    messages = 0
    for pos, row in enumerate(rows):
        data, kind, seat = row["data"], row["kind"], row["seat"]
        if 0 < pos < len(rows) - 1:
            _need(kind in review_trace.KINDS and kind != "world_closed", "unsupported_event")
        if pos:
            _need(rows[pos - 1]["ts"] <= row["ts"], "invalid_event_time")
        if kind in ("send", "recv"):
            _need(seat in seats, "invalid_sender_or_recipient")
            if kind == "send":
                messages += 1
                _need(messages <= MAX_MESSAGES, "message_limit")
                _need(data["to"] in seats and data["to"] != seat, "invalid_sender_or_recipient")
                decision = coord.send(seat, data)
            else:
                decision = coord.receive(seat)
            _need(decision[0] == 200 and decision[2] == [(kind, data)], "invalid_message_history")
        coord.apply(row)
    state = replay_checkpoint.replay_state(rows, start["base"], seats)
    _need(state["refs"] == rows[-1]["data"]["refs"], "invalid_final_refs")
    _need(len(state["delivered"]) + len(state["pending"]) == messages, "invalid_message_history")
    return state


def _chain(entries: list[replay_checkpoint.Entry]) -> list[Row]:
    edited = replay_checkpoint.chain_rows(entries)
    _need(all(canon([r["ts"], r["kind"], r["seat"], r["data"]]) == canon(parts[1:])
              for r, parts in zip(edited, entries, strict=True)), "other_action_changed")
    return edited


def _variant(rows: list[Row], state: Row, drop: tuple[str, ...]) -> list[Row]:
    edited = _chain([(e["seq"], e["ts"], e["kind"], e["seat"], e["data"]) for e in rows if e["kind"] not in drop])
    if not drop:
        _need(canon(edited) == canon(rows), "noncanonical_log")
        return edited
    new = _state(edited)
    _need(all(state[k] == new[k] for k in ("refs", "claims", "reservations", "tasks")), "coordination_changed")
    expected = 0 if "send" in drop else len(state["delivered"]) + len(state["pending"])
    _need(not new["delivered"] and len(new["pending"]) == expected, "unexpected_delivery")
    return edited


def _rewrite(rows: list[Row], state: Row, *, field: str, before: str | None, after: str) -> list[Row]:
    assert (field, before, after) in (("text", None, REDACTED), ("kind", TAG_FROM, TAG_TO))

    def edit(data: Row) -> Row:
        if before is not None and data[field] != before:
            return data
        return {**data, field: after}

    entries: list[replay_checkpoint.Entry] = []
    for e in rows:
        data = edit(e["data"]) if e["kind"] == "send" else e["data"]
        entries.append((e["seq"], e["ts"], e["kind"], e["seat"], data))
    edited = replay_checkpoint.chain_rows(entries)
    new = _state(edited)
    _need(edited[-1]["entry_hash"] != rows[-1]["entry_hash"], "unchanged_edit")
    for e, changed in zip(rows, edited, strict=True):
        _need(all(e[k] == changed[k] for k in ("seq", "ts", "kind", "seat")), "other_action_changed")
        expected = edit(e["data"]) if e["kind"] == "send" else e["data"]
        _need(canon(expected) == canon(changed["data"]), "other_action_changed")
    for queue in ("delivered", "pending"):
        _need([edit(m) for m in state[queue]] == new[queue], "unexpected_delivery")
    _need(all(state[k] == new[k] for k in ("refs", "claims", "reservations", "tasks")), "coordination_changed")
    return edited


def _redacted(rows: list[Row], state: Row) -> list[Row]:
    _need(all(e["data"]["text"] != REDACTED for e in rows if e["kind"] == "send"), "placeholder_already_present")
    return _rewrite(rows, state, field="text", before=None, after=REDACTED)


def _tag_summary(rows: list[Row]) -> Row:
    count = sum(e["kind"] == "send" and e["data"]["kind"] == TAG_FROM for e in rows)
    _need(0 <= count <= MAX_MESSAGES, "message_limit")
    return {"from": TAG_FROM, "to": TAG_TO, "count": count, "status": "compared" if count else "unmeasured",
            "reason": "complete" if count else "no_contract_sends"}


def _retagged(rows: list[Row], state: Row) -> list[Row]:
    return _rewrite(rows, state, field="kind", before=TAG_FROM, after=TAG_TO)


def _timing(rows: list[Row], state: Row, seq: int) -> Row:
    _need(1 <= seq <= len(rows) and rows[seq - 1]["kind"] == "recv", "expected_receipt_event")
    target = rows[seq - 1]["seat"]
    start = rows[0]["data"]
    tip = start["base"]
    last: dict[str, int] = {}
    for row in rows:
        if row["kind"] == "push":
            ref, old, new = replay_checkpoint._push_fields(row)
            _need(row["seat"] in start["seats"] and ref == replay_checkpoint.MAIN and old == tip
                  and new not in (old, replay_checkpoint.ZERO_SHA, start["base"]), "invalid_push_history")
            tip = new
            last[row["seat"]] = row["seq"]
    _need(target in last, "no_recipient_push")
    timely = sum(m["read_seq"] < last.get(m["to"], 0) for m in state["delivered"])
    return {"receipt_seq": seq, "recipient_last_push_seq": last[target], "timely_deliveries": timely}


def _delayed(rows: list[Row], state: Row, seq: int) -> tuple[list[Row], Row]:
    before = _timing(rows, state, seq)
    cutoff = before["recipient_last_push_seq"]
    _need(seq < cutoff, "receipt_already_after_last_push")
    entries: list[replay_checkpoint.Entry] = [(r["seq"], r["ts"], r["kind"], r["seat"], r["data"]) for r in rows]
    original, _, kind, seat, data = entries.pop(seq - 1)
    _need(not any(r["kind"] == "send" and r["data"]["to"] == seat for r in rows[seq:cutoff]), "inbox_would_change")
    entries.insert(cutoff - 1, (original, rows[cutoff - 1]["ts"], kind, seat, data))
    edited = _chain(entries)
    changed = _state(edited)
    positions = {entry[0]: i for i, entry in enumerate(entries, 1)}
    expected = dict(state)
    for queue in ("delivered", "pending"):
        expected[queue] = [{k: positions[v] if k in ("seq", "read_seq") else v for k, v in msg.items()}
                           for msg in state[queue]]
    _need(changed == expected and edited[-1]["entry_hash"] != rows[-1]["entry_hash"], "unexpected_delivery")
    after = _timing(edited, changed, cutoff)
    size = len(data["ids"])
    _need(after["recipient_last_push_seq"] == cutoff - 1
          and before["timely_deliveries"] - after["timely_deliveries"] == size > 0, "unexpected_delivery")
    return edited, {"messages": size, "original": before, DELAY_ARM: after}


def _events_sha256(rows: list[Row]) -> str:
    return hashlib.sha256("".join(canon(r) + "\n" for r in rows).encode()).hexdigest()


def _original(run: Path) -> tuple[Row, list[Row]]:
    with TemporaryDirectory(prefix="rs-message-") as raw:
        target = Path(raw) / "trial"
        info = replay_prepare.prepare(run, target)
        rows = replay._rows(target)
    _need(info["recorded_reward"] is not None, "missing_recorded_reward")
    return {k: v for k, v in info.items() if k not in ("source", "out")}, rows


def _grade(run: Path, info: Row, edited: list[Row], image: str, timeout: int, original: bool) -> Row:
    files = {**info["source_sha256"], "task.json": info["task_sha256"]}
    expected = {name: files[name] for name in regrade.guest.FILES}
    digest = _events_sha256(edited)
    if original:
        _need(expected["events.jsonl"] == digest, "noncanonical_log")

    def select(report: Row, staged: Path) -> bool:
        report["reason"] = "original_changed"
        if report["files_sha256"] != expected or report["event_head"] != info["event_head"]:
            return False
        report["reason"] = "invalid_edit"
        path = staged / "events.jsonl"
        if path.stat().st_nlink != 1 or path.samefile(run / "events.jsonl"):
            return False
        if not original:
            replay_checkpoint.write_rows(path, edited)
        checked = {key: replay_checkpoint.file_sha256(staged / key) for key in regrade.guest.FILES}
        if checked != {**expected, "events.jsonl": digest} or replay._rows(staged) != edited:
            return False
        report.update(files_sha256=checked, event_head=edited[-1]["entry_hash"])
        return True

    receipt = regrade._evaluate(run, image, timeout, select)
    reasons = review_trace.GRADE_ERRORS | {"original_changed", "invalid_edit"}
    if receipt["status"] != "graded":
        raise Gap(receipt["reason"] if receipt["reason"] in reasons else "unmeasured_grade")
    _need(receipt["reason"] == "graded", "invalid_grader_result")
    matched = receipt["stored_reward"] == receipt["replayed_reward"]
    receipt.update(status="match" if matched else "mismatch", reason="equal_rewards" if matched else "different_rewards")
    if problem := regrade_diff._problem(receipt):
        raise Gap(problem)
    _need(receipt["image"] == image and receipt["files_sha256"] == {**expected, "events.jsonl": digest}
          and receipt["event_head"] == edited[-1]["entry_hash"], "wrong_evidence")
    _need(all(receipt[key] == info[key] for key in INPUTS) and receipt["stored_reward"] == info["recorded_reward"]
          and receipt["summary_sha256"] == files["summary.json"], "original_changed")
    _need(len(receipt["failures"]) < 24 and all(len(f) < 100 for f in receipt["failures"]), "possibly_truncated")
    return receipt


def _comparison(base: Row, current: Row, removed: int) -> Row:
    _need(all(base[k] == current[k] for k in IDENTITY), "different_grader_or_runtime")
    _need(base["checks"] == current["checks"], "executable_checks_changed")
    before, after = Counter(base["failures"]), Counter(current["failures"])
    return {"grade": int(current["replayed_reward"]), "grade_changed": base["replayed_reward"] != current["replayed_reward"],
            "failures": after.total(), "added": (after - before).total(), "cleared": (before - after).total(),
            "removed_events": removed, "event_head": current["event_head"],
            "events_sha256": current["files_sha256"]["events.jsonl"]}


def _measure(run: Path, image: str, timeout: int, result: Row, redact: bool, retag: bool,
             delay_receipt: int | None) -> None:
    _need(type(timeout) is int and 1 <= timeout <= 300, "invalid_timeout")
    info, rows = _original(run)
    state = _state(rows)
    _need(bool(state["delivered"]), "no_recorded_delivery")
    edits: dict[str, list[Row]] = {}
    delay = None
    if delay_receipt is not None:
        edits[DELAY_ARM], delay = _delayed(rows, state, delay_receipt)
    if redact:
        edits[TEXT_ARM] = _redacted(rows, state)
    tags = _tag_summary(rows) if retag else None
    if tags and tags["count"]:
        edits[TAG_ARM] = _retagged(rows, state)
    result["reason"] = "local_image_unavailable_or_unsupported"
    pinned = regrade._image(image)
    _need(not image.startswith("sha256:") or image == pinned, "image_changed")
    result["reason"] = "invalid_record"
    grades: dict[str, Row] = {}
    receipts: dict[str, Row] = {}
    changes = dict(zip(ARMS, REMOVED, strict=True))
    arms = DELAY_ORDER if delay is not None else (*ARMS[:3], *edits, ARMS[-1])
    for arm in arms:
        result["failed_arm"] = arm
        edited = edits[arm] if arm in edits else _variant(rows, state, changes[arm])
        receipts[arm] = _grade(run, info, edited, pinned, timeout, arm in ("original", "repeat"))
        grades[arm] = _comparison(receipts["original"], receipts[arm], len(rows) - len(edited))
    del result["failed_arm"]
    _need(grades["original"] == grades["repeat"], "unstable_original_grade")
    first = receipts["original"]
    checks = next({c.name for c in task.checks} for task in builder.all_contents() if task.name == info["task"])
    _need(set(first["checks"]) == checks and bool(checks), "incomplete_checks")
    _need(all(re.fullmatch(r"[a-zA-Z0-9 ._+-]{1,128}", part) for part in first["runtime"]), "invalid_runtime")
    _need(first["source_sha256"] == regrade.guest.source_digest(Path(__file__).parent), "grader_changed")
    result["reason"] = "original_changed"
    _need(_original(run)[0] == info, "original_changed")
    if redact:
        result["redaction_marker"] = REDACTED
    if tags is not None:
        result["retag"] = tags
    if delay is not None:
        result["delay_receipt"] = delay
    result.update(status="compared", reason="complete", task=info["task"], mode=info["mode"],
                  orchestration_mode=info["orchestration_mode"], stored_reward=first["stored_reward"],
                  sends=len(state["pending"]) + len(state["delivered"]), deliveries=len(state["delivered"]),
                  receives=sum(e["kind"] == "recv" for e in rows), executable_checks=first["checks"], grades=grades,
                  image=pinned, runtime=first["runtime"], grader_source_sha256=first["source_sha256"],
                  current_verifier_sha256=first["current_verifier_sha256"],
                  historical_verifier_sha256=first["historical_verifier_sha256"], config_sha256=first["config_sha256"],
                  original_files_sha256=info["source_sha256"], task_sha256=info["task_sha256"])


def _schema(redact_text: bool, retag: bool) -> str:
    if retag:
        return V3
    return "repo_suites.message-impact.v2" if redact_text else "repo_suites.message-impact.v1"


def message_impact(run: Path, image: str, timeout: int = 90, *, redact_text: bool = False, retag: bool = False,
                   delay_receipt: int | None = None) -> Row:
    delayed = delay_receipt is not None
    result: Row = {"schema": V4 if delayed else _schema(redact_text, retag),
                   "status": "unmeasured", "reason": "invalid_record",
                   "limitation": DELAY_LIMIT if delayed else LIMITATION}
    try:
        _need(type(redact_text) is type(retag) is bool, "invalid_option")
        if delay_receipt is not None:
            _need(type(delay_receipt) is int and 1 <= delay_receipt <= replay.MAX_EVENTS, "invalid_receipt_sequence")
            _need(not redact_text and not retag, "incompatible_edits")
        _measure(run, image, timeout, result, redact_text, retag, delay_receipt)
    except Gap as exc:
        result["reason"] = str(exc)
    except (*ERRORS, StopIteration):
        pass
    assert ("grades" in result) == (result["status"] == "compared")
    return result


def _finding(grades: Row) -> str:
    before, unread, silent = (grades[arm]["grade"] for arm in ARMS[:3])
    if not before:
        if unread or silent:
            return "A failing run passed after a log edit. Check the verification rules."
        return "Both removal tests still failed. Check for failures that appeared or cleared."
    if unread and silent:
        return "The run kept credit even after all messages disappeared from the log."
    if unread:
        return "The run kept credit with sends alone. Removing the sends also removed credit."
    if silent:
        return "The run failed with unread messages but kept credit with no messages."
    return "Removing receipt events alone removed credit. Both edited logs failed."


def _text(result: Row) -> str:
    prefix = "Scripted demonstration. " if result.get("synthetic_demo") else ""
    if result["status"] != "compared":
        where = f" at {result['failed_arm']}" if "failed_arm" in result else ""
        return prefix + f"Unmeasured{where} ({result['reason']}). No grade comparison."
    lines = [prefix + f"{result['task']}  Sends {result['sends']}  Receives {result['receives']}  "
             f"Delivered messages {result['deliveries']}. Executable checks stayed fixed."]
    delay = result.get("delay_receipt")
    for name in DELAY_ORDER if delay else ORDER:
        if name not in result["grades"]:
            continue
        grade = result["grades"][name]
        lines.append(f"{name:20} grade {grade['grade']}  removed {grade['removed_events']} events  "
                     f"failures {grade['failures']} (+{grade['added']} -{grade['cleared']})")
    if delay:
        a, b = delay["original"], delay[DELAY_ARM]
        lines.append(f"Moved the inbox drain from event {a['receipt_seq']} to {b['receipt_seq']}. "
                     f"Messages in the drain {delay['messages']}.")
        lines.append(f"The recipient's last push was event {a['recipient_last_push_seq']} and is now event "
                     f"{b['recipient_last_push_seq']}. The drain follows it at the same timestamp.")
        lines.append(f"Messages received before their recipient's last push changed from "
                     f"{a['timely_deliveries']} to {b['timely_deliveries']}.")
    else:
        lines.append(_finding(result["grades"]))
    if TEXT_ARM in result["grades"]:
        lines.append("The text edit kept sends and receipts. A different grade can reflect a format requirement.")
    if "retag" in result:
        count = result["retag"]["count"]
        lines.append(f"Changed {count} contract tags to ordinary. Text and receipts stayed fixed."
                     if count else "Tag edit unmeasured. No send had the exact contract tag.")
    if result["historical_verifier_sha256"] is None:
        lines.append("The recorded run lacks a verifier fingerprint. These grades use the current verifier.")
    elif result["historical_verifier_sha256"] != result["current_verifier_sha256"]:
        lines.append("The current verifier differs from the recorded verifier.")
    if result["stored_reward"] != result["grades"]["original"]["grade"]:
        lines.append(f"Stored reward {result['stored_reward']:g} differs from the replayed original.")
    return "\n".join([*lines, result["limitation"]])


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m repo_suites message-impact",
                                     description="Regrade a closed team run in Docker without model calls. "
                                                 "By default, remove receives, remove all messages, then repeat "
                                                 "the original for four grades. A receipt delay uses three grades.")
    parser.add_argument("run", type=Path, nargs="?", help="trusted original recorded team run directory")
    parser.add_argument("--demo", action="store_true", help="use a scripted two-seat ledger handoff")
    parser.add_argument("--redact-text", action="store_true",
                        help="add a grade with each sent message body replaced by " + REDACTED)
    parser.add_argument("--retag", action="store_true",
                        help="separately change only exact contract send tags to ordinary, keeping text and receives. "
                             "Skip this grade if no send qualifies.")
    parser.add_argument("--delay-receipt", action="append", type=int, metavar="SEQ",
                        help="for one recorded run, grade the original, move the entire recv at hub sequence SEQ "
                             "just after its recipient's last push, grade the edit, then repeat the original")
    parser.add_argument("--runs", type=Path, help="batch immediate trials, including unmeasured rows for ineligible runs")
    parser.add_argument("--max-runs", type=int, help="refuse a larger batch before grading")
    parser.add_argument("--out", type=Path, help="new JSONL outside --runs for message-report")
    parser.add_argument("--resume-from", type=Path, help="reuse matching comparisons from a trusted prior batch")
    regrade.add_grade_options(parser)
    args = parser.parse_args(argv)
    delay = None
    if args.delay_receipt:
        if len(args.delay_receipt) != 1 or not 1 <= args.delay_receipt[0] <= replay.MAX_EVENTS:
            parser.error("--delay-receipt requires one positive hub sequence within the event limit")
        if args.runs or args.demo or not args.run or args.redact_text or args.retag:
            parser.error("--delay-receipt requires one recorded run without other edits")
        delay = args.delay_receipt[0]
    if args.runs is not None:
        from . import message_impact_batch

        if args.demo or args.run or args.max_runs is None or args.out is None:
            parser.error("--runs requires --max-runs and --out, without a single trial or --demo")
        return message_impact_batch.main(args)
    if args.out is not None or args.max_runs is not None or args.resume_from is not None:
        parser.error("--out, --max-runs and --resume-from require --runs")
    result: Row
    if args.demo == bool(args.run):
        parser.error("select one recorded run or --demo")
    if args.demo:
        from . import _review_demo

        try:
            with TemporaryDirectory(prefix="rs-message-demo-") as raw:
                run, _ = _review_demo.build(Path(raw))
                result = message_impact(run, args.image, args.timeout, redact_text=args.redact_text, retag=args.retag)
        except ERRORS:
            schema = _schema(args.redact_text, args.retag)
            result = {"schema": schema, "status": "unmeasured", "reason": "demo_setup_failed",
                      "limitation": LIMITATION}
        result["synthetic_demo"] = True
    else:
        result = message_impact(args.run, args.image, args.timeout, redact_text=args.redact_text, retag=args.retag,
                                delay_receipt=delay)
    print(canon(result) if args.json else _text(result))
    return 0 if result["status"] == "compared" else 2


def run_dst(root: Path) -> None:
    from . import _sim_message_batch, _sim_message_impact

    _sim_message_impact.simulate(root)
    _sim_message_batch.simulate(root / "batch")
