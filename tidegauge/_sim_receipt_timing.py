from __future__ import annotations

import hashlib
import json
import random
from pathlib import Path
from typing import Any

from tidegauge import atif_v2 as v2
from tidegauge.commands import lineage

Row = dict[str, Any]
Traces = dict[str, list[Row]]
SCHEMA = "repo-suites.coordination.v1"
NAMESPACE = "org.evallab.repo-suites"
PRIVATE = "omitted-test-payload"


def _send(peer: str, number: int) -> Row:
    item = dict(message_id=f"m{number}", recipients=[dict(trajectory_id=peer)])
    return dict(type="message_send", message_send=item)


def _read(peer: str, *numbers: int) -> Row:
    item = dict(senders=[dict(trajectory_id=peer)], message_ids=[f"m{n}" for n in numbers])
    return dict(type="message_read", message_read=item)


def _script(actors: list[str], session: str, extra: bool, third: bool, late_peer: bool) -> list[tuple[str, str, Row | None]]:
    a, b, c = actors
    first, second, last = (f"{session}:{s}" for s in actors)
    mixed = dict(type="multi", multi=dict(actions=[_read(first, 1), _read(last, 2), _read(first, 3)]))
    if late_peer:
        mixed = _read(first, 1, 2, 3)
    return [
        (b, "push", None), (a, "send", _send(second, 1)), (a if late_peer else c, "send", _send(second, 2)),
        (a, "send", _send(second, 3)), (b, "recv", mixed), (c if late_peer else a, "send", _send(second, 4)),
        (b, "push", None), (b, "recv", _read(last if late_peer else first, 4)), (a, "send", _send(second, 5)),
        (b, "send", _send(first, 6)), (a, "push", None), (a, "send", _send(last, 7)),
        (a, "send", _send(last, 8)), (c, "recv", _read(first, 7, 8)), (a, "send", _send(second, 9)),
        (b, "recv", _read(first, 5, 9)), (b, "push" if extra else "release", None),
        (a, "send", _send(second, 10)), (c, "push" if third else "claim", None),
    ]


def _job(rng: random.Random, extra: bool, third: bool, *, late_peer: bool = False,
         phase: str = "") -> tuple[Row, Traces, list[Row]]:
    actors = rng.sample(["design", "review", "implement"], k=3)
    head = f"{rng.getrandbits(256):064x}"
    session = "shared-review__" + head[:24]
    provenance = dict(schema=SCHEMA, projection="coordination-only", scope="inbox drains", mode="team",
                      seat_names="catalog", report_link="wal_head", wal_head=head)
    traces: Traces = {}
    for name in actors:
        meta = dict(schema_version="ATIF-v2.0", document_type="trajectories", extensions={NAMESPACE: provenance.copy()})
        node = dict(agent=dict(name=name), status=rng.choice(["completed", "unknown"]), step_count=0)
        traces[name] = [dict(type="meta", meta=meta), dict(type="trajectory", trajectory=node,
                        session_id=session, trajectory_id=f"{session}:{name}")]
    clock = 1
    steps = []
    script = _script(actors, session, extra, third, late_peer)
    if phase:
        script = _linked_script(actors, script, phase)
    for seat, kind, canonical in script:
        clock += rng.randint(1, 75)
        key = f"wal-{clock}"
        action: Row = dict(type="internal", action_id=key, name=kind)
        if canonical:
            action["canonical"] = canonical
        trace = traces[seat]
        trace[1]["trajectory"]["step_count"] += 1
        part = dict(type="action", action_id=key)
        step = dict(source="agent", actions=[action], content=[part], step_id=len(trace) - 1)
        steps.append(step)
        trace.append(dict(type="step", session_id=session, trajectory_id=f"{session}:{seat}", step=step))
        assert len(trace) == trace[1]["trajectory"]["step_count"] + 2
    projection = dict(**provenance, events_exported=len(steps), events_total=clock + 1,
                      events_omitted=clock + 1 - len(steps), messages_sent=10, messages_received=8)
    rng.shuffle(actors)
    roster = [dict(seat=s) for s in actors]
    result = dict(source=SCHEMA, config=dict(participants=roster), seat_results=roster, projection=projection,
                  trial_name=session, task_name="shared-review", verifier_result=dict(rewards=dict(reward=1)))
    return result, traces, steps


def _write(folder: Path, result: Row, traces: Traces) -> None:
    folder.mkdir(parents=True)
    (folder / "result.json").write_text(json.dumps(result))
    for name, rows in traces.items():
        agent = folder / "seats" / name / "agent"
        agent.mkdir(parents=True)
        (agent / v2.NATIVE).write_text("".join(json.dumps(row) + "\n" for row in rows))


def _key(step: Row, value: str) -> None:
    step["actions"][0]["action_id"] = step["content"][0]["action_id"] = value


def _fault(fault: str, result: Row, traces: Traces, steps: list[Row]) -> None:
    actor = next(iter(traces))
    rows = traces[actor]
    ids = [step["actions"][0]["action_id"] for step in steps]
    if fault == "duplicate":
        _key(steps[2], ids[1])
    elif fault in ("local", "send", "receipt"):
        i, j = {"local": (1, 3), "send": (1, 2), "receipt": (3, 4)}[fault]
        _key(steps[i], ids[j])
        _key(steps[j], ids[i])
    elif fault == "ambiguous":
        _key(steps[2], "wal-0" + ids[2][4:])
    elif fault == "boundary":
        _key(steps[-1], "wal-" + str(result["projection"]["events_total"]))
    elif fault == "mismatch":
        rows[0]["meta"]["extensions"][NAMESPACE]["wal_head"] = "0" * 64
    elif fault == "missing":
        del traces[actor]
    elif fault == "foreign":
        result["source"] = "other"
    elif fault == "wrong":
        result["projection"]["schema"] = "repo-suites.coordination.v2"
    elif fault == "count":
        result["projection"]["messages_sent"] -= 1
    elif fault == "identity":
        for row in rows[1:]:
            row["session_id"] = "other"
    elif fault == "duplicate_send":
        steps[17]["actions"][0]["canonical"]["message_send"]["message_id"] = "m1"
    elif fault == "payload":
        steps[5]["actions"][0]["body"] = PRIVATE
    elif fault == "header":
        rows[0]["meta"]["extensions"] = {}
    elif fault == "absent":
        del result["projection"]
    else:
        raise AssertionError(fault)


def _inspect(folder: Path, reward: int | None = 1) -> Row:
    report = lineage.inspect(folder, timing=True)
    trial, = report["trials"]
    assert PRIVATE not in json.dumps(report) and PRIVATE not in lineage._text(report)
    assert trial["reward"] == reward and trial["reward_valid"] == (reward is not None)
    timing = trial.pop("timing")
    summary = report.pop("timing")
    assert summary["status"] == timing["status"] and summary.get("counts") == timing.get("counts")
    assert report == lineage.inspect(folder)
    return timing


def _review_case(rng: random.Random, folder: Path, scenario: str) -> None:
    result, traces, _ = _job(rng, False, True)
    declared = "Team-falsify writers share one trajectory across passes."
    if scenario not in ("legacy", "key_only", "header_only"):
        result["projection"]["scope"] = declared
    if scenario not in ("legacy", "key_only"):
        for rows in traces.values():
            rows[0]["meta"]["extensions"][NAMESPACE]["scope"] = declared
    actors = rng.sample(list(traces), len(traces))
    second = dict.fromkeys(actors, "completed")
    review: Row = {"falsifier": "completed", "second_pass": second}
    incomplete = ("timed_out", "failed", "unknown", "not_recorded")
    if scenario in incomplete:
        review.update(falsifier=scenario, second_pass={})
    if scenario == "second_failed":
        second[actors[-1]] = "failed"
    if scenario == "second_unknown":
        second[actors[0]] = "unknown"
    if scenario == "second_timeout":
        second[actors[0]] = "timed_out"
    if scenario == "second_absent":
        second[actors[-1]] = "not_recorded"
    if scenario == "bad_map":
        review["second_pass"] = [PRIVATE]
    if scenario == "missing_reviewer":
        del review["falsifier"]
    if scenario == "truncated":
        second.pop(actors[-1])
    if scenario == "foreign_writer":
        second[PRIVATE] = second.pop(actors[-1])
    if scenario == "unknown_status":
        second[actors[0]] = PRIVATE
    if scenario == "bad_label":
        review["falsifier"] = [PRIVATE]
    if scenario == "surplus":
        review[PRIVATE] = True
    if scenario == "missing_second":
        del review["second_pass"]
    if scenario == "inconsistent":
        review["falsifier"] = "timed_out"
    if scenario == "single_pass":
        review["second_pass"] = {}
    if scenario not in ("legacy", "missing", "header_only"):
        result["team_falsify"] = review
    _write(folder, result, traces)
    if scenario == "duplicate_key":
        (folder / "result.json").write_text('{"team_falsify":null,' + json.dumps(result)[1:])
    flags = ["invalid_review_status"]
    if scenario in incomplete:
        flags = ["reviewer_incomplete"]
    if scenario in ("second_failed", "second_unknown", "second_timeout"):
        flags = ["second_pass_incomplete"]
    if scenario in ("complete", "key_only", "single_pass", "legacy"):
        flags = []
    _review_check(folder, scenario, review, flags)


def _review_check(folder: Path, scenario: str, review: Row, flags: list[str]) -> None:
    plain = lineage.inspect(folder)
    timed = lineage.inspect(folder, timing=True)
    trial, = timed["trials"]
    assert trial.pop("timing")["status"] == ("unknown" if scenario in ("duplicate_key", "header_only") else "observed")
    timed.pop("timing")
    assert timed == plain and trial["reward"] == 1 and trial["reward_valid"]
    assert trial["messages"]["matched"] == 8 and len(trial["seats"]) == 3
    assert all(not row["flags"] for row in trial["seats"].values())
    text = lineage._text(plain)
    assert PRIVATE not in json.dumps(plain) and PRIVATE not in text
    assert trial["inspect"] == bool(flags) and plain["flagged_positive"] == int(bool(flags)), scenario
    if scenario == "legacy":
        assert "team_falsify" not in trial and "review_limitation" not in plain
        return
    assert plain["review_limitation"] in text
    if flags == ["invalid_review_status"]:
        assert trial["team_falsify"] == {"flags": flags} and flags[0] in text
    else:
        assert trial["team_falsify"] == dict(review, flags=flags)
        assert review["falsifier"] in text
        assert all(status in text for status in review["second_pass"].values())
        assert all(flag in text for flag in flags)


def _reviews(rng: random.Random, root: Path) -> None:
    cases = ["complete", "key_only", "single_pass", "legacy", "timed_out", "failed", "unknown", "not_recorded",
             "second_failed", "second_unknown", "truncated", "foreign_writer", "unknown_status", "bad_label",
             "missing", "header_only", "duplicate_key", "missing_second", "inconsistent", "surplus",
             "bad_map", "missing_reviewer", "second_timeout", "second_absent"]
    for name in rng.sample(cases, len(cases)):
        _review_case(rng, root / name, name)


def _pair_swap(rng: random.Random, root: Path) -> None:
    seed = rng.getrandbits(64)
    reports = []
    for late in (False, True):
        result, traces, _ = _job(random.Random(seed), False, False, late_peer=late)
        a, b, c = traces
        folder = root / str(int(late))
        _write(folder, result, traces)
        report = lineage.inspect(folder, pairs=True)
        text = lineage._text(report)
        assert PRIVATE not in text and PRIVATE not in json.dumps(report)
        assert ("another sender arrived" in text) == late
        assert report["timing"]["status"] == "observed"
        expected = dict(matched=3, timely=2 - int(late), no_push=1, late_only=int(late),
                        late_with_timely_peer=int(late), trials_with_mixed_timing=int(late))
        assert report["timing"].pop("pairs") == dict(all=expected, positive=expected)
        t, = report["trials"]
        summary = t["timing"]
        rows = {(p["sender"], p["reader"]): p for p in summary.pop("pairs")}
        assert set(rows) == {(a, b), (c, b), (a, c)}
        assert rows[a, c]["status"] == "no_push" and rows[a, c]["last_push"] is None
        assert rows[a, b]["before_push"] == 2 + late and rows[a, b]["matched"] == 5
        peer = rows[c, b]
        assert peer["first_send"] < peer["last_push"] and peer["timely_peer"] is late
        assert (peer["first_receipt"] > peer["last_push"]) == late
        assert report == lineage.inspect(folder, timing=True)
        reports.append((t["messages"], summary))
    assert reports[0] == reports[1]
    duplicate = lineage.inspect(root, pairs=True)
    assert duplicate["timing"]["status"] == "unknown" and "pairs" not in duplicate["timing"]
    assert all("pairs" not in t["timing"] for t in duplicate["trials"])


def _flags(rng: random.Random, root: Path) -> None:
    absent = object()
    invalid: list[Any] = [None, 0, 1, 0.0, "true", "false", [], [True], {"value": True}]
    cases = [absent, False, True, *invalid]
    for index, value in enumerate(rng.sample(cases, len(cases))):
        result, traces, _ = _job(rng, False, True, late_peer=True)
        if value is not absent:
            result["reward_valid"] = value
        folder = root / str(index)
        _write(folder, result, traces)
        report = lineage.inspect(folder, pairs=True)
        row, = report["trials"]
        counts = report["timing"]["pairs"]
        malformed = value is not absent and type(value) is not bool
        positive = value is absent or value is True
        assert row["reward"] == 1 and row["reward_valid"] is positive
        assert report["inspect"] is row["inspect"] is malformed
        assert row.get("invalid_reward_flag", False) is malformed
        assert ("Invalid reward_valid" in lineage._text(report)) is malformed
        assert report["timing"]["status"] == "observed" and counts["all"]["matched"] == 3
        assert counts["positive"]["matched"] == 3 * positive
        assert report["timing"]["without_receipt_at_last_push"]["positive_trials"] == int(positive)
        assert lineage.inspect(folder)["inspect"] is malformed


def _linked_script(actors: list[str], script: list[tuple[str, str, Row | None]],
                   phase: str) -> list[tuple[str, str, Row | None]]:
    first, second, third = actors
    reader = first if phase == "same" else third if phase == "no_push" else second
    prefix = [(first, "task_add", None), (reader, "task_add", None), (first, "task_claim", None), (first, "push", None)]
    close = [(first, "task_done", None)]
    claim = [] if phase == "open" else [(reader, "task_claim", None), (reader, "task_done", None)]
    if phase == "revision":
        push = (reader, "push", None)
        return [*prefix, *close, *script, claim[0], push, claim[1], push]
    if phase == "pending":
        return [*prefix, *close, *script, claim[0]]
    if phase == "after_claim":
        return [*prefix, *close, *claim, *script]
    if phase == "before_completion":
        return [*prefix, *script, *close, *claim]
    return [*prefix, *close, *script, *claim]


def _task_board(result: Row, traces: Traces, steps: list[Row], fault: str) -> None:
    keys = [(s["actions"][0]["name"], int(s["actions"][0]["action_id"][4:])) for s in steps]
    positions = [seq for kind, seq in keys if kind.startswith("task_")]
    source, dependent, start, done = positions[:4]
    assert 4 <= len(positions) <= 6
    claim = positions[4] if len(positions) >= 5 else None
    end = positions[5] if len(positions) == 6 else None
    pushes = [seq for kind, seq in keys if kind == "push"]
    one: Row = dict(add=source, system=False, needs=[], claim=start, done=done, cited_push=pushes[0])
    two: Row = dict(add=dependent, system=False, needs=[source], claim=claim, done=end, cited_push=None)
    if fault == "cycle":
        one["needs"] = [dependent]
    if fault == "duplicate":
        two["needs"] = [source, source]
    if fault in ("prior", "early", "cite_pending"):
        two["cited_push"] = pushes[2]
    if fault == "late":
        two["cited_push"] = pushes[-2]
    if fault == "future":
        two["cited_push"] = pushes[-1]
    if fault == "wrong_actor":
        two["cited_push"] = pushes[0]
    if fault == "missing_claim":
        two["claim"] = None
    if fault == "false_slot":
        one["claim"] = True
    if fault == "unlisted":
        two["done"] = None
    if fault == "unmet":
        one["done"] = one["cited_push"] = None
    if fault == "extra":
        one["name"] = PRIVATE
    if fault == "plain":
        return
    result["task_links"] = [one, two]
    raw = json.dumps(result["task_links"], sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(raw.encode()).hexdigest()
    result["projection"]["task_links_sha256"] = digest
    for rows in traces.values():
        rows[0]["meta"]["extensions"][NAMESPACE]["task_links_sha256"] = digest
    if fault == "edited":
        two["needs"] = []
    if fault == "removed":
        del result["task_links"]
    if fault == "mismatch":
        del next(iter(traces.values()))[0]["meta"]["extensions"][NAMESPACE]["task_links_sha256"]


def _dependencies(rng: random.Random, root: Path) -> None:
    phases = ["after_claim", "before_claim", "before_completion", "no_push"]
    faults = ["plain", "cycle", "duplicate", "wrong_actor", "missing_claim", "unlisted",
              "false_slot", "edited", "mismatch", "removed", "extra", "unmet"]
    rng.shuffle(faults)
    for n, fault in enumerate(["valid"] * 4 + ["same", "open"] + faults):
        phase = fault if fault in ("open", "same") else phases[n % 4]
        result, traces, steps = _job(rng, False, False, phase=phase)
        _task_board(result, traces, steps, fault)
        case = root / str(n)
        _write(case, result, traces)
        raw = lineage.inspect(case, tasks=True)
        report, trial = raw["task_links"], raw["trials"][0]
        assert trial["reward"] == 1 and PRIVATE not in json.dumps(raw)
        assert "task_links" not in lineage.inspect(case, pairs=True)
        if fault in ("open", "same"):
            counts = report["all"]
            assert counts["declared"] == 1 and counts["links"] == 0
            assert counts["same_seat"] == int(fault == "same") and counts["unclaimed"] == int(fault == "open")
            continue
        if fault != "valid":
            assert report["status"] == "unknown" and "all" not in report
            assert "links" not in trial["task_links"]
            assert (trial["timing"]["status"] == "unknown") == (fault == "mismatch")
            continue
        link, = trial["task_links"]["links"]
        assert link["phase"] == phase and link["first_send"] < link["first_receipt"]
        assert link["dependent_cited_push"] is None and link["dependent_cited_phase"] == "no_citation"
        assert (link["last_push"] is None) == (phase == "no_push")
        assert report["all"]["dependent_cited_phases"]["no_citation"] == 1
        assert report["all"] == report["positive"] and report["all"]["links"] == 1
        assert report["all"]["before_claim_with_receipt"] == int(phase == "before_claim")
        assert report["all"]["phases"][phase] == 1 and phase in lineage._text(raw)
    result = lineage.inspect(root, tasks=True)["task_links"]
    assert result["observed_trials"] == 6 and result["unknown_sources"] == len(faults)
    assert result["all"]["declared"] == 6 and result["all"]["links"] == 4


def _citations(rng: random.Random, root: Path) -> None:
    cases = {"prior": ("before_completion", "before_completion"), "early": ("revision", "before_claim"),
             "late": ("revision", "after_claim"), "pending": ("pending", "no_completion"),
             "future": ("revision", None), "cite_pending": ("pending", None)}
    for name in rng.sample(list(cases), len(cases)):
        scenario, expected = cases[name]
        result, traces, steps = _job(rng, False, False, phase=scenario)
        _task_board(result, traces, steps, name)
        result["reward_valid"] = name != "late"
        folder = root / name
        _write(folder, result, traces)
        raw = lineage.inspect(folder, tasks=True)
        trial, = raw["trials"]
        assert trial["timing"]["status"] == "observed" and trial["reward"] == 1
        assert trial["reward_valid"] == result["reward_valid"] and PRIVATE not in lineage._text(raw)
        if expected is None:
            assert trial["task_links"] == dict(status="unknown", reason="invalid_task_links")
            assert "all" not in raw["task_links"]
            continue
        link, = trial["task_links"]["links"]
        push = link["dependent_cited_push"]
        assert link["cited_push"] == result["task_links"][0]["cited_push"]
        assert push == result["task_links"][1]["cited_push"] and link["dependent_cited_phase"] == expected
        assert f"dependent cited push {push or 'none'}   {expected}" in lineage._text(raw)
        if scenario == "revision":
            assert push < link["dependent_completion"] < link["last_push"] and link["phase"] == "after_claim"
            assert (push < link["dependent_claim"]) == (name == "early")
        elif name == "pending":
            assert link["dependent_completion"] is None and push is None and link["last_push"] is not None
        else:
            assert push == link["last_push"] < link["producer_completion"]
    report = lineage.inspect(root, tasks=True)["task_links"]
    assert report["observed_trials"] == 4 and report["unknown_sources"] == 2
    for key, later in (("all", 2), ("positive", 1)):
        summary = report[key]
        assert summary["links_with_later_push"] == later and summary["links_with_phase_change"] == 1
        assert summary["dependent_cited_phases"] == dict(before_completion=1, before_claim=1,
                after_claim=later - 1, no_completion=1, no_citation=0)


def _coverage(rng: random.Random, root: Path) -> None:
    cases = [(33, [26, 31, 32]), (2, []), (50_000, [2, 49_999]), (8, [5]), (20, []), (5, [2, 3, 4])]
    cases.append((rng.randint(22, 90), sorted(rng.sample(range(2, 21), rng.randint(1, 3)))))
    expected = []
    for index, (total, ids) in enumerate(cases):
        result, traces, _ = _job(rng, False, False)
        result["projection"].update(events_total=total, events_exported=len(ids), events_omitted=total - len(ids),
                                    messages_sent=0, messages_received=0)
        for i, rows in enumerate(traces.values()):
            rows[1]["trajectory"]["step_count"] = int(i < len(ids))
            del rows[3 if i < len(ids) else 2:]
            if i < len(ids):
                step = rows[2]["step"]
                step["actions"] = [dict(name="push", type="internal")]
                _key(step, f"wal-{ids[i]}")
        folder = root / str(index)
        _write(folder, result, traces)
        report = lineage.inspect(folder, timing=True)
        trial, = report["trials"]
        gaps = [k for k in range(2, total) if k not in ids]
        item = dict(total=total, included=len(ids), boundaries=2, other_omitted=len(gaps),
                    before_first_push=sum(k < ids[0] for k in gaps) if ids else 0,
                    between_pushes=sum(ids[0] < k < ids[-1] for k in gaps) if ids else 0,
                    after_last_push=sum(k > ids[-1] for k in gaps) if ids else 0, no_push=0 if ids else len(gaps))
        assert trial["timing"]["hub_events"] == item and trial["reward"] == 1
        text = lineage._text(report)
        assert f"included {len(ids)} of {total}" in text and ("Other omissions" in text) == bool(gaps)
        assert "hub_events" not in json.dumps(lineage.inspect(folder))
        expected.append(item)
    broken, traces, _ = _job(rng, False, False)
    broken["projection"]["events_omitted"] -= 1
    _write(root / "invalid", broken, traces)
    report = lineage.inspect(root, pairs=True)
    assert report["timing"]["status"] == "partial" and report["timing"]["reasons"] == {"invalid_counts": 1}
    counts = report["timing"]["hub_events"]
    assert counts["trials_with_other_omissions"] == sum(bool(r["other_omitted"]) for r in expected)
    assert all(counts[k] == sum(r[k] for r in expected) for k in expected[0])
    assert sum("hub_events" in r["timing"] for r in report["trials"]) == len(cases)


def run_checks(rng: random.Random, root: Path) -> None:
    for variant in range(4):
        extra, third = bool(variant & 1), bool(variant & 2)
        result, traces, _ = _job(rng, extra, third)
        folder = root / "jobs" / str(variant)
        reward = (1, 0, None, 1)[variant]
        result["verifier_result"]["rewards"]["reward"] = reward
        result["reward_valid"] = reward is not None
        _write(folder, result, traces)
        measured = _inspect(folder, reward)
        assert measured["status"] == "observed" and measured["outstanding_after_last_push"] == 1
        assert measured["counts"] == dict(receipt_before_last_push=3 + 3 * extra + 2 * third,
                                           receipt_after_last_push=int(not extra), missing_receipt=1,
                                           send_after_last_push=3 - 2 * extra, no_observed_push=2 * (not third))
        a, b, c = traces
        assert measured["by_recipient"][a]["missing_receipt"] == 1
        assert measured["by_recipient"][b]["send_after_last_push"] == 3 - 2 * extra
        assert measured["by_recipient"][c]["no_observed_push"] == 2 * (not third)
        single = lineage.inspect(folder / "seats" / a / "agent" / v2.NATIVE, timing=True)
        assert single["timing"] == dict(status="unknown", reason="trial_required")
        if variant == 0:
            _write(root / "jobs" / "copy", result, traces)
    sample = lineage.inspect(root / "jobs", timing=True)["timing"]
    assert sample["status"] == "partial" and sample["observed_trials"] == 3
    assert sample["hub_events"]["boundaries"] == 6
    assert sample["reasons"] == {"duplicate_trial": 2} and sum(sample["counts"].values()) == 30
    assert sample["without_receipt_at_last_push"] == dict(sends=4, trials=3, positive_sends=1, positive_trials=1)
    _faults(rng, root / "faults")
    _reviews(rng, root / "review-status")
    _pair_swap(rng, root / "pair-timing")
    _flags(rng, root / "reward-flags")
    _dependencies(rng, root / "task-links")
    _citations(rng, root / "citations")
    _coverage(rng, root / "coverage")


def _faults(rng: random.Random, root: Path) -> None:
    expected = dict(duplicate="ambiguous_order", local="ambiguous_order", send="send_order_mismatch",
                    receipt="receipt_order_mismatch", ambiguous="missing_order", boundary="ambiguous_order",
                    mismatch="wrong_schema", missing="incomplete_roster", foreign="not_coordination_projection",
                    wrong="wrong_schema", count="count_mismatch", identity="identity_mismatch",
                    duplicate_send="reference_mismatch", payload="unsupported_action", header="wrong_schema",
                    absent="wrong_schema", mixed="ambiguous_trace", surplus="ambiguous_roster",
                    duplicate_key="invalid_manifest")
    for fault in rng.sample(list(expected), len(expected)):
        result, traces, steps = _job(rng, True, False)
        if fault not in ("mixed", "surplus", "duplicate_key"):
            _fault(fault, result, traces, steps)
        folder = root / fault
        _write(folder, result, traces)
        if fault == "mixed":
            (folder / "seats" / next(iter(traces)) / "agent" / v2.V1).write_text("{}")
        if fault == "surplus":
            other = folder / "seats" / "unknown" / "agent"
            other.mkdir(parents=True)
            (other / v2.NATIVE).write_text("{}")
        if fault == "duplicate_key":
            (folder / "result.json").write_text('{"projection":null,' + json.dumps(result)[1:])
        timing = _inspect(folder)
        assert timing == dict(status="unknown", reason=expected[fault]), fault
    sample = lineage.inspect(root, timing=True)["timing"]
    assert sample["status"] == "unknown" and sample["unknown_sources"] == len(expected) and "counts" not in sample
