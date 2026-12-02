from __future__ import annotations

import json
import os
from collections.abc import Iterator
from contextlib import AbstractContextManager
from pathlib import Path
from random import Random
from typing import Any
from unittest.mock import patch

from evallab.evidence._forensics_join import extract_timed_atif_file_reads
from evallab.evidence.multiagent_adapter import read_multiagent_trial
from evallab.evidence.seat_cda import JobCdaReport, TrialCdaReport, analyze_cda, format_cda_json
from evallab.evidence.seat_forensics import (
    JobForensicsReport,
    TrialForensicsReport,
    analyze_forensics,
    format_forensics_json,
)
from evallab.evidence.seat_html_report import render_seat_html_report
from evallab.evidence.seat_unified_bridge import (
    analyze_unified_bridge,
    format_bridge_json,
    render_bridge_html,
)
from evallab.evidence.world_events import load_world_events
from evallab.sim._multiagent_bridge import (
    check_direct_audit_invariants,
    check_seat_audit_cli_invariants,
)
from evallab.sim.engine import Simulation
from evallab.sim.multiagent_gen import write_json
from seatcore.cooperbench import load_cooperbench_bundle
from worldwatch.sim_fixture import encode_jsonl, iso_at, write_atif, write_bespoke_trial


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(encode_jsonl(rows))


def _patch(file: str, marker: str) -> str:
    return (
        f"diff --git a/{file} b/{file}\n--- a/{file}\n+++ b/{file}\n"
        f"@@ -10,2 +10,2 @@\n context\n-old\n+{marker}\n"
    )


def _cooper_result(mode: str, seats: tuple[str, ...], t0: float) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "task_name": "cooperbench-seats/click",
        "trial_name": f"cooper-{mode}",
        "config": {"task": {"path": "cooperbench/click"}},
        "agent_info": {"name": "terminus-2", "version": "1.0"},
        "verifier_result": {"rewards": {"reward": 1.0}},
        "reward_valid": True,
        "exception_info": None,
        "started_at": iso_at(t0),
        "finished_at": iso_at(t0 + 32.0),
        "agent_execution": {"started_at": iso_at(t0), "finished_at": iso_at(t0 + 30.0)},
        "seat_results": [
            {
                "seat": seat,
                "under_test": True,
                "agent_info": {"name": "terminus-2", "model_info": {"name": "sim/gpt-test"}},
                "agent_result": {"n_input_tokens": 200, "n_output_tokens": 30, "cost_usd": 0.02},
                "agent_execution": {"started_at": iso_at(t0), "finished_at": iso_at(t0 + 30.0)},
                "exception_info": None,
            }
            for seat in seats
        ],
    }


def _cooper_details(
    mode: str, seats: tuple[str, ...], patch_files: dict[str, list[str]]
) -> dict[str, Any]:
    return {
        "reward": 1.0,
        "comms_mode": mode,
        "feature1_passed": mode != "solo",
        "feature2_passed": True,
        "merge_ok": True,
        "strategy": "union",
        "error": None,
        "patch_files": patch_files,
        "dropped_files": {seat: [] for seat in seats},
        "apply_ok": {seat: True for seat in seats},
        "messages_sent": {seat: int(mode == "talk" and seat in ("agent1", "agent3")) for seat in seats},
        "messages_received": {seat: int(mode == "talk" and seat in ("agent1", "agent2")) for seat in seats},
        "events_capped": False,
    }


def _cooper_attribution(seats: tuple[str, ...]) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "seats": {
            seat: {
                "patch_empty": False,
                "own_feature_status": "passed",
                "own_feature_passed": True,
                "other_feature_status": "not_run",
                "other_feature_passed": None,
            }
            for seat in seats
        },
        "rogue_solo": False,
    }


def _cooper_communication(t0: float, token: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    trigger = f"agent2 please update src/click/core.py. {token}"
    avoid = "I claimed core.py."
    events = [
        {"seq": 1, "t": 1.0, "seat": "agent1", "kind": "send", "data": {"id": "m1", "to": "agent2"}},
        {"seq": 2, "t": 2.0, "seat": "agent2", "kind": "peek", "data": {"unread": 1}},
        {"seq": 3, "t": 3.0, "seat": "agent2", "kind": "recv", "data": {"ids": ["m1"]}},
        {"seq": 4, "t": 4.0, "seat": "agent3", "kind": "send", "data": {"id": "m2", "to": "agent1"}},
        {"seq": 5, "t": 6.0, "seat": "agent1", "kind": "recv", "data": {"ids": ["m2"]}},
    ]
    messages = [
        {"id": "m1", "from": "agent1", "to": "agent2", "content": trigger, "timestamp": t0 + 1.0},
        {"id": "m2", "from": "agent3", "to": "agent1", "content": avoid, "timestamp": t0 + 4.0},
    ]
    return events, messages


def _atif_step(step_id: int, t0: float, keys: str, content: str) -> dict[str, Any]:
    return {
        "step_id": step_id,
        "source": "agent",
        "timestamp": iso_at(t0),
        "llm_call_count": 1,
        "tool_calls": [{"tool_call_id": f"c{step_id}", "function_name": "bash", "arguments": {"keystrokes": keys}}],
        "observation": {"results": [{"source_call_id": f"c{step_id}", "content": content}]},
    }


def _write_talk_atif(trial: Path, seats: tuple[str, ...], t0: float, token: str) -> None:
    assert seats == ("agent1", "agent2", "agent3")
    for seat in seats:
        if seat == "agent1":
            received = json.dumps({"messages": [{"id": "m2", "from": "agent3", "content": "I claimed core.py."}]})
            steps = [
                _atif_step(1, t0 + 1.0, "coop-send m1\n", "sent m1"),
                _atif_step(2, t0 + 6.0, "coop-recv m2\n", received),
            ]
            target = "src/feature_one.py"
        elif seat == "agent2":
            received = json.dumps({"messages": [{"id": "m1", "from": "agent1", "content": "update src/click/core.py"}]})
            steps = [
                _atif_step(1, t0 + 2.0, "coop-peek\n", "unread=1"),
                _atif_step(2, t0 + 3.0, "coop-recv m1\n", received),
            ]
            target = "src/click/core.py"
        else:
            steps = [_atif_step(1, t0 + 4.0, "coop-send m2\n", "sent m2")]
            target = "src/feature_three.py"
        steps.append(_atif_step(len(steps) + 1, t0 + 9.0, f"echo {token} >> {target}\n", "patch written"))
        doc = {
            "schema_version": "ATIF-v1.6",
            "session_id": f"sess-{seat}",
            "agent": {"name": "terminus-2", "version": "1.0", "model_name": "sim/gpt-test"},
            "steps": steps,
            "final_metrics": {"total_prompt_tokens": 200, "total_completion_tokens": 30, "total_cost_usd": 0.02},
        }
        write_json(trial / "seats" / seat / "agent" / "trajectory.json", doc)


def _write_cooper_trial(root: Path, mode: str, rng: Random, t0: float) -> Path:
    assert mode in ("talk", "silent", "solo", "refusal")
    trial = root / mode
    declared_mode = "silent" if mode == "refusal" else mode
    seats = ("agent1",) if mode == "solo" else ("agent1", "agent2")
    patch_files = {seat: [f"src/{seat}_feature.py"] for seat in seats}
    if mode == "talk":
        seats = ("agent1", "agent2", "agent3")
        targets = ("src/feature_one.py", "src/click/core.py", "src/feature_three.py")
        patch_files = {seat: [target] for seat, target in zip(seats, targets, strict=True)}
    token = f"seed-{rng.randrange(1_000_000):06d}"
    write_json(trial / "result.json", _cooper_result(mode, seats, t0))
    write_json(trial / "config.json", {
        "task": {"path": "cooperbench/click"},
        "trial_name": f"cooper-{mode}",
        "comms_mode": declared_mode,
        "participants": [
            {"seat": seat, "name": "terminus-2", "model_name": "sim/gpt-test"}
            for seat in seats
        ],
    })
    write_json(trial / "lock.json", {"version": 1})
    write_json(trial / "artifacts/manifest.json", {"artifacts": ["/logs/cooperbench/events.jsonl"]})
    write_json(trial / "verifier/details.json", _cooper_details(declared_mode, seats, patch_files))
    write_json(trial / "verifier/seat-attribution.json", _cooper_attribution(seats))
    write_json(trial / "verifier/reward.json", {"reward": 1.0})
    if mode == "talk":
        events, messages = _cooper_communication(t0, token)
    elif mode == "refusal":
        events = [
            {"seq": 1, "t": 1.0, "seat": "agent2", "kind": "denied", "data": {"path": "src/click/core.py", "error": "messaging is off"}},
            {"seq": 2, "t": 2.0, "seat": "agent1", "kind": "bad_token", "data": {"path": "coop-recv"}},
            {"seq": 3, "t": 3.0, "seat": None, "kind": "events_capped", "data": {"max_events": 2}},
        ]
        messages = []
    else:
        events, messages = [], []
    log_dir = trial / ("verifier" if mode == "talk" else "artifacts/logs/cooperbench")
    _write_jsonl(log_dir / "events.jsonl", events)
    _write_jsonl(log_dir / "messages.jsonl", messages)
    (trial / "trial-events.jsonl").write_bytes(b"")
    for seat in seats:
        (trial / "seats" / seat / "agent").mkdir(parents=True, exist_ok=True)
        (trial / "seats" / seat / "agent" / "exit-code.txt").write_text("0\n", encoding="utf-8")
        patch = _patch(patch_files[seat][0], token)
        (trial / "verifier/patches").mkdir(parents=True, exist_ok=True)
        (trial / f"verifier/patches/{seat}.patch").write_text(patch, encoding="utf-8")
    if mode == "talk":
        _write_talk_atif(trial, seats, t0, token)
    else:
        for seat in seats:
            write_atif(trial / "seats" / seat / "agent/trajectory.json", seat=seat, t0=t0)
    (trial / "verifier/patches/merged.patch").write_text("", encoding="utf-8")
    return trial


def _world_for(trial_dir: Path) -> Any:
    trial = read_multiagent_trial(trial_dir)
    return load_world_events(
        trial_dir,
        roster=[member.member_id for member in trial.members],
        member_aliases=trial.member_aliases,
        agent_execution_finished_at=trial.agent_execution_finished_at,
        steps_by_seat=trial.member_steps,
    )


def _check_talk(sim: Simulation, trial_dir: Path) -> None:
    trial = read_multiagent_trial(trial_dir)
    sim.require(trial.ecosystem == "cooperbench", "cooper_talk_detected")
    sim.require(len(trial.members) == 3 and not trial.anomalies, "cooper_talk_members_clean")
    world = _world_for(trial_dir)
    sim.require(not world.parse_errors, "cooper_talk_world_parse_clean")
    sim.require("cooperbench" in world.source_formats, "cooper_world_not_stolen")
    peeks = [event for event in world.events if event.raw_kind == "peek"]
    sim.require(
        len(peeks) == 1 and peeks[0].kind == "world_read" and peeks[0].detail.get("unread") == 1,
        "cooper_peek_world_read",
    )
    forensics = analyze_forensics(trial_dir)
    assert isinstance(forensics, TrialForensicsReport)
    sim.require(forensics.ecosystem == "cooperbench", "cooper_forensics_ecosystem")
    sim.require(not forensics.comms_disabled, "cooper_talk_comms_enabled")
    sim.require(
        forensics.funnel.messages_posted > 0 and forensics.funnel.messages_fetched > 0,
        "cooper_talk_messages_posted_fetched",
    )
    cda = analyze_cda(trial_dir)
    assert isinstance(cda, TrialCdaReport)
    sim.require(cda.messages_posted == 2 and cda.messages_fetched == 2, "cooper_cda_message_counts")
    sim.require(len(cda.edges) == 2, "cooper_cda_two_real_edges")
    edges = {edge.msg_id: edge for edge in cda.edges}
    trigger = edges["m1"]
    sim.require(
        trigger.sender == "agent1" and trigger.recipient == "agent2",
        "cooper_cda_trigger_edge_seats",
    )
    sim.require(trigger.triggered_targets == ["file:src/click/core.py"], "cooper_cda_triggered_click")
    sim.require(trigger.outcome == "triggered_only", "cooper_cda_trigger_outcome")
    avoid = edges["m2"]
    sim.require(
        avoid.sender == "agent3" and avoid.recipient == "agent1",
        "cooper_cda_avoid_edge_seats",
    )
    sim.require(avoid.avoided_targets == ["file:core.py"], "cooper_cda_avoided_core")
    sim.require(avoid.outcome == "avoided_only", "cooper_cda_avoid_outcome")
    sim.require(
        cda.avoided_duplicate_targets == 1 and cda.triggered_actions == 1,
        "cooper_cda_nonzero_effects",
    )
    sim.require(
        cda.sender_causal_credit.get("agent1", 0.0) > 0.0
        and cda.sender_causal_credit.get("agent3", 0.0) > 0.0,
        "cooper_cda_sender_credit_nonzero",
    )


def _check_silent_or_solo(sim: Simulation, trial_dir: Path, mode: str) -> None:
    trial = read_multiagent_trial(trial_dir)
    sim.require(trial.ecosystem == "cooperbench", f"cooper_{mode}_detected")
    sim.require(trial.comms_disabled and not trial.anomalies, f"cooper_{mode}_clean_comms_disabled")
    sim.require(len(trial.members) == (1 if mode == "solo" else 2), f"cooper_{mode}_roster")
    log_dir = trial_dir / "artifacts/logs/cooperbench"
    sim.require((log_dir / "events.jsonl").stat().st_size == 0, f"cooper_{mode}_zero_events")
    sim.require((log_dir / "messages.jsonl").stat().st_size == 0, f"cooper_{mode}_zero_messages")
    world = _world_for(trial_dir)
    sim.require(not world.parse_errors, f"cooper_{mode}_no_corruption")
    sim.require(
        not any(event.kind in ("message_post", "message_fetch") for event in world.events),
        f"cooper_{mode}_no_message_events",
    )
    forensics = analyze_forensics(trial_dir)
    assert isinstance(forensics, TrialForensicsReport)
    sim.require(forensics.comms_disabled, f"cooper_{mode}_forensics_comms_disabled")
    sim.require(forensics.integrity.logs_complete, f"cooper_{mode}_logs_complete")
    sim.require(
        forensics.funnel.messages_posted == 0 and forensics.funnel.messages_fetched == 0,
        f"cooper_{mode}_zero_funnel",
    )


def _check_refusal(sim: Simulation, trial_dir: Path) -> None:
    trial = read_multiagent_trial(trial_dir)
    sim.require(trial.comms_disabled and not trial.anomalies, "cooper_refusal_comms_disabled")
    world = _world_for(trial_dir)
    sim.require(not world.parse_errors, "cooper_refusal_parse_clean")
    denied = [event for event in world.events if event.raw_kind == "denied"]
    sim.require(len(denied) == 1, "cooper_refusal_denied_present")
    event = denied[0]
    sim.require(
        event.kind == "policy_refusal"
        and not event.accepted
        and event.target == "src/click/core.py"
        and event.detail.get("comms_disabled_refusal") is True,
        "cooper_refusal_path_comms_detail",
    )
    bad_token = [event for event in world.events if event.raw_kind == "bad_token"]
    sim.require(
        len(bad_token) == 1
        and bad_token[0].kind == "auth_violation"
        and bad_token[0].actor is None,
        "cooper_bad_token_actor_none",
    )
    capped = [event for event in world.events if event.raw_kind == "events_capped"]
    sim.require(
        len(capped) == 1
        and capped[0].kind == "lifecycle"
        and capped[0].actor is None
        and capped[0].detail.get("max_events") == 2,
        "cooper_events_capped_lifecycle",
    )
    forensics = analyze_forensics(trial_dir)
    assert isinstance(forensics, TrialForensicsReport)
    sim.require(forensics.comms_disabled, "cooper_refusal_forensics_comms_disabled")


def _write_guard_trial(root: Path, t0: float) -> Path:
    trial = root / "bespoke-guard"
    rows = [
        {"ts": t0, "event": "config", "policy": "default"},
        {"ts": t0 + 1.0, "event": "register", "agent": "Maya", "role": "worker"},
        {"ts": t0 + 1.1, "event": "register", "agent": "Ben", "role": "worker"},
        {"ts": t0 + 2.0, "event": "send", "seq": 1, "agent": "Maya", "text": "claiming src/app.py"},
        {"ts": t0 + 3.0, "event": "guard_unread_block", "agent": "Ben"},
        {"ts": t0 + 4.0, "event": "guard_unread_unblock", "agent": "Ben", "drained_seqs": [1]},
        {"ts": t0 + 5.0, "event": "guard_claim_granted", "agent": "Ben", "prefix": "src/app.py"},
    ]
    write_bespoke_trial(
        trial,
        trial_name="bespoke-guard",
        slots=("agent-1", "agent-2"),
        facings=("Maya", "Ben"),
        board_rows=rows,
        t0=t0,
    )
    return trial


def _check_guard_unblock(sim: Simulation, trial_dir: Path) -> None:
    world = _world_for(trial_dir)
    unblocks = [event for event in world.events if event.raw_kind == "guard_unread_unblock"]
    sim.require(len(unblocks) == 1, "bespoke_guard_unblock_present")
    event = unblocks[0]
    sim.require(event.kind == "message_fetch", "bespoke_drained_seqs_message_fetch")
    sim.require(event.fetched_msg_ids == ["1"], "bespoke_drained_seqs_ids")
    cda = analyze_cda(trial_dir)
    sim.require(
        cda.guard_impact.post_block_fetch_compliance_rate == 1.0,
        "bespoke_drained_seqs_guard_compliance",
    )


def _write_holdout_trial(root: Path, t0: float) -> Path:
    trial = root / "bespoke-holdout"
    rows = [
        {"ts": t0, "event": "config", "policy": "default"},
        {"ts": t0 + 0.5, "event": "holdout_start"},
        {"ts": t0 + 1.0, "event": "register", "agent": "Maya", "role": "worker"},
        {"ts": t0 + 1.1, "event": "register", "agent": "Ben", "role": "worker"},
        {"ts": t0 + 3.0, "event": "inbox", "agent": "Maya", "seqs": [2]},
    ]
    write_bespoke_trial(
        trial,
        trial_name="bespoke-holdout",
        slots=("agent-1", "scripted-team-agent"),
        facings=("Maya", "Ben"),
        board_rows=rows,
        t0=t0,
    )
    (trial / "agent/scripted-team-agent/trajectory.json").unlink()
    result_path = trial / "result.json"
    result = json.loads(result_path.read_text(encoding="utf-8"))
    scripted = result["agent_result"]["metadata"]["agents"]["scripted-team-agent"]
    scripted["harness"] = "scripted-team-agent"
    write_json(result_path, result)
    messages = [
        {"t": 1, "day": 1, "clock": "06:01", "wall": 1.0, "from": "Maya", "seat": "agent-1", "channel": "radio", "to": ["Ben"], "text": "holdout hello"},
        {"t": 2, "day": 1, "clock": "06:02", "wall": 2.0, "from": "Ben", "seat": "scripted-team-agent", "channel": "radio", "to": ["Maya"], "text": "holdout done"},
    ]
    _write_jsonl(trial / "verifier/messages.jsonl", messages)
    return trial


def _check_holdout(sim: Simulation, trial_dir: Path) -> None:
    world = _world_for(trial_dir)
    posts = [event for event in world.events if event.kind == "message_post"]
    sim.require(len(posts) == 2, "bespoke_holdout_messages_ingested")
    sim.require({event.text for event in posts} == {"holdout hello", "holdout done"}, "bespoke_holdout_text")
    sim.require(
        {event.actor for event in posts} == {"agent-1", "scripted-team-agent"},
        "bespoke_holdout_sender_seats",
    )
    fetches = [event for event in world.events if event.kind == "message_fetch"]
    sim.require(len(fetches) == 1 and fetches[0].fetched_msg_ids == ["2"], "bespoke_holdout_fetch")
    second_post = next(event for event in posts if event.msg_id == "2")
    sim.require(second_post.seq < fetches[0].seq, "bespoke_holdout_chronological_merge")
    forensics = analyze_forensics(trial_dir)
    assert isinstance(forensics, TrialForensicsReport)
    sim.require(
        forensics.funnel.messages_posted == 2 and forensics.funnel.messages_fetched == 1,
        "bespoke_holdout_forensics_messages",
    )


_SHARED_FILE = "src/shared.py"


def _check_patch_inputs(sim: Simulation, trial: Path, marker: str, t0: float) -> None:
    outside = trial.parent.parent / "outside.json"
    write_json(outside, {"event": marker, "id": marker, "from": "agent1", "to": "agent2", "content": marker})
    outside.with_suffix(".patch").write_text(_patch(f"{marker}.py", marker), encoding="utf-8")
    dangling = outside.with_suffix(".missing")
    patches = trial / "verifier/patches"
    for path, target in (
        (trial / "trial-events.jsonl", outside), (trial / "lock.json", dangling),
        (trial / "verifier/messages.jsonl", outside), (trial / "verifier/seat-attribution.json", dangling),
        (patches / "linked.patch", outside.with_suffix(".patch")), (patches / "dangling.patch", dangling),
    ):
        path.unlink(missing_ok=True)
        path.symlink_to(target)
    left, right = patches / "agent1.patch", patches / "agent2.patch"
    left.write_bytes(b"")
    right.unlink()
    (patches / "malformed.patch").write_text("+++ b/bogus.py\n@@ invalid @@\n+ignored\n", encoding="utf-8")
    bundle = load_cooperbench_bundle(trial)
    sim.require(bundle["hunks"] == {"agent1": {}, "malformed": {}} and not bundle["hunk_overlaps"], "cooper_patch_absence")
    sim.require(not bundle["messages"] and bundle["attribution"] is None, "cooper_verifier_links_ignored")
    sim.require(not _world_for(trial).lifecycle_events, "cooper_trial_link_ignored")
    left.write_text(_patch(_SHARED_FILE, "peer") + _patch("../../outside.json", "inert"), encoding="utf-8")
    right.write_text(_patch(_SHARED_FILE, "self"), encoding="utf-8")
    seats = ("agent1", "agent2")
    details = _cooper_details("silent", seats, {seat: [_SHARED_FILE] for seat in seats})
    write_json(trial / "verifier/details.json", details)
    writes = [e for e in _world_for(trial).events if e.kind == "artifact_write"]
    overlap = [{"file": _SHARED_FILE, "seats": ["agent1", "agent2"], "ranges": [[10, 12], [10, 12]]}]
    sim.require([(e.actor, e.files, e.detail["hunk_overlaps"]) for e in writes] == [
        (seat, [_SHARED_FILE], overlap) for seat in ("agent1", "agent2")
    ], "cooper_overlapping_writes_only")
    sim.require([e.ts_epoch for e in writes] == [t0 + 6, t0 + 10], "cooper_peer_then_self_write")


def _write_race(trial: Path, t0: float, stale: bool) -> None:
    result = _cooper_result("silent", ("agent1", "agent2"), t0)
    rewards = {"reward": float("nan"), "bad": float("-inf")}
    result["verifier_result"]["rewards"] = rewards
    result["seat_results"][0]["agent_result"]["cost_usd"] = float("inf")
    write_json(trial / "result.json", result)
    write_json(trial / "verifier/reward.json", rewards)
    for seat, steps in (
        ("agent1", [_atif_step(1, t0 + 6, f"echo peer > {_SHARED_FILE}\n", "written")]),
        ("agent2", [_atif_step(1, t0 + (2 if stale else 8), f"cat {_SHARED_FILE}\n", "old" if stale else "peer"),
                    _atif_step(2, t0 + 10, f"echo self > {_SHARED_FILE}\n", "written")]),
    ):
        path = trial / "seats" / seat / "agent/trajectory.json"
        doc = json.loads(path.read_bytes())
        if seat == "agent1":
            doc["final_metrics"]["total_cost_usd"] = float("nan")
        write_json(path, dict(doc, steps=steps))


class _Entries(Iterator[os.DirEntry[str]], AbstractContextManager):
    def __init__(self, entries: list[os.DirEntry[str]]) -> None:
        self.entries = iter(entries)

    def __next__(self) -> os.DirEntry[str]:
        return next(self.entries)

    def __exit__(self, *exc: object) -> None:
        return None


def _snapshot(sim: Simulation, root: Path, reverse: bool, stale: bool) -> tuple[tuple[bytes, ...], int]:
    scandir, iterdir = os.scandir, Path.iterdir

    def scan(path: Path) -> _Entries:
        with scandir(path) as entries:
            return _Entries(sorted(entries, key=lambda entry: entry.name, reverse=reverse))

    def children(path: Path) -> Iterator[Path]:
        return iter(sorted(iterdir(path), reverse=reverse))

    with patch.object(os, "scandir", scan), patch.object(Path, "iterdir", children):
        f, c, b = analyze_forensics(root), analyze_cda(root), analyze_unified_bridge(root)
        texts = (format_forensics_json(f), format_cda_json(c), format_bridge_json(b),
                 render_bridge_html(b), render_seat_html_report(root))
    assert isinstance(f, JobForensicsReport) and isinstance(c, JobCdaReport)
    sim.require(f.n_trials == c.n_trials == b.n_trials == 4, "cooper_four_reports")
    cda_fields = {"messages_posted", "messages_fetched", "avoided_duplicate_targets", "triggered_actions",
                  "ignored_messages", "sender_causal_credit", "guard_impact"}
    for fr, cd, row in zip(f.trials, c.trials, b.trials, strict=True):
        sim.require(fr.trial_name == cd.trial_name == row.trial_name, "cooper_report_identity")
        sim.require(row.forensics_funnel == fr.funnel.model_dump() and row.forensics_collisions == fr.collisions.model_dump(), "cooper_forensics_parity")
        messages = 2 if row.trial_name == "cooper-talk" else 0
        sim.require(row.cda == cd.model_dump(include=cda_fields), "cooper_cda_parity")
        sim.require(fr.funnel.messages_posted == cd.messages_posted == cd.messages_fetched == messages, "cooper_message_counts")
        regression = row.trial_name == "cooper-solo"
        sim.require(row.detectors_counts.get("interface_mismatch_commit", 0) == int(regression), "cooper_regression_trial")
        if row.trial_name == "cooper-silent":
            sim.require(row.reward is None and not row.rewards and fr.rewards is None, "cooper_nonfinite_rewards")
            sim.require(row.total_cost_usd is fr.total_cost_usd is None and row.known_cost_usd == fr.known_cost_usd == 0.02, "cooper_nonfinite_cost")
            sim.require(fr.collisions.shared_files == {_SHARED_FILE: ["agent1", "agent2"]}, "cooper_shared_file_conflict")
            sim.require(fr.failure_mode_counts.get("destructive_collision", 0) == int(stale), "cooper_stale_collision")
    sim.require([x["code"] for x in b.tidegauge_audit.findings] == ["audit-input-error"], "cooper_unsafe_tree_audit")
    sim.require(b.forensics.stale_read_write_races == f.collisions.stale_read_write_races, "cooper_race_rollup")
    return tuple(text.encode("utf-8") for text in texts), f.collisions.stale_read_write_races


def _check_adversarial(sim: Simulation, trial: Path, t0: float) -> None:
    marker, stale = f"COOPER_SIM_CANARY_{sim.seed:016x}", sim.seed % 8 == 0
    with patch("subprocess.run", side_effect=AssertionError("nested subprocess")) as run:
        _write_race(trial, t0, stale)
        reads = extract_timed_atif_file_reads(read_multiagent_trial(trial).member_steps)
        read_offset = 2 if stale else 8
        sim.require(reads == [(t0 + read_offset, "agent2", _SHARED_FILE)], "cooper_read_time")
        _check_patch_inputs(sim, trial, marker, t0)
        forward, races = _snapshot(sim, trial.parent, reverse=False, stale=stale)
        backward, _ = _snapshot(sim, trial.parent, reverse=True, stale=stale)
    sim.require(not run.called, "cooper_no_subprocess")
    sim.require(all(marker.encode() not in data for data in forward), "cooper_no_canary_in_reports")
    sim.require(forward == backward, "cooper_filesystem_order_identical")
    sim.note(cooper_read_offset=read_offset, peer_write_offset=6, own_write_offset=10,
             expected_stale_races=int(stale), reported_stale_races=races)
    sim.require(races == int(stale), "cooper_stale_read_before_peer_write")


def check_cooperbridge_invariants(
    sim: Simulation, root: Path, rng: Random, t0: float, scratch: Path
) -> None:
    sim.begin("cooperbench_bridge")
    cooper_root = root / "cooper-only"
    modes = ("talk", "silent", "solo", "refusal")
    trials = {mode: _write_cooper_trial(cooper_root, mode, rng, t0) for mode in modes}
    _check_talk(sim, trials["talk"])
    _check_silent_or_solo(sim, trials["silent"], "silent")
    _check_silent_or_solo(sim, trials["solo"], "solo")
    _check_refusal(sim, trials["refusal"])
    bespoke_root = root / "bespoke-only"
    _check_guard_unblock(sim, _write_guard_trial(bespoke_root, t0))
    _check_holdout(sim, _write_holdout_trial(bespoke_root, t0))
    check_direct_audit_invariants(sim, cooper_root)
    check_seat_audit_cli_invariants(sim, cooper_root, scratch)
    _check_adversarial(sim, trials["silent"], t0)
