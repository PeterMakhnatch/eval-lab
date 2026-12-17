from __future__ import annotations

import argparse
import hashlib
import json
import shutil
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from random import Random

from evallab.evidence.mac_bench import Record, analyze_mac_bench, render_mac_bench
from evallab.seat_parser import register_parser
from evallab.sim.engine import Simulation
from seatcore.chain import canonical_json

_CANARY = "PRIVATE_AGENT_NAME_4117"
_FAULTS = [
    "partial",
    "duplicate",
    "symlink",
    "mismatch",
    "nonfinite",
    "duplicate_key",
    "hash",
    "duplicate_goal",
    "unknown_goal",
    "outcome",
    "oversize",
    "duplicate_member",
]


def _member(name: str, body: Record) -> Record:
    digest = hashlib.sha256(canonical_json(body).encode()).hexdigest()
    return dict(name=name, encoding="json", content=body, content_sha256=digest)


def _write_case(path: Path, passed: bool, rng: Random) -> None:
    path.mkdir(parents=True)
    fields = dict(case_id=path.name, task_id="task", method="team")
    identity = dict(**fields, execution_revision="a" * 64, grading_revision="b" * 64)
    header = dict(**identity, format="mac_bench.case_material.v1")
    common = dict(gc=1 if passed else 0.5, task_success=passed)
    status = "passed" if passed else "failed"
    goals = (
        [{"id": "one", "passed": True}, {"id": "two", "passed": True}]
        if passed
        else [{"id": "one", "status": "passed"}, {"id": "two", "status": "failed"}]
    )
    rng.shuffle(goals)
    result = dict(
        **common,
        format="collaboration.episode.v2",
        task_id="task",
        instance_id=path.name,
        baseline="team",
        status="completed",
        evaluation_status=status,
        agents_used=[_CANARY, "second"],
        active_agents_peak=1,
        world_id="task",
        world_revision="c" * 64 if passed else "a" * 64,
        stop_reason="finish" if passed else "budget:tokens",
    )
    run: Record = dict(**header, category="05_run", files=[_member("result.json", result)])
    run["identity"] = dict(**identity, original_instance_id=path.name)
    outcome = dict(**common, status=status, goals=goals, tool_text=_CANARY)
    availability = dict(availability="included" if passed else "not_located")
    grade: Record = dict(**header, category="04_evaluation")
    grade["files"] = [_member("evaluation.json", outcome)]
    grade["availability"] = {"historical_verifier": availability}
    (path / "run.json").write_text(canonical_json(run))
    (path / "evaluation.json").write_text(canonical_json(grade))


def _inject(case: Path, fault: str) -> None:
    path = case / "evaluation.json"
    if fault == "partial":
        path.unlink()
    elif fault == "symlink":
        path.rename(case / "other")
        path.symlink_to("other")
    elif fault == "duplicate":
        shutil.copytree(case, case.parents[1] / "other" / case.name)
    elif fault == "oversize":
        path.write_text(" " * 1_048_577)
    elif fault in ("duplicate_key", "nonfinite"):
        path.write_text('{"k":0,"k":1}' if fault == "duplicate_key" else '{"k":1e999}')
    else:
        wrapper = json.loads(path.read_text())
        member = wrapper["files"][0]
        body = member["content"]
        if fault == "mismatch":
            wrapper["grading_revision"] = "d" * 64
        elif fault == "hash":
            member["content_sha256"] = "0" * 64
        elif fault == "duplicate_member":
            wrapper["files"].append(member)
        else:
            if fault == "duplicate_goal":
                body["goals"][1]["id"] = body["goals"][0]["id"]
            elif fault == "unknown_goal":
                body["goals"][1]["status"] = "unknown"
            else:
                body["task_success"] = True
            wrapper["files"] = [_member("evaluation.json", body)]
        path.write_text(canonical_json(wrapper))


def check_mac_bench(sim: Simulation, root: Path) -> None:
    rng = Random(sim.seed ^ 0x4D4143)
    fault = _FAULTS[(sim.seed // 4) % len(_FAULTS)]
    sim.begin("mac_bench", fault=fault)
    (root / "data").mkdir(parents=True)
    tasks = [dict(task_id="task", world_revision="c" * 64, instruction=_CANARY)]
    (root / "data/public_tasks.json").write_text(
        canonical_json(dict(format="mac_bench.public_tasks.v1", tasks=tasks))
    )
    section = root / "examples/case_studies/section"
    _write_case(section / "first", False, rng)
    _write_case(section / "second", True, rng)
    clean = analyze_mac_bench(root)
    sim.require((clean["completed_evaluations"], clean["task_successes"]) == (2, 1), "mac_status")
    counts = ("world_revisions_changed", "historical_verifier_not_located", "token_stops")
    sim.require(all(clean[key] == 1 for key in counts), "mac_revisions")
    row = clean["cases"][0]
    sim.require((row["goals_passed"], row["goals_total"]) == (1, 2), "mac_goals")
    sim.require((row["agents_used"], row["active_agents_peak"]) == (2, 1), "mac_agents")
    sim.require(_CANARY not in canonical_json(clean) + render_mac_bench(clean), "mac_redaction")
    _inject(section / "first", fault)
    parser = argparse.ArgumentParser()
    register_parser(parser.add_subparsers())
    args = parser.parse_args(["seat", "mac-bench", str(root), "--json"])
    with redirect_stdout(StringIO()) as buf:
        status = args.func(args, root)
    report = json.loads(buf.getvalue())
    sim.require(status == 2 and report["cases"] == clean["cases"][1:], "mac_isolate_fault")
    sim.require(
        len(report["excluded"]) == (2 if fault == "duplicate" else 1)
        and report["task_failures"] == 0
        and _CANARY not in buf.getvalue(),
        "mac_abstain",
    )
