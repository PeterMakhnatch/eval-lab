from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from tidegauge import render
from tidegauge.agent_system import read_system

DESCRIPTION = """``tidegauge timeline``: what happened inside an AgentSystem trial?

Give 1 or more AgentSystem trial directories. The report attributes tokens, cost,
turns and calls to each execution seat, then combines service events into 1 order.
It also shows dependency and handoff delays, Legion grades, and evidence problems.
The command reads evidence only and does not contact services or run a model.
"""
HELP = "show AgentSystem seat usage, events, dependencies, handoffs, grades and evidence problems"
MAX_PATHS = 10_000


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("paths", nargs="+", metavar="PATH", help="an AgentSystem trial directory")
    parser.add_argument("--json", action="store_true", help="print the complete report as JSON")


def build(paths: list[str]) -> dict[str, Any]:
    assert 1 <= len(paths) <= MAX_PATHS
    systems = []
    for name in paths:
        path = Path(name)
        report = read_system(path)
        if report is None:
            raise ValueError(f"not an AgentSystem trial: {path}")
        systems.append({"path": str(path), **report})
    if len(systems) == 1:
        return {"command": "timeline", **systems[0]}
    return {"command": "timeline", "systems": systems}


def _number(value: Any) -> str:
    if value is None:
        return "-"
    if isinstance(value, float):
        return f"{value:,.2f}"
    return f"{value:,}" if isinstance(value, int) else str(value)


def _lag(summary: dict[str, Any]) -> str:
    return f"count={summary['count']} mean={_number(summary['mean'])}s max={_number(summary['max'])}s"


def _seat_table(system: dict[str, Any]) -> str:
    rows = []
    for seat in system["seats"]:
        agent = seat["agent"] or "-"
        if seat["agent_version"]:
            agent += f"@{seat['agent_version']}"
        rows.append([
            seat["seat"], seat["executions"], agent, seat["model"] or "-",
            _number(seat["tokens_in"]), _number(seat["tokens_cache"]), _number(seat["tokens_out"]),
            _number(seat["cost_usd"]), _number(seat["turns"]), _number(seat["calls"]),
            _number(seat["agent_steps"]), str(seat["usage_complete"]).lower(), seat["trajectory"],
        ])
    headers = [
        "seat", "runs", "agent", "model", "input", "cache", "output", "USD", "turns", "calls",
        "steps", "usage", "trajectory",
    ]
    return render.table(headers, rows, right=(1, 4, 5, 6, 7, 8, 9, 10))


def _event_text(event: dict[str, Any]) -> str:
    where = event["path"] or "-"
    if event["line"] is not None:
        where += f":{event['line']}"
    refs = ",".join(event["refs"]) or "-"
    data = json.dumps(event["data"], sort_keys=True, separators=(",", ":"), default=str)
    return (
        f"{event['timestamp'] or '-'} {event['service']} {event['kind']} {event['id'] or '-'} "
        f"actor={event['actor'] or '-'} refs={refs} {where} {render.shorten(data, 160)}"
    )


def _dependency_text(row: dict[str, Any]) -> str:
    return (
        f"{row['event']} <- {row['depends_on']} seconds={_number(row['seconds'])} "
        f"actor={row['actor'] or '-'} dependency_actor={row['dependency_actor'] or '-'}"
    )


def _grade_table(system: dict[str, Any]) -> str:
    rows = [
        [g["step"], g["worker"], _number(g["reward"]), g["path"] or "-", g["error"] or "-"]
        for g in system["grades"]
    ]
    return render.table(["step", "worker", "reward", "path", "error"], rows, right=(2,))


def _problem_text(problem: dict[str, Any]) -> str:
    where = problem.get("path") or "-"
    if problem.get("line") is not None:
        where = f"{where}:{problem['line']}"
    reason = problem.get("message") or problem.get("reason") or problem.get("error") or "invalid evidence"
    return f"{where}: {reason}"


def system_text(system: dict[str, Any]) -> str:
    metrics = system["metrics"]
    out = [
        f"{system['path']}: {system['name'] or '-'} {system['version'] or '-'} ended_by={system['ended_by'] or '-'}",
        "", "SEATS", _seat_table(system), "",
        f"METRICS dependencies={metrics['dependencies']} handoffs={metrics['handoffs']}",
        f"dependency lag: {_lag(metrics['dependency_lag_seconds'])}",
        f"handoff lag: {_lag(metrics['handoff_lag_seconds'])}",
    ]
    sections = (
        ("EVENTS", [_event_text(event) for event in system["events"]]),
        ("DEPENDENCIES", [_dependency_text(row) for row in system["dependencies"]]),
        ("HANDOFFS", [_dependency_text(row) for row in system["handoffs"]]),
        ("GRADES", [_grade_table(system)] if system["grades"] else []),
        ("PROBLEMS", [_problem_text(problem) for problem in system["problems"]]),
    )
    for title, lines in sections:
        out.extend(["", title, *(lines or ["none"])])
    return "\n".join(out)


def text(report: dict[str, Any]) -> str:
    systems = report.get("systems")
    return "\n\n".join(system_text(system) for system in (systems if systems is not None else [report]))


def run(args: argparse.Namespace) -> int:
    report = build(args.paths)
    print(render.to_json(report) if args.json else text(report))
    return 0
