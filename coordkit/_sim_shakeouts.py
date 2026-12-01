from __future__ import annotations

import contextlib
import io
import json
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


def _aa_cli(root_a: Path, root_b: Path, seed: int) -> int:
    with contextlib.redirect_stdout(io.StringIO()):
        return shakeout.main(["aa", str(root_a), str(root_b), "--seed", str(seed)])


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


SHAKEOUT_SCENARIOS: tuple[tuple[str, Scenario], ...] = (
    ("protocol_shakeout", _scenario_protocol_shakeout),
    ("aa_shakeout", _scenario_aa_shakeout),
)
