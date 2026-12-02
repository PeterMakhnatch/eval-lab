from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

from .barriers import BarrierStore, ReviewGateStore
from .claims import PathClaimTable
from .codec import Reject
from .idempotency import IdempotencyCache
from .inbox import InboxStore
from .ratelimit import TokenBucket
from .rfc4299 import export_agent_system_bundle, export_system_snapshot, redact_value
from .sagas import SagaLedger
from .server import CoordConfig, CoordWorld
from .tasks import TaskDagStore

if TYPE_CHECKING:
    from .shakeout import run_aa_shakeout, run_protocol_shakeout

__all__ = [
    "BarrierStore", "CoordConfig", "CoordWorld", "IdempotencyCache", "InboxStore", "PathClaimTable", "Reject", "ReviewGateStore", "SagaLedger", "TaskDagStore", "TokenBucket",
    "export_agent_system_bundle", "export_system_snapshot", "redact_value", "run_aa_shakeout", "run_protocol_shakeout",
]
LAZY_NAMES = ("run_aa_shakeout", "run_protocol_shakeout")


def __getattr__(name: str) -> Any:
    if name not in LAZY_NAMES:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(importlib.import_module(f"{__name__}.shakeout"), name)
