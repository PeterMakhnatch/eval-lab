from __future__ import annotations

import argparse
import json
import math
import random
import re
import shlex
from collections.abc import Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

from . import refusal_scan as traces
from .rt_common import canon

SCHEMA = 1
MAX_TRIALS = traces.MAX_TRIALS
MAX_EVENTS = 8192
MAX_CALLS = 64
MAX_ARGUMENT_CHARS = 16384
DST_SEED = 20261207
READ_TOOLS = frozenset({"read", "read_file", "readfile", "view_file"})
COMMAND_TOOLS = frozenset({"bash", "shell", "exec", "exec_command", "terminal", "run_command"})
MARKERS = frozenset({"context compaction performed", "context compacted", "compacted context"})
METRICS = (
    "steps", "tokens_in", "tokens_out", "token_steps", "repeated_reads", "repeated_commands",
    "repeated_steps", "repeat_step_tokens_in", "repeat_step_tokens_out", "repeat_token_steps",
    "compactions", "sources", "token_complete_sources",
)
LIMITS = frozenset({"trial_limit", "depth_limit", "child_limit", "dir_limit", "source_limit", "step_limit", "event_limit"})


@dataclass
class Step:
    at: int
    agent: bool = False
    boundary: str | None = None
    tokens_in: int | None = None
    tokens_out: int | None = None
    actions: list[tuple[str, str]] = field(default_factory=list)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites.compaction_audit", description="Audit recorded context compaction and subsequent repeated work in Harbor trajectories and native seat logs.")
    parser.add_argument("--root", required=True, type=Path, help="trial or directory tree of stored runs")
    parser.add_argument("--task", help="exact task name")
    parser.add_argument("--model", help="exact model name")
    parser.add_argument("--max-trials", type=lambda raw: traces._bound(raw, MAX_TRIALS), default=MAX_TRIALS)
    parser.add_argument("--max-events", type=lambda raw: traces._bound(raw, MAX_EVENTS), default=MAX_EVENTS)
    parser.add_argument("--strict", action="store_true", help="exit 1 on missing evidence, faults, truncation, or no matching runs")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write to this file instead of stdout")
    return parser


def _token(value: Any) -> int | None:
    if value is None:
        return None
    if type(value) is not int or value < 0:
        raise ValueError("malformed token metric")
    return value


def _reward(value: Any) -> float | None:
    return float(value) if type(value) in (float, int) and math.isfinite(value) else None


def _arguments(value: Any) -> Mapping[str, Any]:
    if isinstance(value, str):
        if len(value) > MAX_ARGUMENT_CHARS:
            raise ValueError("oversized arguments")
        value = json.loads(value)
    if not isinstance(value, Mapping):
        raise ValueError("malformed arguments")
    return value


def _shell_reads(command: str) -> list[str]:
    if len(command) > MAX_ARGUMENT_CHARS or re.search(r"[\n\r;&|<>`$*?~\[\]\\]", command):
        return []
    try:
        words = shlex.split(command)
    except ValueError:
        return []
    if not words or Path(words[0]).name not in {"cat", "head", "tail", "sed"}:
        return []
    verb, args = Path(words[0]).name, words[1:]
    if verb == "sed":
        return args[2:] if len(args) >= 3 and args[0] == "-n" and re.fullmatch(r"[0-9,$]+p", args[1]) and all(not arg.startswith("-") for arg in args[2:]) else []
    paths: list[str] = []
    skip = literal = False
    for arg in args:
        if skip:
            if not re.fullmatch(r"[+-]?\d+", arg):
                return []
            skip = False
        elif not literal and arg == "--":
            literal = True
        elif not literal and verb in {"head", "tail"} and arg in {"-n", "-c"}:
            skip = True
        elif arg == "-":
            continue
        elif not literal and arg.startswith("-"):
            if not (verb == "cat" and re.fullmatch(r"-[AbEnstTuv]+", arg) or verb in {"head", "tail"} and re.fullmatch(r"-(?:[nc])?\d+", arg)):
                return []
        else:
            paths.append(arg)
    return [] if skip else paths


def _actions(name: str, args: Mapping[str, Any]) -> list[tuple[str, str]]:
    assert isinstance(name, str)
    tool = name.lower().rsplit(".", 1)[-1]
    cwd = args.get("workdir", args.get("cwd", ""))
    prefix = cwd if isinstance(cwd, str) else ""
    path = args.get("path", args.get("file_path", args.get("file")))
    if tool in READ_TOOLS and isinstance(path, str) and path:
        return [("read", canon([prefix, path.removeprefix("./")]))]
    command = args.get("command", args.get("cmd"))
    if tool not in COMMAND_TOOLS and "command" not in args:
        return []
    if not isinstance(command, str) or not command.strip():
        return []
    if len(command) > MAX_ARGUMENT_CHARS:
        raise ValueError("oversized command")
    return [("command", canon([prefix, command.strip()])), *(("read", canon([prefix, item.removeprefix("./")])) for item in _shell_reads(command))]


def _boundary(row: Mapping[str, Any]) -> str | None:
    if row.get("source") != "system":
        return None
    extra = traces._as_map(row.get("extra"))
    if "context_management" in extra:
        marker = extra["context_management"]
        if not isinstance(marker, Mapping) or not isinstance(marker.get("type"), str):
            raise ValueError("malformed context_management")
        return "atif" if marker["type"] == "compaction" else None
    message = row.get("message")
    return "system_message" if isinstance(message, str) and message.strip().lower().rstrip(".") in MARKERS else None


def _atif_steps(body: Mapping[str, Any]) -> list[Step]:
    rows, capped = traces._rows(body.get("steps"))
    if capped:
        raise ValueError("step_limit")
    if not rows:
        raise ValueError("no_trace")
    steps: list[Step] = []
    last = -1
    for index, row in enumerate(rows, 1):
        at = row.get("step_id", index)
        if type(at) is not int or at <= last:
            raise ValueError("malformed step order")
        last = at
        source = row.get("source")
        if source not in ("agent", "assistant", "system", "user"):
            raise ValueError("malformed step source")
        agent = source in ("agent", "assistant")
        item = Step(at, agent, _boundary(row))
        if agent:
            metrics = traces._as_map(row.get("metrics"))
            item.tokens_in = _token(metrics.get("prompt_tokens"))
            item.tokens_out = _token(metrics.get("completion_tokens"))
            if row.get("llm_call_count") == 0:
                item.tokens_in = item.tokens_out = 0
            calls = row.get("tool_calls") or []
            if not isinstance(calls, list) or len(calls) > MAX_CALLS:
                raise ValueError("malformed or oversized tool calls")
            for call in calls:
                if not isinstance(call, Mapping) or not isinstance(call.get("function_name"), str):
                    raise ValueError("malformed tool call")
                item.actions.extend(_actions(call["function_name"], _arguments(call.get("arguments", {}))))
        steps.append(item)
    return steps


def _native_event(event: Mapping[str, Any], at: int, steps: list[Step]) -> None:
    kind = event.get("type")
    if kind == "compaction" or (kind == "auto_compaction_end" and event.get("aborted") is False and isinstance(event.get("result"), Mapping) and not event.get("errorMessage")):
        steps.append(Step(at, boundary="native"))
    elif kind == "message_end":
        message = traces._as_map(event.get("message"))
        if message.get("role") != "assistant":
            return
        usage = traces._as_map(message.get("usage"))
        tin = usage.get("input", usage.get("input_tokens", message.get("tokens_in", event.get("tokens_in"))))
        tout = usage.get("output", usage.get("output_tokens", message.get("tokens_out", event.get("tokens_out"))))
        steps.append(Step(at, True, tokens_in=_token(tin), tokens_out=_token(tout)))
    elif kind == "tool_execution_start":
        if not steps or not steps[-1].agent:
            raise ValueError("malformed native tool order")
        if len(steps[-1].actions) >= MAX_CALLS * MAX_CALLS:
            raise ValueError("oversized tool calls")
        steps[-1].actions.extend(_actions(str(event.get("toolName", "")), _arguments(event.get("args", {}))))


def _native_steps(path: Path) -> list[Step]:
    if path.is_symlink() or not path.is_file():
        raise ValueError("unreadable trace")
    with path.open("rb") as handle:
        raw = handle.read(traces.MAX_TRACE_BYTES + 1)
    if len(raw) > traces.MAX_TRACE_BYTES:
        raise ValueError("oversized trace")
    lines = raw.decode("utf-8").splitlines()
    if len(lines) > traces.MAX_LOG_LINES:
        raise ValueError("step_limit")
    steps: list[Step] = []
    for index, line in enumerate(lines, 1):
        if not line.strip():
            continue
        event = json.loads(line)
        if not isinstance(event, Mapping):
            raise ValueError("malformed native event")
        _native_event(event, index, steps)
    if not steps:
        raise ValueError("no_trace")
    return steps


def _blank() -> dict[str, int]:
    return dict.fromkeys(METRICS, 0)


def _accumulate(target: dict[str, int], source: Mapping[str, int]) -> None:
    for key in METRICS:
        target[key] += source[key]


def _step_counts(step: Step, seen: dict[tuple[str, str], int], boundary: int) -> dict[str, int]:
    counts = _blank()
    assert step.agent and step.at > boundary
    counts.update(steps=1, tokens_in=step.tokens_in or 0, tokens_out=step.tokens_out or 0, token_steps=int(step.tokens_in is not None and step.tokens_out is not None))
    for action in step.actions:
        first = seen.setdefault(action, step.at)
        if first < boundary:
            counts["repeated_reads" if action[0] == "read" else "repeated_commands"] += 1
    counts["repeated_steps"] = int(counts["repeated_reads"] + counts["repeated_commands"] > 0)
    if counts["repeated_steps"]:
        counts.update(repeat_step_tokens_in=counts["tokens_in"], repeat_step_tokens_out=counts["tokens_out"], repeat_token_steps=counts["token_steps"])
    return counts


def _audit_steps(steps: Sequence[Step], seat: str, model: str) -> tuple[dict[str, int], list[dict[str, Any]]]:
    assert steps and len(steps) <= traces.MAX_LOG_LINES
    seen: dict[tuple[str, str], int] = {}
    total = _blank()
    events: list[dict[str, Any]] = []
    boundary = -1
    for step in steps:
        if step.boundary:
            if events:
                events[-1]["end_before_step"] = step.at
            boundary = step.at
            total["compactions"] += 1
            events.append({"seat": seat, "model": model, "step": step.at, "marker": step.boundary, "steps_before": total["steps"], "end_before_step": None, "post": _blank()})
            continue
        if not step.agent:
            continue
        counts = _step_counts(step, seen, boundary)
        _accumulate(total, counts)
        if events:
            event = events[-1]
            _accumulate(event["post"], counts)
    assert total["compactions"] == len(events)
    assert total["repeated_steps"] == sum(event["post"]["repeated_steps"] for event in events)
    return total, events


Source = tuple[str, str, list[Step], tuple[int | None, int | None]]


def _final_tokens(body: Mapping[str, Any]) -> tuple[int | None, int | None]:
    metrics = traces._as_map(body.get("final_metrics"))
    return _token(metrics.get("total_prompt_tokens")), _token(metrics.get("total_completion_tokens"))


def _source_totals(counts: dict[str, int], final: tuple[int | None, int | None]) -> None:
    counts["sources"] = 1
    if not counts["steps"]:
        return
    if counts["token_steps"] == counts["steps"]:
        counts["token_complete_sources"] = 1
        return
    tin, tout = final
    if tin is not None and tout is not None:
        if tin < counts["tokens_in"] or tout < counts["tokens_out"]:
            raise ValueError("malformed final token totals")
        counts.update(tokens_in=tin, tokens_out=tout, token_complete_sources=1)


def _harbor(path: Path) -> tuple[str, float | None, list[Source]]:
    result = traces._load(path / "result.json", traces.MAX_META_BYTES)
    if (path / "agent").is_symlink():
        raise ValueError("unreadable trace")
    traj = traces._load(path / "agent" / "trajectory.json", traces.MAX_TRACE_BYTES)
    model = traces._model_name(result, traj)
    raw = traj.get("subagent_trajectories")
    if isinstance(raw, (list, dict)) and len(raw) > traces.MAX_SUBS:
        raise ValueError("source_limit")
    if isinstance(raw, list) and any(not isinstance(sub, Mapping) for sub in raw):
        raise ValueError("malformed subagents")
    sources = [("main", model, _atif_steps(traj), _final_tokens(traj))]
    for index, (name, sub) in enumerate(traces._subs(raw), 1):
        named = traces._model_name({}, sub)
        sources.append((f"{name}:{index}", model if named == "unknown" else named, _atif_steps(sub), _final_tokens(sub)))
    rewards = traces._as_map(traces._as_map(result.get("verifier_result")).get("rewards"))
    reward = _reward(rewards.get("reward", next(iter(rewards.values()), None)))
    return traces._clip(result.get("task_name"), path.parent.name), reward, sources


def _native(path: Path) -> tuple[str, float | None, list[Source]]:
    summary, details = (traces._load(item, traces.MAX_META_BYTES) if item.exists() or item.is_symlink() else {} for item in (path / "summary.json", path / "details.json"))
    logs = sorted(path.glob("*.stdout.log"))
    if not logs:
        raise ValueError("no_trace")
    if len(logs) > traces.MAX_SOURCES:
        raise ValueError("source_limit")
    models = traces._as_map(summary.get("seat_models"))
    sources = []
    for log in logs:
        seat = log.name.removesuffix(".stdout.log")
        sources.append((seat, traces._clip(models.get(seat), "unknown"), _native_steps(log), (None, None)))
    return traces._clip(details.get("task") or summary.get("task"), path.name), _reward(details.get("reward", summary.get("reward"))), sources


def _rate(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 6) if denominator else None


def _cohort(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    counts = _blank()
    measured = passed = token_runs = full_tokens = 0
    for row in rows:
        _accumulate(counts, row)
        measured += int(row["reward"] is not None)
        passed += int(row["reward"] == 1.0)
        if row["sources"] and row["token_complete_sources"] == row["sources"]:
            token_runs += 1
            full_tokens += row["tokens_in"] + row["tokens_out"]
    assert 0 <= passed <= measured <= len(rows)
    return {**counts, "runs": len(rows), "measured": measured, "passed": passed, "unmeasured": len(rows) - measured, "pass_rate": _rate(passed, measured), "mean_steps": _rate(counts["steps"], len(rows)), "token_complete_runs": token_runs, "mean_tokens": _rate(full_tokens, token_runs)}


def _delta(compacted: Any, clean: Any) -> float | None:
    return round(compacted - clean, 6) if compacted is not None and clean is not None else None


def _comparison(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    compacted = _cohort([row for row in rows if row["compactions"]])
    clean = _cohort([row for row in rows if not row["compactions"]])
    return {"compacted": compacted, "uncompacted": clean, **{f"{key}_delta": _delta(compacted[key], clean[key]) for key in ("pass_rate", "mean_steps", "mean_tokens")}}


def _group_runs(runs: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for run in runs:
        for model, counts in run["models"].items():
            groups.setdefault((run["task"], model), []).append({**counts, "reward": run["reward"]})
    return [{"task": task, "model": model, **_comparison(rows)} for (task, model), rows in sorted(groups.items())]


def _run(path: Path, kind: str, label: str, task_filter: str | None, model_filter: str | None) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    assert kind in {"harbor", "native"}
    task, reward, sources = _harbor(path) if kind == "harbor" else _native(path)
    if task_filter not in (None, task):
        return None, []
    models: dict[str, dict[str, int]] = {}
    events: list[dict[str, Any]] = []
    total = _blank()
    for seat, model, steps, final in sources:
        if model_filter not in (None, model):
            continue
        counts, found = _audit_steps(steps, seat, model)
        _source_totals(counts, final)
        _accumulate(models.setdefault(model, _blank()), counts)
        _accumulate(total, counts)
        events.extend({**event, "trial": label, "task": task} for event in found)
    if not models:
        return None, []
    return {"trial": label, "task": task, "reward": reward, "models": models, **total}, events


def audit_compaction(root: Path, *, task: str | None = None, model: str | None = None, max_trials: int = MAX_TRIALS, max_events: int = MAX_EVENTS) -> dict[str, Any]:
    assert isinstance(root, Path)
    if not 0 < max_trials <= MAX_TRIALS or not 0 < max_events <= MAX_EVENTS:
        raise ValueError("audit bounds out of range")
    if root.is_symlink() or not root.is_dir():
        raise ValueError("root must be a non-symlink run directory")
    found, faults, truncated = traces._discover(root, max_trials)
    runs: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    for kind, path in found:
        label = "." if path == root else path.relative_to(root).as_posix()
        try:
            run, findings = _run(path, kind, label, task, model)
        except (OSError, ValueError, RecursionError) as exc:
            reason = "unreadable" if isinstance(exc, OSError) else str(exc) if str(exc) in LIMITS | {"no_trace"} else traces._why(exc)
            faults.append({"trial": label, "reason": reason})
            truncated = truncated or reason in LIMITS
            continue
        if run is None:
            continue
        runs.append(run)
        available = max_events - len(events)
        events.extend(findings[:available])
        truncated = truncated or len(findings) > available
    event_count = sum(row["compactions"] for row in runs)
    assert len(events) <= event_count and (truncated or len(events) == event_count)
    missing = sum(row["reward"] is None or row["sources"] != row["token_complete_sources"] or "unknown" in row["models"] for row in runs)
    return {
        "schema": SCHEMA, "ok": bool(runs) and not faults and not truncated and not missing,
        "run_count": len(runs), "event_count": event_count, "incomplete_runs": missing,
        "truncated": truncated, "faults": faults, "overall": _comparison(runs),
        "by_task_model": _group_runs(runs), "runs": runs, "events": events,
        "interpretation": (
            "Deltas are compacted minus uncompacted; observational, not causal. "
            "Model cohorts count each trial once using that model's seats and the trial reward. "
            "Repeats require an earlier identical action before the latest compaction in the same seat. "
            "Shell reads also count as commands. Event token sums are observed; mean tokens use complete run totals only."
        ),
    }


def format_text(report: Mapping[str, Any]) -> str:
    lines = [f"Compaction audit ok={report['ok']} runs={report['run_count']} events={report['event_count']} incomplete={report['incomplete_runs']} truncated={report['truncated']}", report["interpretation"]]
    for row in [report["overall"], *report["by_task_model"]]:
        lines.append(f"{row.get('task', 'overall')} / {row.get('model', 'all')} pass_rate_delta={row['pass_rate_delta']} mean_steps_delta={row['mean_steps_delta']} mean_tokens_delta={row['mean_tokens_delta']}")
        for name in ("compacted", "uncompacted"):
            lines.append(f"  {name} " + " ".join(f"{key}={value}" for key, value in row[name].items()))
    for event in report["events"]:
        lines.append(f"event {event['trial']} {event['task']} {event['seat']} {event['model']} step={event['step']} before={event['steps_before']} end_before={event['end_before_step']} marker={event['marker']} " + " ".join(f"{key}={value}" for key, value in event["post"].items()))
    lines.extend(f"fault {fault['trial']} {fault['reason']}" for fault in report["faults"])
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = audit_compaction(args.root, task=args.task, model=args.model, max_trials=args.max_trials, max_events=args.max_events)
        rendered = (canon(report) if args.json else format_text(report)) + "\n"
        if args.out is None:
            print(rendered, end="")
        else:
            if traces._inside(args.root, args.out):
                raise ValueError("output must not be inside the run root")
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered, encoding="utf-8")
        return int(args.strict and not report["ok"])
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _dst_agent(at: int, command: str, tokens: int) -> dict[str, Any]:
    return {"step_id": at, "source": "agent", "metrics": {"prompt_tokens": tokens, "completion_tokens": 2}, "tool_calls": [{"function_name": "bash", "arguments": {"command": command}}]}


def _dst_marker(at: int, kind: str = "compaction") -> dict[str, Any]:
    return {"step_id": at, "source": "system", "extra": {"context_management": {"type": kind, "boundary": "replace"}}}


def _dst_trial(path: Path, steps: Sequence[Mapping[str, Any]], reward: float | None, model: str = "m") -> None:
    (path / "agent").mkdir(parents=True, exist_ok=True)
    (path / "result.json").write_text(canon({"task_name": "suite", "verifier_result": {"rewards": {"reward": reward}}}), encoding="utf-8")
    (path / "agent" / "trajectory.json").write_text(canon({"agent": {"model_name": model}, "steps": steps}), encoding="utf-8")


def _dst_capture(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_native(root: Path) -> None:
    root.mkdir()
    (root / "events.jsonl").touch()
    (root / "summary.json").write_text(canon({"task": "suite", "reward": 1, "seat_models": {"main": "native"}}), encoding="utf-8")
    events = [{"type": "message_end", "message": {"role": "assistant", "usage": {"input": 7, "output": 2}}}, {"type": "tool_execution_start", "toolName": "read", "args": {"path": "src/a.py"}}]
    records = [*events, {"type": "auto_compaction_end", "aborted": True}, {"type": "auto_compaction_end", "aborted": False, "result": {}}, *events]
    (root / "main.stdout.log").write_text("\n".join(map(canon, records)), encoding="utf-8")
    report = audit_compaction(root)
    event, = report["events"]
    assert report["ok"] and event["step"] == 4 and event["post"]["repeated_reads"] == 1 and event["post"]["repeated_commands"] == 0
    assert event["post"]["repeat_step_tokens_in"] == 7


def _dst_faults(root: Path, baseline: dict[str, Any]) -> None:
    corrupt = root / "corrupt"
    _dst_trial(corrupt, [_dst_agent(1, "cat a", 1)], None)
    trace = corrupt / "agent" / "trajectory.json"
    trace.write_text("{", encoding="utf-8")
    report = audit_compaction(root)
    assert not report["ok"] and report["faults"] == [{"trial": "corrupt", "reason": "malformed"}]
    assert report["overall"] == baseline["overall"]
    original = traces._load
    def fail(path: Path, limit: int) -> dict[str, Any]:
        if path == root / "clean" / "agent" / "trajectory.json":
            raise OSError("injected read failure")
        return original(path, limit)
    with patch.object(traces, "_load", fail):
        report = audit_compaction(root)
    assert not report["ok"] and report["run_count"] == baseline["run_count"] - 1
    assert {"trial": "clean", "reason": "unreadable"} in report["faults"]
    assert audit_compaction(root, max_trials=1)["truncated"]
    assert _dst_capture(("--root", str(root), "--strict"))[0] == 1


def _dst_multiseat(path: Path) -> None:
    _dst_trial(path, [_dst_agent(1, "cat a", 3), {**_dst_agent(2, "cat b", 3), "message": "Context compacted"}], 1)
    target = path / "agent" / "trajectory.json"
    body = json.loads(target.read_text(encoding="utf-8"))
    body["subagent_trajectories"] = [
        {"seat": "second", "agent": {"model_name": "m"}, "steps": [_dst_marker(1), _dst_agent(2, "cat a", 4)]},
        {"seat": "third", "agent": {"model_name": "other"}, "steps": [{"step_id": 1, "source": "agent"}], "final_metrics": {"total_prompt_tokens": 9, "total_completion_tokens": 1}},
    ]
    target.write_text(canon(body), encoding="utf-8")
    report = audit_compaction(path)
    event, = report["events"]
    assert event["post"]["repeated_reads"] == event["post"]["repeated_commands"] == 0
    first, last = report["by_task_model"]
    assert first["model"] == "m" and first["compacted"]["runs"] == first["compacted"]["passed"] == 1
    assert first["compacted"]["steps"] == 3 and first["compacted"]["mean_tokens"] == 16
    assert report["ok"] and last["uncompacted"]["mean_tokens"] == 10
    assert last["uncompacted"]["token_steps"] == 0 and last["uncompacted"]["token_complete_runs"] == 1


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    runs = root / "runs"
    rng = random.Random(DST_SEED)
    tokens = rng.randrange(10, 30)
    steps = [_dst_agent(1, "cat src/a1.py", tokens), _dst_agent(2, "echo 1", tokens), _dst_marker(3), _dst_agent(4, "cat src/a2.py", tokens), _dst_agent(5, "head -n 2 src/a1.py", tokens), _dst_agent(6, "echo 1", tokens), _dst_marker(7, "pruning"), _dst_marker(8), _dst_agent(9, "cat src/a2.py", tokens), _dst_marker(10)]
    _dst_trial(runs / "compact", steps, 0)
    _dst_trial(runs / "clean", [_dst_agent(1, "cat src/a1.py", tokens), _dst_agent(2, "cat src/a1.py", tokens)], 1)
    _dst_trial(runs / "other", [_dst_agent(1, "cat src/a1.py", tokens)], 1, "other")
    report = audit_compaction(runs)
    assert report == audit_compaction(runs) and report["ok"] and report["event_count"] == 3
    first, second, last = report["events"]
    assert first["step"] == 3 and first["end_before_step"] == 8 and first["post"]["repeated_reads"] == first["post"]["repeated_commands"] == 1
    assert first["post"]["repeat_step_tokens_in"] == 2 * tokens and first["post"]["steps"] == 3
    assert second["post"]["repeated_reads"] == second["post"]["repeated_commands"] == 1 and last["post"]["steps"] == 0
    group = report["by_task_model"][0]
    assert group["model"] == "m" and group["pass_rate_delta"] == -1 and group["mean_steps_delta"] == 4 and group["mean_tokens_delta"] == 4 * (tokens + 2)
    assert report["by_task_model"][1]["pass_rate_delta"] is None
    assert audit_compaction(runs, max_events=1)["truncated"]
    argv = ("--root", str(runs), "--task", "suite", "--model", "m", "--json", "--strict")
    code, output, errors = _dst_capture(argv)
    assert code == 0 and not errors and json.loads(output)["run_count"] == 2
    target = root / "out" / "report.json"
    assert _dst_capture((*argv, "--out", str(target))) == (0, "", "")
    assert target.read_text(encoding="utf-8") == output
    assert "step=3" in _dst_capture(("--root", str(runs)))[1]
    assert _dst_capture(("--help",))[0] == 0 and _dst_capture((*argv, "--max-events", "0"))[0] == 2
    assert _dst_capture((*argv, "--model", "missing"))[0] == 1
    _dst_native(root / "native")
    _dst_multiseat(root / "multi")
    _dst_faults(runs, report)
    _dst_trial(root / "unmeasured", [{"source": "agent"}], None)
    incomplete = audit_compaction(root / "unmeasured")
    assert not incomplete["ok"] and incomplete["overall"]["uncompacted"]["pass_rate"] is None and incomplete["overall"]["uncompacted"]["mean_tokens"] is None


if __name__ == "__main__":
    raise SystemExit(main())
