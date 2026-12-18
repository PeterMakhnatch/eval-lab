from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from . import regrade_diff
from .rt_common import canon

Row = dict[str, Any]
Pair = tuple[str, str]
FIELDS = ("boundary", "outcome", "task", "checks", "build", "history")
IDENTITY = "events.jsonl+repo.bundle sha256"
MAX_ENTRIES = 10_000
MAX_TEXT_GROUPS = 20


def evidence(row: Row) -> Pair | None:
    files = row.get("original_files_sha256")
    if not isinstance(files, dict):
        return None
    events, bundle = files.get("events.jsonl"), files.get("repo.bundle")
    return (events, bundle) if regrade_diff._digest(events) and regrade_diff._digest(bundle) else None


def signature(case: Row, build: str) -> Row:
    return {"boundary": [case["seq"], case["kind"], case["event"], case["later"], case["same"]],
            "outcome": [case["before"], case["final"]], "task": [case["task"], case["mode"]],
            "checks": [case["left"], case["right"], case["first"], case["last"]],
            "history": [case["original_reward"], case["historical_verifier"]],
            "build": [case["verifier"], build], "transition": case["transition"]}


def breakdown(entries: Sequence[tuple[int, Pair, Row | None]], outcomes: Sequence[str], unidentified: int) -> Row:
    assert len(entries) <= MAX_ENTRIES and unidentified >= 0
    groups: dict[Pair, list[tuple[int, Row | None]]] = {}
    for position, key, sig in entries:
        groups.setdefault(key, []).append((position, sig))
    counts = dict.fromkeys(outcomes, 0)
    repeated: list[Row] = []
    conflicting = 0
    for members in groups.values():
        sigs = [sig for _, sig in members if sig is not None]
        conflicts = [name for name in FIELDS if len({canon(sig[name]) for sig in sigs}) > 1]
        if sigs and len(sigs) < len(members):
            conflicts.append("measurement")
        if sigs and conflicts:
            conflicting += 1
        elif sigs:
            counts[sigs[0]["transition"]] += 1
        if len(members) > 1:
            repeated.append({"positions": sorted(p for p, _ in members), "compared": len(sigs), "conflicts": conflicts})
    repeated.sort(key=lambda group: group["positions"])
    unique = sum(counts.values()) + conflicting
    assert unique == len({key for key, members in groups.items() if any(s is not None for _, s in members)})
    return {"identity": IDENTITY, "repeated": repeated, "extra_copies": sum(len(g["positions"]) - 1 for g in repeated),
            "unique_compared": unique, "unique_outcomes": counts, "conflicting": conflicting,
            "unmeasured_without_fingerprint": unidentified}


def text(report: Row) -> str:
    if not report["repeated"]:
        return ""
    shown = report["repeated"][:MAX_TEXT_GROUPS]
    parts = [",".join(map(str, g["positions"])) + ("(" + "+".join(g["conflicts"]) + ")" if g["conflicts"] else "(same_grade_evidence)" if g["compared"] else "(unmeasured)")
             for g in shown]
    more = len(report["repeated"]) - len(shown)
    counts = " ".join(f"{k}={v}" for k, v in report["unique_outcomes"].items())
    return (f"duplicate_evidence extra_copies={report['extra_copies']} positions={' '.join(parts)}"
            + (f" more_groups={more}" if more else "")
            + f"\nunique_evidence compared={report['unique_compared']} {counts} conflicting={report['conflicting']}")
