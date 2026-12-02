from __future__ import annotations

import base64
import hashlib
import html
import json
import math
import re
import shutil
import stat
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from random import Random
from typing import Any, cast

from evallab.evidence.multiagent_adapter import detect_trial_format, read_multiagent_trial
from evallab.evidence.seat_rl_export import export_trials
from evallab.evidence.world_events import load_world_events
from evallab.sim.engine import Simulation

_TARGETS = ("verifiers", "prime-rl", "skyrl", "drmas-verl", "c3")
_MEMBERS = ("lead", "worker")
_PLAN = "Lead prepared the implementation plan"
_DONE = "Worker finished the implementation"
_REVISION = "Revision published after the worker read the plan"
_FUTURE = "Notice published after the empty query"
_UNREAD = "Notice never requested by the lead"
_TURNS = {
    "lead": ((2.0, "posts", "m-lead", _PLAN), (7.0, "messages", "m-worker", _DONE),
             (7.5, "messages", "m-unknown", ""), (8.0, "posts", "m-lead", _REVISION),
             (8.5, "posts", "m-future", _FUTURE)),
    "worker": ((4.0, "messages", "m-lead", _PLAN), (5.0, "posts", "m-worker", _DONE),
               (6.0, "messages", "m-future", ""), (8.6, "posts", "m-unread", _UNREAD)),
}
_BAD_REWARDS = {"bool_reward": True, "sentinel_reward": -1.0, "string_reward": "0.75"}
_BAD_TAILS = {"truncated_log": b'{"seat":', "nul_log": b"\x00\n", "non_utf8_log": b"\xff\n"}
_LINK_PATHS = {"service": "system/board/posts.jsonl", "member": "agent/worker/trajectory.json",
               "result": "result.json"}
_REJECTIONS = (
    "missing_member", "corrupt_json", "missing_reward", "nonfinite_reward", "traversal",
    *_BAD_REWARDS, *_BAD_TAILS,
    *(f"{kind}_{field}" for kind in ("external", "broken") for field in _LINK_PATHS),
)


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False) + "\n"
    path.write_text(payload, encoding="utf-8")


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).isoformat().replace("+00:00", "Z")


def _context_step(step_id: int, epoch: float, source: str, text: str) -> dict[str, Any]:
    assert source in ("system", "user")
    return {"step_id": step_id, "source": source, "timestamp": _iso(epoch), "message": text}


def _action_step(
    step_id: int,
    epoch: float,
    member: str,
    action: str,
    msg_id: str,
    text: str,
    observation: dict[str, Any],
    canary_secret: str,
) -> dict[str, Any]:
    call_id = f"{member}-{action}-{step_id}"
    arguments = {"path": action, "id": msg_id}
    if action == "posts":
        arguments["text"] = text
    result = dict(observation)
    result.update({"source_call_id": call_id, "extra": {"exit_code": 0}})
    return {
        "step_id": step_id,
        "source": "agent",
        "timestamp": _iso(epoch),
        "message": f"{action} {msg_id}",
        "reasoning_content": f"Coordinate {msg_id}; secret={canary_secret}",
        "tool_calls": [{
            "tool_call_id": call_id,
            "function_name": f"board.{action}",
            "arguments": arguments,
        }],
        "observation": {"results": [result]},
        "metrics": {"prompt_tokens": 60, "cached_tokens": 10, "completion_tokens": 15, "cost_usd": 0.005},
        "extra": {"seat": member, "message_id": msg_id},
    }


def _member_document(member: str, t0: float, canary_secret: str) -> dict[str, Any]:
    steps = [
        _context_step(0, t0, "system", f"internal-{member}-workspace; secret={canary_secret}"),
        _context_step(1, t0 + 0.5, "user", "Coordinate the implementation and report completion"),
    ]
    for step_id, (offset, action, msg_id, text) in enumerate(_TURNS[member], 2):
        response = {"id": msg_id, "text": text} if action == "posts" else {
            "messages": [{"id": msg_id, "text": text}] if text else [], "note": f"secret={canary_secret}",
        }
        steps.append(_action_step(step_id, t0 + offset, member, action, msg_id, text,
                                  {"content": response}, canary_secret))
    return {
        "schema_version": "ATIF-v1.6",
        "session_id": f"rfc4299-{member}",
        "agent": {"name": "terminus-2", "version": "2.0", "model_name": "sim/gpt-test"},
        "steps": steps,
        "final_metrics": {
            "total_prompt_tokens": 60 * len(_TURNS[member]),
            "total_cached_tokens": 10 * len(_TURNS[member]),
            "total_completion_tokens": 15 * len(_TURNS[member]),
            "total_cost_usd": 0.005 * len(_TURNS[member]),
        },
        "extra": {"seat": member, "topology": "swarm"},
    }


def _event_rows(t0: float, rng: Random) -> dict[str, list[dict[str, Any]]]:
    logs: dict[str, list[dict[str, Any]]] = {"posts.jsonl": [], "messages.jsonl": []}
    for member, turns in _TURNS.items():
        for offset, action, msg_id, text in turns:
            row: dict[str, Any] = {"t": _iso(t0 + offset + 0.1), "seat": member, "target": msg_id,
                                   "id": msg_id, "text": text, "method": "POST" if action == "posts" else "GET",
                                   "status": 200}
            if action == "messages":
                row.update(fetched_msg_ids=["m-unread", "m-forged"],
                           response={"messages": [{"id": msg_id, "text": text}] if text else []})
            logs[f"{action}.jsonl"].append(row)
    for rows in logs.values():
        rng.shuffle(rows)
        if all(a["t"] <= b["t"] for a, b in zip(rows, rows[1:], strict=False)):
            rows.reverse()
    return logs


def _root_document(t0: float) -> dict[str, Any]:
    references = [{"trajectory_path": f"{member}/trajectory.json"} for member in _MEMBERS]
    return {
        "schema_version": "ATIF-v1.6",
        "session_id": "rfc4299-root",
        "agent": {"name": "swarm", "version": "1.0", "model_name": "sim/gpt-test"},
        "steps": [{"step_id": 1, "source": "agent", "timestamp": _iso(t0 + 1),
                   "observation": {"results": [{"subagent_trajectory_ref": references}]}}],
        "final_metrics": {"total_cost_usd": 0.02},
    }


def _result_document(t0: float) -> dict[str, Any]:
    agents = {
        member: {"trajectory_path": f"agent/{member}/trajectory.json", "role": role}
        for member, role in zip(_MEMBERS, ("coordinator", "implementer"), strict=True)
    }
    return {
        "trial_name": "rfc4299-swarm",
        "id": "rfc4299-swarm-episode",
        "task_name": "agent-system/cooperative-fix",
        "task_checksum": "4299-fixture-checksum",
        "config": {"seed": 4299, "task": {"path": "agent-system/cooperative-fix"}},
        "agent_info": {"name": "swarm", "version": "1.0", "model_info": {"name": "sim/gpt-test"}},
        "system_info": {"name": "swarm", "rfc": 4299},
        "system_result": {"status": "complete", "agents": agents},
        "agent_result": {"n_input_tokens": 240, "n_output_tokens": 60, "cost_usd": 0.02},
        "verifier_result": {"rewards": {"reward": 1.0}},
        "reward_valid": True,
        "exception_info": None,
        "started_at": _iso(t0),
        "finished_at": _iso(t0 + 10.0),
        "agent_execution": {"started_at": _iso(t0), "finished_at": _iso(t0 + 9.0)},
    }


def _make_trial(root: Path, t0: float, canary_secret: str, rng: Random) -> Path:
    trial = root / "rfc4299_valid"
    trial.mkdir(parents=True, exist_ok=True)
    _write_json(trial / "config.json", {"trial_name": "rfc4299-swarm", "seed": 4299})
    _write_json(trial / "lock.json", {"harbor": {"version": "rfc-4299"}})
    _write_json(trial / "agent/trajectory.json", _root_document(t0))
    for member in _MEMBERS:
        _write_json(trial / f"agent/{member}/trajectory.json", _member_document(member, t0, canary_secret))
        _write_json(trial / f"system/grading/solve/{member}/reward.json", {"reward": 0.75 if member == "lead" else 0.5})
    for filename, rows in _event_rows(t0, rng).items():
        path = trial / "system/board" / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(row, sort_keys=True, allow_nan=False) + "\n" for row in rows), encoding="utf-8")
    _write_json(trial / "result.json", _result_document(t0))
    return trial


def _read_rows(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _trajectories(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    output: list[dict[str, Any]] = []
    for row in rows:
        if isinstance(row.get("traces"), list):
            output.extend(row["traces"])
        elif isinstance(row.get("trajectories"), list):
            output.extend(row["trajectories"])
        else:
            output.append(row)
    return output


def _check_normalization(sim: Simulation, trial_dir: Path) -> None:
    sim.require(detect_trial_format(trial_dir) == "agent_system", "agent_system_detected")
    trial = read_multiagent_trial(trial_dir)
    sim.require(trial.ecosystem == "agent_system" and not trial.anomalies, "agent_system_normalized_clean")
    sim.require({m.member_id for m in trial.members} == set(_MEMBERS), "agent_system_members")
    for member in trial.members:
        sim.require(member.under_test is True and member.trajectory_status == "present", "agent_system_member_present")
        sim.require(member.trajectory_path == f"agent/{member.member_id}/trajectory.json", "agent_system_member_path")
        steps = trial.member_steps[member.member_id]
        count = len(_TURNS[member.member_id])
        sim.require([s.source for s in steps] == ["system", "user", *(["agent"] * count)], "agent_system_step_sources")
        sim.require(member.n_steps == count + 2 and member.n_tool_calls == count, "agent_system_member_step_totals")
        for step in steps[2:]:
            sim.require(len(step.tool_calls) == 1 and len(step.observations) == 1, "agent_system_calls_observations")
            sim.require(step.prompt_tokens == 60 and step.completion_tokens == 15, "agent_system_finite_metrics")
    rewards = trial.rewards or {}
    expected = {f"system/grading/solve/{member}": 0.75 if member == "lead" else 0.5 for member in _MEMBERS}
    sim.require(all(rewards.get(key) == value for key, value in expected.items()), "agent_system_grade_rewards")
    sim.require(bool(rewards) and all(math.isfinite(value) for value in rewards.values()), "agent_system_finite_rewards")
    world = load_world_events(trial_dir, roster=list(_MEMBERS), steps_by_seat=trial.member_steps)
    sim.require(not world.parse_errors and world.event_log_present, "agent_system_world_loaded")
    sim.require("agent_system" in world.source_formats and len(world.events) == 9, "agent_system_world_count")
    posts = [event for event in world.events if event.kind == "message_post"]
    fetches = [event for event in world.events if event.kind == "message_fetch"]
    sim.require(Counter(p.msg_id for p in posts) == Counter(("m-lead", "m-lead", "m-worker", "m-future", "m-unread")),
                "agent_system_duplicate_post_id")
    sim.require(sorted(f.fetched_msg_ids for f in fetches) == [["m-future"], ["m-lead"], ["m-unknown"], ["m-worker"]],
                "agent_system_untrusted_fetch_fields")
    sim.require(any(a.ts_epoch > b.ts_epoch for a, b in zip(posts, posts[1:], strict=False)
                    if a.ts_epoch is not None and b.ts_epoch is not None), "agent_system_out_of_order_posts")
    sim.require({event.actor for event in world.events} == set(_MEMBERS), "agent_system_world_actors")


def _check_masks(sim: Simulation, rows: list[dict[str, Any]]) -> None:
    trajectories = _trajectories(rows)
    sim.require(bool(trajectories), "agent_system_export_nonempty")
    sim.require({row["seat_id"] for row in trajectories} == set(_MEMBERS), "agent_system_export_members")
    roles: set[str] = set()
    for row in trajectories:
        sim.require(row["ecosystem"] == "agent_system" and math.isfinite(row["team_reward"]), "agent_system_export_identity")
        messages = row["messages"]
        for message in messages:
            role = message["role"]
            roles.add(role)
            expected = int(role == "assistant")
            sim.require(message["loss_mask"] == expected, "agent_system_role_loss_mask")
            sim.require(message["trainable"] is (role == "assistant"), "agent_system_role_trainable")
            if role != "assistant":
                sim.require(message["sampled_mask"] == 0, "agent_system_context_not_sampled")
    sim.require({"system", "user", "assistant", "tool", "peer_message"} <= roles, "agent_system_roles_covered")
    sim.require(any(message["loss_mask"] == 1 for row in trajectories for message in row["messages"]),
                "agent_system_trainable_actions")


def _causal_errors(rows: list[dict[str, Any]], grouped: bool) -> set[str]:
    errors: set[str] = set()
    for row in _trajectories(rows):
        member = row["seat_id"]
        sender, msg_id, step, body = ("worker", "m-worker", 3, _DONE) if member == "lead" else (
            "lead", "m-lead", 2, _PLAN)
        messages = row["messages"]
        view = json.dumps(row)
        if f"internal-{member}-workspace" not in view or f"internal-{sender}-workspace" in view:
            errors.add("seat_private_context")
        forbidden = {"unread_post": _UNREAD} if member == "lead" else {
            "duplicate_revision": _REVISION, "post_after_empty_fetch": _FUTURE,
        }
        errors.update(f"{member}_{reason}" for reason, text in forbidden.items() if text in view)
        fetch = next(i for i, m in enumerate(messages) if m["role"] == "assistant" and m["step_id"] == step)
        if any(body in m["content"] for m in messages[:fetch + 1]):
            errors.add(f"{member}_response_before_request")
        peers = [m for m in messages if m["role"] == "peer_message"]
        if [(m["step_id"], m["content"]) for m in peers] != [(step, f"{sender}: {body}")]:
            errors.add(f"{member}_peer_history")
        elif not {f"msg_id:{msg_id}", f"from:{sender}"} <= set(peers[0]["causal_flags"]):
            errors.add(f"{member}_peer_provenance")
    if grouped:
        edges = [(e["message_id"], e["from_seat"], e["to_seat"], e["recipient_step_id"])
                 for r in rows for e in r["causal_message_edges"]]
        if sorted(edges) != [("m-lead", "lead", "worker", 2), ("m-worker", "worker", "lead", 3)]:
            errors.add("unobserved_causal_edge")
    return errors


def _check_html(sim: Simulation, path: Path, canary_secret: str, target: str) -> None:
    document = path.read_text(encoding="utf-8")
    sim.require(canary_secret not in document and target in document, "agent_system_html_scrubbed_target")
    meta = re.search(r'<meta http-equiv="Content-Security-Policy" content="([^"]+)"', document)
    sim.require(meta is not None, "agent_system_html_csp")
    csp = html.unescape(meta.group(1)) if meta else ""
    script_csp = " ".join(re.findall(r"(?:^|;)\s*script-src[^;]*", csp))
    sim.require(bool(script_csp) and "unsafe-inline" not in script_csp and "unsafe-eval" not in script_csp,
                "agent_system_html_no_unsafe_script")
    tags = re.findall(r"<script([^>]*)>(.*?)</script>", document, flags=re.DOTALL)
    executable = [body for attrs, body in tags if not re.search(r'type=["\']application/json["\']', attrs)]
    sim.require(len(executable) == 1, "agent_system_html_single_executable")
    digest = hashlib.sha256(executable[0].encode("utf-8")).digest() if executable else b""
    declared = set(re.findall(r"script-src[^;]*'sha256-([A-Za-z0-9+/=]+)'", csp))
    sim.require(declared == {base64.b64encode(digest).decode("ascii")}, "agent_system_html_sha256_csp")


def _output_digest(sim: Simulation, out: Path, manifest: dict[str, Any], canary_secret: str) -> str:
    paths = sorted(out.iterdir())
    sim.require({p.name for p in paths} == {"trajectories.jsonl", "manifest.json", "preview.html"},
                "agent_system_export_artifacts")
    digest = ""
    for path in paths:
        payload = path.read_bytes()
        sim.require(canary_secret.encode() not in payload, f"agent_system_canary_absent_{path.name}")
        if path.name == "trajectories.jsonl":
            digest = hashlib.sha256(payload).hexdigest()
        if path.name == "manifest.json":
            sim.require(json.loads(payload) == manifest, "agent_system_manifest_matches_disk")
    sim.require(manifest["trajectories_sha256"] == digest, "agent_system_trajectories_sha256")
    return digest


def _export(
    sim: Simulation, trial_dir: Path, out: Path, target: str, output_format: str, canary_secret: str
) -> tuple[str, list[dict[str, Any]]]:
    preview = out / "preview.html"
    manifest = cast(dict[str, Any], export_trials(
        trial_dir, out, output_format=output_format, target_trainer=target,
        allow_failed_reward=True, html_path=preview,
    ))
    rows = _read_rows(out / "trajectories.jsonl")
    funnel = manifest["admission_drop_funnel"]
    sim.require(funnel["total_trials"] == 1 and funnel["admitted"] == 1 and funnel["dropped"] == 0,
                f"agent_system_{target}_{output_format}_admission")
    sim.require(bool(rows) and manifest["target_trainer"] == target, f"agent_system_{target}_nonempty")
    sim.require(all(manifest["trainer_field_coverage"].values()), f"agent_system_{target}_coverage")
    sim.require(manifest["format"] == output_format and manifest["scrubbed_secrets"] > 0,
                f"agent_system_{target}_format_scrubbing")
    _check_html(sim, preview, canary_secret, target)
    return _output_digest(sim, out, manifest, canary_secret), rows


def _permuted_trial(source: Path, destination: Path) -> Path:
    for path in sorted(source.rglob("*"), reverse=True):
        if not path.is_file():
            continue
        copy = destination / path.relative_to(source)
        copy.parent.mkdir(parents=True, exist_ok=True)
        if copy.name == "result.json":
            document = json.loads(path.read_bytes())
            agents = document["system_result"]["agents"]
            document["system_result"]["agents"] = dict(reversed(agents.items()))
            copy.write_text(json.dumps(document), encoding="utf-8")
        elif path.parent == source / "agent":
            document = json.loads(path.read_bytes())
            document["steps"][0]["observation"]["results"][0]["subagent_trajectory_ref"].reverse()
            _write_json(copy, document)
        else:
            shutil.copyfile(path, copy)
    return destination


def _check_exports(sim: Simulation, trial: Path, permuted: Path, root: Path, canary: str) -> set[str]:
    errors: set[str] = set()
    for output_format in ("chat-masked", "episode-grouped"):
        for target in _TARGETS:
            out = root / output_format / target
            digest, rows = _export(sim, trial, out / "original", target, output_format, canary)
            other, _ = _export(sim, permuted, out / "permuted", target, output_format, canary)
            sim.require(digest == other, f"agent_system_{target}_{output_format}_permutation_sha256")
            _check_masks(sim, rows)
            issues = _causal_errors(rows, output_format == "episode-grouped")
            errors.update(issues)
            sim.note(target=target, format=output_format, sha256=digest, causal_errors=sorted(issues))
            if target == "drmas-verl":
                sim.require(all("non_tensor_batch" in row for row in rows), "agent_system_drmas_verl_schema")
            if target == "c3":
                sim.require(all(re.fullmatch(r"[0-9a-f]{64}", row["adv_group_id"]) for row in rows),
                            "agent_system_c3_group_hashes")
    return errors


def _link_fixture(trial: Path, outside: Path, kind: str, field: str, canary: str) -> None:
    path = trial / _LINK_PATHS[field]
    target = outside / f"{kind}_{field}"
    if kind == "external":
        if field == "service":
            row = _read_rows(path)[0] | {"text": canary}
            _write_json(target, row)
        else:
            document = json.loads(path.read_bytes())
            if field == "member":
                document["steps"][0]["message"] = canary
            else:
                document["id"] = canary
            _write_json(target, document)
    else:
        assert kind == "broken" and not target.exists()
    path.unlink()
    path.symlink_to(target)


def _mutate_rejection(source: Path, destination: Path, outside: Path, scenario: str, canary: str) -> None:
    shutil.copytree(source, destination)
    result = destination / "result.json"
    document = json.loads(result.read_bytes())
    document["id"] = scenario
    if scenario in _BAD_REWARDS:
        document["verifier_result"]["rewards"]["reward"] = _BAD_REWARDS[scenario]
    elif scenario == "missing_reward":
        document["verifier_result"] = None
    _write_json(result, document)
    if scenario.partition("_")[0] in ("external", "broken"):
        kind, field = scenario.split("_")
        _link_fixture(destination, outside, kind, field, canary)
    elif scenario == "missing_member":
        (destination / "agent/worker/trajectory.json").unlink()
    elif scenario == "corrupt_json":
        (destination / "agent/worker/trajectory.json").write_text("{not-json\n", encoding="utf-8")
    elif scenario in _BAD_TAILS:
        with (destination / "system/board/messages.jsonl").open("ab") as stream:
            stream.write(_BAD_TAILS[scenario])
    elif scenario == "nonfinite_reward":
        (destination / "system/grading/solve/worker/reward.json").write_text('{"reward": NaN}\n', encoding="utf-8")
    elif scenario == "traversal":
        path = destination / "agent/trajectory.json"
        document = json.loads(path.read_text(encoding="utf-8"))
        reference = document["steps"][0]["observation"]["results"][0]["subagent_trajectory_ref"][1]
        reference["trajectory_path"] = "../worker/trajectory.json"
        _write_json(path, document)


def _snapshot(root: Path) -> dict[Path, tuple[Any, ...]]:
    snapshot = {}
    for path in (root, *root.rglob("*")):
        assert len(snapshot) < 1024
        info = path.lstat()
        content: bytes | Path | None = None
        if stat.S_ISLNK(info.st_mode):
            content = path.readlink()
        elif stat.S_ISREG(info.st_mode):
            content = hashlib.sha256(path.read_bytes()).digest()
        else:
            assert stat.S_ISDIR(info.st_mode)
        snapshot[path.relative_to(root)] = (info.st_mode, info.st_ino, info.st_nlink, info.st_size,
                                            info.st_mtime_ns, info.st_ctime_ns, content)
    return snapshot


def _check_rejections(sim: Simulation, job: Path, root: Path, canary: str) -> None:
    scenarios = sorted(_REJECTIONS)
    for target in _TARGETS:
        out = root / target
        manifest = cast(dict[str, Any], export_trials(
            job, out, target_trainer=target, allow_failed_reward=True, html_path=out / "preview.html",
        ))
        digest = _output_digest(sim, out, manifest, canary)
        sim.require(digest == hashlib.sha256(b"").hexdigest(), f"agent_system_{target}_all_rejected_empty")
        funnel = manifest["admission_drop_funnel"]
        sim.require((funnel["total_trials"], funnel["admitted"], funnel["dropped"]) ==
                    (len(scenarios), 0, len(scenarios)), f"agent_system_{target}_all_rejected_funnel")
        records = manifest["trials"]
        sim.require(len({r["trial"] for r in records}) == len(records) == len(scenarios) and
                    not manifest["discovery_issues"], f"agent_system_{target}_all_rejected_membership")
        reasons: Counter[str] = Counter()
        for scenario, record in zip(scenarios, records, strict=True):
            reason = record["reasons"]
            sim.require(record["admitted"] is False and len(reason) == 1 and bool(reason[0]),
                        f"agent_system_{scenario}_explicit_rejection")
            if scenario not in ("broken_result", "external_result"):
                sim.require(record["trial"] == scenario, f"agent_system_{scenario}_rejection_identity")
            if scenario in _BAD_REWARDS:
                sim.require(reason == ["unmeasured:invalid-reward"], f"agent_system_{scenario}_unscored")
            if scenario in _BAD_TAILS:
                sim.require(reason == ["unmeasured:corrupt-world-log"], f"agent_system_{scenario}_corrupt_log")
            reasons.update(reason)
        sim.require(manifest["rejection_reasons"] == reasons, f"agent_system_{target}_all_rejected_reasons")
        sim.note(rejected=target, manifest=hashlib.sha256((out / "manifest.json").read_bytes()).hexdigest())


def check_agent_system_rl_export_invariants(
    sim: Simulation, root: Path, rng: Random, t0: float, canary_secret: str
) -> None:
    fixture_seed = rng.randrange(1_000_000)
    sim.begin("agent_system_rl_export", fixture_seed=fixture_seed)
    inputs = root / "inputs"
    trial = _make_trial(inputs / "original", t0 + 4299.0, canary_secret, Random(fixture_seed))
    permuted = _permuted_trial(trial, inputs / "permuted" / trial.name)
    job = inputs / "rejected"
    _write_json(job / "result.json", {"id": "all-rejected", "n_total_trials": len(_REJECTIONS)})
    for scenario in _REJECTIONS:
        _mutate_rejection(trial, job / scenario, inputs / "outside", scenario, canary_secret)
    before = _snapshot(inputs)
    _check_normalization(sim, trial)
    errors = _check_exports(sim, trial, permuted, root / "exports", canary_secret)
    _check_rejections(sim, job, root / "rejections", canary_secret)
    sim.require(_snapshot(inputs) == before, "agent_system_disk_inputs_immutable")
    sim.require(not errors, "agent_system_causality:" + ",".join(sorted(errors)))
