from __future__ import annotations

import hashlib
import json
from pathlib import Path
from random import Random
from typing import Any

from evallab.evidence._multiagent_io import MemberRecord, MemberUsage
from evallab.evidence.multiagent_adapter import NormalizedMultiAgentTrial, read_multiagent_trial
from evallab.evidence.seat_failure_modes import detect_failure_episodes
from evallab.evidence.seat_forensics import analyze_normalized_trial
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
from seatcore.chain import compute_entry_hash
from worldwatch.sim_fixture import encode_jsonl, seal_chain, write_olam_trial


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, sort_keys=True), encoding="utf-8")


def _canonical_bytes(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode("utf-8")


def _make_trial(root: Path, name: str, t0: float) -> Path:
    trial = root / name
    write_olam_trial(
        trial, trial_name=name, seats=("p1", "p2"), reward=0.75, t0=t0, duration_s=20.0
    )
    result_path = trial / "result.json"
    result = json.loads(result_path.read_bytes())
    result["id"] = name
    _write_json(result_path, result)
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
    test_sh = task / "tests/test.sh"
    test_sh.write_text("printf '{\"reward\": 1}\\n' > reward.json\n", encoding="utf-8")
    test_sh.chmod(0o755)


def _check_linked_inputs(
    sim: Simulation, trial: Path, outside: Path, secret: str, *, broken: bool, link_atif: bool
) -> None:
    agent = trial / "seats/p1/agent"
    oracle = agent / "oracle.txt"
    oracle.write_text(secret, encoding="utf-8")
    reward = trial / "verifier/reward.json"
    _write_json(reward, {"reward": 0.75, secret: 1.0})
    lifecycle = trial / "trial-events.jsonl"
    lifecycle.write_bytes(encode_jsonl([{"event": secret}]))
    paths = [oracle, reward, lifecycle]
    if link_atif:
        trajectory = agent / "trajectory.json"
        doc = json.loads(trajectory.read_bytes())
        doc["steps"][0]["message"] = secret
        _write_json(trajectory, doc)
        paths.append(trajectory)
    control = read_multiagent_trial(trial)
    sim.require(control.members[0].oracle_log_present and control.reward_file_mismatch,
                "adv_regular_log_and_reward_read")
    sim.require([ev.raw_kind for ev in load_world_events(trial).lifecycle_events] == [secret],
                "adv_regular_lifecycle_read")
    if link_atif:
        sim.require(control.member_steps["p1"][0].message == secret, "adv_regular_atif_read")
    outside.mkdir()
    assert not outside.resolve().is_relative_to(trial.resolve())
    for path in paths:
        target = outside / path.name
        if broken:
            path.unlink()
        else:
            path.rename(target)
        path.symlink_to(target.resolve())
        assert path.is_symlink() and path.exists() != broken
    adapted = read_multiagent_trial(trial)
    members = {member.member_id: member for member in adapted.members}
    sim.require(not members["p1"].oracle_log_present, "adv_linked_agent_log_absent")
    sim.require(adapted.rewards == {"reward": 0.75} and not adapted.reward_file_mismatch,
                "adv_linked_reward_not_used")
    sim.require(members["p2"].trajectory_status == "present" and bool(adapted.member_steps["p2"]),
                "adv_unaffected_peer_trajectory")
    sim.require(members["p1"].trajectory_status == ("missing" if link_atif else "present")
                and bool(adapted.member_steps["p1"]) != link_atif, "adv_linked_trajectory_status")
    world = load_world_events(trial)
    sim.require(not world.trial_events_present and not world.lifecycle_events and bool(world.events),
                "adv_linked_lifecycle_ignored")
    for report in (adapted, world):
        sim.require(secret.encode() not in _canonical_bytes(report.model_dump(mode="json")),
                    "adv_normalized_no_canary")


def _check_escape_containment(
    sim: Simulation, root: Path, t0: float, canary: Path, canary_secret: str
) -> None:
    sim.begin("multiagent_adv_escape_containment")
    trials = root / "trials"
    expected = {}
    for mode in ("escape", "broken"):
        for link_atif in (False, True):
            name = f"{mode}_{'trajectory' if link_atif else 'logs'}"
            trial = _make_trial(trials, name, t0)
            _check_linked_inputs(sim, trial, root / name, canary_secret,
                                 broken=mode == "broken", link_atif=link_atif)
            expected[name] = ["missing_trajectory"] if link_atif else []
    task = root / "task"
    _make_escape_task(task, canary)
    assert not canary.resolve().is_relative_to(task.resolve())
    lint = lint_task_dir(task)
    bridge = analyze_unified_bridge(trials, include_regrade=False)
    manifest = export_trials(trials, root / "rl", html_path=root / "rl.html")
    sim.require(any(f.code == "unsafe_path_escape" and f.path == "instructions/p1.md"
                    for f in lint.findings), "adv_lint_escape")
    sim.require(not lint.passed and bridge.n_trials == len(expected), "adv_escape_reports")
    records = manifest["trials"]
    sim.require(isinstance(records, list) and {
        r["trial"]: (r["admitted"], r["reasons"]) for r in records
    } == {name: (not reasons, reasons) for name, reasons in expected.items()}, "adv_escape_admission")
    rows = [json.loads(line) for line in (root / "rl/trajectories.jsonl").read_bytes().splitlines()]
    sim.require(len(rows) == 4 and {(r["episode_id"], r["seat_id"]) for r in rows} == {
        (name, seat) for name, reasons in expected.items() if not reasons for seat in ("p1", "p2")
    }, "adv_escape_exported_seats")
    outputs = {
        "lint.json": format_task_lint_json(lint), "lint.txt": render_task_lint_text(lint),
        "bridge.json": format_bridge_json(bridge), "bridge.md": render_bridge_text(bridge),
    }
    for name, text in outputs.items():
        (root / name).write_text(text, encoding="utf-8")
    write_bridge_html(bridge, root / "bridge.html")
    marker = canary_secret.encode()
    for value in (lint.model_dump(mode="json"), bridge.model_dump(mode="json"), manifest):
        sim.require(marker not in _canonical_bytes(value), "adv_returned_no_canary")
    for name in (*outputs, "bridge.html", "rl.html", "rl/trajectories.jsonl", "rl/manifest.json"):
        sim.require(marker not in (root / name).read_bytes(), f"adv_output_no_canary:{name}")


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


def _check_bespoke_boundaries(sim: Simulation, trial: Path) -> None:
    cases = {
        "true": (True, None), "false": (False, None), "nan": (float("nan"), None),
        "pos_inf": (float("inf"), None), "neg_inf": (float("-inf"), None),
        "negative": (-1, None), "zero": (0, 0), "three": (3, 3),
    }
    usage_fields = ("n_input_tokens", "n_cache_tokens", "n_output_tokens", "cost_usd")
    duration_fields = ("mark_s", "elapsed_s", "verifier_s")
    alias = "a" * 128
    names = {"zero": alias, "negative": alias + "x", "true": "shared", "false": "shared",
             "three": "zero", "nan": False, "pos_inf": [], "neg_inf": "bad\nname", "bad/slot": "orphan"}
    marks: list[Any] = [
        {"mark": key, **dict.fromkeys(duration_fields, raw)} for key, (raw, _) in cases.items()
    ]
    marks.extend([None] * (499 - len(marks)))
    marks.extend(({"mark": "at_limit"}, {"mark": "over_limit"}))
    meta = {"agents": {key: dict.fromkeys(usage_fields, raw) for key, (raw, _) in cases.items()},
            "agent_names": names, "marks": marks}
    _write_json(trial / "result.json", {"agent_result": {"metadata": meta}})
    posts = [{"event": "send", "agent": alias, "to": ["shared", "orphan"]},
             {"event": "send", "agent": "shared", "to": alias}]
    (trial / "board-events.jsonl").write_bytes(encode_jsonl(posts))
    adapted = read_multiagent_trial(trial)
    members = {member.member_id: member for member in adapted.members}
    sim.require(set(members) == set(cases) and adapted.member_aliases == {alias: "zero"},
                "adv_alias_roster_and_bounds")
    sim.require({"alias_collision:shared", "alias_collision:zero"} <= set(adapted.anomalies),
                "adv_ambiguous_alias_reported")
    sim.require([mark.mark for mark in adapted.grade_marks] == [*cases, "at_limit"],
                "adv_mark_list_boundary")
    for mark, (key, (_, expected)) in zip(adapted.grade_marks[:-1], cases.items(), strict=True):
        usage = members[key].usage
        sim.require((usage.n_input_tokens, usage.n_cache_tokens, usage.n_output_tokens, usage.cost_usd)
                    == (expected,) * 4, f"adv_usage_boundary:{key}")
        sim.require(usage.cost_status == ("missing" if expected is None else "recorded"),
                    f"adv_cost_boundary:{key}")
        sim.require((mark.mark_s, mark.elapsed_s, mark.verifier_s) == (expected,) * 3,
                    f"adv_duration_boundary:{key}")
    sim.require(adapted.known_cost_usd == 3 and adapted.total_cost_usd is None
                and not adapted.cost_complete, "adv_partial_billing_not_zero")
    world = load_world_events(trial, roster=list(members), member_aliases=adapted.member_aliases)
    sim.require([(e.actor, e.recipients) for e in world.events] == [
        ("zero", ["shared", "orphan"]), ("shared", ["zero"])
    ], "adv_alias_message_attribution")


def _check_poison_inputs(sim: Simulation, root: Path, t0: float) -> None:
    sim.begin("multiagent_adv_poison_inputs")
    _check_bespoke_boundaries(sim, root / "bespoke_boundaries")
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


def _check_clock_and_claim(sim: Simulation, trial: Path) -> None:
    path = trial / "verifier/events.jsonl"
    first, second, close = [json.loads(line) for line in path.read_bytes().splitlines()]
    late = {**first, "t": first["t"]}
    first["t"] = close["t"] + 10.0
    adapted = read_multiagent_trial(trial)
    for claim in ("p2", "p1"):
        second["request"]["seat"] = claim
        path.write_bytes(encode_jsonl(seal_chain([first, second, close, late])))
        world = load_world_events(trial, roster=["p1", "p2"])
        sim.require(not world.parse_errors and len(world.events) == 4
                    and all(ev.detail.get("hash_chain_valid") is True for ev in world.events),
                    "adv_signed_clock_skew")
        sim.require(world.end_of_play_seq == 3 and [(ev.seq, ev.phase) for ev in world.events] == [
            (1, "play"), (2, "play"), (3, "lifecycle"), (4, "post_play")
        ], "adv_sequence_not_wall_clock")
        ev = world.events[1]
        sim.require((ev.actor, ev.claimed_actor, ev.authenticated) == ("p2", claim, True),
                    "adv_seat_claim_not_identity")
        report = analyze_normalized_trial(adapted, world)
        episodes = [(ep.event_seq, ep.actor, ep.peer_actor) for ep in report.failure_episodes
                    if ep.kind == "unauthenticated_author_spoof"]
        sim.require(episodes == ([(2, "p2", "p1")] if claim == "p1" else []), "adv_spoof_attribution")
        sim.require({k: m.n_actions for k, m in report.members.items()} == {"p1": 1, "p2": 1},
                    "adv_spoof_and_late_action_not_credited")


def _relink(row: dict[str, Any], previous: str) -> dict[str, Any]:
    changed = {**row, "prev_hash": previous}
    return {**changed, "entry_hash": compute_entry_hash(changed)}


def _check_damaged_chains(sim: Simulation, trials: Path, t0: float) -> set[str]:
    valid = _make_trial(trials, "valid", t0)
    relative = "verifier/events.jsonl"
    first, mid, last = [json.loads(line) for line in (valid / relative).read_bytes().splitlines()]
    bad_link = _relink(mid, first["prev_hash"])
    bad_entry = {**mid, "entry_hash": first["entry_hash"]}
    cases = (
        ("broken_prev", [first, bad_link, _relink(last, bad_link["entry_hash"])], b"", (), 1),
        ("broken_entry", [first, bad_entry, _relink(last, bad_entry["entry_hash"])], b"", (), 1),
        ("duplicate", [first, mid, mid, last], b"", ("invalid_seq",), 2),
        ("reordered", [first, last, mid], b"", ("invalid_seq",), 1),
        ("malformed", [first, mid, last], b"[]\n{bad\n", ("invalid_lines=2",), 0),
    )
    for name, rows, noise, errors, prefix in cases:
        trial = _make_trial(trials, name, t0)
        (trial / relative).write_bytes(encode_jsonl(rows[:1]) + noise + encode_jsonl(rows[1:]))
        world = load_world_events(trial, roster=["p1", "p2"])
        sim.require(set(world.parse_errors) == {
            f"{relative}:{code}" for code in ("broken_hash_chain", *errors)
        }, f"adv_chain_diagnosis:{name}")
        sim.require([ev.seq for ev in world.events] == [row["seq"] for row in rows],
                    f"adv_chain_evidence_order:{name}")
        sim.require(all(ev.detail.get("hash_chain_valid") is (i < prefix)
                        for i, ev in enumerate(world.events)), f"adv_chain_trust_prefix:{name}")
    return {name for name, *_ in cases}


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
    _check_clock_and_claim(sim, _make_trial(root, "skew", t0))
    corrupt = _check_damaged_chains(sim, trials, t0)
    bridge1 = analyze_unified_bridge(trials, include_regrade=False)
    bridge2 = analyze_unified_bridge(trials, include_regrade=False)
    json1, json2 = format_bridge_json(bridge1), format_bridge_json(bridge2)
    hash1 = hashlib.sha256(_canonical_bytes(bridge1.model_dump(mode="json"))).hexdigest()
    hash2 = hashlib.sha256(_canonical_bytes(json.loads(json2))).hexdigest()
    sim.require(json1 == json2 and hash1 == hash2, "adv_bridge_two_pass_canonical_hash")
    sim.require({r.trial_name: r.ww_chain_ok for r in bridge1.trials}
                == {"valid": True, **dict.fromkeys(corrupt, False)}, "adv_bridge_chain_verdicts")
    sim.require(bridge1.n_trials == bridge2.n_trials == 1 + len(corrupt), "adv_bridge_summary_coverage")
    manifest1, rows1, rl_hash1 = _rl_export_digest(trials, root / "rl_first")
    manifest2, rows2, rl_hash2 = _rl_export_digest(trials, root / "rl_second")
    sim.require(bool(rows1) and rows1 == rows2 and rl_hash1 == rl_hash2, "adv_rl_two_pass_canonical_hash")
    sim.require(manifest1 == manifest2, "adv_rl_manifest_deterministic")
    records = manifest1["trials"]
    admitted = [record for record in records if record["admitted"] is True]
    rejected = [record for record in records if record["admitted"] is False]
    sim.require([r["trial"] for r in admitted] == ["valid"]
                and [r["episode_id"] for r in rows1] == ["valid"], "adv_valid_rl_accepted")
    sim.require(len(records) == 1 + len(corrupt) and {r["trial"] for r in rejected} == corrupt,
                "adv_poison_rl_rejected")
    sim.require(all(r["reasons"] == ["unmeasured:corrupt-world-log"] for r in rejected),
                "adv_poison_rl_reason")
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
