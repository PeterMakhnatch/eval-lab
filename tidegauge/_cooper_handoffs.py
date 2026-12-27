from __future__ import annotations

import hashlib
import json
import os
import stat
from collections import Counter
from pathlib import Path
from typing import Any

from tidegauge._cooper_witness import witness
from tidegauge.commands import cooperbench as cb

Row = dict[str, Any]
LABELS = ("sequence", "read", "bytes", "no_match", "unknown")
LIMIT = ("A match describes rendered command records. It cannot prove who wrote the patch, "
         "that a command succeeded or when another agent ran. No match does not exclude a handoff.")
ERRORS = {"missing_input", "invalid_input", "size_limit", "identity_mismatch", "unavailable",
          "indistinguishable", "invalid_trace", "invalid_patch"}


def _require(ok: object, reason: str) -> None:
    if not ok:
        raise ValueError(reason)


def _read(folder: int, name: str, budget: list[int]) -> bytes:
    try:
        handle = os.open(name, cb.FLAGS, dir_fd=folder)
    except FileNotFoundError:
        raise ValueError("missing_input") from None
    with os.fdopen(handle, "rb") as stream:
        info = os.fstat(handle)
        _require(stat.S_ISREG(info.st_mode), "invalid_input")
        _require(0 < info.st_size <= min(cb.MAX_FILE, budget[0]), "size_limit")
        budget[0] -= info.st_size
        raw = stream.read(info.st_size + 1)
        after = os.fstat(handle)
        _require(len(raw) == info.st_size == after.st_size and info.st_mtime_ns == after.st_mtime_ns, "invalid_input")
    return raw


def _parse(raw: bytes) -> Row:
    result = json.loads(raw.decode("utf-8"), object_pairs_hook=cb._unique, parse_float=cb._finite, parse_constant=cb._finite)
    if not isinstance(result, dict):
        raise ValueError("invalid_input")
    return result


def _roles(meta: Row, key: str) -> list[str]:
    repo, task, pair = key.split("/")
    features = meta.get("source_features")
    _require(type(meta.get("task_id")) is int and meta["task_id"] == int(task), "identity_mismatch")
    _require(meta.get("repo", repo) == repo, "identity_mismatch")
    _require(isinstance(features, list) and all(type(x) is int for x in features)
             and features == [int(x[1:]) for x in pair.split("_")], "identity_mismatch")
    mapping = meta.get("agent_id_mapping")
    if not isinstance(mapping, dict):
        raise ValueError("identity_mismatch")
    first, second = mapping.get("agent1"), mapping.get("agent2")
    if not isinstance(first, str) or not isinstance(second, str):
        raise ValueError("identity_mismatch")
    _require(first and second and first != second and meta.get("lead_agent") == first, "identity_mismatch")
    return [first, second]


def _messages(doc: Row, role: str) -> list[dict[str, str]]:
    team, messages = doc.get("team"), doc.get("messages")
    _require(isinstance(team, dict) and team.get("source_agent_id") == role, "identity_mismatch")
    if not isinstance(messages, list) or not 1 <= len(messages) <= 4096:
        raise ValueError("invalid_trace")
    for m in messages:
        _require(isinstance(m, dict) and isinstance(m.get("role"), str)
                 and isinstance(m.get("content"), str), "invalid_trace")
    _require(any(m["role"] == "assistant" and m["content"].startswith("[command] ") for m in messages), "invalid_trace")
    return messages


def _bundle(fd: int, case: str, budget: list[int]) -> Row:
    raw = {n: _read(fd, n, budget) for n in
           ("metadata.json", "agent1.patch", "agent2.patch", "agent1_traj.json", "agent2_traj.json")}
    roles = _roles(_parse(raw["metadata.json"]), case)
    lead, member = raw["agent1.patch"], raw["agent2.patch"]
    _require(all(len(b) > 64 and b.startswith(b"diff --git ") and b"\0" not in b for b in (lead, member)), "invalid_patch")
    _require(lead != member, "indistinguishable")
    traces = [_messages(_parse(raw[f"agent{i}_traj.json"]), role) for i, role in enumerate(roles, 1)]
    evidence = witness(traces[0], traces[1], lead, member)
    assert evidence["label"] in LABELS[:-1]
    return dict(**evidence, reason=None, member_bytes=len(member),
                sha256={k: hashlib.sha256(v).hexdigest() for k, v in raw.items()})


def _case(root: Path, row: Row, budget: list[int]) -> Row:
    case_id = row["case_id"]
    info = dict(case_id=case_id, receipt_sha256=row["sha256"], method=row["method"])
    try:
        repo, task, pair = case_id.split("/")
        with cb._directory(root) as top, cb._directory(repo, top) as project, \
                cb._directory(task, project) as job, cb._directory(pair, job) as fd:
            return info | _bundle(fd, case_id, budget)
    except (OSError, ValueError, OverflowError, RecursionError, RuntimeError) as exc:
        msg = str(exc)
        reason = msg if msg in ERRORS else "invalid_input"
        return info | dict(reason=reason, label="unknown", indices=None, first_output=None)


def audit(path: Path, run: Row) -> Row:
    root = path if path.absolute().name == "coop" else path / "coop"
    eligible = [row for row in run["records"] if row["outcome"] == "pass"]
    assert len(eligible) == run["outcomes"]["pass"] <= cb.MAX_CASES
    budget = [512 << 20]
    rows = [_case(root, row, budget) for row in eligible]
    counts = Counter(r["label"] for r in rows)
    reasons = Counter(r["reason"] for r in rows if r["reason"])
    assert sum(counts[k] for k in LABELS) == len(eligible)
    assert reasons.total() == counts["unknown"]
    return dict(eligible=len(eligible), counts={k: counts[k] for k in LABELS}, records=rows,
                reasons=dict(sorted(reasons.items())))


def describe(runs: list[Row]) -> str:
    lines = ["Member patch in the lead's saved command records",
             "Sequence requires a shared write and read, then an apply command and a display of the final lead patch.",
             "Read and bytes require the complete member patch but do not establish the full sequence."]
    for i, run in enumerate(runs, 1):
        section = run["handoffs"]
        counts = section["counts"]
        lines.append(f"Run {i}   {section['eligible']} passes   sequence {counts['sequence']}   "
                     f"read {counts['read']}   bytes {counts['bytes']}   "
                     f"no match {counts['no_match']}   unknown {counts['unknown']}")
        if section["reasons"]:
            lines.append("  " + "   ".join(f"{k} {v}" for k, v in section["reasons"].items()))
    return "\n".join([*lines, "", LIMIT])
