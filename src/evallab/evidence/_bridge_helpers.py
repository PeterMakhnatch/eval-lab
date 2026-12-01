from __future__ import annotations

import json
import subprocess
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from muster.model import InputError as MusterInputError
from muster.regrade import run_regrade
from worldwatch.audit import run_audit
from worldwatch.model import InputError

from ._multiagent_io import safe_finite_float

_SUBPROCESS_TIMEOUT_SEC = 120.0


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class BridgeTidegaugeAudit(_StrictModel):
    available: bool
    error: str | None = None
    stall_seconds: float
    arms: list[dict[str, Any]] = Field(default_factory=list)
    counts: dict[str, int] = Field(default_factory=dict)
    worst: str | None = None
    findings: list[dict[str, Any]] = Field(default_factory=list)


class BridgeMusterRegrade(_StrictModel):
    available: bool
    reason: str | None = None
    trials: int = 0
    counts: dict[str, int] = Field(default_factory=dict)
    trials_with_late_actions: int = 0
    chain_checked: int = 0
    chain_failures: int = 0


_RegradeIndex = tuple[
    dict[str, dict[str, Any]],
    dict[str, dict[str, Any]],
    dict[tuple[str, str], dict[str, Any]],
]


def _run_json_tool(
    module: str, args: list[str], *, ok_codes: tuple[int, ...] = (0,)
) -> tuple[dict[str, Any] | None, str | None]:
    cmd = [sys.executable, "-m", module, *args]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=False,
            timeout=_SUBPROCESS_TIMEOUT_SEC,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"{module}: {type(exc).__name__}: {exc}"
    stdout = proc.stdout.strip()
    stderr = proc.stderr.strip()
    if proc.returncode not in ok_codes:
        return None, stderr or stdout or f"{module} exited {proc.returncode}"
    if not stdout:
        return None, stderr or f"{module} produced no JSON output"
    try:
        parsed = json.loads(stdout)
    except ValueError as exc:
        return None, f"{module} returned invalid JSON: {exc}"
    if not isinstance(parsed, dict):
        return None, f"{module} JSON root is not an object"
    return parsed, None


def _run_tidegauge_audit(
    target: Path, stall_seconds: float, *, split: bool = False
) -> BridgeTidegaugeAudit:
    try:
        doc = run_audit([str(target)], split=split, stall_seconds=stall_seconds)
    except InputError as exc:
        error = f"worldwatch.audit: {type(exc).__name__}: {exc}"
        if not target.is_dir():
            return BridgeTidegaugeAudit(
                available=False, error=error, stall_seconds=stall_seconds
            )
        finding = {
            "code": "audit-input-error",
            "severity": "error",
            "arm": target.name,
            "message": error,
            "evidence": {},
            "fix": "Remove unsafe input paths and rerun the audit.",
        }
        return BridgeTidegaugeAudit(
            available=True,
            error=error,
            stall_seconds=stall_seconds,
            counts={"error": 1, "warn": 0, "note": 0},
            worst="error",
            findings=[finding],
        )
    except OSError as exc:
        error = f"worldwatch.audit: {type(exc).__name__}: {exc}"
        return BridgeTidegaugeAudit(available=False, error=error, stall_seconds=stall_seconds)
    options = doc.get("options") or {}
    return BridgeTidegaugeAudit(
        available=True,
        stall_seconds=safe_finite_float(options.get("stall_seconds")) or stall_seconds,
        arms=list(doc.get("arms") or []),
        counts={str(k): int(v) for k, v in (doc.get("counts") or {}).items()},
        worst=doc.get("worst"),
        findings=list(doc.get("findings") or []),
    )


def _run_muster_regrade(
    target: Path, task_root: Path | None
) -> tuple[BridgeMusterRegrade, _RegradeIndex]:
    try:
        doc = run_regrade(target, task_root)
    except (MusterInputError, OSError) as exc:
        reason = f"muster.regrade: {type(exc).__name__}: {exc}"
        return BridgeMusterRegrade(available=False, reason=reason), ({}, {}, {})
    if not isinstance(doc.get("rows"), list):
        return BridgeMusterRegrade(available=False, reason="no regrade rows"), ({}, {}, {})
    rows = [r for r in doc["rows"] if isinstance(r, dict)]
    by_path: dict[str, dict[str, Any]] = {}
    by_name: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_pair: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        raw_path = row.get("trial_dir") or row.get("path")
        if isinstance(raw_path, str) and raw_path:
            by_path[Path(raw_path).resolve().as_posix()] = row
        tname = str(row.get("trial") or "")
        ttask = str(row.get("task") or "").lower()
        by_name[tname].append(row)
        by_pair[(tname, ttask)].append(row)
    uniq_name = {k: v[0] for k, v in by_name.items() if len(v) == 1}
    uniq_pair = {k: v[0] for k, v in by_pair.items() if len(v) == 1}
    summary = BridgeMusterRegrade(
        available=True,
        trials=int(doc.get("trials", len(rows))),
        counts={str(k): int(v) for k, v in (doc.get("counts") or {}).items()},
        trials_with_late_actions=int(doc.get("trials_with_late_actions", 0)),
        chain_checked=int(doc.get("chain_checked", 0)),
        chain_failures=int(doc.get("chain_failures", 0)),
    )
    return summary, (by_path, uniq_name, uniq_pair)
