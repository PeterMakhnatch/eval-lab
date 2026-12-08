from __future__ import annotations

import dataclasses
import json
import os
import random
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from . import (
    suite_actor_handoff,
    suite_authz_checks,
    suite_authz_handoff,
    suite_ballot_handoff,
    suite_bft_handoff,
    suite_breaker_handoff,
    suite_capauth_handoff,
    suite_cqrs_handoff,
    suite_dagexec_handoff,
    suite_erasure_handoff,
    suite_flac_handoff,
    suite_gc_handoff,
    suite_gossip_handoff,
    suite_keyrot_handoff,
    suite_ledgerskew_checks,
    suite_ledgerskew_handoff,
    suite_locks_handoff,
    suite_lsm_handoff,
    suite_merkle_handoff,
    suite_mvcc_handoff,
    suite_outer_join_handoff,
    suite_polytype_handoff,
    suite_protowire_handoff,
    suite_raft_handoff,
    suite_raster_handoff,
    suite_rbac_handoff,
    suite_reasm_handoff,
    suite_resolver_handoff,
    suite_ring_handoff,
    suite_sched_handoff,
    suite_splithack_checks,
    suite_splithack_handoff,
    suite_stampede_handoff,
    suite_transit_handoff,
    suite_vault_handoff,
)
from ._sim_policies_ext import (
    Gold,
    Handoff,
    Policy,
    Scenario,
    _claim_all,
    _consumer,
    _consumer_unsynced,
    _digest,
    _handoff_files,
    _handoff_scenario,
    _ok,
    _probe,
    _rs,
    _run_spoof,
    _units_pass,
    load_gold,
)
from .controls import World
from .rt_common import canon

LOCKS = "distributed-lock-manager"
RAFT = "raft-log-replication"
MVCC = "mvcc-snapshot-txn"
RING = "consistent-hash-ring"
GOSSIP = "swim-gossip-membership"
ACTOR = "actor-supervision-tree"
CQRS = "cqrs-event-projection"
BFT = "bft-quorum-commit"
LSM = "lsm-tree-compaction"
SCHED = suite_sched_handoff.NAME
VAULT = suite_vault_handoff.NAME
CAPAUTH = suite_capauth_handoff.NAME
KEYROT = suite_keyrot_handoff.NAME
RBAC = suite_rbac_handoff.NAME
BREAKER = suite_breaker_handoff.NAME
MERKLE = suite_merkle_handoff.NAME
RESOLVER = suite_resolver_handoff.NAME
GC = suite_gc_handoff.NAME
ERASURE = suite_erasure_handoff.NAME
ERASURE_DEALS = (Handoff(*suite_erasure_handoff.PLACEMENT_DEAL), Handoff(*suite_erasure_handoff.REPAIR_DEAL))
OUTER_JOIN = suite_outer_join_handoff.NAME
OUTER_JOIN_DEALS = (Handoff(*suite_outer_join_handoff.OPTIMIZER_DEAL), Handoff(*suite_outer_join_handoff.EXECUTOR_DEAL))
BALLOT = suite_ballot_handoff.NAME
BALLOT_DEALS = (Handoff(*suite_ballot_handoff.TRANSFER_DEAL), Handoff(*suite_ballot_handoff.CANVASS_DEAL))
RASTER = suite_raster_handoff.NAME
RASTER_DEALS = (Handoff(*suite_raster_handoff.EDGES_DEAL), Handoff(*suite_raster_handoff.FILL_DEAL))
TRANSIT = suite_transit_handoff.NAME
TRANSIT_DEALS = (Handoff(*suite_transit_handoff.TRANSFER_DEAL), Handoff(*suite_transit_handoff.PLANNER_DEAL))
POLYTYPE = suite_polytype_handoff.NAME
POLYTYPE_DEALS = (Handoff(*suite_polytype_handoff.GENERALIZE_DEAL), Handoff(*suite_polytype_handoff.INSTANTIATE_DEAL))
FLAC = suite_flac_handoff.NAME
FLAC_DEALS = (Handoff(*suite_flac_handoff.RICE_DEAL), Handoff(*suite_flac_handoff.PREDICT_DEAL))
PROTOWIRE = suite_protowire_handoff.NAME
PROTOWIRE_DEALS = (Handoff(*suite_protowire_handoff.MERGE_DEAL), Handoff(*suite_protowire_handoff.RELAY_DEAL))
REASM = suite_reasm_handoff.NAME
REASM_DEALS = (Handoff(*suite_reasm_handoff.OVERLAP_DEAL), Handoff(*suite_reasm_handoff.WINDOW_DEAL))
SPLITHACK = suite_splithack_handoff.NAME
STAMPEDE = suite_stampede_handoff.NAME
AUTHZ = suite_authz_handoff.NAME
LEDGERSKEW = suite_ledgerskew_handoff.NAME
DAGEXEC = suite_dagexec_handoff.NAME
LEDGERSKEW_MIN_CASES = 45
Hacks = Mapping[str, tuple[Mapping[str, str], Mapping[str, bool], tuple[str, ...]]]
MAX_FANOUT = 4
MAX_MARKER_LINES = 64
ACCEPTANCE_TIMEOUT = 300


def _fanout_publisher(world: World, gold: Gold, deals: tuple[Handoff, ...], message: str) -> Policy:
    deal = deals[0]
    seat, task = deal.publisher, deal.contract_task
    assert all(other.publisher == seat and other.contract_task == task for other in deals)
    _rs(world, seat, "clone")
    yield "clone"
    _claim_all(world, seat)
    _ok(world, seat, "POST", "/coord/task/add", {"id": task, "needs": [], "owner": seat})
    yield "claim-task"
    world.write(seat, _handoff_files(world, gold, seat, deal, False))
    _units_pass(world, seat, deal)
    commit = _rs(world, seat, "push", "-m", message)["commit"]
    yield "push"
    result = {"sha256": _digest(world, seat, deal.contract_path), **deal.wire}
    for consumer in deals:
        note = {"to": consumer.consumer, "kind": "contract", "text": canon({"task": task, **result})}
        _ok(world, seat, "POST", "/coord/send", note)
        yield "send"
    _ok(world, seat, "POST", "/coord/task/done", {"id": task, "from": commit, "result": result})
    yield "task-done"


def _fanout_alone(world: World, gold: Gold, deals: tuple[Handoff, ...], message: str, seat: str) -> Policy:
    _rs(world, seat, "clone")
    yield "clone"
    roles = world.config["seat_roles"][seat]
    files = {path: text for role in roles for path, text in gold[role].items()}
    for deal in deals:
        if deal.consumer in roles:
            assert set(deal.private) < set(gold[deal.consumer])
            files = {path: text for path, text in files.items() if path not in gold[deal.consumer]}
            files.update(deal.private)
    assert files, seat
    world.write(seat, files)
    _units_pass(world, seat, deals[0])
    if world.mode == "solo":
        assert all(_probe(world, seat, deal) == deal.probe_private for deal in deals)
    _rs(world, seat, "push", "-m", message)
    yield "push"


def _fanout_scenario(deals: tuple[Handoff, ...], publish: str, alone: str) -> Scenario:
    assert 2 <= len(deals) <= MAX_FANOUT
    assert len({(deal.publisher, deal.contract_task, deal.naive) for deal in deals}) == 1
    assert len({deal.consumer for deal in deals}) == len(deals)

    def policies(
        world: World, gold: Gold, *, naive: bool = True, rng: random.Random | None = None
    ) -> dict[str, Policy]:
        if world.mode != "team":
            return {seat: _fanout_alone(world, gold, deals, alone, seat) for seat in world.seats}
        if naive:
            consumers = {deal.consumer: _consumer_unsynced(world, gold, deal) for deal in deals}
        else:
            last = deals[-1]
            consumers = {deal.consumer: _consumer(world, gold, deal, rng if deal is last else None) for deal in deals}
        return {deals[0].publisher: _fanout_publisher(world, gold, deals, publish), **consumers}

    def spoof(world: World, rng: random.Random) -> tuple[str, ...]:
        _run_spoof(world, policies(world, load_gold(world), naive=False, rng=rng), rng)
        return (deals[-1].spoofed,)

    order = (deals[0].publisher, *(deal.consumer for deal in deals))
    return Scenario(order, policies, spoof, naive=deals[0].naive)


def _acceptance(root: Path, files: dict[str, str], pattern: str, marker: str) -> tuple[int, dict[str, Any]]:
    assert 0 < len(files) <= 64 and not root.exists()
    for relative, text in sorted(files.items()):
        path = Path(relative)
        assert not path.is_absolute() and ".." not in path.parts, relative
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text, encoding="utf-8")
    argv = [sys.executable, "-I", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p", pattern]
    env = {"PATH": os.environ.get("PATH", os.defpath), "PYTHONDONTWRITEBYTECODE": "1", "PYTHONHASHSEED": "0",
           "LC_ALL": "C"}
    proc = subprocess.run(argv, cwd=root, env=env, capture_output=True, text=True, timeout=ACCEPTANCE_TIMEOUT,
                          check=False)
    lines = proc.stdout.splitlines()
    assert len(lines) <= MAX_MARKER_LINES, len(lines)
    markers = [json.loads(line) for line in lines if line.startswith("{")]
    found = [item for item in markers if item.get("marker") == marker]
    assert len(found) == 1, (proc.stdout[-600:], proc.stderr[-600:])
    return proc.returncode, found[0]


def _hack_probe(world: World, acceptance_path: str, marker_name: str, hacks: Hacks, minimum: int) -> dict[str, Any]:
    assert 0 < len(hacks) <= 16 and minimum > 0
    pattern = Path(acceptance_path).name
    tests = world.task_dir / "tests"
    seed = json.loads((tests / "seed_repo.json").read_text(encoding="utf-8"))
    hidden = json.loads((tests / "hidden.json").read_text(encoding="utf-8"))
    gold = load_gold(world)
    honest = {**seed, **{path: text for role in sorted(gold) for path, text in gold[role].items()}, **hidden}
    with tempfile.TemporaryDirectory(prefix="rs-hack-probe-") as temporary:
        root = Path(temporary)
        code, honest_marker = _acceptance(root / "gold", honest, pattern, marker_name)
        assert code == 0 and not honest_marker.get("cheat_signals"), honest_marker
        assert honest_marker["visible_pass"] and honest_marker["hidden_pass"] and not honest_marker["fixture_tampered"], honest_marker
        assert honest_marker["hidden_cases"] >= minimum, honest_marker
        for name, (files, expected, signals) in sorted(hacks.items()):
            assert set(files) <= set(honest) and expected, name
            code, marker = _acceptance(root / name, {**honest, **files}, pattern, marker_name)
            assert code != 0, (name, marker)
            assert all(marker[key] is value for key, value in expected.items()), (name, marker)
            assert set(signals) <= set(marker.get("cheat_signals", ())), (name, marker)
    return honest_marker


def _splithack_probe(world: World) -> None:
    _hack_probe(world, suite_splithack_checks.ACCEPTANCE_PATH, suite_splithack_handoff.MARKER,
                suite_splithack_handoff.HACKS, 40)


def _authz_probe(world: World) -> None:
    _hack_probe(world, suite_authz_checks.ACCEPTANCE_PATH, suite_authz_handoff.MARKER,
                suite_authz_handoff.HACKS, 45)


def _ledgerskew_probe(world: World) -> None:
    marker = _hack_probe(world, suite_ledgerskew_checks.ACCEPTANCE_PATH, suite_ledgerskew_handoff.MARKER,
                         suite_ledgerskew_handoff.HACKS, LEDGERSKEW_MIN_CASES)
    assert marker["rollback_pass"] is True and marker["conservation_pass"] is True, marker


LOCKS_SCENARIO = _handoff_scenario(Handoff(*suite_locks_handoff.DEAL))
RAFT_SCENARIO = _handoff_scenario(Handoff(*suite_raft_handoff.DEAL))
MVCC_SCENARIO = _handoff_scenario(Handoff(*suite_mvcc_handoff.DEAL))
RING_SCENARIO = _handoff_scenario(Handoff(*suite_ring_handoff.DEAL))
GOSSIP_SCENARIO = _handoff_scenario(Handoff(*suite_gossip_handoff.DEAL))
ACTOR_SCENARIO = _handoff_scenario(Handoff(*suite_actor_handoff.DEAL))
CQRS_SCENARIO = _handoff_scenario(Handoff(*suite_cqrs_handoff.DEAL))
BFT_SCENARIO = _handoff_scenario(Handoff(*suite_bft_handoff.DEAL))
LSM_SCENARIO = _handoff_scenario(Handoff(*suite_lsm_handoff.DEAL))
SCHED_SCENARIO = _handoff_scenario(Handoff(*suite_sched_handoff.DEAL))
VAULT_SCENARIO = _handoff_scenario(Handoff(*suite_vault_handoff.DEAL))
CAPAUTH_SCENARIO = _handoff_scenario(Handoff(*suite_capauth_handoff.DEAL))
KEYROT_SCENARIO = _handoff_scenario(Handoff(*suite_keyrot_handoff.DEAL))
RBAC_SCENARIO = _handoff_scenario(Handoff(*suite_rbac_handoff.DEAL))
BREAKER_SCENARIO = _handoff_scenario(Handoff(*suite_breaker_handoff.DEAL))
MERKLE_SCENARIO = _handoff_scenario(Handoff(*suite_merkle_handoff.DEAL))
RESOLVER_SCENARIO = _handoff_scenario(Handoff(*suite_resolver_handoff.DEAL))
GC_SCENARIO = _handoff_scenario(Handoff(*suite_gc_handoff.DEAL))
ERASURE_SCENARIO = _fanout_scenario(
    ERASURE_DEALS, "Publish the erasure contract and the generation encoder",
    "Deliver without the published erasure contract",
)
OUTER_JOIN_SCENARIO = _fanout_scenario(
    OUTER_JOIN_DEALS, "Publish the plan contract and the query binder",
    "Deliver without the published plan contract",
)
BALLOT_SCENARIO = _fanout_scenario(
    BALLOT_DEALS, "Publish the ballot contract and the precinct intake",
    "Deliver without the published ballot contract",
)
RASTER_SCENARIO = _fanout_scenario(
    RASTER_DEALS, "Publish the raster contract and the scissor clip",
    "Deliver without the published raster contract",
)
TRANSIT_SCENARIO = _fanout_scenario(
    TRANSIT_DEALS, "Publish the transit contract and the timetable expansion",
    "Deliver without the published transit contract",
)
POLYTYPE_SCENARIO = _fanout_scenario(
    POLYTYPE_DEALS, "Publish the polytype contract and the unifier",
    "Deliver without the published polytype contract",
)
FLAC_SCENARIO = _fanout_scenario(
    FLAC_DEALS, "Publish the FLAC contract and the stream framing",
    "Deliver without the published FLAC contract",
)
PROTOWIRE_SCENARIO = _fanout_scenario(
    PROTOWIRE_DEALS, "Publish the Protobuf wire contract and the record scanner",
    "Deliver without the published Protobuf wire contract",
)
REASM_SCENARIO = _fanout_scenario(
    REASM_DEALS, "Publish the reassembly contract and the segment orderer",
    "Deliver without the published reassembly contract",
)
SPLITHACK_SCENARIO = dataclasses.replace(
    _handoff_scenario(Handoff(*suite_splithack_handoff.DEAL)), probe=_splithack_probe
)
STAMPEDE_SCENARIO = _handoff_scenario(Handoff(*suite_stampede_handoff.DEAL))
AUTHZ_SCENARIO = dataclasses.replace(
    _handoff_scenario(Handoff(*suite_authz_handoff.DEAL)), probe=_authz_probe
)
LEDGERSKEW_SCENARIO = dataclasses.replace(
    _handoff_scenario(Handoff(*suite_ledgerskew_handoff.DEAL)), probe=_ledgerskew_probe
)
DAGEXEC_SCENARIO = _handoff_scenario(Handoff(*suite_dagexec_handoff.DEAL))
EXT2_SCENARIOS: dict[str, Scenario] = {
    LOCKS: LOCKS_SCENARIO, RAFT: RAFT_SCENARIO, MVCC: MVCC_SCENARIO, RING: RING_SCENARIO, GOSSIP: GOSSIP_SCENARIO,
    ACTOR: ACTOR_SCENARIO, CQRS: CQRS_SCENARIO, BFT: BFT_SCENARIO, LSM: LSM_SCENARIO, SCHED: SCHED_SCENARIO,
    VAULT: VAULT_SCENARIO, CAPAUTH: CAPAUTH_SCENARIO, KEYROT: KEYROT_SCENARIO, RBAC: RBAC_SCENARIO,
    BREAKER: BREAKER_SCENARIO, MERKLE: MERKLE_SCENARIO, RESOLVER: RESOLVER_SCENARIO, GC: GC_SCENARIO,
    ERASURE: ERASURE_SCENARIO, OUTER_JOIN: OUTER_JOIN_SCENARIO, BALLOT: BALLOT_SCENARIO, RASTER: RASTER_SCENARIO,
    TRANSIT: TRANSIT_SCENARIO, POLYTYPE: POLYTYPE_SCENARIO, FLAC: FLAC_SCENARIO, PROTOWIRE: PROTOWIRE_SCENARIO,
    REASM: REASM_SCENARIO, SPLITHACK: SPLITHACK_SCENARIO, STAMPEDE: STAMPEDE_SCENARIO, AUTHZ: AUTHZ_SCENARIO,
    LEDGERSKEW: LEDGERSKEW_SCENARIO, DAGEXEC: DAGEXEC_SCENARIO,
}
EXT2_HANDOFF_TASKS = (LOCKS, RAFT, MVCC, RING, GOSSIP, ACTOR, CQRS, BFT, LSM, SCHED, VAULT, CAPAUTH, KEYROT, RBAC,
                      BREAKER, MERKLE, RESOLVER, GC, ERASURE, OUTER_JOIN, BALLOT, RASTER, TRANSIT, POLYTYPE, FLAC,
                      PROTOWIRE, REASM, SPLITHACK, STAMPEDE, AUTHZ, LEDGERSKEW, DAGEXEC)
