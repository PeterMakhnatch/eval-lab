from __future__ import annotations

import base64
import hashlib
import html
import json
import re
import shutil
from pathlib import Path
from random import Random
from typing import Any

from evallab.evidence._seat_rl_html import render_preview
from evallab.evidence.seat_rl_export import export_trials
from evallab.sim._multiagent_cooperbridge import _write_cooper_trial
from evallab.sim.engine import Simulation
from worldwatch.sim_fixture import iso_at, write_bespoke_trial, write_olam_trial


def _write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, sort_keys=True), encoding="utf-8")


def _step(
    step_id: int,
    epoch: float,
    *,
    source: str = "agent",
    copied: bool = False,
    marker: str = "ok",
    command: str | None = None,
    phase: str | None = None,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "step_id": step_id,
        "source": source,
        "timestamp": iso_at(epoch),
        "llm_call_count": 1,
        "tool_calls": [{
            "tool_call_id": f"c{step_id}",
            "function_name": "bash",
            "arguments": {"keystrokes": command or f"echo {marker}\n"},
        }],
        "observation": {"results": [{"source_call_id": f"c{step_id}", "content": marker}]},
    }
    if copied:
        row["is_copied_context"] = True
    if phase is not None:
        row["phase"] = phase
    return row


def _event(epoch: float, seat: str | None, kind: str, method: str, box: int = 0) -> dict[str, Any]:
    request: dict[str, Any] | None = {"box": box} if kind == "open" else None
    response: dict[str, Any] = {"closed": True} if kind == "admin.close" else {"box": box, "flag": True}
    if kind == "msg":
        request = {"text": "opened box 5"}
        response = {"id": 1}
    if kind == "msgs":
        response = {"messages": [{"id": 1, "from": "p1", "text": "opened box 5"}]}
    return {
        "t": epoch, "seat": seat, "kind": kind, "method": method,
        "status": 200, "ok": True, "request": request, "response": response,
    }


def _make_olam(root: Path, t0: float, canary: Path) -> Path:
    trial = root / "olam_valid"
    events = [
        _event(t0 + 1.0, "p1", "open", "POST", 5),
        _event(t0 + 2.0, "p1", "msg", "POST"),
        _event(t0 + 4.0, "p2", "msgs", "GET"),
        _event(t0 + 4.2, "p2", "open", "POST", 5),
        _event(t0 + 15.0, None, "admin.close", "POST"),
    ]
    write_olam_trial(
        trial, trial_name="olam_valid", seats=("p1", "p2"), events=events,
        reward=0.9, t0=t0, duration_s=20.0,
    )
    p1_steps = [
        _step(0, t0 + 0.1, source="system", marker="system_context"),
        _step(1, t0 + 0.2, source="user", marker="user_context"),
        _step(2, t0 + 0.5, copied=True, marker="copied_context"),
        _step(
            3,
            t0 + 3.0,
            marker="opened box 5",
            command=(
                'curl -X POST "$WORLD/open" -d \'{"box": 5}\' && '
                'curl -X POST "$WORLD/msg" -d \'opened box 5\''
            ),
        ),
        _step(90, t0 + 40.0, marker="POST_PLAY_ONLY_90", phase="post_play"),
        _step(91, t0 + 41.0, marker="VERIFICATION_ONLY_91", phase="verification"),
    ]
    _write_json(trial / "seats/p1/agent/trajectory.json", {
        "schema_version": "ATIF-v1.6", "agent": {"name": "terminus-2", "model_name": "sim/gpt-test"},
        "steps": p1_steps,
    })
    _write_json(trial / "seats/p2/agent/trajectory.json", {
        "schema_version": "ATIF-v1.6", "agent": {"name": "terminus-2", "model_name": "sim/gpt-test"},
        "steps": [_step(
            1,
            t0 + 6.0,
            marker='{"messages":[{"id":1,"from":"p1","text":"opened box 5"}],"box":5}',
            command=(
                'curl -s "$WORLD/msgs" && '
                'curl -X POST "$WORLD/open" -d \'{"box": 5}\''
            ),
        )],
    })
    trial_events = [
        {"event": "agent-end", "timestamp": iso_at(t0 + 15.0)},
        {"event": "verification-start", "timestamp": iso_at(t0 + 30.0)},
    ]
    (trial / "trial-events.jsonl").write_text(
        "".join(json.dumps(row, sort_keys=True) + "\n" for row in trial_events), encoding="utf-8"
    )
    (trial / "artifacts").mkdir(exist_ok=True)
    (trial / "artifacts/canary.json").symlink_to(canary)
    return trial


def _make_bespoke(root: Path, t0: float) -> Path:
    trial = root / "bespoke_valid"
    write_bespoke_trial(
        trial, trial_name="bespoke_valid", slots=("agent-0", "agent-1"),
        facings=("amber-hawk", "brisk-otter"), reward=0.8, t0=t0 + 100.0,
    )
    return trial


def _make_fixtures(root: Path, rng: Random, t0: float, canary: Path) -> dict[str, Path]:
    valid = root / "valid"
    trials = {
        "olam": _make_olam(valid, t0, canary),
        "bespoke": _make_bespoke(valid, t0),
        "cooper": _write_cooper_trial(valid, "talk", rng, t0 + 200.0),
    }
    cooper_result_path = trials["cooper"] / "result.json"
    cooper_result = json.loads(cooper_result_path.read_text(encoding="utf-8"))
    supporting = next(row for row in cooper_result["seat_results"] if row["seat"] == "agent3")
    supporting["under_test"] = False
    _write_json(cooper_result_path, cooper_result)
    low = root / "low/olam_low"
    shutil.copytree(trials["olam"], low, symlinks=True)
    result_path = low / "result.json"
    result = json.loads(result_path.read_text(encoding="utf-8"))
    result["trial_name"] = "olam_low"
    if "id" in result:
        result["id"] = "olam_low"
    result["config"]["trial_name"] = "olam_low"
    result["verifier_result"]["rewards"]["reward"] = 0.1
    _write_json(result_path, result)
    config_path = low / "config.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["trial_name"] = "olam_low"
    _write_json(config_path, config)
    trials["low"] = low
    stalled = root / "invalid/stalled"
    write_olam_trial(
        stalled, trial_name="stalled", seats=("p1", "p2"), reward=1.0,
        t0=t0 + 300.0, duration_s=450.0, stalled_seat="p1",
    )
    trials["stalled"] = stalled
    unmeasured = root / "invalid/unmeasured"
    shutil.copytree(trials["bespoke"], unmeasured)
    result_path = unmeasured / "result.json"
    result = json.loads(result_path.read_text(encoding="utf-8"))
    result["trial_name"] = "unmeasured"
    result["verifier_result"] = None
    _write_json(result_path, result)
    trials["unmeasured"] = unmeasured
    return trials


def _rows(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _trajectories(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not rows:
        return []
    if rows[0]["schema_version"] == "evallab.seat-rl-chat/v1":
        return rows
    assert all(row["schema_version"] == "evallab.seat-rl-episode/v1" for row in rows)
    return [trajectory for row in rows for trajectory in row["trajectories"]]


def _check_masks(sim: Simulation, rows: list[dict[str, Any]]) -> None:
    trajectories = _trajectories(rows)
    sim.require(bool(trajectories), "seat_rl_nonempty_trajectories")
    copied_seen = False
    trainable_seen = False
    roles: set[str] = set()
    blind_flags: set[str] = set()
    for row in trajectories:
        messages = row["messages"]
        sim.require(row["loss_mask"] == [m["loss_mask"] for m in messages], "seat_rl_mask_mirror")
        for message in messages:
            mask = message["loss_mask"]
            role = message["role"]
            sim.require(mask in (0, 1), "seat_rl_binary_mask")
            roles.add(role)
            trainable_seen |= mask == 1
            if role != "assistant":
                sim.require(mask == 0 and message["trainable"] is False, "seat_rl_nonassistant_zero")
            if "copied_context" in message["causal_flags"]:
                copied_seen |= role == "assistant"
                sim.require(mask == 0 and message["trainable"] is False, "seat_rl_copied_zero")
            blind_flags.update(flag for flag in message["causal_flags"] if flag in ("batch_blind_act", "dup_unseen"))
    sim.require(copied_seen and trainable_seen, "seat_rl_copied_and_trainable_covered")
    sim.require(
        {"system", "user", "tool", "peer_message"} <= roles,
        "seat_rl_context_roles_covered",
    )
    sim.require(blind_flags == {"batch_blind_act", "dup_unseen"}, "seat_rl_blind_fixture_flags")


def _check_blind_drop(sim: Simulation, before: list[dict[str, Any]], after: list[dict[str, Any]]) -> None:
    before_map = {(r["episode_id"], r["seat_id"]): r for r in _trajectories(before)}
    after_map = {(r["episode_id"], r["seat_id"]): r for r in _trajectories(after)}
    sim.require(before_map.keys() <= after_map.keys(), "seat_rl_blind_drop_retains_trajectories")
    flagged = 0
    for key, old in before_map.items():
        new = after_map[key]
        sim.require(len(old["messages"]) == len(new["messages"]), "seat_rl_blind_drop_retains_messages")
        for old_message, new_message in zip(old["messages"], new["messages"], strict=True):
            flags = set(old_message["causal_flags"])
            if flags & {"batch_blind_act", "dup_unseen"}:
                flagged += 1
                sim.require(new_message["loss_mask"] == 0, "seat_rl_blind_drop_zero")
                sim.require(new_message["content"] == old_message["content"], "seat_rl_blind_drop_content")
    sim.require(flagged >= 2, "seat_rl_both_blind_kinds_dropped")


def _check_admission(sim: Simulation, rows: list[dict[str, Any]], *, allow_low: bool) -> None:
    trajectories = _trajectories(rows)
    keys = {(row["ecosystem"], row["team_reward"]) for row in trajectories}
    sim.require(("olam_seats", 0.9) in keys, "seat_rl_valid_olam_admitted")
    sim.require(("bespoke_team", 0.8) in keys, "seat_rl_valid_bespoke_admitted")
    sim.require(("cooperbench", 1.0) in keys, "seat_rl_valid_cooper_admitted")
    sim.require((("olam_seats", 0.1) in keys) == allow_low, "seat_rl_reward_threshold")
    sim.require(("olam_seats", 1.0) not in keys, "seat_rl_stalled_always_dropped")
    sim.require(
        all(row["team_reward"] == 0.8 for row in trajectories if row["ecosystem"] == "bespoke_team"),
        "seat_rl_unmeasured_always_dropped",
    )
    sim.require(len({row["episode_id"] for row in trajectories}) == (4 if allow_low else 3), "seat_rl_admission_count")


def _check_funnel(sim: Simulation, manifest: dict[str, Any], *, allow_low: bool) -> None:
    funnel = manifest["admission_drop_funnel"]
    sim.require(funnel["total_trials"] == 6, "seat_rl_all_fixtures_discovered")
    sim.require(funnel["validity_passed"] == 4, "seat_rl_validity_gate_counts")
    sim.require(funnel["admitted"] == (4 if allow_low else 3), "seat_rl_funnel_admitted")
    sim.require(funnel["dropped"] == (2 if allow_low else 3), "seat_rl_funnel_dropped")
    reasons = manifest["rejection_reasons"]
    sim.require(any("stalled" in reason for reason in reasons), "seat_rl_stalled_reason_recorded")
    sim.require(any("invalid-reward" in reason for reason in reasons), "seat_rl_unmeasured_reason_recorded")
    sim.require(("below_min_reward" in reasons) != allow_low, "seat_rl_threshold_reason_recorded")


def _check_supporting(sim: Simulation, default: list[dict[str, Any]], included: list[dict[str, Any]]) -> None:
    default_cooper = [r for r in _trajectories(default) if r["ecosystem"] == "cooperbench"]
    included_cooper = [r for r in _trajectories(included) if r["ecosystem"] == "cooperbench"]
    sim.require({r["seat_id"] for r in default_cooper} == {"agent1", "agent2"}, "seat_rl_default_under_test")
    sim.require({r["seat_id"] for r in included_cooper} == {"agent1", "agent2", "agent3"}, "seat_rl_supporting_included")
    agent3 = next(r for r in included_cooper if r["seat_id"] == "agent3")
    sim.require(agent3["under_test"] is False, "seat_rl_supporting_status_preserved")
    sim.require(any(m["loss_mask"] == 1 for m in agent3["messages"]), "seat_rl_supporting_trainable")


def _check_episode_support(sim: Simulation, default: list[dict[str, Any]], included: list[dict[str, Any]]) -> None:
    cooper = next(row for row in default if row["ecosystem"] == "cooperbench")
    sim.require("agent3" in cooper["frozen_seats"], "seat_rl_episode_supporting_frozen")
    frozen = next(r for r in cooper["trajectories"] if r["seat_id"] == "agent3")
    sim.require(all(m["loss_mask"] == 0 for m in frozen["messages"]), "seat_rl_frozen_all_zero")
    cooper_included = next(row for row in included if row["ecosystem"] == "cooperbench")
    sim.require("agent3" in cooper_included["trainable_seats"], "seat_rl_episode_supporting_trainable")
    sim.require("agent3" not in cooper_included["frozen_seats"], "seat_rl_episode_frozen_removed")


def _check_html(sim: Simulation, document: str, canary_secret: str) -> None:
    sim.require(document.startswith("<!DOCTYPE html>") and document.rstrip().endswith("</html>"), "seat_rl_html_document")
    meta = re.search(r'<meta http-equiv="Content-Security-Policy" content="([^"]+)"', document)
    sim.require(meta is not None, "seat_rl_html_csp_present")
    csp = html.unescape(meta.group(1)) if meta else ""
    script_tags = re.findall(r"<script([^>]*)>(.*?)</script>", document, flags=re.DOTALL)
    scripts = [
        body for attrs, body in script_tags
        if not re.search(r'type=["\']application/json["\']', attrs)
    ]
    sim.require(len(scripts) == 1, "seat_rl_html_one_inline_script")
    digest = hashlib.sha256(scripts[0].encode("utf-8")).digest() if scripts else b""
    expected = {digest.hex(), base64.b64encode(digest).decode("ascii")}
    declared = set(re.findall(r"script-src[^;]*'sha256-([A-Za-z0-9+/=]+)'", csp))
    sim.require(len(declared) == 1 and declared <= expected, "seat_rl_html_exact_script_sha256")
    sim.require(canary_secret not in document, "seat_rl_html_canary_absent")


def _export(root: Path, out: Path, **options: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    manifest = export_trials(root, out, **options)
    return manifest, _rows(out / "trajectories.jsonl")


def check_seat_rl_export_invariants(
    sim: Simulation, root: Path, rng: Random, t0: float, canary: Path, canary_secret: str
) -> None:
    sim.begin("seat_rl_export")
    trials = _make_fixtures(root / "fixtures", rng, t0, canary)
    assert set(trials) == {"olam", "bespoke", "cooper", "low", "stalled", "unmeasured"}
    fixture_root = root / "fixtures"
    preview_path = root / "preview.html"
    chat, chat_rows = _export(
        fixture_root, root / "chat", min_reward=0.5, html_path=preview_path
    )
    _check_masks(sim, chat_rows)
    _check_admission(sim, chat_rows, allow_low=False)
    _check_funnel(sim, chat, allow_low=False)
    repeat, repeat_rows = _export(fixture_root, root / "chat_repeat", min_reward=0.5)
    first_bytes = (root / "chat/trajectories.jsonl").read_bytes()
    second_bytes = (root / "chat_repeat/trajectories.jsonl").read_bytes()
    sim.require(first_bytes == second_bytes, "seat_rl_two_pass_jsonl_identical")
    sim.require(
        (root / "chat/manifest.json").read_bytes() == (root / "chat_repeat/manifest.json").read_bytes(),
        "seat_rl_two_pass_manifest_identical",
    )
    sim.require(chat == repeat and chat_rows == repeat_rows, "seat_rl_two_pass_api_identical")
    sim.require(chat["trajectories_sha256"] == hashlib.sha256(first_bytes).hexdigest(), "seat_rl_manifest_sha256")
    allowed, allowed_rows = _export(
        fixture_root, root / "allowed", min_reward=0.5, allow_failed_reward=True,
        drop_blind_acts=True, include_supporting_seats=True,
    )
    _check_admission(sim, allowed_rows, allow_low=True)
    _check_funnel(sim, allowed, allow_low=True)
    _check_blind_drop(sim, chat_rows, allowed_rows)
    _check_supporting(sim, chat_rows, allowed_rows)
    episode, episode_rows = _export(
        fixture_root, root / "episode", output_format="episode-grouped",
        min_reward=0.5, drop_blind_acts=True,
    )
    _check_admission(sim, episode_rows, allow_low=False)
    episode_support, episode_support_rows = _export(
        fixture_root, root / "episode_support", output_format="episode-grouped",
        min_reward=0.5, include_supporting_seats=True,
    )
    _check_episode_support(sim, episode_rows, episode_support_rows)
    direct_html = render_preview(chat, chat_rows)
    sim.require(direct_html == preview_path.read_text(encoding="utf-8"), "seat_rl_html_api_matches_export")
    output_dirs = ("chat", "chat_repeat", "allowed", "episode", "episode_support")
    for name in output_dirs:
        for filename in ("trajectories.jsonl", "manifest.json"):
            payload = (root / name / filename).read_bytes()
            sim.require(canary_secret.encode() not in payload, "seat_rl_canary_absent_all_outputs")
    sim.require(canary_secret.encode() not in direct_html.encode(), "seat_rl_html_canary_absent")
    sim.require(b"POST_PLAY_ONLY_90" not in first_bytes and b"VERIFICATION_ONLY_91" not in first_bytes, "seat_rl_post_play_not_emitted")
    sim.require(all(m["step_id"] not in (90, 91) for r in _trajectories(chat_rows) for m in r["messages"]), "seat_rl_post_play_steps_absent")
    _check_html(sim, direct_html, canary_secret)
    sim.require(episode["format"] == "episode-grouped" and episode_support["format"] == "episode-grouped", "seat_rl_episode_formats")
    sim.require(allowed["format"] == "chat-masked" and chat["format"] == "chat-masked", "seat_rl_chat_formats")
