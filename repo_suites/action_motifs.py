from __future__ import annotations

import argparse
import itertools
import json
import math
import random
import sys
from collections.abc import Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout, suppress
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

from . import refusal_scan, trace_audit
from .rt_common import canon

SCHEMA = 1
MAX_TRIALS, MAX_FAULTS, MAX_SOURCES, MAX_LOG_LINES, MAX_TRACE_BYTES, MAX_META_BYTES = 256, 256, 32, 20_000, 8 << 20, 1 << 20
MAX_CALLS, MAX_STEP_CALLS, MAX_N, MAX_TOP, MAX_MOTIFS = 4096, 64, 5, 100, 100_000
MAX_VERB_WORDS, TOKEN_CHARS, MAX_ALPHA, MAX_THRESHOLD = 8, 48, 100.0, 1_000_000.0
LEVELS, COUNTS, DIRECTIONS = ("verb", "tool", "phase"), ("runs", "passed", "failed", "unmeasured"), (("success", 1), ("failure", -1))
FAILED_MARK, JOINER, DST_SEEDS = "!", " > ", (1, 7, 20261207)
SUBCOMMANDS = frozenset({"git", "rs", "make", "uv", "npm", "cargo", "docker", "go", "pip", "kubectl"})
DEFAULTS: dict[str, Any] = {
    "task": None, "model": None, "level": "verb", "min_n": 1, "max_n": 3, "min_support": 3, "alpha": 0.5,
    "pass_threshold": 1.0, "top": 10, "mark_errors": False, "collapse_repeats": False, "max_trials": MAX_TRIALS,
}
LIMITS = {"min_n": MAX_N, "max_n": MAX_N, "min_support": MAX_TRIALS, "top": MAX_TOP, "max_trials": MAX_TRIALS, "alpha": MAX_ALPHA, "pass_threshold": MAX_THRESHOLD}
_CAPS = frozenset({"step_limit", "trial_limit", "depth_limit", "child_limit", "dir_limit", "source_limit", "motif_limit"})
_REASONS = ("malformed", "oversized", "unreadable", "symlink", "unstructured", "no_trace")
FAULTS = _CAPS | frozenset(_REASONS)
_SKIP = tuple(f'{{"type":{gap}"{kind}"' for gap in ("", " ") for kind in ("message_update", "tool_execution_update"))
Call = tuple[str, str, bool]
Motif = tuple[str, ...]
Scored = tuple[float, float, Motif, int, int]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites.action_motifs", description="Mine bounded tool-call n-grams from run trajectories and rank them by smoothed log-odds between passing and failing runs.")
    parser.add_argument("--root", required=True, type=Path, help="run directory or tree of native and Harbor runs")
    parser.add_argument("--task", help="mine only this task")
    parser.add_argument("--model", help="mine only seats that used this model")
    parser.add_argument("--level", choices=LEVELS, default=DEFAULTS["level"], help="action token: tool with command verb, tool name, or command phase")
    parser.add_argument("--min-n", type=lambda raw: refusal_scan._bound(raw, MAX_N), default=DEFAULTS["min_n"], help="shortest motif length")
    parser.add_argument("--max-n", type=lambda raw: refusal_scan._bound(raw, MAX_N), default=DEFAULTS["max_n"], help=f"longest motif length (at most {MAX_N})")
    parser.add_argument("--min-support", type=lambda raw: refusal_scan._bound(raw, MAX_TRIALS), default=DEFAULTS["min_support"], help="least number of measured runs that contain a scored motif")
    parser.add_argument("--alpha", type=float, default=DEFAULTS["alpha"], help=f"pseudo-runs per cell that shrink each class toward the pooled motif rate (above 0, at most {MAX_ALPHA:g})")
    parser.add_argument("--pass-threshold", type=float, default=DEFAULTS["pass_threshold"], help="a run passes when its reward is at least this value (above 0)")
    parser.add_argument("--top", type=lambda raw: refusal_scan._bound(raw, MAX_TOP), default=DEFAULTS["top"], help="motifs for each direction, after nested motifs with equal run counts are dropped")
    parser.add_argument("--mark-errors", action="store_true", help=f"append {FAILED_MARK} to the token of a failed tool call")
    parser.add_argument("--collapse-repeats", action="store_true", help="merge consecutive identical tokens before mining")
    parser.add_argument("--max-trials", type=lambda raw: refusal_scan._bound(raw, MAX_TRIALS), default=MAX_TRIALS)
    parser.add_argument("--strict", action="store_true", help="exit 1 on faults, truncation, or when passing and failing runs are not both present")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _verb(command: str) -> str:
    normalized = trace_audit.normalize_command(command)
    match = trace_audit.VERB_RE.match(normalized)
    raw = normalized[match.start(1):].split()[:MAX_VERB_WORDS] if match else []
    words = [word for word in (item.strip(";&|") for item in raw) if word]
    words = words[next((index for index, word in enumerate(words) if "=" not in word), len(words)):]
    head = words[0].rsplit("/", 1)[-1] if words else ""
    if head.startswith("python") and words[1:2] == ["-m"] and len(words) > 2:
        head = words[2]
    elif head in SUBCOMMANDS and len(words) > 1 and words[1][:1].isalnum():
        head = f"{head}-{words[1]}"
    return head[:TOKEN_CHARS]


def action_token(tool: str, command: str, level: str) -> str:
    assert level in LEVELS and isinstance(tool, str) and isinstance(command, str)
    if level == "phase":
        return trace_audit.classify_phase(command) if command else "other"
    name = "_".join(tool.split())[:TOKEN_CHARS] or "tool"
    verb = _verb(command) if level == "verb" and command else ""
    return f"{name}:{verb}" if verb else name


def mine_motifs(tokens: Sequence[str], min_n: int, max_n: int) -> set[Motif]:
    assert 0 < min_n <= max_n <= MAX_N and len(tokens) <= MAX_CALLS
    return {tuple(tokens[start:start + size]) for size in range(min_n, max_n + 1) for start in range(len(tokens) - size + 1)}


def log_odds(pass_with: int, passed: int, fail_with: int, failed: int, alpha: float) -> tuple[float, float]:
    assert 0 <= pass_with <= passed and 0 <= fail_with <= failed and passed > 0 and failed > 0 and math.isfinite(alpha) and alpha > 0.0
    if pass_with * failed == fail_with * passed:
        return 0.0, 0.0
    prior = 2.0 * alpha * (pass_with + fail_with) / (passed + failed)
    cells = (pass_with + prior, passed - pass_with + 2.0 * alpha - prior, fail_with + prior, failed - fail_with + 2.0 * alpha - prior)
    assert min(cells) > 0.0
    delta = (math.log(cells[0]) - math.log(cells[1])) - (math.log(cells[2]) - math.log(cells[3]))
    return delta, delta / math.sqrt(math.fsum(1.0 / cell for cell in cells))


def _nested(left: Motif, right: Motif) -> bool:
    short, long = sorted((left, right), key=len)
    return any(long[start:start + len(short)] == short for start in range(len(long) - len(short) + 1))


def _reward(value: Any) -> float | None:
    return float(value) if type(value) in (int, float) and math.isfinite(value) else None


def _fault(state: dict[str, Any], trial: str, reason: str) -> None:
    assert reason in FAULTS and trial
    row, faults = {"trial": trial[:200], "reason": reason}, state["faults"]
    state["truncated"] = bool(state["truncated"] or reason in _CAPS or (row not in faults and len(faults) >= MAX_FAULTS))
    if row not in faults and len(faults) < MAX_FAULTS:
        faults.append(row)


def _harbor_calls(body: Mapping[str, Any]) -> tuple[list[Call], bool]:
    rows, capped = refusal_scan._rows(body.get("steps"))
    calls: list[Call] = []
    for step in rows:
        listed, results = (value if isinstance(value, list) else [] for value in (step.get("tool_calls"), refusal_scan._as_map(step.get("observation")).get("results")))
        answered = [item for item in results[:MAX_STEP_CALLS] if isinstance(item, Mapping) and item.get("source_call_id")]
        outputs = {str(item["source_call_id"]): refusal_scan._text(item.get("content")).lower() for item in answered}
        room = min(MAX_STEP_CALLS, MAX_CALLS - len(calls))
        capped = capped or len(listed) > room
        for call in listed[:room]:
            if not isinstance(call, Mapping):
                continue
            command = refusal_scan._as_map(call.get("arguments")).get("command")
            output = outputs.get(str(call.get("tool_call_id")), "")
            failed = "exit code" in output and "exit code 0" not in output
            calls.append((str(call.get("function_name") or "tool"), command if isinstance(command, str) else "", failed))
    return calls, capped


def _log_calls(path: Path) -> tuple[list[Call], bool]:
    if path.is_symlink():
        raise ValueError(f"symlink trace: {path.name}")
    with path.open("rb") as handle:
        raw = handle.read(MAX_TRACE_BYTES + 1)
    if len(raw) > MAX_TRACE_BYTES:
        raise ValueError(f"oversized trace: {path.name}")
    lines = [line.strip() for line in raw.decode("utf-8", errors="replace").splitlines()]
    calls: list[Call] = []
    pending: dict[str, int] = {}
    structured, capped = 0, len(lines) > MAX_LOG_LINES
    for number, line in enumerate(lines[:MAX_LOG_LINES], 1):
        try:
            event = {} if line.startswith(_SKIP) else json.loads(line or "null")
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        structured += 1
        kind, call_id = event.get("type"), str(event.get("toolCallId", f"line:{number}"))
        if kind == "tool_execution_start" and len(calls) >= MAX_CALLS:
            capped = True
        elif kind == "tool_execution_start":
            command = refusal_scan._as_map(event.get("args")).get("command")
            pending[call_id] = len(calls)
            calls.append((str(event.get("toolName") or "tool"), command if isinstance(command, str) else "", False))
        elif kind == "tool_execution_end" and call_id in pending:
            index = pending.pop(call_id)
            calls[index] = (calls[index][0], calls[index][1], bool(event.get("isError", False)))
    if any(lines) and not structured:
        raise ValueError(f"unstructured trace: {path.name}")
    return calls, capped


def _run_row(trial: str, task: str, reward: float | None, streams: Sequence[tuple[str, list[Call], bool]], state: dict[str, Any]) -> dict[str, Any]:
    assert trial and task and streams and all(len(stream) <= MAX_CALLS for _, stream, _ in streams)
    motifs: dict[str, set[Motif]] = {}
    for model, stream, capped in streams:
        if capped:
            _fault(state, trial, "step_limit")
        tokens: list[str] = []
        for tool, command, failed in stream:
            token = action_token(tool, command, state["level"]) + (FAILED_MARK if state["mark_errors"] and failed else "")
            if not (state["collapse_repeats"] and tokens and tokens[-1] == token):
                tokens.append(token)
        motifs.setdefault(model, set()).update(mine_motifs(tokens, state["min_n"], state["max_n"]))
    passed, calls = None if reward is None else reward >= state["pass_threshold"], sum(len(stream) for _, stream, _ in streams)
    return {"trial": trial, "task": task, "models": sorted(motifs), "reward": reward, "passed": passed, "calls": calls, "motifs": motifs}


def _harbor_run(path: Path, trial: str, state: dict[str, Any]) -> dict[str, Any] | None:
    result = refusal_scan._load(path / "result.json", MAX_META_BYTES)
    task = refusal_scan._clip(result.get("task_name"), path.parent.name)
    if state["task"] not in {None, task}:
        return None
    traj = refusal_scan._load(path / "agent" / "trajectory.json", MAX_TRACE_BYTES)
    model, raw = refusal_scan._model_name(result, traj), traj.get("subagent_trajectories")
    if isinstance(raw, (list, dict)) and len(raw) > refusal_scan.MAX_SUBS:
        _fault(state, trial, "source_limit")
    streams = [(model, *_harbor_calls(traj))]
    for _, sub in refusal_scan._subs(raw):
        named = refusal_scan._model_name({}, sub)
        streams.append((model if named == "unknown" else named, *_harbor_calls(sub)))
    rewards = refusal_scan._as_map(refusal_scan._as_map(result.get("verifier_result")).get("rewards"))
    return _run_row(trial, task, _reward(rewards.get("reward", next(iter(rewards.values()), None))), streams, state)


def _native_run(path: Path, trial: str, state: dict[str, Any]) -> dict[str, Any] | None:
    paths = (path / "details.json", path / "summary.json")
    details, summary = (refusal_scan._load(item, MAX_META_BYTES) if item.is_file() and not item.is_symlink() else {} for item in paths)
    task = refusal_scan._clip(details.get("task") or summary.get("task"), path.name)
    if state["task"] not in {None, task}:
        return None
    logs, seat_models = sorted(path.glob("*.stdout.log")), refusal_scan._as_map(summary.get("seat_models"))
    if not logs:
        raise ValueError("no_trace: run has no seat log")
    if len(logs) > MAX_SOURCES:
        _fault(state, trial, "source_limit")
    streams = [(refusal_scan._clip(seat_models.get(log.name.removesuffix(".stdout.log")), "unknown"), *_log_calls(log)) for log in logs[:MAX_SOURCES]]
    return _run_row(trial, task, _reward(details.get("reward", summary.get("reward"))), streams, state)


def _tally(state: dict[str, Any], run: dict[str, Any], models: Sequence[str]) -> None:
    motifs: dict[str, set[Motif]] = run.pop("motifs")
    merged: set[Motif] = set().union(*(motifs[model] for model in models))
    task, passed = run["task"], run["passed"]
    targets = [(("overall", "", ""), merged), (("by_task", task, ""), merged)]
    for model in models:
        targets.extend(((("by_model", "", model), motifs[model]), (("by_task_model", task, model), motifs[model])))
    for key, found in targets:
        group = state["groups"].setdefault(key, {**dict.fromkeys(COUNTS, 0), "table": {}})
        group["runs"] += 1
        group["unmeasured" if passed is None else "passed" if passed else "failed"] += 1
        table, dropped = group["table"], 0
        for motif in () if passed is None else found if len(table) + len(found) <= MAX_MOTIFS else sorted(found):
            if motif in table or len(table) < MAX_MOTIFS:
                table.setdefault(motif, [0, 0])[0 if passed else 1] += 1
            else:
                dropped += 1
        if dropped:
            _fault(state, run["trial"], "motif_limit")
    state["runs"].append(run)


def _audit_trial(kind: str, path: Path, root: Path, state: dict[str, Any]) -> None:
    assert kind in {"harbor", "native"}
    trial = ("." if path == root else path.relative_to(root).as_posix())[:200]
    try:
        run = _harbor_run(path, trial, state) if kind == "harbor" else _native_run(path, trial, state)
    except (ValueError, OSError) as exc:
        _fault(state, trial, "unreadable" if isinstance(exc, OSError) else next((name for name in _REASONS if str(exc).startswith(name)), "malformed"))
        state["unaudited"] += 1
        return
    models = [] if run is None else [model for model in run["models"] if state["model"] in {None, model}]
    if run is not None and models:
        _tally(state, run, models)


def _top(scored: Sequence[Scored], sign: int, limit: int) -> list[Scored]:
    assert sign in (1, -1) and 0 < limit <= MAX_TOP and len(scored) <= MAX_MOTIFS
    ordered = sorted((row for row in scored if sign * row[0] > 0.0), key=lambda row: (-sign * row[0], -(row[3] + row[4]), len(row[2]), row[2]))
    chosen: list[Scored] = []
    for row in ordered:
        if len(chosen) >= limit:
            break
        if not any(kept[3:] == row[3:] and _nested(kept[2], row[2]) for kept in chosen):
            chosen.append(row)
    return chosen


def _score_group(group: Mapping[str, Any], state: Mapping[str, Any]) -> dict[str, Any]:
    passed, failed, table = group["passed"], group["failed"], group["table"]
    assert passed + failed + group["unmeasured"] == group["runs"] and len(table) <= MAX_MOTIFS
    scorable = passed > 0 and failed > 0
    scored: list[Scored] = []
    for motif, (pass_with, fail_with) in table.items() if scorable else ():
        assert pass_with + fail_with > 0 and pass_with <= passed and fail_with <= failed
        if pass_with + fail_with >= state["min_support"]:
            scored.append((*log_odds(pass_with, passed, fail_with, failed, state["alpha"]), motif, pass_with, fail_with))
    lists = {name: [{
        "motif": list(motif), "n": len(motif), "pass_runs": pass_with, "fail_runs": fail_with, "support": pass_with + fail_with,
        "pass_share": round(pass_with / passed, 6), "fail_share": round(fail_with / failed, 6), "log_odds": round(delta, 6), "z": round(z, 6),
    } for delta, z, motif, pass_with, fail_with in _top(scored, sign, state["top"])] for name, sign in DIRECTIONS}
    return {**{key: group[key] for key in COUNTS}, "scorable": scorable, "candidates": len(table), "supported": len(scored), **lists}


def _finish(state: dict[str, Any]) -> dict[str, Any]:
    scored = {key: _score_group(group, state) for key, group in sorted(state["groups"].items())}
    overall = scored.get(("overall", "", "")) or _score_group({**dict.fromkeys(COUNTS, 0), "table": {}}, state)
    runs, faults = state["runs"], state["faults"]
    by_task = {task: row for (scope, task, _), row in scored.items() if scope == "by_task"}
    assert overall["runs"] == len(runs) == sum(row["runs"] for row in by_task.values()) and len(faults) <= MAX_FAULTS
    assert all(row["supported"] <= row["candidates"] <= MAX_MOTIFS for row in scored.values())
    return {
        "schema": SCHEMA, "ok": overall["scorable"] and not faults and not state["truncated"], "config": state["config"],
        "trial_count": len(runs) + state["unaudited"], "audited": len(runs), "unaudited": state["unaudited"],
        "fault_count": len(faults), "truncated": bool(state["truncated"]),
        "overall": overall, "by_task": by_task, "by_model": {model: row for (scope, _, model), row in scored.items() if scope == "by_model"},
        "by_task_model": [{"task": task, "model": model, **row} for (scope, task, model), row in scored.items() if scope == "by_task_model"],
        "runs": runs, "faults": faults,
    }


def analyze_motifs(root: Path, **overrides: Any) -> dict[str, Any]:
    assert isinstance(root, Path)
    config = {**DEFAULTS, **overrides}
    bad = [key for key, upper in LIMITS.items() if type(config[key]) not in ((int,) if type(upper) is int else (int, float)) or not 0 < config[key] <= upper]
    if bad or config.keys() != DEFAULTS.keys() or config["level"] not in LEVELS:
        raise ValueError(f"motif options out of range: {', '.join(bad) or 'level or unknown option'}")
    if config["min_n"] > config["max_n"]:
        raise ValueError("--min-n must not exceed --max-n")
    if root.is_symlink() or not root.is_dir():
        raise ValueError("unsafe run root" if root.is_symlink() else f"missing run root: {root}" if not root.exists() else f"run root is not a directory: {root}")
    found, faults, truncated = refusal_scan._discover(root, config["max_trials"])
    assert all(fault["reason"] in FAULTS for fault in faults)
    state: dict[str, Any] = {**config, "config": config, "groups": {}, "runs": [], "faults": list(faults), "truncated": truncated, "unaudited": 0}
    for kind, path in found:
        _audit_trial(kind, path, root, state)
    return _finish(state)


def format_text(report: Mapping[str, Any]) -> str:
    config = report["config"]
    groups = [("overall", report["overall"]), *((f"task {key}", row) for key, row in report["by_task"].items())]
    groups.extend((f"model {key}", row) for key, row in report["by_model"].items())
    groups.extend((f"task {row['task']} model {row['model']}", row) for row in report["by_task_model"])
    lines = [
        f"Action motifs ok={report['ok']} trials={report['trial_count']} audited={report['audited']} unaudited={report['unaudited']} "
        f"faults={report['fault_count']} truncated={report['truncated']} level={config['level']} n={config['min_n']}..{config['max_n']} "
        f"min_support={config['min_support']} alpha={config['alpha']} pass_threshold={config['pass_threshold']}"
    ]
    for name, group in groups:
        lines.append(f"{name} | " + " ".join(f"{key}={group[key]}" for key in (*COUNTS, "scorable", "candidates", "supported")))
        lines.extend(
            f"  {direction} {row['log_odds']:+.3f} z={row['z']:+.2f} pass={row['pass_runs']}/{group['passed']} fail={row['fail_runs']}/{group['failed']} {JOINER.join(row['motif'])}"
            for direction, _ in DIRECTIONS for row in group[direction]
        )
    lines.extend(f"run {row['trial']} {row['task']} {','.join(row['models'])} reward={row['reward']} passed={row['passed']} calls={row['calls']}" for row in report["runs"])
    lines.extend(f"fault {row['trial']} {row['reason']}" for row in report["faults"])
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = analyze_motifs(args.root, **{key: getattr(args, key) for key in DEFAULTS})
        rendered = (canon(report) if args.json else format_text(report)) + "\n"
        if args.out is not None and refusal_scan._inside(args.root, args.out):
            raise ValueError("output must not be inside the run root")
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered, encoding="utf-8")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    if args.out is None:
        sys.stdout.write(rendered)
    return int(args.strict and not report["ok"])


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(list(argv))
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


_S, _E, _T, _P, _X = ("bash", "rg needle src", False), ("edit", "", False), ("bash", "pytest -q", False), ("bash", "git push origin main", False), ("bash", "pytest -q", True)
_POOL, _NAMES = (_S, _E, _T, _P), ("bash:rg", "edit", "bash:pytest", "bash:git-push")
_RG, _EDIT, _TEST, _PUSH = _NAMES


def _dst_write(root: Path, name: str, native: bool, task: str, reward: float | None, seats: Mapping[str, tuple[str, Sequence[Call]]]) -> None:
    base, scored = root / "jobs" / name, {} if reward is None else {"reward": reward}
    numbered = {seat: [(f"c{index}", tool, {"command": command} if command else {"path": "src/app.py"}, failed) for index, (tool, command, failed) in enumerate(calls)] for seat, (_, calls) in seats.items()}
    if native:
        refusal_scan._dump(base / "events.jsonl", "")
        refusal_scan._dump(base / "summary.json", {"task": task, "seat_models": {seat: model for seat, (model, _) in seats.items()}, **scored})
        for seat, calls in numbered.items():
            pairs = [({"type": "tool_execution_start", "toolCallId": call_id, "toolName": tool, "args": args}, {"type": "tool_execution_end", "toolCallId": call_id, "isError": failed}) for call_id, tool, args, failed in calls]
            refusal_scan._dump(base / f"{seat}.stdout.log", "".join(canon(row) + "\n" for pair in pairs for row in pair))
        return
    trajs = [{"agent": {"model_name": seats[seat][0]}, "steps": [{"source": "user", "message": "solve"}, *(
        {"source": "agent", "tool_calls": [{"tool_call_id": call_id, "function_name": tool, "arguments": args}], "observation": {"results": [{"source_call_id": call_id, "content": f"done, exit code {int(failed)}"}]}}
        for call_id, tool, args, failed in calls
    )]} for seat, calls in numbered.items()]
    verdict = {"verifier_result": {"rewards": scored}} if scored else {}
    refusal_scan._dump(base / "result.json", {"task_name": task, "agent_info": {"model_info": {"name": next(iter(seats.values()))[0]}}, **verdict})
    refusal_scan._dump(base / "agent" / "trajectory.json", {**trajs[0], "subagent_trajectories": dict(zip(list(seats)[1:], trajs[1:], strict=True))})


def _dst_units() -> None:
    cases = (
        ("bash", "git push origin main", "bash:git-push"), ("bash", "cd repo && PYTHONPATH=. python3 -m pytest -q", "bash:pytest"), ("bash", "/usr/bin/rg needle", "bash:rg"),
        ("bash", "seat-sh 'rs push'", "bash:rs-push"), ("bash", "git -C repo status", "bash:git"), ("bash", "FOO=1 BAR=2", "bash"), ("str replace", "", "str_replace"),
        ("", "", "tool"), ("x" * 99, "y" * 99, "x" * TOKEN_CHARS + ":" + "y" * TOKEN_CHARS),
    )
    assert all(action_token(tool, command, "verb") == token for tool, command, token in cases)
    assert (action_token("bash", "pytest -q", "tool"), action_token("bash", "pytest -q", "phase"), action_token("edit", "", "phase")) == ("bash", "test", "other")
    assert mine_motifs(["a", "b", "a", "b"], 1, 3) == {("a",), ("b",), ("a", "b"), ("b", "a"), ("a", "b", "a"), ("b", "a", "b")}
    assert mine_motifs([], 1, 3) == set() and mine_motifs(["a"], 2, 3) == set() and mine_motifs(["a", "b"], 2, 2) == {("a", "b")}
    assert abs(log_odds(3, 3, 0, 3, 0.5)[0] - 2 * math.log(7)) < 1e-12 and log_odds(2, 4, 3, 6, 0.5) == log_odds(4, 4, 9, 9, 0.5) == (0.0, 0.0)
    for pass_with, fail_with in itertools.product(range(5), range(10)):
        (delta, z), mirror, raw = log_odds(pass_with, 4, fail_with, 9, 0.5), log_odds(fail_with, 9, pass_with, 4, 0.5), pass_with * 9 - fail_with * 4
        assert (delta, z) == (-mirror[0], -mirror[1]) and abs(z) <= abs(delta) and (delta > 0, delta < 0) == (raw > 0, raw < 0), (pass_with, fail_with)
        assert pass_with == 4 or log_odds(pass_with + 1, 4, fail_with, 9, 0.5)[0] > delta, (pass_with, fail_with)
    assert 0 < log_odds(2, 2, 9, 10, 5.0)[0] < log_odds(2, 2, 9, 10, 0.5)[0] < log_odds(2, 2, 9, 10, 0.01)[0]
    assert _nested(("a", "b"), ("x", "a", "b")) and _nested(("a",), ("a",)) and not _nested(("a", "b"), ("a", "x", "b")) and _reward(1) == 1.0
    assert _reward(0.5) == 0.5 and _reward(True) is None and _reward(float("nan")) is None and _reward("1") is None and _reward(None) is None


def _dst_motifs(group: Mapping[str, Any], direction: str) -> list[list[str]]:
    return [row["motif"] for row in group[direction]]


def _dst_happy(root: Path) -> dict[str, Any]:
    specs: tuple[tuple[str, bool, str, float | None, dict[str, tuple[str, Sequence[Call]]]], ...] = (
        ("a1", False, "api", 1.0, {"main": ("model-a", [_S, _E, _T, _T, _P])}), ("a2", True, "api", 1.0, {"main": ("model-a", [_S, _E, _T, _P])}),
        ("a3", False, "api", 1.0, {"main": ("model-a", [_E, _T, _P])}), ("a4", False, "api", 0.0, {"main": ("model-a", [_S, _E, _P])}),
        ("a5", True, "api", 0.0, {"main": ("model-a", [_E, _P, _X])}), ("a6", False, "api", 0.5, {"main": ("model-a", [_S, _E, _P])}),
        ("b1", False, "queue", 1.0, {"main": ("model-b", [_E, _T, _P]), "reviewer": ("model-c", [_S, _S])}),
        ("b2", True, "queue", 0.0, {"left": ("model-b", [_E, _P]), "right": ("model-b", [_S])}),
        ("b3", False, "queue", None, {"main": ("model-b", [_T, _P])}), ("c1", False, "cache", 1.0, {"main": ("model-a", [_E, _T, _P])}),
    )
    for name, native, task, reward, seats in specs:
        _dst_write(root, name, native, task, reward, seats)
    noise = [{"type": "message_end", "message": {"role": "assistant", "content": "pushing"}}, {"type": "tool_execution_end", "toolCallId": "orphan", "isError": True}]
    with (root / "jobs" / "a2" / "main.stdout.log").open("a", encoding="utf-8") as handle:
        handle.write("warning: not json\n\n[1, 2]\n" + "".join(canon(row) + "\n" for row in noise) + '{"type":"tool_execution_start","toolCallId":"to')
    report, wide = analyze_motifs(root), {"min_support": 1, "top": MAX_TOP}
    assert report["ok"] and canon(report) == canon(analyze_motifs(root))
    assert (report["trial_count"], report["audited"], report["unaudited"], report["fault_count"]) == (10, 10, 0, 0)
    assert [report["overall"][key] for key in COUNTS] == [10, 5, 4, 1] and list(report["by_task"]) == ["api", "cache", "queue"]
    cache = report["by_task"]["cache"]
    assert not cache["scorable"] and cache["supported"] == 0 and cache["success"] == cache["failure"] == [] and cache["candidates"] == 6
    api = next(row for row in report["by_task_model"] if (row["task"], row["model"]) == ("api", "model-a"))
    assert [api[key] for key in COUNTS] == [6, 3, 3, 0] and api["supported"] == 8
    assert _dst_motifs(api, "success") == [[_TEST, _PUSH], [_EDIT, _TEST], [_TEST]] and _dst_motifs(api, "failure") == [[_EDIT, _PUSH]]
    best, worst = api["success"][0], api["failure"][0]
    assert (best["pass_runs"], best["fail_runs"], best["support"], best["pass_share"], best["fail_share"]) == (3, 0, 3, 1.0, 0.0)
    assert best["log_odds"] == round(2 * math.log(7), 6) == -worst["log_odds"] and best["z"] == -worst["z"] > 0
    assert api["success"][2]["log_odds"] == round(math.log(15.4), 6) and api["success"][2]["fail_runs"] == 1
    assert report["by_model"]["model-c"]["runs"] == 1 and report["by_model"]["model-b"]["unmeasured"] == 1
    assert {"trial": "jobs/b1", "task": "queue", "models": ["model-b", "model-c"], "reward": 1.0, "passed": True, "calls": 5} in report["runs"]
    loose = analyze_motifs(root, **wide)
    queue = next(row for row in loose["by_task_model"] if (row["task"], row["model"]) == ("queue", "model-b"))
    assert [queue[key] for key in COUNTS] == [3, 1, 1, 1] and _dst_motifs(queue, "failure") == [[_RG], [_EDIT, _PUSH]]
    assert _dst_motifs(queue, "success") == [[_TEST]] and (queue["candidates"], queue["supported"]) == (8, 8)
    plain, tuned = loose["by_task"]["api"], analyze_motifs(root, mark_errors=True, collapse_repeats=True, **wide)["by_task"]["api"]
    assert [_TEST, _TEST] in _dst_motifs(plain, "success") and not any(token.endswith(FAILED_MARK) for row in plain["failure"] for token in row["motif"])
    assert [_TEST, _TEST] not in _dst_motifs(tuned, "success") and [_TEST + FAILED_MARK] in _dst_motifs(tuned, "failure")
    assert _dst_motifs(plain, "success")[0] == [_TEST, _PUSH] and _dst_motifs(tuned, "success")[0] == [_TEST] and [_TEST, _PUSH] not in _dst_motifs(tuned, "success")
    phases = analyze_motifs(root, level="phase", pass_threshold=0.5)["by_task"]["api"]
    assert [phases[key] for key in COUNTS] == [6, 4, 2, 0] and _dst_motifs(phases, "success")[:2] == [["other", "test"], ["test", "coord"]]
    assert analyze_motifs(root, level="tool", min_n=2, max_n=2)["by_task"]["api"]["supported"] == 3
    only = analyze_motifs(root, model="model-c")
    assert list(only["by_model"]) == ["model-c"] and only["audited"] == 1 and only["overall"]["candidates"] == 2 and not only["ok"]
    return report


def _dst_check_group(group: Mapping[str, Any], mirror: Mapping[str, Any], members: Sequence[tuple[Any, ...]], seed: int) -> None:
    texts = [("|" + "|".join(_NAMES[pick] for pick in picks) + "|", reward == 1.0) for *_, reward, picks in members if reward is not None]
    passed, failed = sum(good for _, good in texts), sum(not good for _, good in texts)
    assert [group[key] for key in COUNTS] == [len(members), passed, failed, len(members) - len(texts)], seed
    expected: dict[Motif, tuple[int, int, float]] = {}
    for motif in (motif for size in (1, 2, 3) for motif in itertools.product(_NAMES, repeat=size)):
        needle = "|" + "|".join(motif) + "|"
        pass_with, fail_with = sum(needle in text for text, good in texts if good), sum(needle in text for text, good in texts if not good)
        if pass_with + fail_with >= 2 and passed and failed:
            prior, level = (pass_with + fail_with) / len(texts), pass_with * failed == fail_with * passed
            odds = 1.0 if level else (pass_with + prior) * (failed - fail_with + 1 - prior) / ((passed - pass_with + 1 - prior) * (fail_with + prior))
            expected[motif] = (pass_with, fail_with, math.log(odds))
    assert group["supported"] == len(expected), seed
    for direction, sign in DIRECTIONS:
        rows, flipped = group[direction], mirror["failure" if sign > 0 else "success"]
        swapped = [(row["motif"], row["fail_runs"], row["pass_runs"], -row["log_odds"], -row["z"]) for row in flipped]
        assert [(row["motif"], row["pass_runs"], row["fail_runs"], row["log_odds"], row["z"]) for row in rows] == swapped, seed
        assert [sign * row["log_odds"] for row in rows] == sorted((sign * row["log_odds"] for row in rows), reverse=True), seed
        for row in rows:
            pass_with, fail_with, delta = expected[tuple(row["motif"])]
            assert (row["pass_runs"], row["fail_runs"]) == (pass_with, fail_with) and abs(row["log_odds"] - delta) < 1e-5 and sign * delta > 0, seed
        for motif, (pass_with, fail_with, delta) in expected.items():
            shown = any((row["pass_runs"], row["fail_runs"]) == (pass_with, fail_with) and _nested(tuple(row["motif"]), motif) for row in rows)
            assert shown or sign * delta <= 0, (seed, motif)


def _dst_seeded(root: Path, seed: int) -> None:
    rng, wide, specs = random.Random(seed), {"min_support": 2, "top": MAX_TOP}, []
    for index in range(rng.randrange(8, 12)):
        picks = [rng.randrange(len(_POOL)) for _ in range(rng.randrange(0, 9))]
        specs.append((f"run-{index:02d}", rng.choice(("api", "queue")), rng.choice(("model-a", "model-b")), rng.choice((1.0, 1.0, 0.0, 0.0, None)), picks))
        _dst_write(root, specs[-1][0], bool(rng.randrange(2)), specs[-1][1], specs[-1][3], {"main": (specs[-1][2], [_POOL[pick] for pick in picks])})
    report = analyze_motifs(root, **wide)
    with patch.object(sys.modules[__name__], "_reward", lambda value: None if value is None else 1.0 - value):
        flipped = analyze_motifs(root, **wide)
    assert not report["faults"] and report["audited"] == len(specs) and report["ok"] == report["overall"]["scorable"], seed
    _dst_check_group(report["overall"], flipped["overall"], specs, seed)
    assert [(row["task"], row["model"]) for row in report["by_task_model"]] == sorted({spec[1:3] for spec in specs}), seed
    for row, mirror in zip(report["by_task_model"], flipped["by_task_model"], strict=True):
        _dst_check_group(row, mirror, [spec for spec in specs if spec[1:3] == (row["task"], row["model"])], seed)
    for name in ("by_task", "by_model"):
        for key, group in report[name].items():
            _dst_check_group(group, flipped[name][key], [spec for spec in specs if key in spec[1:3]], seed)


def _dst_probe(root: Path) -> tuple[list[str], dict[str, Any]]:
    report = analyze_motifs(root)
    assert not report["ok"] and report["audited"] + report["unaudited"] == report["trial_count"] and report["fault_count"] == len(report["faults"])
    return [row["reason"] for row in report["faults"]], report


def _dst_faults(root: Path, happy: Path) -> None:
    solo = {"solo": ("model-a", [_S, _E, _T, _P])}
    _dst_write(root / "bad", "broken", False, "api", 1.0, solo)
    (root / "bad" / "jobs" / "broken" / "agent" / "trajectory.json").write_text("{", encoding="utf-8")
    reasons, report = _dst_probe(root / "bad")
    assert reasons == ["malformed"] and report["faults"][0]["trial"] == "jobs/broken" and (report["audited"], report["unaudited"]) == (0, 1)
    for tree, native in (("one", True), ("two", False)):
        _dst_write(root / tree, "trial", native, "api", 1.0, solo)
        reasons, report = _dst_probe(root / tree)
        assert reasons == [] and report["overall"]["candidates"] == 9 and not report["truncated"] and not report["overall"]["scorable"], tree
    caps = (
        ("one", "MAX_CALLS", 2, "step_limit", 3), ("two", "MAX_CALLS", 2, "step_limit", 3), ("one", "MAX_LOG_LINES", 4, "step_limit", 3),
        ("one", "MAX_MOTIFS", 2, "motif_limit", 2), ("one", "MAX_TRACE_BYTES", 8, "oversized", 0), ("two", "MAX_TRACE_BYTES", 8, "oversized", 0),
    )
    for tree, name, value, reason, candidates in caps:
        with patch.object(sys.modules[__name__], name, value):
            reasons, report = _dst_probe(root / tree)
        assert reasons == [reason] and report["overall"]["candidates"] == candidates and report["truncated"] == (reason in _CAPS), (tree, name)
        assert report["unaudited"] == int(reason == "oversized") and report["faults"][0]["trial"] == "jobs/trial", (tree, name)
    log = root / "one" / "jobs" / "trial" / "solo.stdout.log"
    log.write_text("plain agent transcript\n", encoding="utf-8")
    assert _dst_probe(root / "one")[0] == ["unstructured"]
    log.write_text("", encoding="utf-8")
    reasons, report = _dst_probe(root / "one")
    assert reasons == [] and report["runs"][0]["calls"] == 0 and report["overall"]["candidates"] == 0
    log.unlink()
    log.mkdir()
    assert _dst_probe(root / "one")[0] == ["unreadable"]
    log.rmdir()
    assert _dst_probe(root / "one")[0] == ["no_trace"]
    (root / "links").mkdir(parents=True, exist_ok=True)
    if not (root / "links" / "jump").is_symlink():
        (root / "links" / "jump").symlink_to(root / "bad" / "jobs" / "broken")
    assert _dst_probe(root / "links")[0] == ["symlink"]
    for bad in ({"alpha": 0.0}, {"alpha": math.nan}, {"top": True}, {"seat": "main"}, {"level": "seat"}):
        with suppress(ValueError):
            analyze_motifs(happy, **bad)
            raise AssertionError(bad)


def _dst_cli(root: Path, happy: Path, report: Mapping[str, Any]) -> None:
    code, output, errors = _capture(["--help"])
    assert code == 0 and errors == "" and all(flag in output for flag in ("--json", "--strict", "--out", "--root", "--min-support", "--alpha", "--max-n"))
    code, output, errors = _capture(["--root", str(happy), "--json", "--strict"])
    assert code == 0 and errors == "" and output == canon(report) + "\n"
    code, output, errors = _capture(["--root", str(root / "two"), "--strict", "--json"])
    assert code == 1 and errors == "" and not json.loads(output)["ok"] and _capture(["--root", str(root / "two")])[0] == 0
    code, output, errors = _capture(["--root", str(root / "bad"), "--strict"])
    assert code == 1 and errors == "" and "fault jobs/broken malformed" in output
    target, flags = root / "nested" / "report.json", {"model": "model-b", "level": "phase", "min_n": 2, "max_n": 4, "min_support": 1, "alpha": 1.0, "pass_threshold": 0.5, "top": 3, "max_trials": 9}
    argv = [item for key, value in flags.items() for item in ("--" + key.replace("_", "-"), str(value))]
    code, output, errors = _capture(["--root", str(happy), "--json", "--out", str(target), "--mark-errors", "--collapse-repeats", *argv])
    written = json.loads(target.read_text(encoding="utf-8"))
    assert code == 0 and output == "" and errors == "" and target.read_text(encoding="utf-8") == canon(written) + "\n" and written["faults"] == [{"trial": "jobs/c1", "reason": "trial_limit"}]
    assert written["config"] == {**DEFAULTS, **flags, "mark_errors": True, "collapse_repeats": True} and written["audited"] == 3 and written["truncated"]
    code, output, errors = _capture(["--root", str(happy)])
    labels = ("Action motifs ok=True", "\ntask api | ", "\nmodel model-a | ", "\ntask api model model-a | runs=6 passed=3 failed=3", f"\n  success +3.892 z=+1.82 pass=3/3 fail=0/3 {_TEST}{JOINER}{_PUSH}\n", "\nrun jobs/a1 api model-a reward=1.0")
    assert code == 0 and errors == "" and all(label in output for label in labels), output
    assert _capture(["--root", str(root / "two"), "--out", str(root / "two" / "report.json")])[0] == 2 and not (root / "two" / "report.json").exists()
    code, output, errors = _capture(["--root", str(root / "missing")])
    assert code == 2 and output == "" and "missing run root" in errors
    if not (root / "root-link").is_symlink():
        (root / "root-link").symlink_to(happy)
    assert _capture(["--root", str(root / "root-link")])[0] == 2 and _capture([])[0] == 2
    invalid = (
        ["--min-n", "0"], ["--max-n", str(MAX_N + 1)], ["--min-n", "3", "--max-n", "2"], ["--min-support", "0"], ["--alpha", "0"], ["--alpha", "nan"],
        ["--alpha", "x"], ["--pass-threshold", "inf"], ["--top", "0"], ["--top", "x"], ["--level", "seat"], ["--max-trials", "0"],
    )
    for bad in invalid:
        code, output, errors = _capture(["--root", str(root / "two"), *bad])
        assert code == 2 and output == "" and "error:" in errors, bad


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_units()
    report = _dst_happy(root / "happy")
    for seed in DST_SEEDS:
        _dst_seeded(root / f"seed-{seed}", seed)
    _dst_faults(root, root / "happy")
    _dst_cli(root, root / "happy", report)
    args = build_parser().parse_args(["--root", str(root)])
    assert args.out is None and not args.strict and not args.json and {key: getattr(args, key) for key in DEFAULTS} == DEFAULTS and MAX_N == 5
    assert (MAX_CALLS, MAX_MOTIFS, MAX_TRACE_BYTES, MAX_LOG_LINES) == (4096, 100_000, 8 << 20, 20_000)


if __name__ == "__main__":
    raise SystemExit(main())
