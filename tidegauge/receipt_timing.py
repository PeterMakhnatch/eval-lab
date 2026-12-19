from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping
from itertools import groupby
from typing import Any

from tidegauge import atif, atif_v2
from tidegauge.model import COORDINATION, Trial, malformed_reward_flag

Row = dict[str, Any]
SCHEMA = COORDINATION
NAMESPACE = "org.evallab.repo-suites"
LIMIT = ("Timing requires the shared order in an Eval Lab export. The reader cannot verify the original log. "
         "The hub records pushes after Git returns. Receipts do not establish model use or an opportunity to act.")
COUNTERS = ("events_total", "events_exported", "events_omitted", "messages_sent", "messages_received")
KEYS = ("receipt_before_last_push", "receipt_after_last_push", "missing_receipt",
        "send_after_last_push", "no_observed_push")
ACTIONS = ("send", "recv", "claim", "release", "reserve", "task_add", "task_claim", "task_done", "push")
MAX_EVENTS = 50_000
MAX_SEATS = 64
MAX_RECEIPTS = 4095
Refs = tuple[tuple[str, str], ...]
Event = tuple[str, str, Refs]


class Unknown(ValueError):
    pass


def _require(condition: bool, reason: str) -> None:
    if not condition:
        raise Unknown(reason)


def unknown(reason: str) -> Row:
    return dict(status="unknown", reason=reason)


def _declares_review(meta: Any) -> bool:
    scope = meta.get("scope") if isinstance(meta, dict) else None
    return isinstance(scope, str) and "team-falsify" in scope[:2048].lower().replace("_", "-")


def _invalid_review() -> Row:
    return dict(flags=["invalid_review_status"])


def _review(raw: Any, mode: str, seats: tuple[str, ...]) -> Row:
    assert 1 <= len(seats) <= MAX_SEATS
    if mode != "team" or "falsifier" in seats or {s + "_pass2" for s in seats}.intersection(seats):
        return _invalid_review()
    if not isinstance(raw, dict) or len(raw) != 2 or set(raw) != {"falsifier", "second_pass"}:
        return _invalid_review()
    reviewer, second = raw["falsifier"], raw["second_pass"]
    states = ("completed", "failed", "timed_out", "unknown")
    if reviewer not in (*states, "not_recorded") or not isinstance(second, dict):
        return _invalid_review()
    if second and (reviewer != "completed" or len(second) != len(seats) or set(second) != set(seats)):
        return _invalid_review()
    if any(status not in states for status in second.values()):
        return _invalid_review()
    flags = []
    if reviewer != "completed":
        flags.append("reviewer_incomplete")
    if any(status != "completed" for status in second.values()):
        flags.append("second_pass_incomplete")
    return dict(falsifier=reviewer, second_pass={s: second[s] for s in seats if s in second}, flags=flags)


def _manifest(trial: Trial, data: Mapping[str, Any]) -> tuple[Row, Row]:
    seats = trial.seats
    _require(1 <= len(seats) <= MAX_SEATS and not trial.roster_issues
             and len(set(seats)) == len(seats), "ambiguous_roster")
    _require(atif.unlisted_seat_logs(trial.path, seats) == (), "ambiguous_roster")
    _require(data["source"] == SCHEMA and data["trial_name"] == trial.trial_name and
             data["task_name"] == trial.task_name, "trial_mismatch")
    results = data["seat_results"]
    _require(data["config"]["participants"] == [dict(seat=s) for s in seats]
             and isinstance(results, list) and len(results) == len(seats)
             and [s["seat"] for s in results] == list(seats), "ambiguous_roster")
    _require(isinstance(data.get("projection"), dict), "wrong_schema")
    meta = dict(data["projection"])
    counters = {key: meta.pop(key) for key in COUNTERS}
    task_key = "task_links_sha256"
    if task_key in meta:
        _require(bool(re.fullmatch("[0-9a-f]{64}", meta[task_key])), "invalid_task_digest")
    _require(set(meta) - {task_key} == {"schema", "projection", "wal_head", "mode", "seat_names", "report_link", "scope"}
             and meta["schema"] == SCHEMA and meta["projection"] == "coordination-only"
             and meta["mode"] in ("team", "silent", "solo", "unknown")
             and meta["seat_names"] in ("catalog", "roster order")
             and meta["report_link"] in ("wal_head", "same directory")
             and isinstance(meta["scope"], str) and 0 < len(meta["scope"]) <= 2048, "wrong_schema")
    head = meta["wal_head"]
    _require(bool(re.fullmatch("[0-9a-f]{64}", head)) and trial.trial_name == f"{trial.task_name}__{head[:24]}",
             "trial_mismatch")
    _require(all(type(n) is int and 0 <= n <= MAX_EVENTS for n in counters.values()), "invalid_counts")
    _require(counters["events_total"] == counters["events_exported"] + counters["events_omitted"]
             and counters["events_omitted"] >= 2, "invalid_counts")
    return meta, counters


def _canonical(kind: str, refs: Refs) -> Row | None:
    if kind == "send":
        _require(len(refs) == 1, "ambiguous_reference")
        token, peer = refs[0]
        return dict(type="message_send", message_send=dict(message_id=token, recipients=[dict(trajectory_id=peer)]))
    if kind == "recv":
        _require(bool(refs), "ambiguous_reference")
        parts = []
        for peer, group in groupby(refs, key=lambda item: item[1]):
            read = dict(senders=[dict(trajectory_id=peer)], message_ids=[key for key, _ in group])
            parts.append(dict(type="message_read", message_read=read))
        return parts[0] if len(parts) == 1 else dict(type="multi", multi=dict(actions=parts))
    _require(not refs, "ambiguous_reference")
    return None


def _event(step: Row, messages: list[atif_v2.Message], actors: dict[str, str]) -> tuple[int, str, Refs]:
    _require(set(step) == {"actions", "content", "step_id", "source"} and step["source"] == "agent"
             and type(step["step_id"]) is int and len(step["actions"]) == 1, "unsupported_step")
    action = step["actions"][0]
    key, kind = action["action_id"], action["name"]
    _require(kind in ACTIONS and action["type"] == "internal" and
             step["content"] == [dict(type="action", action_id=key)], "unsupported_action")
    _require(bool(re.fullmatch("wal-[1-9][0-9]{0,4}", key)), "missing_order")
    _require(len(messages) <= MAX_RECEIPTS, "ambiguous_reference")
    refs = []
    for m in messages:
        if m.unusable or m.message is None or m.sending != (kind == "send") or len(m.peers) != 1:
            raise Unknown("ambiguous_reference")
        peer = next(iter(m.peers))
        _require(peer in actors and peer != m.origin, "ambiguous_reference")
        refs.append((m.message, peer))
    expected = _canonical(kind, tuple(refs))
    wanted: Row = dict(action_id=key, name=kind, type="internal")
    if expected is not None:
        wanted["canonical"] = expected
    _require(action == wanted, "unsupported_action")
    return int(key[4:]), kind, tuple((token, actors[peer]) for token, peer in refs)


def _pairs(events: dict[int, Event], sends: dict[str, tuple[str, int]], receipts: dict[str, int],
           pushes: dict[str, int]) -> list[Row]:
    rows: dict[tuple[str, str], Row] = {}
    timely: set[str] = set()
    for token, read in receipts.items():
        peer, sent = sends[token]
        sender = events[sent][0]
        push = pushes.get(peer)
        before = push is not None and read < push
        if before:
            timely.add(peer)
        if (sender, peer) not in rows:
            rows[sender, peer] = dict(sender=sender, reader=peer, matched=0, before_push=0,
                                      first_send=sent, first_receipt=read, last_push=push)
        row = rows[sender, peer]
        assert row["first_send"] <= sent < read and row["first_receipt"] <= read
        row["matched"] += 1
        row["before_push"] += int(before)
    for (_, peer), row in rows.items():
        row["status"] = "no_push" if peer not in pushes else "timely" if row["before_push"] else "late_only"
        row["timely_peer"] = row["status"] == "late_only" and peer in timely
    assert sum(r["matched"] for r in rows.values()) == len(receipts)
    return [rows[key] for key in sorted(rows)]


def _pair_counts(trials: list[Row]) -> Row:
    matched = timely = late = no_push = mixed = affected = 0
    for trial in trials:
        rows = trial["timing"]["pairs"]
        matched += len(rows)
        timely += sum(r["status"] == "timely" for r in rows)
        late += sum(r["status"] == "late_only" for r in rows)
        no_push += sum(r["status"] == "no_push" for r in rows)
        mixed += sum(r["timely_peer"] for r in rows)
        affected += any(r["timely_peer"] for r in rows)
    assert matched == timely + late + no_push and affected <= mixed <= late
    return dict(matched=matched, timely=timely, late_only=late, no_push=no_push,
                late_with_timely_peer=mixed, trials_with_mixed_timing=affected)


def _coverage(events: dict[int, Event], counts: Row) -> Row:
    total = counts["events_total"]
    omitted = counts["events_omitted"] - 2
    assert 2 <= total <= MAX_EVENTS and total == len(events) + omitted + 2
    pushes = [seq for seq, (_, kind, _) in events.items() if kind == "push"]
    before = after = between = no_push = 0
    if pushes:
        first, last = min(pushes), max(pushes)
        before = first - 2 - sum(seq < first for seq in events)
        after = total - 1 - last - sum(seq > last for seq in events)
        between = omitted - before - after
        assert first != last or between == 0
    else:
        no_push = omitted
    assert min(before, between, after, no_push) >= 0 and before + between + after + no_push == omitted
    return dict(total=total, included=len(events), boundaries=2, other_omitted=omitted,
                before_first_push=before, between_pushes=between, after_last_push=after, no_push=no_push)


def _all_coverage(measured: list[Row]) -> Row:
    assert measured
    rows = [trial["timing"]["hub_events"] for trial in measured]
    totals = {key: sum(r[key] for r in rows) for key in rows[0]}
    assert totals["total"] == totals["included"] + totals["boundaries"] + totals["other_omitted"]
    return dict(**totals, trials_with_other_omissions=sum(r["other_omitted"] > 0 for r in rows))


def _replay(events: dict[int, Event], seats: tuple[str, ...], counts: Row, *, pairs: bool) -> Row:
    inbox: dict[str, list[tuple[str, str]]] = {s: [] for s in seats}
    sends: dict[str, tuple[str, int]] = {}
    receipts: dict[str, int] = {}
    pushes: dict[str, int] = {}
    for seq, (seat, kind, refs) in sorted(events.items()):
        if kind == "push":
            pushes[seat] = seq
        if kind == "send":
            token, recipient = refs[0]
            _require(token == f"m{len(sends) + 1}", "send_order_mismatch")
            sends[token] = (recipient, seq)
            inbox[recipient].append((token, seat))
        if kind == "recv":
            _require(refs == tuple(inbox[seat]), "receipt_order_mismatch")
            for token, _ in refs:
                receipts[token] = seq
            inbox[seat].clear()
    _require(len(sends) == counts["messages_sent"] and len(receipts) == counts["messages_received"]
             and len(events) == counts["events_exported"], "count_mismatch")
    report = _classify(sends, receipts, pushes)
    report["hub_events"] = _coverage(events, counts)
    if pairs:
        report["pairs"] = _pairs(events, sends, receipts, pushes)
        assert sum(p["before_push"] for p in report["pairs"]) == report["counts"]["receipt_before_last_push"]
    return report


def _classify(sends: dict[str, tuple[str, int]], receipts: dict[str, int], pushes: dict[str, int]) -> Row:
    totals = dict.fromkeys(KEYS, 0)
    by_seat: dict[str, dict[str, int]] = {}
    after_missing = 0
    for token, (seat, sent) in sends.items():
        push, read = pushes.get(seat), receipts.get(token)
        if push is None:
            key = "no_observed_push"
        elif sent > push:
            key = "send_after_last_push"
            after_missing += int(read is None)
        elif read is None:
            key = "missing_receipt"
        elif read > push:
            key = "receipt_after_last_push"
        else:
            key = "receipt_before_last_push"
        totals[key] += 1
        if seat not in by_seat:
            by_seat[seat] = dict.fromkeys(KEYS, 0)
        by_seat[seat][key] += 1
    assert sum(totals.values()) == len(sends)
    return dict(status="observed", counts=totals, by_recipient=by_seat, outstanding_after_last_push=after_missing)


class Tracker:
    def __init__(self, trial: Trial, *, timing: bool = True) -> None:
        self.trial = trial
        self.timing = timing
        self.task_links: Any = None
        self.review: Row | None = None
        self.invalid_reward_flag = False
        self.reason = ""
        self.previous: dict[str, int] = {}
        self.events: dict[int, Event] = {}
        try:
            _require(trial.source == SCHEMA, "not_coordination_projection")
            data = atif.coordination_result(trial.path)
            self.task_links = data.get("task_links")
            self.invalid_reward_flag = malformed_reward_flag(data)
            if "team_falsify" in data or _declares_review(data.get("projection")):
                self.review = _invalid_review()
            if not timing and self.review is None:
                return
            self.meta, self.counters = _manifest(trial, data)
            if self.review is not None:
                self.review = _review(data.get("team_falsify"), self.meta["mode"], trial.seats)
            self.actors = {f"{self.trial.trial_name}:{s}": s for s in self.trial.seats}
        except Unknown as exc:
            self.reason = str(exc)
        except (OSError, ValueError, KeyError, TypeError, RecursionError, OverflowError):
            self.reason = "invalid_manifest"

    def record(self, seat: str, row: Row, messages: list[atif_v2.Message]) -> None:
        if self.review is None and self.trial.source == SCHEMA and row["type"] == "meta":
            extensions = row["meta"].get("extensions")
            if isinstance(extensions, dict) and _declares_review(extensions.get(NAMESPACE)):
                self.review = _invalid_review()
        if self.reason or not self.timing:
            return
        try:
            self._capture(seat, row, messages)
        except Unknown as exc:
            self.reason = str(exc)
        except (KeyError, ValueError, TypeError, IndexError, RecursionError, OverflowError):
            self.reason = "invalid_record"

    def _capture(self, seat: str, row: Row, messages: list[atif_v2.Message]) -> None:
        kind = row["type"]
        if kind == "meta":
            expected = dict(schema_version="ATIF-v2.0", document_type="trajectories", extensions={NAMESPACE: self.meta})
            _require(row == dict(type="meta", meta=expected), "wrong_schema")
            return
        _require(kind in ("trajectory", "step") and set(row) == {"type", "trajectory_id", "session_id", kind}
                 and row["session_id"] == self.trial.trial_name and self.actors.get(row["trajectory_id"]) == seat,
                 "identity_mismatch")
        if kind == "trajectory":
            node = row["trajectory"]
            _require(set(node) == {"agent", "status", "step_count"} and node["agent"] == dict(name=seat)
                     and node["status"] in ("completed", "failed", "unknown") and type(node["step_count"]) is int,
                     "unsupported_trajectory")
            self.previous[seat] = 1
            return
        seq, action, refs = _event(row["step"], messages, self.actors)
        _require(self.previous[seat] < seq < self.counters["events_total"] and seq not in self.events,
                 "ambiguous_order")
        _require(len(self.events) < self.counters["events_exported"], "count_mismatch")
        self.previous[seat] = seq
        self.events[seq] = seat, action, refs

    def finish(self, docs: dict[str, atif_v2.Document], links: Row, *, pairs: bool = False) -> Row:
        if self.reason:
            return unknown(self.reason)
        if set(docs) != set(self.trial.seats) or set(self.previous) != set(docs):
            return unknown("incomplete_roster")
        if links["matched"] != self.counters["messages_received"]:
            return unknown("reference_mismatch")
        try:
            result = _replay(self.events, self.trial.seats, self.counters, pairs=pairs)
            if pairs:
                expected = {(r["sender"], r["reader"]): r["count"] for r in links["seat_pairs"]}
                linked = {(r["sender"], r["reader"]): r["matched"] for r in result["pairs"]}
                _require(linked == expected, "reference_mismatch")
            return result
        except Unknown as exc:
            return unknown(str(exc))


def _at_push(measured: list[Row]) -> Row:
    sends = trials = positive_sends = positive_trials = 0
    for trial in measured:
        counts = trial["timing"]["counts"]
        missing = counts["missing_receipt"] + counts["receipt_after_last_push"]
        if missing:
            sends += missing
            trials += 1
            if trial["reward_valid"] and trial["reward"] is not None and trial["reward"] > 0:
                positive_sends += missing
                positive_trials += 1
    assert 0 <= positive_trials <= trials <= len(measured) and positive_sends <= sends
    return dict(sends=sends, trials=trials, positive_sends=positive_sends, positive_trials=positive_trials)


def aggregate(trials: list[Row], problems: int) -> Row:
    names = Counter(t["trial"] for t in trials)
    for trial in trials:
        if names[trial["trial"]] > 1 and trial["timing"]["status"] == "observed":
            trial["timing"] = unknown("duplicate_trial")
    reasons = Counter(t["timing"]["reason"] for t in trials if t["timing"]["status"] == "unknown")
    if problems:
        reasons["unreadable"] += problems
    measured = [t for t in trials if t["timing"]["status"] == "observed"]
    status = ("partial" if reasons else "observed") if measured else "unknown"
    result: Row = dict(status=status, observed_trials=len(measured),
                       unknown_sources=reasons.total(), reasons=dict(reasons), limitation=LIMIT)
    if measured:
        result["counts"] = {k: sum(t["timing"]["counts"][k] for t in measured) for k in KEYS}
        result["outstanding_after_last_push"] = sum(t["timing"]["outstanding_after_last_push"] for t in measured)
        result["without_receipt_at_last_push"] = _at_push(measured)
        result["hub_events"] = _all_coverage(measured)
        if "pairs" in measured[0]["timing"]:
            positive = [t for t in measured if t["reward_valid"] and t["reward"] is not None and t["reward"] > 0]
            result["pairs"] = dict(all=_pair_counts(measured), positive=_pair_counts(positive))
    return result
