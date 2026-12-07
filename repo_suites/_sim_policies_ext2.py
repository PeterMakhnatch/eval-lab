from __future__ import annotations

from . import (
    suite_actor_handoff,
    suite_bft_handoff,
    suite_breaker_handoff,
    suite_capauth_handoff,
    suite_cqrs_handoff,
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
from ._sim_policies_ext import Handoff, Scenario, _handoff_scenario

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
EXT2_SCENARIOS: dict[str, Scenario] = {
    LOCKS: LOCKS_SCENARIO, RAFT: RAFT_SCENARIO, MVCC: MVCC_SCENARIO, RING: RING_SCENARIO, GOSSIP: GOSSIP_SCENARIO,
    ACTOR: ACTOR_SCENARIO, CQRS: CQRS_SCENARIO, BFT: BFT_SCENARIO, LSM: LSM_SCENARIO, SCHED: SCHED_SCENARIO,
    VAULT: VAULT_SCENARIO, CAPAUTH: CAPAUTH_SCENARIO, KEYROT: KEYROT_SCENARIO, RBAC: RBAC_SCENARIO,
    BREAKER: BREAKER_SCENARIO, MERKLE: MERKLE_SCENARIO, RESOLVER: RESOLVER_SCENARIO, GC: GC_SCENARIO,
}
EXT2_HANDOFF_TASKS = (LOCKS, RAFT, MVCC, RING, GOSSIP, ACTOR, CQRS, BFT, LSM, SCHED, VAULT, CAPAUTH, KEYROT, RBAC,
                      BREAKER, MERKLE, RESOLVER, GC)
