from __future__ import annotations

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


def _script(actors: list[str], session: str, extra: bool, third: bool) -> list[tuple[str, str, Row | None]]:
    a, b, c = actors
    first, second, last = (f"{session}:{s}" for s in actors)
    mixed = dict(type="multi", multi=dict(actions=[_read(first, 1), _read(last, 2), _read(first, 3)]))
    return [
        (b, "push", None), (a, "send", _send(second, 1)), (c, "send", _send(second, 2)),
        (a, "send", _send(second, 3)), (b, "recv", mixed), (a, "send", _send(second, 4)),
        (b, "push", None), (b, "recv", _read(first, 4)), (a, "send", _send(second, 5)),
        (b, "send", _send(first, 6)), (a, "push", None), (a, "send", _send(last, 7)),
        (a, "send", _send(last, 8)), (c, "recv", _read(first, 7, 8)), (a, "send", _send(second, 9)),
        (b, "recv", _read(first, 5, 9)), (b, "push" if extra else "release", None),
        (a, "send", _send(second, 10)), (c, "push" if third else "claim", None),
    ]


def _job(rng: random.Random, extra: bool, third: bool) -> tuple[Row, Traces, list[Row]]:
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
    for seat, kind, canonical in _script(actors, session, extra, third):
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
    assert sample["reasons"] == {"duplicate_trial": 2} and sum(sample["counts"].values()) == 30
    assert sample["without_receipt_at_last_push"] == dict(sends=4, trials=3, positive_sends=1, positive_trials=1)
    _faults(rng, root / "faults")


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
