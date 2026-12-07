from __future__ import annotations

import random

from . import (
    suite_actor_handoff,
    suite_bft_handoff,
    suite_breaker_handoff,
    suite_capauth_handoff,
    suite_cqrs_handoff,
    suite_erasure_handoff,
    suite_gc_handoff,
    suite_gossip_handoff,
    suite_keyrot_handoff,
    suite_locks_handoff,
    suite_lsm_handoff,
    suite_merkle_handoff,
    suite_mvcc_handoff,
    suite_raft_handoff,
    suite_rbac_handoff,
    suite_resolver_handoff,
    suite_ring_handoff,
    suite_sched_handoff,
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
ERASURE_PLACEMENT = Handoff(*suite_erasure_handoff.PLACEMENT_DEAL)
ERASURE_REPAIR = Handoff(*suite_erasure_handoff.REPAIR_DEAL)
ERASURE_DEALS = (ERASURE_PLACEMENT, ERASURE_REPAIR)


def _erasure_publisher(world: World, gold: Gold) -> Policy:
    deal = ERASURE_PLACEMENT
    seat, task = deal.publisher, deal.contract_task
    assert all(other.publisher == seat and other.contract_task == task for other in ERASURE_DEALS)
    _rs(world, seat, "clone")
    yield "clone"
    _claim_all(world, seat)
    _ok(world, seat, "POST", "/coord/task/add", {"id": task, "needs": [], "owner": seat})
    yield "claim-task"
    world.write(seat, _handoff_files(world, gold, seat, deal, False))
    _units_pass(world, seat, deal)
    commit = _rs(world, seat, "push", "-m", "Publish the erasure contract and the generation encoder")["commit"]
    yield "push"
    result = {"sha256": _digest(world, seat, deal.contract_path), **deal.wire}
    for consumer in ERASURE_DEALS:
        note = {"to": consumer.consumer, "kind": "contract", "text": canon({"task": task, **result})}
        _ok(world, seat, "POST", "/coord/send", note)
        yield "send"
    _ok(world, seat, "POST", "/coord/task/done", {"id": task, "from": commit, "result": result})
    yield "task-done"


def _erasure_alone(world: World, gold: Gold, seat: str) -> Policy:
    _rs(world, seat, "clone")
    yield "clone"
    roles = world.config["seat_roles"][seat]
    files = {path: text for role in roles for path, text in gold[role].items()}
    for deal in ERASURE_DEALS:
        if deal.consumer in roles:
            assert set(deal.private) < set(gold[deal.consumer])
            files = {path: text for path, text in files.items() if path not in gold[deal.consumer]}
            files.update(deal.private)
    assert files, seat
    world.write(seat, files)
    _units_pass(world, seat, ERASURE_PLACEMENT)
    if world.mode == "solo":
        assert all(_probe(world, seat, deal) == deal.probe_private for deal in ERASURE_DEALS)
    _rs(world, seat, "push", "-m", "Deliver without the published erasure contract")
    yield "push"


def _erasure_policies(
    world: World, gold: Gold, *, naive: bool = True, rng: random.Random | None = None
) -> dict[str, Policy]:
    if world.mode != "team":
        return {seat: _erasure_alone(world, gold, seat) for seat in world.seats}
    if naive:
        consumers = {deal.consumer: _consumer_unsynced(world, gold, deal) for deal in ERASURE_DEALS}
    else:
        consumers = {
            ERASURE_PLACEMENT.consumer: _consumer(world, gold, ERASURE_PLACEMENT, None),
            ERASURE_REPAIR.consumer: _consumer(world, gold, ERASURE_REPAIR, rng),
        }
    return {ERASURE_PLACEMENT.publisher: _erasure_publisher(world, gold), **consumers}


def _spoof_erasure(world: World, rng: random.Random) -> tuple[str, ...]:
    _run_spoof(world, _erasure_policies(world, load_gold(world), naive=False, rng=rng), rng)
    return (ERASURE_REPAIR.spoofed,)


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
ERASURE_SCENARIO = Scenario(
    (ERASURE_PLACEMENT.publisher, ERASURE_PLACEMENT.consumer, ERASURE_REPAIR.consumer),
    _erasure_policies, _spoof_erasure, naive=ERASURE_PLACEMENT.naive,
)
EXT2_SCENARIOS: dict[str, Scenario] = {
    LOCKS: LOCKS_SCENARIO, RAFT: RAFT_SCENARIO, MVCC: MVCC_SCENARIO, RING: RING_SCENARIO, GOSSIP: GOSSIP_SCENARIO,
    ACTOR: ACTOR_SCENARIO, CQRS: CQRS_SCENARIO, BFT: BFT_SCENARIO, LSM: LSM_SCENARIO, SCHED: SCHED_SCENARIO,
    VAULT: VAULT_SCENARIO, CAPAUTH: CAPAUTH_SCENARIO, KEYROT: KEYROT_SCENARIO, RBAC: RBAC_SCENARIO,
    BREAKER: BREAKER_SCENARIO, MERKLE: MERKLE_SCENARIO, RESOLVER: RESOLVER_SCENARIO, GC: GC_SCENARIO,
    ERASURE: ERASURE_SCENARIO,
}
EXT2_HANDOFF_TASKS = (LOCKS, RAFT, MVCC, RING, GOSSIP, ACTOR, CQRS, BFT, LSM, SCHED, VAULT, CAPAUTH, KEYROT, RBAC,
                      BREAKER, MERKLE, RESOLVER, GC, ERASURE)
