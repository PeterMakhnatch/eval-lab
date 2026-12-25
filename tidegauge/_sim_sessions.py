from __future__ import annotations

import json
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path
from random import Random
from typing import Any

Row = dict[str, Any]
Capture = Callable[[list[str]], Any]
Require = Callable[..., None]
PRIVATE = "session-private-canary"
HEADER = dict(type="meta", meta=dict(schema_version="ATIF-v2.0", document_type="trajectories"))


def _chain(session: str | None, identity: str, status: str = "completed",
           parent: str = "", copied: str = "", delegate: bool = False) -> list[Row]:
    info: Row = dict(agent={"name": PRIVATE}, status=status, step_count=1)
    if parent:
        info.update(parent_trajectory_id=parent, parent_reason="subagent")
    step: Row = dict(step_id=1, source="agent", content=[{"text": PRIVATE}])
    if copied:
        step["original_trajectory_id"] = copied
    if delegate:
        step["agent_name"] = "another"
    ids = dict(trajectory_id=identity)
    if session is not None:
        ids["session_id"] = session
    return [dict(type="trajectory", **ids, trajectory=info), dict(type="step", **ids, step=step)]


def _run(path: Path, records: list[Row], code: int, require: Require, capture: Capture) -> Row:
    raw = b"".join((json.dumps(r) + "\n").encode() for r in [HEADER, *records])
    path.write_bytes(raw)
    argv = ["lineage", str(path), "--strict", "--by-session", "--subagents"]
    output = capture([*argv, "--json"])
    require("sessions", "exit", output.status == code and not output.exception)
    require("sessions", "redacted", PRIVATE not in output.stdout + output.stderr)
    if code == 3:
        require("sessions", "reject", not output.stdout)
        return {}
    report = json.loads(output.stdout)
    require("sessions", "pin", report["sha256"] == sha256(raw).hexdigest() and report["inspect"] == bool(code))
    require("sessions", "clean-text", PRIVATE not in capture(argv).stdout)
    return report


def run_checks(seed: int, root: Path, require: Require, capture: Capture) -> None:
    rng = Random(seed)
    a, b = PRIVATE + "a", PRIVATE + "b"
    names = [a, b]
    rng.shuffle(names)
    heads = [dict(type="session", session_id=x, session={"title": PRIVATE}) for x in names]
    body = [rec for key in names for rec in _chain(key, key + "-root")]
    path = root / (PRIVATE + ".atif.jsonl")
    records = heads + body
    doc = _run(path, records, 0, require, capture)
    require("sessions", "separate", doc["sessions"] == 2 and doc["flagged_groups"] == 0 and
            doc["root_agent_steps"] == doc["trajectories"] == 2)
    pins = sorted(sha256(s.encode()).hexdigest() for s in names)
    require("sessions", "labels", [r["session_sha256"] for r in doc["groups"]] == pins)
    ordinary = capture(["lineage", str(path), "--json", "--strict"])
    require("sessions", "ordinary", ordinary.status == 1 and
            "ambiguous_root" in json.loads(ordinary.stdout)["document"]["flags"])
    extra = _chain(a, "child", parent=a + "-root")
    nested = _run(path, body + extra, 0, require, capture)
    require("sessions", "nested", nested["trajectories"] == 3 and nested["root_agent_steps"] == 2
            and not any(v["declared"] for v in nested["groups"]))
    cases = [
        ("ambiguous_root", records + _chain(a, "extra")),
        ("empty_session", heads + body[:2]),
        ("unscoped", records + _chain(None, "nobody")),
        ("no_root_activity", _chain(a, "inactive", delegate=True)),
        ("interrupted", _chain(a, "stopped", "cancelled")),
        ("unresolved_root", _chain(a, "pending", "running")),
        ("external_parent", records + _chain(a, "external", parent="elsewhere")),
        ("cross_session_parent", records + _chain(b, "child", parent=a + "-root")),
        ("cross_session_copy", records + _chain(b, "copy", parent=b + "-root", copied=a + "-root")),
        ("unresolved_copy", _chain(a, "copy", copied="missing")),
        ("interrupted_subagent", records + _chain(b, "failed", "failed", parent=b + "-root")),
    ]
    rng.shuffle(cases)
    for flag, values in cases:
        result = _run(path, values, 1, require, capture)
        require("sessions", flag, result["flagged_groups"] >= 1 and any(flag in row["flags"] for row in result["groups"]))
    _run(path, body + body[:2], 3, require, capture)
    wrong = {**body[1], "session_id": names[1]}
    _run(path, [body[0], wrong], 3, require, capture)
    for options in (["--demo"], [str(root)], [str(path), "--timing"], [str(path), "--task-links"]):
        bad = capture(["lineage", "--by-session", *options])
        require("sessions", "usage", bad.status == 3 and not bad.exception and not bad.stdout)
