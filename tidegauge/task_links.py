from __future__ import annotations

import hashlib
import json
from collections import Counter
from typing import Any

from tidegauge.receipt_timing import Event, Tracker, Unknown, unknown

Row = dict[str, Any]
FIELDS = {"add", "system", "needs", "claim", "done", "cited_push"}
PUSH_PHASES = ("before_completion", "before_claim", "after_claim")
STATES = (*PUSH_PHASES, "no_push")
CITED_PHASES = (*PUSH_PHASES, "no_completion", "no_citation")
LIMIT = ("Each link counts one declared prerequisite from a different seat. A claim can accompany completion. "
         "The cited push is a reference. These records cannot establish file contents, file use or when work began.")


def _check(condition: bool) -> None:
    if not condition:
        raise Unknown("invalid_task_links")


def _actor(events: dict[int, Event], seq: int, kind: str, seen: set[int]) -> str:
    _check(type(seq) is int and seq in events and events[seq][1] == kind)
    if kind != "push":
        _check(seq not in seen)
        seen.add(seq)
    return events[seq][0]


def _check_board(board: list[Row], events: dict[int, Event], total: int) -> dict[int, Row]:
    _check(len(board) <= 4096)
    assigned: set[int] = set()
    tasks: dict[int, Row] = {}
    edges = 0
    previous = 1
    for row in board:
        _check(isinstance(row, dict) and len(row) == len(FIELDS) and set(row) == FIELDS)
        add, needs, claim, done, push = (row[key] for key in ("add", "needs", "claim", "done", "cited_push"))
        _check(type(add) is int and previous < add < total and type(row["system"]) is bool)
        if row["system"]:
            _check(add not in events)
        else:
            _actor(events, add, "task_add", assigned)
        previous = add
        _check(isinstance(needs, list))
        edges += len(needs)
        _check(edges <= 8192 and all(type(n) is int and n in tasks for n in needs) and len(set(needs)) == len(needs))
        if claim is not None:
            seat = _actor(events, claim, "task_claim", assigned)
            _check(add < claim and all(tasks[n]["done"] is not None and tasks[n]["done"] < claim for n in needs))
            if done is not None:
                _check(_actor(events, done, "task_done", assigned) == seat and claim < done)
            if push is not None:
                _check(done is not None and _actor(events, push, "push", assigned) == seat and push < done)
        else:
            _check(done is None and push is None)
        tasks[add] = row
    _check(assigned == {i for i, (_, kind, _) in events.items() if kind in ("task_add", "task_claim", "task_done")})
    return tasks


def _phase(last: int | None, done: int, claim: int) -> str:
    assert 0 < done < claim
    if last is None:
        return "no_push"
    if last < done:
        return "before_completion"
    return "before_claim" if last < claim else "after_claim"


def _dependent_phase(task: Row, done: int, claim: int) -> str:
    if task["done"] is None:
        return "no_completion"
    push = task["cited_push"]
    return "no_citation" if push is None else _phase(push, done, claim)


def _links(tasks: dict[int, Row], events: dict[int, Event], pairs: list[Row]) -> list[Row]:
    latest: dict[str, int] = {}
    for seq, (seat, action, _) in events.items():
        if action == "push":
            latest[seat] = max(seq, latest.get(seat, 0))
    receipts = {(p["sender"], p["reader"]): p for p in pairs}
    links = []
    for task in tasks.values():
        claim = task["claim"]
        if claim is None:
            continue
        reader = events[claim][0]
        last = latest.get(reader)
        for need in task["needs"]:
            source = tasks[need]
            done = source["done"]
            producer = events[done][0]
            if producer == reader:
                continue
            pair = receipts.get((producer, reader), {})
            links.append(dict(producer=producer, reader=reader, cited_push=source["cited_push"],
                              producer_completion=done, dependent_claim=claim, dependent_completion=task["done"],
                              dependent_cited_push=task["cited_push"], dependent_cited_phase=_dependent_phase(task, done, claim),
                              first_send=pair.get("first_send"), first_receipt=pair.get("first_receipt"),
                              last_push=last, phase=_phase(last, done, claim)))
    assert len(links) <= 8192
    return links


def inspect(tracker: Tracker, timing: Row) -> Row:
    if timing["status"] != "observed":
        return unknown(timing["reason"])
    digest = tracker.meta.get("task_links_sha256")
    if not digest:
        return unknown("no_task_links")
    try:
        board = tracker.task_links
        _check(isinstance(board, list))
        raw = json.dumps(board, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
        _check(hashlib.sha256(raw.encode()).hexdigest() == digest)
        tasks = _check_board(board, tracker.events, tracker.counters["events_total"])
        declared = sum(len(t["needs"]) for t in tasks.values())
        unclaimed = sum(len(t["needs"]) for t in tasks.values() if t["claim"] is None)
        links = _links(tasks, tracker.events, timing["pairs"])
        same = declared - unclaimed - len(links)
        assert 0 <= same <= declared <= 8192
        return dict(status="observed", task_count=len(tasks), declared=declared, unclaimed=unclaimed,
                    same_seat=same, links=links)
    except (ValueError, TypeError, RecursionError, OverflowError):
        return unknown("invalid_task_links")


def _count(trials: list[Row]) -> Row:
    links = [link for trial in trials for link in trial["task_links"]["links"]]
    phases = Counter(link["phase"] for link in links)
    citations = Counter(link["dependent_cited_phase"] for link in links)
    later = [link for link in links if link["dependent_cited_push"] is not None
             and link["dependent_cited_push"] < link["last_push"]]
    assert citations.total() == len(links) and citations.keys() <= set(CITED_PHASES)
    early = [link for link in links if link["phase"] == "before_claim"]
    matched = sum(link["first_receipt"] is not None and link["first_receipt"] < link["last_push"] for link in early)
    assert phases.total() == len(links) and phases.keys() <= set(STATES)
    totals = {key: sum(t["task_links"][key] for t in trials) for key in ("declared", "unclaimed", "same_seat")}
    assert totals["declared"] == totals["unclaimed"] + totals["same_seat"] + len(links)
    return dict(**totals, links=len(links), trials=sum(bool(t["task_links"]["links"]) for t in trials),
                phases={k: phases[k] for k in STATES}, before_claim_with_receipt=matched,
                dependent_cited_phases={k: citations[k] for k in CITED_PHASES}, links_with_later_push=len(later),
                links_with_phase_change=sum(link["phase"] != link["dependent_cited_phase"] for link in later),
                without_cited_push=sum(link["cited_push"] is None for link in links))


def aggregate(trials: list[Row], problems: int) -> Row:
    reasons: Counter[str] = Counter()
    observed = []
    for trial in trials:
        if trial["timing"]["status"] == "unknown":
            trial["task_links"] = unknown(trial["timing"]["reason"])
        data = trial["task_links"]
        if data["status"] == "observed":
            observed.append(trial)
        else:
            reasons[data["reason"]] += 1
    if problems:
        reasons["unreadable"] += problems
    status = ("partial" if reasons else "observed") if observed else "unknown"
    result = dict(status=status, observed_trials=len(observed), unknown_sources=reasons.total(),
                  reasons=dict(reasons), limitation=LIMIT)
    if observed:
        positive = [t for t in observed if t["reward_valid"] and t["reward"] is not None and t["reward"] > 0]
        result.update(all=_count(observed), positive=_count(positive))
    return result


def text(data: Row) -> list[str]:
    if data["status"] == "unknown":
        return [f"  Task links unknown   {data['reason']}"]
    lines = []
    for link in data["links"]:
        last = link["last_push"] or "none"
        receipt = link["first_receipt"] or "none"
        sent = link["first_send"] or "none"
        lines.append(f"  {ascii(link['producer'])} completed at {link['producer_completion']}   "
                     f"{ascii(link['reader'])} claimed at {link['dependent_claim']}   "
                     f"first send {sent}   first receipt {receipt}   last push {last}   {link['phase']}   "
                     f"dependent cited push {link['dependent_cited_push'] or 'none'}   {link['dependent_cited_phase']}")
    return lines


def totals(data: Row) -> list[str]:
    lines = [f"Task links across {data['observed_trials']} trials   unknown sources {data['unknown_sources']}"]
    for key in ("all", "positive"):
        if key in data:
            group = data[key]
            counts = "   ".join(f"{k} {n}" for k, n in group["phases"].items())
            lines.append(f"  {key}   {group['declared']} declared   {group['unclaimed']} unclaimed   "
                         f"{group['same_seat']} same seat   {group['links']} cross-seat   {counts}")
            cited = "   ".join(f"{k} {n}" for k, n in group["dependent_cited_phases"].items())
            lines.append(f"  {key} dependent citations   {cited}   later final push {group['links_with_later_push']}   "
                         f"phase changed {group['links_with_phase_change']}")
    return [*lines, LIMIT]
