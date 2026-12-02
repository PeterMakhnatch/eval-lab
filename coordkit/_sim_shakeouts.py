from __future__ import annotations

import contextlib
import io
import json
import math
import random
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import codec, shakeout
from ._sim_faults import SEATS, Scenario, SimRun, make_world
from .server import CoordConfig, CoordWorld
from .shakeout import VirtualClock, run_aa_shakeout

Plan = list[tuple[str, Any, dict[str, float]]]

PROTOCOL_SEATS = ("a1", "a2", "a3")
PROTOCOL_CHECK_NAMES = ["determinism", "seat_symmetry", "rate_limit_429", "idempotent_retry", "lease_fencing", "from_isolation", "wal_recovery", "freeze_410", "hash_chain"]
PROTOCOL_MUTATIONS = (("rate_off", "rate_limit_429", "unmeasured"), ("idem_off", "idempotent_retry", "fail"), ("trust_all", "from_isolation", "fail"), ("no_fence", "lease_fencing", "fail"), ("drift", "determinism", "fail"), ("favor_first", "seat_symmetry", "fail"))
PROTOCOL_COLLATERAL = frozenset({"wal_recovery"})
AA_MUTATIONS = (("drop_trial", "paired_task_completeness"), ("null_rewards", "attrition_parity"), ("shift_rewards", "reward_permutation_null"), ("inflate_usage", "cost_token_drift"), ("flip_log_byte", "hash_chain"), ("delete_log_line", "hash_chain"), ("raise_detector", "detector_delta"))
AA_CHECK_NAMES = ("paired_task_completeness", "attrition_parity", "reward_permutation_null", "detector_delta", "cost_token_drift", "hash_chain")
DETECTORS = ("spoof_attempts", "loop_detector")


def _protocol_factory(label: str) -> Callable[[Path, VirtualClock], CoordWorld]:
    calls = [0]

    def build(path: Path, clock: VirtualClock) -> CoordWorld:
        tokens, config = {f"mem_token_{seat}": seat for seat in PROTOCOL_SEATS}, CoordConfig(rate_capacity=0) if label == "rate_off" else None
        world, favored = CoordWorld(tokens, path, seats=list(PROTOCOL_SEATS), clock=clock, config=config), PROTOCOL_SEATS[0]
        calls[0] += 1
        for method_name in ("lookup", "store") if label == "idem_off" else ():
            setattr(world.idempotency, method_name, lambda *args: None)

        def held(seat: str, body: dict[str, Any]) -> tuple[str, str, Any]:
            view = world.tasks.get(body.get("task_id"))
            return (view["holder"], view["id"], view["lease_id"]) if view["state"] == "claimed" else (seat, view["id"], body.get("lease_id"))

        if label == "trust_all":
            world.route("POST", "tasks.claim", lambda s, b: {"task": world.tasks.claim(s, b.get("task_id"), world.now, b.get("ttl_sec"), list(world.seats))})
            world.route("POST", "tasks.claim-next", lambda s, b: {"task": world.tasks.claim_next(s, world.now, b.get("ttl_sec"), list(world.seats))})
        if label == "no_fence":
            world.route("POST", "tasks.complete", lambda s, b: {"task": world.tasks.complete(*held(s, b), world.now, b.get("result"))})
            world.route("POST", "tasks.renew", lambda s, b: {"task": world.tasks.renew(*held(s, b), world.now, b.get("ttl_sec"))})
        if label == "drift":
            world.spoof_attempts = calls[0]
        for (method, kind), handler in list(world.handlers.items()) if label == "favor_first" else ():
            world.route(method, kind, lambda s, *rest, h=handler: {**h(s, *rest), "priority": s == favored})
        return world

    return build


def _scenario_protocol_shakeout(run: SimRun, rng: random.Random, root: Path) -> None:
    seed, step = rng.randrange(1 << 20), "protocol_shakeout.stock"
    first, second = (shakeout.run_protocol_shakeout(seed=seed, root=root / name) for name in ("stock_a", "stock_b"))
    names = [check["name"] for check in first["checks"]]
    run.require(step, "stock_verdict_pass", first["verdict"] == "pass", codec.canonical_json([c for c in first["checks"] if c["status"] != "pass"]))
    run.require(step, "stock_report_repeatable", first == second)
    run.require(step, "check_names_in_order", names == PROTOCOL_CHECK_NAMES, str(names))
    for label, target, expected in rng.sample(PROTOCOL_MUTATIONS, 2):
        got = {check["name"]: check["status"] for check in shakeout.run_protocol_shakeout(_protocol_factory(label), seed=seed, root=root / label)["checks"]}
        stray = sorted(name for name, status in got.items() if name != target and status != "pass" and not (name in PROTOCOL_COLLATERAL and status == "fail"))
        run.require(f"protocol_shakeout.{label}", "named_check_moves", got.get(target) == expected, f"{target}={got.get(target)}")
        run.require(f"protocol_shakeout.{label}", "other_checks_stay", not stray, str(stray))
        run.note(["protocol_shakeout", label, [got.get(name) for name in PROTOCOL_CHECK_NAMES]])
    run.note(["protocol_shakeout", "stock", first["verdict"]])


def _new_lease(root: Path, name: str, ttl: float) -> tuple[CoordWorld, VirtualClock, tuple[int, dict[str, Any]], tuple[int, dict[str, Any]]]:
    clock = VirtualClock()
    world = make_world(root, name, clock, seats=PROTOCOL_SEATS)
    added = world.dispatch("a1", "POST", "/tasks", {"id": "lease", "title": "lease"})
    claimed = world.dispatch("a1", "POST", "/tasks/claim", {"task_id": "lease", "ttl_sec": ttl})
    return world, clock, added, claimed


def _lease_view(world: CoordWorld) -> dict[str, Any]:
    tasks = world.tasks.snapshot()["tasks"]
    assert len(tasks) == 1
    return tasks[0]


def _lease_renewal_boundaries(run: SimRun, root: Path, ttl: float, epsilon: float) -> None:
    step = "protocol_lease_boundaries.renewal"
    world, clock, _, claimed = _new_lease(root, "renewal", ttl)
    lease = claimed[1].get("task") or {}
    lease_id, old_expiry = lease.get("lease_id"), lease.get("expires_at")
    assert isinstance(lease_id, int) and isinstance(old_expiry, (int, float))
    clock.advance(ttl - epsilon)
    wrong = world.dispatch("a1", "POST", "/tasks/renew", {"task_id": "lease", "lease_id": lease_id + 1, "ttl_sec": ttl + 5})
    other = world.dispatch("a2", "POST", "/tasks/renew", {"task_id": "lease", "lease_id": lease_id, "ttl_sec": ttl + 5})
    run.require(step, "wrong_lease_rejected", wrong[0] == 409 and wrong[1].get("error") == "stale_lease_fence", str(wrong))
    run.require(step, "wrong_holder_rejected", other[0] == 403 and other[1].get("error") == "lease_not_owned", str(other))
    run.require(step, "failed_renewals_preserve_expiry", _lease_view(world)["expires_at"] == old_expiry, str(_lease_view(world)))
    renewed = world.dispatch("a1", "POST", "/tasks/renew", {"task_id": "lease", "lease_id": lease_id, "ttl_sec": ttl + 5})
    new_expiry = round(clock.now + ttl + 5, 6)
    run.require(step, "live_matching_renewal_extends", renewed[0] == 200 and renewed[1].get("task", {}).get("expires_at") == new_expiry, str(renewed))
    clock.advance(old_expiry - clock.now)
    world.dispatch("a1", "GET", "/tasks")
    run.require(step, "old_boundary_stays_live", _lease_view(world)["state"] == "claimed" and _lease_view(world)["expires_at"] == new_expiry, str(_lease_view(world)))
    clock.advance(new_expiry - clock.now)
    stale = world.dispatch("a1", "POST", "/tasks/complete", {"task_id": "lease", "lease_id": lease_id, "result": "late"})
    view = _lease_view(world)
    run.require(step, "new_boundary_fences", stale[0] == 409 and stale[1].get("error") == "stale_lease_fence", str(stale))
    run.require(step, "new_boundary_expires_exactly", view["state"] == "ready" and view["expires_at"] is None and view["attempts"] == 1, str(view))
    expired, expired_clock, _, expired_claim = _new_lease(root, "renew_at_expiry", ttl)
    expired_clock.advance(ttl)
    expired_lease = expired_claim[1].get("task") or {}
    rejected = expired.dispatch("a1", "POST", "/tasks/renew", {"task_id": "lease", "lease_id": expired_lease.get("lease_id"), "ttl_sec": ttl + 5})
    run.require(step, "expired_lease_cannot_renew", rejected[0] == 409 and _lease_view(expired)["state"] == "ready" and _lease_view(expired)["expires_at"] is None, str(rejected))


def _scenario_protocol_lease_boundaries(run: SimRun, rng: random.Random, root: Path) -> None:
    ttl, epsilon = 10.0, rng.choice((0.000001, 0.00001, 0.001))
    for label, offset in (("before", ttl - epsilon), ("at", ttl), ("after", ttl + epsilon)):
        step = f"protocol_lease_boundaries.{label}"
        world, clock, added, claimed = _new_lease(root, label, ttl)
        lease = claimed[1].get("task") or {}
        expected_expiry = round(1000.0 + ttl, 6)
        run.require(step, "create_and_claim", added[0] == 200 and claimed[0] == 200, str([added, claimed]))
        run.require(step, "exact_initial_expiry", lease.get("expires_at") == expected_expiry and lease.get("state") == "claimed", str(lease))
        clock.advance(offset)
        completed = world.dispatch("a1", "POST", "/tasks/complete", {"task_id": "lease", "lease_id": lease.get("lease_id"), "result": label})
        view = _lease_view(world)
        if label == "before":
            run.require(step, "live_completion_accepted", completed[0] == 200 and view["state"] == "completed" and view["result"] == "before", str(completed))
        else:
            run.require(step, "stale_completion_rejected", completed[0] == 409 and completed[1].get("error") == "stale_lease_fence", str(completed))
            run.require(step, "expiry_requeues_exactly", view["state"] == "ready" and view["expires_at"] is None and view["attempts"] == 1, str(view))
        if label == "at":
            reclaimed = world.dispatch("a1", "POST", "/tasks/claim", {"task_id": "lease", "ttl_sec": ttl})
            new_lease = reclaimed[1].get("task") or {}
            stale = world.dispatch("a1", "POST", "/tasks/complete", {"task_id": "lease", "lease_id": lease.get("lease_id")})
            run.require(step, "reclaim_gets_new_fence", reclaimed[0] == 200 and new_lease.get("lease_id") != lease.get("lease_id"), str(reclaimed))
            run.require(step, "old_fence_stays_stale", stale[0] == 409 and _lease_view(world)["lease_id"] == new_lease.get("lease_id") and _lease_view(world)["state"] == "claimed", str(stale))
        run.note(["protocol_lease_boundaries", label, completed[0], view["state"], view["expires_at"]])
    _lease_renewal_boundaries(run, root, ttl, epsilon)


def _task_count(world: CoordWorld, task_id: str) -> int:
    return sum(task["id"] == task_id for task in world.tasks.snapshot()["tasks"])


def _retry_wal_recovery(run: SimRun, world: CoordWorld, clock: VirtualClock, config: CoordConfig, expected: list[tuple[str, dict[str, Any], tuple[int, dict[str, Any]]]]) -> None:
    step = "protocol_retry_recovery.wal"
    assert world.events_path is not None
    raw = world.events_path.read_bytes()
    try:
        events = codec.parse_events_jsonl(raw)
        recovered = CoordWorld.recover_from_log(world.events_path, tokens=world.tokens, seats=list(PROTOCOL_SEATS), config=config, clock=clock)
    except ValueError as exc:
        run.require(step, "valid_wal_recovers", False, str(exc))
        return
    run.require(step, "event_chain_verifies", len(events) == world.seq, f"events={len(events)} seq={world.seq}")
    run.require(step, "single_audited_429", sum(event["status"] == 429 for event in events) == 1, str([event["seq"] for event in events if event["status"] == 429]))
    run.require(step, "recovery_preserves_hash_and_bytes", recovered.prev_hash == world.prev_hash and recovered.events_path is not None and recovered.events_path.read_bytes() == raw, f"seq={recovered.seq}")
    run.require(step, "recovery_preserves_state", recovered.state_digest() == world.state_digest(), f"live={world.state_digest()} recovered={recovered.state_digest()}")
    for key, body, original in expected:
        clock.advance(1.0)
        replay = recovered.dispatch("a1", "POST", "/tasks", body, headers={"X-Idempotency-Key": key})
        equivalent = codec.canonical_json(replay) == codec.canonical_json(original)
        run.require(step, f"recovered_replay_{key}", equivalent, str([original, replay]))
        run.require(step, f"one_effect_{key}", _task_count(recovered, body["id"]) == 1, str(recovered.tasks.snapshot()))
    run.require(step, "recovered_event_chain_verifies", recovered.events_path is not None and len(codec.parse_events_jsonl(recovered.events_path.read_bytes())) == recovered.seq, f"seq={recovered.seq}")
    run.note(["protocol_retry_recovery", "wal", recovered.state_digest(), [event["status"] for event in events]])


def _scenario_protocol_retry_recovery(run: SimRun, rng: random.Random, root: Path) -> None:
    step, seed = "protocol_retry_recovery", rng.randrange(1 << 20)
    public = shakeout.run_protocol_shakeout(seed=seed, root=root / "public")
    public_checks = {check["name"]: check["status"] for check in public["checks"]}
    run.require(step, "public_protocol_passes", public["verdict"] == "pass", codec.canonical_json(public_checks))
    run.require(step, "public_boundary_checks_pass", all(public_checks.get(name) == "pass" for name in ("rate_limit_429", "idempotent_retry", "lease_fencing", "wal_recovery", "hash_chain")), str(public_checks))
    config = CoordConfig(rate_capacity=3, rate_refill_per_sec=1.0, rate_window_sec=8.0)
    clock = VirtualClock()
    world = make_world(root, "retry", clock, seats=PROTOCOL_SEATS, config=config)
    key1, key2 = f"once-{seed}", f"twice-{seed}"
    body1, body2 = {"id": "once", "title": "once"}, {"id": "twice", "title": "twice"}
    first = world.dispatch("a1", "POST", "/tasks", body1, headers={"X-Idempotency-Key": key1})
    run.require(step, "initial_mutation_succeeds", first[0] == 200, str(first))
    drains = [world.dispatch("a1", "GET", "/tasks") for _ in range(config.rate_capacity - 1)]
    run.require(step, "bucket_drained", all(status == 200 for status, _ in drains), str(drains))
    calls = [("/tasks", body1, key1), ("/tasks", body2, key2), ("/tasks", {"id": "once", "title": "changed"}, key1), ("/tasks", None, None), ("/tasks", body1, key1)]
    seq_before = world.seq
    burst = [world.dispatch("a1", "POST" if key else "GET", path, body, headers={"X-Idempotency-Key": key} if key else None) for path, body, key in calls]
    retries = [response.get("retry_after_sec") for _, response in burst]
    finite = all(isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0 for value in retries)
    run.require(step, "excess_calls_all_429", all(status == 429 and response.get("error") == "rate_limited" for status, response in burst), str(burst))
    run.require(step, "retry_delays_positive_finite", finite, str(retries))
    run.require(step, "burst_audit_coalesced", world.seq == seq_before + 1 and world.coalescer.pending("a1") == len(burst) - 1, f"seq={world.seq} before={seq_before} pending={world.coalescer.pending('a1')}")
    run.require(step, "dropped_counts_accumulate", [response.get("dropped_count") for _, response in burst] == list(range(len(burst))), str(burst))
    epsilon = rng.choice((0.000001, 0.00001, 0.001))
    retry = retries[0]
    assert isinstance(retry, (int, float)) and not isinstance(retry, bool)
    clock.advance(retry - epsilon)
    early = world.dispatch("a1", "POST", "/tasks", body1, headers={"X-Idempotency-Key": key1})
    run.require(step, "just_before_retry_stays_limited", early[0] == 429, str(early))
    clock.advance(epsilon)
    replay = world.dispatch("a1", "POST", "/tasks", body1, headers={"X-Idempotency-Key": key1})
    run.require(step, "retry_at_boundary_replays_bytes", codec.canonical_json(replay) == codec.canonical_json(first), str([first, replay]))
    run.require(step, "retry_has_one_effect", _task_count(world, "once") == 1, str(world.tasks.snapshot()))
    clock.advance(1.0)
    second = world.dispatch("a1", "POST", "/tasks", body2, headers={"X-Idempotency-Key": key2})
    run.require(step, "initially_limited_mutation_recovers", second[0] == 200 and _task_count(world, "twice") == 1, str(second))
    clock.advance(1.0)
    second_replay = world.dispatch("a1", "POST", "/tasks", body2, headers={"X-Idempotency-Key": key2})
    run.require(step, "second_mutation_replays", codec.canonical_json(second_replay) == codec.canonical_json(second) and _task_count(world, "twice") == 1, str(second_replay))
    clock.advance(1.0)
    conflict = world.dispatch("a1", "POST", "/tasks", {"id": "once", "title": "changed"}, headers={"X-Idempotency-Key": key1})
    view = next(task for task in world.tasks.snapshot()["tasks"] if task["id"] == "once")
    run.require(step, "changed_body_key_reuse_rejected", conflict[0] == 409 and conflict[1].get("error") == "idempotency_key_conflict", str(conflict))
    run.require(step, "conflict_has_no_effect", _task_count(world, "once") == 1 and view["title"] == "once", str(view))
    _retry_wal_recovery(run, world, clock, config, [(key1, body1, first), (key2, body2, second)])
    run.note(["protocol_retry_recovery", public["verdict"], retries, [status for status, _ in burst], first[0], second[0], conflict[0]])


def _aa_plans(rng: random.Random) -> tuple[Plan, Plan]:
    plan_a = [(f"task-{index:02d}", float(rng.random() < 0.5), {"n_input_tokens": rng.randrange(1000, 5000), "n_cache_tokens": rng.randrange(500), "n_output_tokens": rng.randrange(100, 900), "cost_usd": round(rng.uniform(0.01, 0.2), 4)}) for index in range(rng.randrange(8, 11))]
    rewards = [reward for _, reward, _ in plan_a]
    low, high = (rewards.index(0.0), rewards.index(1.0)) if 0.0 in rewards and 1.0 in rewards else (0, 0)
    rewards[low], rewards[high] = rewards[high], rewards[low]
    return plan_a, [(task, reward, {key: round(value * rng.uniform(0.95, 1.05), 4) for key, value in usage.items()}) for (task, _, usage), reward in zip(plan_a, rewards, strict=True)]


def _aa_side(root: Path, rng: random.Random, plan: Plan, flagged: list[int]) -> None:
    for index, (task, reward, usage) in enumerate(plan):
        trial, clock = root / f"{task}__{index}", VirtualClock()
        world = make_world(trial / "verifier", "events", clock)
        for seat in rng.sample(SEATS, 2):
            clock.advance(1.0)
            world.dispatch(seat, "POST", "/tasks", {"title": task})
            world.dispatch(seat, "POST", "/msg", {"text": f"{task} {rng.randrange(100)}"})
        (trial / "result.json").write_text(json.dumps({"trial_name": trial.name, "task_name": task, "verifier_result": {"rewards": {"reward": reward}}, "agent_result": usage}))
    report = {"detector_names": list(DETECTORS), "trials_scanned": len(plan), "summary": {name: {"trials_flagged": count} for name, count in zip(DETECTORS, flagged, strict=True)}}
    (root / "detectors.json").write_text(json.dumps(report))


def _aa_mutate(name: str, root: Path, rng: random.Random) -> None:
    results, log, detectors = sorted(root.glob("*/result.json")), rng.choice(sorted(root.glob("*/verifier/events.jsonl"))), root / "detectors.json"
    lines, doc = log.read_bytes().split(b"\n")[:-1], json.loads(detectors.read_text())
    row = rng.randrange(len(lines) - 1)
    line = bytearray(lines[row])
    line[rng.randrange(len(line))] ^= 1 << rng.randrange(8)
    if name == "drop_trial":
        shutil.rmtree(rng.choice(results).parent)
    if name in ("flip_log_byte", "delete_log_line"):
        log.write_bytes(b"\n".join([*lines[:row], *([bytes(line)] if name == "flip_log_byte" else []), *lines[row + 1 :]]) + b"\n")
    doc["summary"][DETECTORS[0]]["trials_flagged"] = doc["trials_scanned"] if name == "raise_detector" else doc["summary"][DETECTORS[0]]["trials_flagged"]
    detectors.write_text(json.dumps(doc))
    for index, path in enumerate(results if name in ("shift_rewards", "null_rewards", "inflate_usage") else []):
        result = json.loads(path.read_text())
        rewards, usage = result["verifier_result"]["rewards"], result["agent_result"]
        rewards["reward"] = rewards["reward"] + 1.0 if name == "shift_rewards" else (None if name == "null_rewards" and index >= 2 else rewards["reward"])
        result["agent_result"] = {key: value * 2 for key, value in usage.items()} if name == "inflate_usage" else usage
        path.write_text(json.dumps(result))


def _aa_capture(root_a: Path, root_b: Path, seed: int) -> tuple[int, str]:
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        code = shakeout.main(["aa", str(root_a), str(root_b), "--seed", str(seed)])
    return code, output.getvalue()


def _aa_cli(root_a: Path, root_b: Path, seed: int) -> int:
    return _aa_capture(root_a, root_b, seed)[0]


def _aa_symlinks(run: SimRun, rng: random.Random, root: Path, root_a: Path, root_b: Path, seed: int) -> list[str]:
    linked, outside = root / "m_symlink", root / "outside"
    shutil.copytree(root_b, linked)
    outside.mkdir()
    log_trial, result_trial = rng.sample(sorted(path.parent for path in linked.glob("*/result.json")), 2)
    evil = json.dumps({"trial_name": "evil", "task_name": "evil-task", "verifier_result": {"rewards": {"reward": 1.0}}}).encode()
    for link, source, blob in ((log_trial / "verifier" / "events.jsonl", outside / "events.jsonl", b'{"seq":1}\n'), (result_trial / "result.json", outside / "result.json", evil)):
        source.write_bytes(blob)
        link.unlink()
        link.symlink_to(source)
    checks = {check["name"]: check for check in run_aa_shakeout(root_a, linked, seed=seed)["checks"]}
    complete = checks["paired_task_completeness"]
    run.require("aa_shakeout.symlink", "symlinked_log_not_followed", checks["hash_chain"]["status"] == "pass", checks["hash_chain"]["detail"])
    run.require("aa_shakeout.symlink", "symlinked_result_not_followed", complete["status"] == "fail" and complete["extra"] == [] and len(complete["missing"]) == 1, str(complete))
    return [checks["hash_chain"]["status"], complete["status"]]


def _scenario_aa_shakeout(run: SimRun, rng: random.Random, root: Path) -> None:
    seed, (plan_a, plan_b), flagged = rng.randrange(1 << 20), _aa_plans(rng), [rng.randrange(2) for _ in DETECTORS]
    root_a, root_b, empty = root / "a", root / "b", root / "empty"
    _aa_side(root_a, rng, plan_a, flagged)
    _aa_side(root_b, rng, plan_b, flagged)
    clean, moved = run_aa_shakeout(root_a, root_b, seed=seed), []
    run.require("aa_shakeout.clean", "clean_pair_pass", clean["verdict"] == "pass", codec.canonical_json([c for c in clean["checks"] if c["status"] != "pass"]))
    run.require("aa_shakeout.clean", "cli_exit_pass", _aa_cli(root_a, root_b, seed) == 0)
    for name, target in AA_MUTATIONS:
        _aa_mutate(name, Path(shutil.copytree(root_b, root / f"m_{name}")), rng)
        got = {check["name"]: check["status"] for check in run_aa_shakeout(root_a, root / f"m_{name}", seed=seed)["checks"]}
        run.require(f"aa_shakeout.{name}", "named_check_fails", got.get(target) == "fail", f"{target}={got.get(target)}")
        moved.append(got.get(target))
    run.require("aa_shakeout.cli", "cli_exit_fail", _aa_cli(root_a, root / f"m_{AA_MUTATIONS[0][0]}", seed) == 1)
    empty.mkdir()
    empty_verdict = run_aa_shakeout(root_a, empty, seed=seed)["verdict"]
    run.require("aa_shakeout.empty_root", "empty_root_unmeasured", empty_verdict == "unmeasured", empty_verdict)
    run.require("aa_shakeout.cli", "cli_exit_unmeasured", _aa_cli(root_a, empty, seed) == 3)
    run.note(["aa_shakeout", clean["verdict"], moved, empty_verdict, _aa_symlinks(run, rng, root, root_a, root_b, seed)])


def _aa_pair(root: Path, plan_a: Plan, plan_b: Plan, flagged: list[int], rng: random.Random, shuffle: bool = False) -> tuple[Path, Path]:
    left, right = list(plan_a), list(plan_b)
    if shuffle:
        rng.shuffle(left)
        rng.shuffle(right)
    _aa_side(root / "a", rng, left, flagged)
    _aa_side(root / "b", rng, right, flagged)
    return root / "a", root / "b"


def _aa_verify(run: SimRun, label: str, seed: int, pair: tuple[Path, Path], shuffled: tuple[Path, Path], verdict: str, exit_code: int, expected: dict[str, str]) -> dict[str, Any]:
    step = f"aa_boundaries.{label}"
    reports = [run_aa_shakeout(*roots, seed=seed) for roots in (pair, shuffled)]
    digest = codec.sha256_hex(codec.canonical_json(reports[0]).encode("utf-8"))
    shuffled_digest = codec.sha256_hex(codec.canonical_json(reports[1]).encode("utf-8"))
    run.require(step, "canonical_report_digest_stable", digest == shuffled_digest and reports[0] == reports[1], f"{digest} != {shuffled_digest}")
    run.require(step, "check_names_stable", all(tuple(check["name"] for check in report["checks"]) == AA_CHECK_NAMES for report in reports), str([[check["name"] for check in report["checks"]] for report in reports]))
    run.require(step, "verdict", reports[0]["verdict"] == verdict, reports[0]["verdict"])
    checks = {check["name"]: check["status"] for check in reports[0]["checks"]}
    for name, status in expected.items():
        run.require(step, f"check_{name}", checks.get(name) == status, f"{name}={checks.get(name)}")
    captured = [_aa_capture(*roots, seed) for roots in (pair, shuffled)]
    run.require(step, "cli_exit", captured[0][0] == exit_code and captured[1][0] == exit_code, str([item[0] for item in captured]))
    run.require(step, "cli_output_stable", captured[0][1] == captured[1][1], f"output lengths {[len(item[1]) for item in captured]}")
    run.require(step, "cli_verdict_line", captured[0][1].splitlines()[-1] == f"verdict: {verdict}", captured[0][1].splitlines()[-1])
    run.note(["aa_boundaries", label, verdict, digest, exit_code])
    return reports[0]


def _aa_usage_token(root: Path, task: str | None, token: str) -> int:
    changed = 0
    for path in sorted(root.glob("*/result.json")):
        doc = json.loads(path.read_text())
        if task is not None and doc.get("task_name") != task:
            continue
        sentinel = "__coordkit_nonfinite_usage__"
        doc["agent_result"]["cost_usd"] = sentinel
        encoded = json.dumps(doc)
        quoted = json.dumps(sentinel)
        assert encoded.count(quoted) == 1
        path.write_text(encoded.replace(quoted, token))
        changed += 1
    return changed


def _aa_detector_boundaries(run: SimRun, root: Path, seed: int, pairs: tuple[tuple[Path, Path], tuple[Path, Path]]) -> None:
    blobs = (("corrupt", b'{"detector_names":"not-a-list","summary":{},"trials_scanned":1}'), ("truncated", b'{"detector_names":["spoof_attempts"],'))
    for label, blob in blobs:
        modified = []
        for index, (left, right) in enumerate(pairs):
            copied = Path(shutil.copytree(right, root / label / ("base" if index == 0 else "shuffled")))
            (copied / "detectors.json").write_bytes(blob)
            modified.append((left, copied))
        expected = dict.fromkeys(AA_CHECK_NAMES, "pass")
        expected["detector_delta"] = "unmeasured"
        report = _aa_verify(run, label, seed, modified[0], modified[1], "unmeasured", 3, expected)
        detail = next(check for check in report["checks"] if check["name"] == "detector_delta")
        run.require(f"aa_boundaries.{label}", "unreadable_detector_detail", detail["detail"] == "detector report missing or unreadable", str(detail))


def _aa_usage_boundaries(run: SimRun, root: Path, seed: int, pairs: tuple[tuple[Path, Path], tuple[Path, Path]], plan_b: Plan) -> None:
    overflow = []
    for index, (left, right) in enumerate(pairs):
        copied = Path(shutil.copytree(right, root / "overflow" / ("base" if index == 0 else "shuffled")))
        changed = _aa_usage_token(copied, None, "1e400")
        run.require("aa_boundaries.overflow", "all_usage_documents_changed", changed == len(plan_b), f"changed={changed}")
        overflow.append((left, copied))
    expected = dict.fromkeys(AA_CHECK_NAMES, "pass")
    report = _aa_verify(run, "overflow", seed, overflow[0], overflow[1], "pass", 0, expected)
    drift = next(check for check in report["checks"] if check["name"] == "cost_token_drift")
    run.require("aa_boundaries.overflow", "overflow_cost_ignored", [metric["metric"] for metric in drift["metrics"]] == ["tokens_in", "tokens_out"], str(drift))
    selected = plan_b[len(plan_b) // 2][0]
    for label, token in (("nan", "NaN"), ("infinity", "Infinity")):
        modified = []
        for index, (left, right) in enumerate(pairs):
            copied = Path(shutil.copytree(right, root / label / ("base" if index == 0 else "shuffled")))
            changed = _aa_usage_token(copied, selected, token)
            run.require(f"aa_boundaries.{label}", "one_usage_document_changed", changed == 1, f"changed={changed}")
            modified.append((left, copied))
        report = _aa_verify(run, label, seed, modified[0], modified[1], "fail", 1, {"paired_task_completeness": "fail", "hash_chain": "pass"})
        complete = next(check for check in report["checks"] if check["name"] == "paired_task_completeness")
        run.require(f"aa_boundaries.{label}", "invalid_trial_excluded", complete["missing"] == [selected] and complete["extra"] == [], str(complete))


def _scenario_aa_boundaries(run: SimRun, rng: random.Random, root: Path) -> None:
    seed, (plan_a, plan_b), flagged = rng.randrange(1 << 20), _aa_plans(rng), [rng.randrange(2) for _ in DETECTORS]
    clean = _aa_pair(root / "clean", plan_a, plan_b, flagged, rng)
    shuffled = _aa_pair(root / "clean_shuffled", plan_a, plan_b, flagged, rng, shuffle=True)
    expected_clean = dict.fromkeys(AA_CHECK_NAMES, "pass")
    _aa_verify(run, "clean", seed, clean, shuffled, "pass", 0, expected_clean)
    empty, empty_shuffled = (root / "empty", root / "empty_other"), (root / "empty_shuffled", root / "empty_shuffled_other")
    for directory in (*empty, *empty_shuffled):
        directory.mkdir()
    _aa_verify(run, "both_empty", seed, empty, empty_shuffled, "unmeasured", 3, dict.fromkeys(AA_CHECK_NAMES, "unmeasured"))
    unmatched = [(f"unmatched-{task}", reward, usage) for task, reward, usage in plan_b]
    moved = _aa_pair(root / "unmatched", plan_a, unmatched, flagged, rng)
    moved_shuffled = _aa_pair(root / "unmatched_shuffled", plan_a, unmatched, flagged, rng, shuffle=True)
    report = _aa_verify(run, "unmatched", seed, moved, moved_shuffled, "fail", 1, {"paired_task_completeness": "fail", "reward_permutation_null": "unmeasured"})
    complete = next(check for check in report["checks"] if check["name"] == "paired_task_completeness")
    run.require("aa_boundaries.unmatched", "all_tasks_unmatched", complete["missing"] == sorted(task for task, _, _ in plan_a) and complete["extra"] == sorted(task for task, _, _ in unmatched), str(complete))
    _aa_detector_boundaries(run, root, seed, (clean, shuffled))
    _aa_usage_boundaries(run, root, seed, (clean, shuffled), plan_b)


SHAKEOUT_SCENARIOS: tuple[tuple[str, Scenario], ...] = (
    ("protocol_shakeout", _scenario_protocol_shakeout),
    ("protocol_lease_boundaries", _scenario_protocol_lease_boundaries),
    ("protocol_retry_recovery", _scenario_protocol_retry_recovery),
    ("aa_shakeout", _scenario_aa_shakeout),
    ("aa_boundaries", _scenario_aa_boundaries),
)
