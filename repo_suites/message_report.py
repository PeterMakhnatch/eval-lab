from __future__ import annotations

import argparse
import sys
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from . import _regrade_html, message_impact, replay, replay_prepare, trace_report
from .rt_common import canon

Row = dict[str, Any]
V1, V2 = "repo_suites.message-impact.v1", "repo_suites.message-impact.v2"
V3 = "repo_suites.message-impact.v3"
REDACTED = '{"redacted":true}'
PATTERNS = tuple(f"{score:03b}" for score in range(8))
FIELDS = frozenset(["schema", "status", "reason", "limitation", "task", "mode", "orchestration_mode", "stored_reward", "sends", "deliveries", "receives", "executable_checks", "grades", "image", "runtime", "grader_source_sha256", "current_verifier_sha256", "historical_verifier_sha256", "config_sha256", "original_files_sha256", "task_sha256"])
POINT = frozenset(["added", "cleared", "event_head", "events_sha256", "failures", "grade", "grade_changed", "removed_events"])
BASE = frozenset(("schema", "status", "reason", "limitation"))
KEYS = ("grader_source_sha256", "config_sha256", "current_verifier_sha256", "task_sha256")
NOTE = "Counts use distinct, nonconflicting event logs and Git bundles in this file. Coverage of a larger collection is unknown."


def _need(condition: bool, reason: str) -> None:
    if not condition:
        raise ValueError(reason)


def _point(point: Row, before: Row, removed: int, checks_pass: bool, *, edited: bool = False) -> None:
    _need(isinstance(point, dict) and set(point) == POINT, "invalid grade fields")
    _need(trace_report._int(point["removed_events"], removed, removed), "wrong number of removed events")
    for key in ("event_head", "events_sha256"):
        _need(trace_report._match(trace_report.DIGEST, point[key]), "invalid event fingerprint")
    grade = trace_report._grade(point["grade"])
    _need(point["grade_changed"] is (grade != before["grade"]), "inconsistent grade change")
    added, cleared, count = point["added"], point["cleared"], point["failures"]
    _need(all(trace_report._int(n, 0, 23) for n in (added, cleared, count)), "invalid failure count")
    _need(added <= count and cleared <= before["failures"] and count == before["failures"] + added - cleared,
          "failure counts disagree")
    _need(removed > 0 or edited or added == cleared == 0, "unmodified failure count changed")
    _need(bool(grade) == (checks_pass and count == 0), "grade disagrees with checks or failures")
    point["grade"] = grade


def _tag_edit(row: Row) -> bool:
    tag = row["retag"]
    _need(isinstance(tag, dict) and set(tag) == {"from", "to", "count", "status", "reason"}, "invalid tag fields")
    _need(tag["from"] == "contract" and tag["to"] == "ordinary", "invalid tag substitution")
    count = tag["count"]
    _need(trace_report._int(count, 0, row["sends"]), "invalid tag count")
    status = ("compared", "complete") if count else ("unmeasured", "no_contract_sends")
    _need((tag["status"], tag["reason"]) == status, "inconsistent tag coverage")
    return count > 0


def _grades(row: Row) -> None:
    grades = row["grades"]
    delayed = row["schema"] == message_impact.V4
    arms = message_impact.DELAY_ORDER if delayed else message_impact.ARMS
    expected = set(arms)
    if "redaction_marker" in row:
        _need(row["redaction_marker"] == REDACTED, "incorrect redaction marker")
        expected.add("redacted_text")
    if "retag" in row and _tag_edit(row):
        expected.add("retagged")
    _need(isinstance(grades, dict) and set(grades) == expected, "grade arms disagree with requested edits")
    checks = trace_report._checks(row["executable_checks"])
    _need(bool(checks), "missing executable checks")
    first = grades["original"]
    removed = (0, 0, 0) if delayed else (0, row["receives"], row["receives"] + row["sends"], 0)
    for name, n in zip(arms, removed, strict=True):
        _point(grades[name], first, n, all(checks.values()), edited=name == message_impact.DELAY_ARM)
    for name in sorted(expected.difference(arms)):
        _point(grades[name], first, 0, all(checks.values()), edited=True)
    _need(first == grades["repeat"], "original and repeat disagree")
    _need(first["events_sha256"] == row["original_files_sha256"]["events.jsonl"], "wrong original evidence")
    for key in ("events_sha256", "event_head"):
        _need(len({p[key] for p in grades.values()}) == len(expected) - 1, "missing or repeated edit")


def _compared(row: Row) -> None:
    expected = FIELDS | {"delay_receipt"} if row["schema"] == message_impact.V4 else FIELDS
    if row["schema"] == V3:
        expected = expected | {"retag"}
    if row["schema"] == V2 or row["schema"] == V3 and "redaction_marker" in row:
        expected = expected | {"redaction_marker"}
    _need(set(row) == expected and row["reason"] == "complete", "unexpected compared fields")
    _need(row["mode"] == "team" and trace_report._match(trace_report.LABEL, row["task"]), "invalid task or mode")
    workflow = row["orchestration_mode"]
    _need(workflow is None or replay_prepare.orchestration("team", workflow) is not None, "invalid orchestration")
    row["stored_reward"] = trace_report._grade(row["stored_reward"])
    _need(all(trace_report._int(row[k], 1, message_impact.MAX_MESSAGES) for k in ("receives", "sends", "deliveries"))
          and row["receives"] <= row["deliveries"] <= row["sends"], "invalid message counts")
    _need(all(trace_report._match(trace_report.DIGEST, row[k]) for k in KEYS), "invalid provenance")
    archived = row["historical_verifier_sha256"]
    _need(archived is None or trace_report._match(trace_report.DIGEST, archived), "invalid historical verifier")
    _need(trace_report._match(trace_report.IMAGE, row["image"]), "invalid image")
    runtime = row["runtime"]
    _need(isinstance(runtime, list) and len(runtime) == 2 and all(trace_report._match(trace_report.RUNTIME, v) for v in runtime),
          "invalid runtime")
    trace_report._files(row["original_files_sha256"], trace_report.ORIGINAL)
    _grades(row)


def _validate(row: Row) -> str | None:
    _need(row.get("schema") in (V1, V2, V3) and row.get("status") in ("compared", "unmeasured"),
          "expected a message-impact receipt")
    _need(row.get("synthetic_demo", True) is True, "invalid demo flag")
    clean = {k: v for k, v in row.items() if k != "synthetic_demo"}
    if row["status"] == "compared":
        _need(clean.get("limitation") == message_impact.LIMITATION, "invalid limitation")
        _compared(clean)
        row.update(clean)
        return None
    _need(BASE <= set(clean) <= BASE | {"failed_arm"} and clean["limitation"] == message_impact.LIMITATION,
          "invalid unmeasured fields")
    allowed = message_impact.ARMS
    if clean["schema"] in (V2, V3):
        allowed += ("redacted_text",)
    if clean["schema"] == V3:
        allowed += ("retagged",)
    _need("failed_arm" not in clean or clean["failed_arm"] in allowed, "invalid failed arm")
    reason = clean["reason"]
    _need(trace_report._match(trace_report.TOKEN, reason) and reason != "complete", "invalid unmeasured reason")
    return reason


def _common(row: Row) -> str:
    shared = {k: v for k, v in row.items() if k not in ("schema", "redaction_marker", "retag", "grades")}
    shared["grades"] = {k: row["grades"][k] for k in message_impact.ARMS}
    return canon(shared)


def _combine(members: list[tuple[int, Row]]) -> Row | None:
    assert members
    if len({_common(r) for _, r in members}) != 1:
        return None
    if len({canon(r["retag"]) for _, r in members if "retag" in r}) > 1:
        return None
    line, preferred = max(members, key=lambda pair: (pair[1]["schema"], "redaction_marker" in pair[1]))
    row = dict(preferred, grades=dict(preferred["grades"]))
    sources: dict[str, list[int]] = {}
    for arm in ("redacted_text", "retagged"):
        edits = [(n, r["grades"][arm]) for n, r in members if arm in r["grades"]]
        if not edits:
            continue
        if len({canon(grade) for _, grade in edits}) != 1:
            return None
        sources[arm] = [n for n, _ in edits]
        row["grades"][arm] = edits[0][1]
    if "redacted_text" in sources:
        row["redaction_marker"] = REDACTED
    if "retag" in row:
        sources["retag"] = [n for n, r in members if "retag" in r]
        if all(k in sources for k in ("redacted_text", "retagged")):
            for key in ("event_head", "events_sha256"):
                if row["grades"]["redacted_text"][key] == row["grades"]["retagged"][key]:
                    return None
    pattern = "".join(str(row["grades"][k]["grade"]) for k in message_impact.ARMS[:3])
    return dict(row, line=line, copies=len(members), lines=[n for n, _ in members], pattern=pattern, edit_lines=sources)


def _distinct(measured: list[tuple[int, Row]]) -> tuple[list[Row], int, int, list[list[int]]]:
    groups: dict[tuple[str, str], list[tuple[int, Row]]] = {}
    versions: dict[str, tuple[str, str]] = {}
    builds = set()
    for line, row in measured:
        key = row["task"]
        version = (row["current_verifier_sha256"], row["task_sha256"])
        _need(versions.setdefault(key, version) == version, f"line {line}: mixed task or verifier versions")
        builds.add(canon([row["image"], row["runtime"], row["grader_source_sha256"]]))
        _need(len(builds) == 1, f"line {line}: separate different grader builds, images or runtimes")
        files = row["original_files_sha256"]
        groups.setdefault((files["events.jsonl"], files["repo.bundle"]), []).append((line, row))
    cases, conflicts = [], []
    duplicates, overlap = 0, 0
    for members in groups.values():
        case = _combine(members)
        if case is None:
            conflicts.append([n for n, _ in members])
            continue
        distinct = {canon(r) for _, r in members}
        duplicates += len(members) - len(distinct)
        overlap += len(distinct) - 1
        cases.append(case)
    assert len(cases) + len(conflicts) == len(groups)
    return sorted(cases, key=lambda c: c["line"]), duplicates, overlap, conflicts


def _optional_edits(cases: list[Row]) -> Row:
    result: Row = {}
    for arm, name in (("redacted_text", "text"), ("retagged", "tag")):
        counts = Counter(str(c["grades"]["original"]["grade"]) + str(c["grades"][arm]["grade"])
                         for c in cases if arm in c["grades"])
        result[name + "_edits"] = counts.total()
        result[name + "_transitions"] = {k: counts[k] for k in ("00", "01", "10", "11")}
    joint = ("original", "redacted_text", "retagged")
    paired = Counter("".join(str(c["grades"][k]["grade"]) for k in joint)
                     for c in cases if all(k in c["grades"] for k in joint))
    result["tag_unmeasured"] = sum("retag" in c and c["retag"]["count"] == 0 for c in cases)
    result["paired_edits"] = paired.total()
    result["paired_order"] = list(joint)
    result["paired_patterns"] = {k: paired[k] for k in PATTERNS}
    assert paired.total() <= min(result["text_edits"], result["tag_edits"])
    assert result["tag_edits"] + result["tag_unmeasured"] <= len(cases)
    return result


DELAY_SCHEMA = "repo_suites.delay-report.v1"
DELAY_NOTE = ("Each edit moves a single inbox read on fixed evidence. One run can have several edits. "
              "The original and repeat use the replay verifier. The saved score can differ. "
              "A grade change does not predict the agents' response to a delay.")


def _delay_info(row: Row) -> None:
    data = row["delay_receipt"]
    _need(isinstance(data, dict) and set(data) == {"messages", "original", "delayed_receipt"}, "invalid delay data")
    size = data["messages"]
    _need(trace_report._int(size, 1, row["deliveries"] - row["receives"] + 1), "invalid inbox size")
    old, new = data["original"], data["delayed_receipt"]
    for point in (old, new):
        _need(isinstance(point, dict) and set(point) == {"receipt_seq", "recipient_last_push_seq", "timely_deliveries"},
              "invalid timing fields")
        for k in ("receipt_seq", "recipient_last_push_seq"):
            _need(trace_report._int(point[k], 2, replay.MAX_EVENTS - 1), "invalid event sequence")
        _need(trace_report._int(point["timely_deliveries"], 0, row["deliveries"]), "invalid timely delivery count")
    push = old["recipient_last_push_seq"]
    _need(size + 1 < old["receipt_seq"] < push == new["receipt_seq"] == new["recipient_last_push_seq"] + 1,
          "invalid delay order")
    _need(old["timely_deliveries"] == new["timely_deliveries"] + size, "wrong delay effect")


def _delay_control(row: Row) -> str:
    data = {k: v for k, v in row.items() if k not in ("grades", "delay_receipt")}
    data["control"] = row["grades"]["original"]
    data["timely"] = row["delay_receipt"]["original"]["timely_deliveries"]
    return canon(data)


def _delay_group(members: list[tuple[int, Row]]) -> list[Row]:
    assert members
    if len({_delay_control(r) for _, r in members}) != 1:
        return []
    by_seq: dict[int, Row] = {}
    effects: set[str] = set()
    heads: set[str] = set()
    for line, row in members:
        seq = row["delay_receipt"]["original"]["receipt_seq"]
        if seq in by_seq:
            prior = by_seq[seq]
            if prior["grades"] != row["grades"] or prior["delay_receipt"] != row["delay_receipt"]:
                return []
            prior["lines"].append(line)
            continue
        point = row["grades"]["delayed_receipt"]
        if point["events_sha256"] in effects or point["event_head"] in heads:
            return []
        heads.add(point["event_head"])
        effects.add(point["events_sha256"])
        by_seq[seq] = dict(row, line=line, lines=[line])
    source = members[0][1]
    pushes = {v["delay_receipt"]["original"]["recipient_last_push_seq"] for v in by_seq.values()}
    count = sum(v["delay_receipt"]["messages"] for v in by_seq.values())
    timely = source["delay_receipt"]["original"]["timely_deliveries"]
    if not len(pushes) == len(by_seq) <= source["receives"] or pushes.intersection(by_seq):
        return []
    if count > timely or count + source["receives"] - len(by_seq) > source["deliveries"]:
        return []
    return list(by_seq.values())


def _delay_measurements(raw: list[tuple[int, Row]]) -> tuple[dict[tuple[str, str], list[tuple[int, Row]]], Counter[str]]:
    groups: dict[tuple[str, str], list[tuple[int, Row]]] = {}
    reasons: Counter[str] = Counter()
    builds = set()
    versions: dict[str, tuple[str, str]] = {}
    for line, row in raw:
        try:
            _need(row.get("schema") == message_impact.V4, "keep delay and removal measurements in separate files")
            _need(row["limitation"] == message_impact.DELAY_LIMIT, "invalid delay limitation")
            if row["status"] == "unmeasured":
                reason = row["reason"]
                _need(BASE <= set(row) <= BASE | {"failed_arm"}, "invalid unmeasured fields")
                _need(trace_report._match(trace_report.TOKEN, reason) and reason != "complete", "invalid unmeasured reason")
                _need("failed_arm" not in row or row["failed_arm"] in message_impact.DELAY_ORDER, "invalid failed arm")
                reasons[reason] += 1
                continue
            _need(row["status"] == "compared", "invalid delay status")
            _compared(row)
            _delay_info(row)
            version = (row["current_verifier_sha256"], row["task_sha256"])
            _need(versions.setdefault(row["task"], version) == version, "mixed task or verifier versions")
            builds.add(canon([row["image"], row["runtime"], row["grader_source_sha256"]]))
            _need(len(builds) == 1, "separate different grader builds, images or runtimes")
            files = row["original_files_sha256"]
            groups.setdefault((files["events.jsonl"], files["repo.bundle"]), []).append((line, row))
        except (KeyError, TypeError, AttributeError):
            raise ValueError(f"line {line}: invalid delay receipt shape") from None
        except ValueError as exc:
            raise ValueError(f"line {line}: {exc}") from None
    return groups, reasons


def _delay_summary(raw: list[tuple[int, Row]]) -> tuple[Row, list[Row]]:
    groups, reasons = _delay_measurements(raw)
    cases: list[Row] = []
    controls: list[Row] = []
    conflicts: list[list[int]] = []
    for members in groups.values():
        edits = _delay_group(members)
        if not edits:
            conflicts.append([n for n, _ in members])
            continue
        controls.append(edits[0])
        cases.extend(edits)
    cases.sort(key=lambda r: r["line"])
    counts = Counter(str(c["grades"]["original"]["grade"]) + str(c["grades"]["delayed_receipt"]["grade"]) for c in cases)
    transitions = {k: counts[k] for k in ("00", "01", "10", "11")}
    duplicates = sum(len(c["lines"]) - 1 for c in cases)
    removed = sum(map(len, conflicts))
    assert sum(transitions.values()) == len(cases)
    assert len(cases) + duplicates + removed + reasons.total() == len(raw)
    report = dict(schema=DELAY_SCHEMA, lines=len(raw), runs=len(controls), edits=len(cases), transitions=transitions,
                  duplicate_copies=duplicates, conflicting_line_count=removed, conflicting_lines=conflicts,
                  unmeasured=reasons.total(), reasons=dict(sorted(reasons.items())), limitation=DELAY_NOTE,
                  recorded_mismatches=sum(c["stored_reward"] != c["grades"]["original"]["grade"] for c in controls),
                  changed_historical_verifier=sum(c["historical_verifier_sha256"] not in (None, c["current_verifier_sha256"])
                                                  for c in controls),
                  unknown_historical_verifier=sum(c["historical_verifier_sha256"] is None for c in controls))
    return report, cases


def _delay_text(report: Row) -> str:
    t = report["transitions"]
    return "\n".join([
        f"Receipt delays   Runs {report['runs']}   Distinct edits {report['edits']}   Unmeasured {report['unmeasured']}",
        f"Lost credit {t['10']}   Kept credit {t['11']}   Gained credit {t['01']}   Still failed {t['00']}",
        f"Duplicate copies {report['duplicate_copies']}   Excluded conflicting lines {report['conflicting_line_count']}",
        f"Stored grade differs in {report['recorded_mismatches']} runs. "
        f"Historical verifier differs in {report['changed_historical_verifier']} runs "
        f"and is unknown for {report['unknown_historical_verifier']} runs.",
        DELAY_NOTE,
    ])


def summarize(source: Path) -> tuple[Row, list[Row]]:
    raw = trace_report._read(source, label="message-impact")
    if any(row.get("schema") == message_impact.V4 for _, row in raw):
        return _delay_summary(raw)
    measured = []
    reasons: Counter[str] = Counter()
    excluded = 0
    batch = None
    for line, row in raw:
        try:
            batch = trace_report._batch(row, line, batch, measured="compared")
            reason = _validate(row)
        except (KeyError, TypeError, AttributeError):
            raise ValueError(f"line {line}: invalid receipt shape") from None
        except ValueError as exc:
            raise ValueError(f"line {line}: {exc}") from None
        if row.get("synthetic_demo"):
            excluded += 1
        elif reason is not None:
            reasons[reason] += 1
        else:
            measured.append((line, row))
    _need(not batch or batch["size"] == len(raw), "incomplete message batch")
    cases, copies, overlap, conflicts = _distinct(measured)
    patterns = Counter(case["pattern"] for case in cases)
    counts = {key: patterns[key] for key in PATTERNS}
    assert sum(counts.values()) == len(cases)
    assert len(raw) == excluded + reasons.total() + len(measured)
    excluded_lines = sum(len(g) for g in conflicts)
    assert len(measured) == copies + overlap + len(cases) + excluded_lines
    report = dict(schema="repo_suites.message-report.v1", lines=len(raw), compared=len(measured), unmeasured=reasons.total(),
                  synthetic_excluded=excluded, reasons=dict(sorted(reasons.items())), duplicate_copies=copies,
                  overlapping_versions=overlap, conflicting_line_count=excluded_lines,
                  conflicting=len(conflicts), conflicting_lines=conflicts, unique=len(cases), patterns=counts,
                  pattern_order=list(message_impact.ARMS[:3]), passed_original=sum(c["grades"]["original"]["grade"] for c in cases),
                  **_optional_edits(cases),
                  recorded_mismatches=sum(c["stored_reward"] != c["grades"]["original"]["grade"] for c in cases),
                  changed_historical_verifier=sum(c["historical_verifier_sha256"] not in (None, c["current_verifier_sha256"])
                                                  for c in cases),
                  unknown_historical_verifier=sum(c["historical_verifier_sha256"] is None for c in cases),
                  limitation=message_impact.LIMITATION, note=NOTE)
    if batch:
        report["batch"] = {k: batch[k] for k in ("id", "size", "names_sha256", "options_sha256")}
    return report, cases


def _text(report: Row) -> str:
    if report["schema"] == DELAY_SCHEMA:
        return _delay_text(report)
    lines = [f"{report['lines']} lines, {report['compared']} compared, {report['unmeasured']} unmeasured, "
             f"{report['synthetic_excluded']} demos excluded.",
             f"{report['unique']} distinct runs, {report['duplicate_copies']} extra copies, "
             f"{report['overlapping_versions']} overlapping versions. Excluded {report['conflicting_line_count']} "
             f"lines from {report['conflicting']} conflicting groups.",
             "Grades show the original, then receives removed, then all messages removed. 1 means pass."]
    lines.extend(f"{k}  {v}" for k, v in report["patterns"].items() if v)
    if report["text_edits"]:
        moves = report["text_transitions"]
        lines.append(f"Text replaced in {report['text_edits']} runs. {moves['10']} of {moves['10'] + moves['11']} passes "
                     f"lost credit. {moves['01']} of {moves['00'] + moves['01']} failures gained credit.")
    if report["tag_edits"] or report["tag_unmeasured"]:
        moves = report["tag_transitions"]
        lines.append(f"Tags changed in {report['tag_edits']} runs. {moves['10']} of {moves['10'] + moves['11']} passes "
                     f"lost credit. {moves['01']} of {moves['00'] + moves['01']} failures gained credit. "
                     f"No contract sends in {report['tag_unmeasured']} other requested runs.")
    if report["paired_edits"]:
        paired = report["paired_patterns"]
        passes = sum(paired[k] for k in ("100", "101", "110", "111"))
        lines.append(f"Both edits tested separately on {passes} original passes. "
                     f"{paired['110']} kept credit after replacing the text but lost it after changing the tags.")
    lines.append(f"Stored grade differs in {report['recorded_mismatches']} runs. "
                 f"Historical verifier differs in {report['changed_historical_verifier']} runs "
                 f"and is unknown for {report['unknown_historical_verifier']} runs.")
    return "\n".join([*lines, NOTE, message_impact.LIMITATION])


CANDIDATE_NOTE = (
    "Each option moves one complete inbox read after the recipient's final push. "
    "Seat numbers follow the recorded roster. The count covers all message types and recipients. "
    "This checks the event order only. No grades or agent responses are predicted."
)
BLOCKED = {"no_recipient_push": "no recorded recipient push",
           "receipt_already_after_last_push": "already after the last push",
           "inbox_would_change": "another message would enter the inbox"}


def _candidate(rows: list[Row], state: Row, read: Row, last: Row, timely: int) -> Row:
    seq, seat = read["seq"], read["seat"]
    data = dict(receipt_seq=seq, recipient_number=rows[0]["data"]["seats"].index(seat) + 1,
                messages=len(read["data"]["ids"]), recipient_last_push_seq=last.get(seat))
    try:
        _, change = message_impact._delayed(rows, state, seq)
    except message_impact.Gap as exc:
        reason = str(exc)
        if reason not in BLOCKED:
            raise
        return dict(**data, reason=reason, remaining=None)
    remaining = change[message_impact.DELAY_ARM]["timely_deliveries"]
    _need(0 <= remaining < timely and remaining + data["messages"] == timely, "unexpected_delivery")
    return dict(**data, reason=None, remaining=remaining)


def _candidates(source: Path) -> Row:
    info, rows = message_impact._original(source)
    reads = [r for r in rows if r["kind"] == "recv"]
    _need(len(reads) <= 64 and len(rows) * len(reads) <= 200_000, "delay_scan_limit")
    size = sum(len(canon(r).encode()) + 1 for r in rows)
    _need(size * len(reads) <= 128 << 20, "delay_scan_limit")
    state = message_impact._state(rows)
    digest = message_impact._events_sha256(rows)
    _need(info["source_sha256"]["events.jsonl"] == digest, "noncanonical_log")
    _need(message_impact._variant(rows, state, ()) == rows, "noncanonical_log")
    last = {r["seat"]: r["seq"] for r in rows if r["kind"] == "push"}
    timely = sum(m["read_seq"] < last.get(m["to"], 0) for m in state["delivered"])
    options = [_candidate(rows, state, r, last, timely) for r in reads]
    possible = sum(o["reason"] is None for o in options)
    assert 0 <= possible <= len(reads) and sum(o["remaining"] == 0 for o in options) <= 1
    return dict(schema="repo_suites.delay-candidates.v1", events_sha256=digest, timely_deliveries=timely,
                eligible=possible, reads=options, limitation=CANDIDATE_NOTE)


def _candidate_text(report: Row) -> str:
    lines = [f"Timely deliveries {report['timely_deliveries']}   Eligible reads {report['eligible']} of {len(report['reads'])}"]
    for r in report["reads"]:
        seq, push = r["receipt_seq"], r["recipient_last_push_seq"]
        suffix = (BLOCKED[r["reason"]] if r["reason"] else
                  f"remaining timely deliveries {r['remaining']}   --delay-receipt {seq}")
        lines.append(f"Read {seq}   seat {r['recipient_number']}   messages {r['messages']}   "
                     f"last push {push if push is not None else 'none'}   {suffix}")
    return "\n".join([*lines, "", CANDIDATE_NOTE])


def _list_delays(source: Path, as_json: bool) -> int:
    try:
        report = _candidates(source)
    except message_impact.ERRORS as exc:
        reason = str(exc) if str(exc) in ("delay_scan_limit", "missing_recorded_reward", "expected_team") else "invalid_record"
        if as_json:
            print(canon(dict(schema="repo_suites.delay-candidates.v1", error=reason)))
        else:
            print(f"Cannot list receipt delays ({reason}). Use a complete, scored team run.", file=sys.stderr)
        return 2
    print(canon(report) if as_json else _candidate_text(report))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m repo_suites message-report",
                                     description="Compare saved message-impact receipts offline, without Docker.")
    parser.add_argument("source", type=Path, help="message-impact JSONL file, or a team directory with --delay-candidates")
    parser.add_argument("--json", action="store_true", help="print aggregate counts as JSON")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--html", type=Path, help="write a new offline report with filters and evidence")
    mode.add_argument("--delay-candidates", action="store_true", help="list receipt sequences and blocked moves in one run")
    mode.add_argument("--control-split", action="store_true",
                      help="separate edit outcomes by saved and replayed score, verifier history and task")
    args = parser.parse_args(argv)
    if args.delay_candidates:
        return _list_delays(args.source, args.json)
    try:
        report, cases = summarize(args.source)
        if args.control_split:
            from . import _message_controls

            split = _message_controls.split(report, cases)
            print(canon(split) if args.json else _message_controls.text(split))
            return 0
        if args.html is not None:
            from . import _delay_html, _message_html

            renderer = _delay_html if report["schema"] == DELAY_SCHEMA else _message_html
            _regrade_html.write_new(args.html, renderer.render(report, cases))
    except FileExistsError:
        print("message-report: output exists. Select a new file.", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f"message-report: {exc}", file=sys.stderr)
        return 2
    except OSError:
        print("message-report: cannot read input or write report", file=sys.stderr)
        return 2
    print(canon(report) if args.json else _text(report))
    return 0


def run_dst(root: Path) -> None:
    from . import _sim_message_report

    _sim_message_report.simulate(root)
