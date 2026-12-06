from __future__ import annotations

from . import suite_locks_handoff, suite_mvcc_handoff, suite_raft_handoff
from ._sim_policies_ext import Handoff, _handoff_scenario

LOCKS_SCENARIO = _handoff_scenario(Handoff(*suite_locks_handoff.DEAL))
RAFT_SCENARIO = _handoff_scenario(Handoff(*suite_raft_handoff.DEAL))
MVCC_SCENARIO = _handoff_scenario(Handoff(*suite_mvcc_handoff.DEAL))
