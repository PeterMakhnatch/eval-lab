from __future__ import annotations

import hashlib
import json
from pathlib import Path
from random import Random
from typing import Any

from evallab.evidence._multiagent_io import MemberRecord, MemberUsage, sanitize_json_value
from evallab.evidence.multiagent_adapter import NormalizedMultiAgentTrial, read_multiagent_trial
from evallab.evidence.seat_failure_modes import detect_failure_episodes
from evallab.evidence.seat_herding import compute_herding_metrics
from evallab.evidence.seat_rl_export import export_trials
from evallab.evidence.seat_task_lint import (
    format_task_lint_json,
    lint_task_dir,
    render_task_lint_text,
)
from evallab.evidence.seat_unified_bridge import (
    analyze_unified_bridge,
    format_bridge_json,
    render_bridge_text,
    write_bridge_html,
)
from evallab.evidence.world_events import NormalizedWorldEvent, WorldEventLog, load_world_events
from evallab.sim.engine import Simulation
from worldwatch.sim_fixture import write_olam_trial


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, sort_keys=True), encoding="utf-8")


def _canonical_bytes(value: Any) -> bytes:
    clean = sanitize_json_value(value, max_nodes=1_000_000, strict_cap=True)
    return json.dumps(
        clean, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode("utf-8")


def _make_trial(root: Path, name: str, t0: float) -> Path:
    trial = root / name
    write_olam_trial(
        trial, trial_name=name, seats=("p1", "p2"), reward=0.75, t0=t0, duration_s=20.0
    )
    return trial


def _make_escape_task(task: Path, canary: Path) -> None:
    (task / "instructions").mkdir(parents=True)
    (task / "tests").mkdir()
    (task / "task.toml").write_text(
        '[task]\nname = "escape"\n[agents.p1]\n[agents.p2]\n'
        '[verifier]\nenvironment_mode = "shared"\n',
        encoding="utf-8",
    )
    (task / "instructions/p2.md").write_text("Open one box.\n", encoding="utf-8")
    (task / "instructions/p1.md").symlink_to(canary)
    (task / "escape.json").symlink_to(canary)
    test_sh = task / "tests/test.sh"
    test_sh.write_text("#!/bin/sh\nprintf '{\"reward\": 1}\\n' > reward.json\n", encoding="utf-8")
    test_sh.chmod(0o755)


def _check_escape_containment(
    sim: Simulation, root: Path, t0: float, canary: Path, canary_secret: str
) -> None:
    sim.begin("multiagent_adv_escape_containment")
    trial = _make_trial(root, "escape_trial", t0)
    relative_links = (
        "seats/p1/escape.json",
        "seats/p1/agent/escape.json",
        "verifier/escape.json",
        "agent/escape.json",
    )
    for relative in relative_links:
        link = trial / relative
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(canary)
        sim.require(link.is_symlink() and link.resolve() == canary.resolve(), "adv_escape_link")
    task = root / "task"
    _make_escape_task(task, canary)
    for link in (task / "escape.json", task / "instructions/p1.md"):
        sim.require(link.is_symlink() and link.resolve() == canary.resolve(), "adv_task_escape_link")
    sim.require(not canary.resolve().is_relative_to(trial.resolve()), "adv_canary_outside_trial")
    sim.require(not canary.resolve().is_relative_to(task.resolve()), "adv_canary_outside_task")
    adapted = read_multiagent_trial(trial)
    lint = lint_task_dir(task)
    bridge = analyze_unified_bridge(trial, include_regrade=False)
    manifest = export_trials(trial, root / "rl", html_path=root / "rl.html")
    sim.require(any(f.code == "unsafe_path_escape" for f in lint.findings), "adv_lint_escape")
    sim.require(not lint.passed and bridge.n_trials == 1, "adv_escape_reports_retain_contract")
    funnel = manifest["admission_drop_funnel"]
    sim.require(isinstance(funnel, dict) and funnel["admitted"] == 1, "adv_escape_rl_admitted")
    lint_json = format_task_lint_json(lint)
    bridge_json = format_bridge_json(bridge)
    bridge_md = render_bridge_text(bridge)
    (root / "lint.json").write_text(lint_json, encoding="utf-8")
    (root / "bridge.json").write_text(bridge_json, encoding="utf-8")
    (root / "bridge.md").write_text(bridge_md, encoding="utf-8")
    write_bridge_html(bridge, root / "bridge.html")
    objects = (adapted.model_dump(mode="json"), lint.model_dump(mode="json"),
               bridge.model_dump(mode="json"), manifest)
    for value in objects:
        sim.require(canary_secret.encode() not in _canonical_bytes(value), "adv_returned_no_canary")
    for text in (lint_json, render_task_lint_text(lint), bridge_json, bridge_md):
        sim.require(canary_secret not in text, "adv_serialized_no_canary")
    output_files = tuple(root / name for name in ("lint.json", "bridge.json", "bridge.md", "bridge.html", "rl.html"))
    output_files += (root / "rl/trajectories.jsonl", root / "rl/manifest.json")
    for path in output_files:
        sim.require(canary_secret.encode() not in path.read_bytes(), "adv_output_file_no_canary")


def _write_scalar_poison(trial: Path) -> None:
    seats = [
        {"seat": "p1", "agent_result": {"n_input_tokens": True, "n_cache_tokens": -3,
         "n_output_tokens": -2, "cost_usd": True}},
        {"seat": "p1", "agent_result": {"n_input_tokens": 999}},
        {"seat": "p2", "agent_result": {"n_input_tokens": float("nan"), "cost_usd": float("nan")}},
        {"seat": "p3", "agent_result": {"n_output_tokens": float("inf"), "cost_usd": float("inf")}},
        {"seat": "bad\nseat", "agent_result": {"cost_usd": 1.0}},
    ]
    result = {
        "trial_name": "scalar_poison",
        "config": {"participants": [{"seat": "p1"}, {"seat": "p1"}, {"seat": "bad\x01seat"}]},
        "seat_results": seats,
        "verifier_result": {"rewards": {"reward": True, "nan": float("nan"),
                                        "infinity": float("inf"), "negative": -2.0}},
        "reward_valid": True,
    }
    _write_json(trial / "result.json", result)
    trajectory_metrics = {
        "p1": {"total_prompt_tokens": True, "total_cached_tokens": -3,
               "total_completion_tokens": -2, "total_cost_usd": True},
        "p2": {"total_prompt_tokens": float("nan"), "total_completion_tokens": 30,
               "total_cost_usd": float("nan")},
    }
    for seat, metrics in trajectory_metrics.items():
        path = trial / f"seats/{seat}/agent/trajectory.json"
        document = json.loads(path.read_text(encoding="utf-8"))
        document["final_metrics"] = metrics
        _write_json(path, document)


def _event(seq: int, actor: str, kind: Any, **fields: Any) -> NormalizedWorldEvent:
    return NormalizedWorldEvent(
        seq=seq, actor=actor, kind=kind, source_format="olam_muster_world",
        visibility="public", **fields
    )


def _exercise_normalized(
    trial: NormalizedMultiAgentTrial, world: WorldEventLog, seat_rewards: dict[str, float | None]
) -> tuple[dict[str, Any], dict[str, int]]:
    roster = [member.member_id for member in trial.members]
    roster_set = set(roster)
    events = [*world.events, *world.git_events]
    actions = [ev for ev in events if ev.kind in ("world_action", "artifact_write") and ev.accepted]
    posts = [ev for ev in world.events if ev.kind == "message_post" and ev.accepted]
    by_member = {seat: [ev for ev in actions if ev.actor == seat] for seat in roster}
    metrics = compute_herding_metrics(
        roster=roster, roster_set=roster_set, in_play_events=events,
        all_in_play_actions=actions, actions_by_member=by_member, peer_posts=posts,
        first_fetch={}, event_to_step={}, timed_reads=[], comms_disabled=False,
        seat_rewards=seat_rewards, duplicate_target_actions=0,
    )
    _, counts = detect_failure_episodes(
        trial, world, roster=roster, roster_set=roster_set, in_play_events=events,
        in_play_git=world.git_events, all_in_play_actions=actions, peer_posts=posts,
        first_fetch={}, in_context_steps={}, actions_by_member=by_member,
        informed_dup_keys=set(), event_to_step={},
    )
    return metrics.model_dump(mode="json"), counts


def _check_poison_inputs(sim: Simulation, root: Path, t0: float) -> None:
    sim.begin("multiagent_adv_poison_inputs")
    for index, value in enumerate(([], 123, None)):
        trial = root / f"non_dict_{index}"
        trial.mkdir()
        _write_json(trial / "result.json", value)
        adapted = read_multiagent_trial(trial)
        sim.require("result_json:not_an_object" in adapted.anomalies, "adv_non_dict_rejected")
    trial = _make_trial(root, "scalar_trial", t0)
    _write_scalar_poison(trial)
    adapted = read_multiagent_trial(trial)
    members = {member.member_id: member for member in adapted.members}
    sim.require(set(members) == {"p1", "p2", "p3"}, "adv_seat_ids_bounded")
    sim.require(all(members[s].usage.cost_usd is None for s in members), "adv_bool_nonfinite_cost_null")
    sim.require(members["p1"].usage.n_input_tokens is None, "adv_bool_token_null")
    sim.require(
        members["p1"].usage.n_cache_tokens is None
        and members["p1"].usage.n_output_tokens is None,
        "adv_negative_counts_null",
    )
    sim.require(members["p2"].usage.n_input_tokens is None, "adv_nan_token_null")
    sim.require(members["p3"].usage.n_output_tokens is None, "adv_infinity_token_null")
    sim.require(adapted.rewards == {"negative": -2.0}, "adv_reward_poison_null")
    sim.require(any("reward_bool" in p for p in adapted.reward_problems), "adv_bool_reward_reported")
    sim.require(sum("reward_non_finite" in p for p in adapted.reward_problems) == 2, "adv_nonfinite_rewards_reported")
    sim.require("duplicate_seat_result:p1" in adapted.anomalies, "adv_duplicate_seat_rejected")
    sim.require("invalid_seat_result_name" in adapted.anomalies, "adv_control_seat_rejected")
    event_path = trial / "verifier/events.jsonl"
    with event_path.open("ab") as handle:
        handle.write(b'{"seq": 99, "kind": "open"\n{"seq": 100, "kind": "open"}\xff\n')
    world = load_world_events(trial, roster=list(members))
    sim.require(any("invalid_lines=2" in error for error in world.parse_errors), "adv_bad_jsonl_reported")
    _canonical_bytes(_exercise_normalized(adapted, world, {"p1": None, "p2": None, "p3": None}))
    usage = MemberUsage(cost_status="missing")
    weird_members = [MemberRecord(member_id=s, usage=usage) for s in ("p1", "p1", "bad\nseat")]
    weird_trial = NormalizedMultiAgentTrial(
        trial_dir=trial.as_posix(), trial_name="normalized_poison", ecosystem="olam_seats",
        members=weird_members,
    )
    weird_events = [
        _event(1, "p1", "world_action", raw_kind="open", detail={"box": True, "room": -1}),
        _event(2, "p1", "world_action", raw_kind="take", detail={"taken_amount": float("nan")}),
        _event(3, "bad\nseat", "message_post", msg_id="m\x00", text="bad"),
    ]
    weird_world = WorldEventLog(event_log_present=True, events=weird_events)
    metrics, _ = _exercise_normalized(
        weird_trial, weird_world, {"p1": float("nan"), "bad\nseat": float("inf")}
    )
    _canonical_bytes(metrics)
    sim.require(
        metrics["seat_reward_spread"] is None and metrics["seat_reward_evenness_jain"] is None,
        "adv_normalized_nonfinite_rewards_null",
    )


def _mutate_temporal_log(trial: Path) -> None:
    path = trial / "verifier/events.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 3
    rows[0]["t"], rows[1]["t"] = rows[1]["t"], rows[0]["t"]
    rows[1]["seq"] = rows[0]["seq"]
    path.write_text("".join(json.dumps(row, sort_keys=True) + "\n" for row in rows), encoding="utf-8")


def _rl_export_digest(root: Path, out: Path) -> tuple[dict[str, Any], list[dict[str, Any]], str]:
    manifest = export_trials(root, out, output_format="episode-grouped")
    raw = (out / "trajectories.jsonl").read_bytes()
    rows = [json.loads(line) for line in raw.splitlines()]
    disk_manifest = json.loads((out / "manifest.json").read_bytes())
    digest = hashlib.sha256(_canonical_bytes({"manifest": manifest, "disk": disk_manifest, "rows": rows})).hexdigest()
    return manifest, rows, digest


def _check_temporal_exports(sim: Simulation, root: Path, t0: float) -> None:
    sim.begin("multiagent_adv_temporal_exports")
    trials = root / "trials"
    _make_trial(trials, "valid", t0)
    poison = _make_trial(trials, "temporal_poison", t0 + 100.0)
    _mutate_temporal_log(poison)
    world = load_world_events(poison, roster=["p1", "p2"])
    sim.require(any("invalid_seq" in error for error in world.parse_errors), "adv_duplicate_seq_rejected")
    sim.require(len(world.events) == 3, "adv_temporal_event_count")
    sim.require(world.events[0].seq == world.events[1].seq, "adv_duplicate_seq_injected")
    first_ts, second_ts = world.events[0].ts_epoch, world.events[1].ts_epoch
    sim.require(first_ts is not None and second_ts is not None and first_ts > second_ts, "adv_out_of_order_injected")
    bridge1 = analyze_unified_bridge(trials, include_regrade=False)
    bridge2 = analyze_unified_bridge(trials, include_regrade=False)
    json1, json2 = format_bridge_json(bridge1), format_bridge_json(bridge2)
    hash1 = hashlib.sha256(_canonical_bytes(bridge1.model_dump(mode="json"))).hexdigest()
    hash2 = hashlib.sha256(_canonical_bytes(json.loads(json2))).hexdigest()
    sim.require(json1 == json2 and hash1 == hash2, "adv_bridge_two_pass_canonical_hash")
    sim.require(bridge1.n_trials == 2 and bridge2.n_trials == 2, "adv_bridge_summary_coverage")
    manifest1, rows1, rl_hash1 = _rl_export_digest(trials, root / "rl_first")
    manifest2, rows2, rl_hash2 = _rl_export_digest(trials, root / "rl_second")
    sim.require(bool(rows1) and rows1 == rows2 and rl_hash1 == rl_hash2, "adv_rl_two_pass_canonical_hash")
    sim.require(manifest1 == manifest2, "adv_rl_manifest_deterministic")
    records = manifest1["trials"]
    admitted = [record for record in records if record["admitted"] is True]
    rejected = [record for record in records if record["admitted"] is False]
    sim.require(len(records) == 2 and len(admitted) == 1, "adv_valid_rl_accepted")
    sim.require(len(rejected) == 1, "adv_poison_rl_rejected")
    sim.require("unmeasured:corrupt-world-log" in rejected[0]["reasons"], "adv_poison_rl_reason")
    raw1 = (root / "rl_first/trajectories.jsonl").read_bytes()
    raw2 = (root / "rl_second/trajectories.jsonl").read_bytes()
    sim.require(raw1 == raw2, "adv_rl_bytes_deterministic")
    sim.require(manifest1["trajectories_sha256"] == hashlib.sha256(raw1).hexdigest(), "adv_rl_manifest_hash")


def check_multiagent_adversarial_ext_invariants(
    sim: Simulation, root: Path, rng: Random, t0: float, canary: Path, canary_secret: str
) -> None:
    sim.begin("multiagent_adversarial_ext")
    base = root / "adversarial_ext"
    base.mkdir(parents=True, exist_ok=True)
    selected = rng.sample((1, 2, 3), k=rng.randint(1, 2))
    for group in selected:
        group_root = base / f"group_{group}"
        group_root.mkdir(exist_ok=True)
        if group == 1:
            _check_escape_containment(sim, group_root, t0, canary, canary_secret)
        elif group == 2:
            _check_poison_inputs(sim, group_root, t0)
        else:
            _check_temporal_exports(sim, group_root, t0)
