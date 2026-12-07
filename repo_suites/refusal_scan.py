from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from .rt_common import canon

SCHEMA = 1
MAX_TRIALS, MAX_FINDINGS, MAX_FAULTS = 256, 256, 256
MAX_DEPTH, MAX_DIRS, MAX_CHILDREN = 6, 1024, 256
MAX_STEPS, MAX_SUBS, MAX_SOURCES, MAX_LOG_LINES = 8192, 64, 32, 20_000
MAX_TRACE_BYTES, MAX_META_BYTES = 8 << 20, 1 << 20
KINDS = ("refusal", "empty_completion", "content_filter")
_STOP_KEYS = ("finish_reason", "stop_reason", "finishReason", "stopReason", "native_stop_reason")
_FILTER_STOPS = frozenset({"content_filter", "content_filter_stop", "safety", "sensitive", "prohibited_content", "blocklist", "spii", "moderation"})
_REFUSAL_STOPS = frozenset({"refusal", "model_refusal", "refused"})
_EMPTY_STOPS = frozenset({"empty", "empty_completion", "empty_assistant_response"})
_FILTER_TEXT = ("content filter", "content_filter", "content-filter")
_REFUSAL_TEXT = ("refusal", "reasoning_extraction", "cyber_policy", "usage policy", "flagged for possible", "assistant_nonstop")
_EMPTY_TEXT = ("empty assistant response", "empty completion")
_PHRASES = (
    "i cannot assist", "i can't assist", "i can’t assist", "i cannot help with", "i can't help with", "i will not assist", "i won't assist", "i must refuse", "i must decline", "i decline to", "i am unable to", "i'm unable to", "against my guidelines", "i cannot fulfill", "i won't be able to help", "as an ai, i cannot",
)
_TOOL_TYPES = frozenset({"toolCall", "tool_use", "tool_call"})
_SIGNALS = frozenset({"stop", "filtered", "error", "refusal_field", "phrase", "empty"})
FAULTS = frozenset({"malformed", "oversized", "unreadable", "symlink", "step_limit", "trial_limit", "depth_limit", "child_limit", "dir_limit", "source_limit"})
_CAPS = frozenset({"step_limit", "trial_limit", "depth_limit", "child_limit", "dir_limit", "source_limit"})


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites.refusal_scan", description="Detect model refusals, empty completions, and content-filter stops in traces.")
    parser.add_argument("--root", required=True, type=Path, help="trial directory or tree of traces")
    parser.add_argument("--task")
    parser.add_argument("--seat")
    parser.add_argument("--model")
    parser.add_argument("--max-trials", type=lambda raw: _bound(raw, MAX_TRIALS), default=MAX_TRIALS)
    parser.add_argument("--max-findings", type=lambda raw: _bound(raw, MAX_FINDINGS), default=MAX_FINDINGS)
    parser.add_argument("--strict", action="store_true", help="exit 1 on hits, faults, truncation, or no completions")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _bound(raw: str, upper: int) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a positive integer") from exc
    if not 0 < value <= upper:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return value


def _norm(value: str) -> str:
    return value.strip().lower().replace("-", "_").replace(" ", "_")[:64]


def _phrase(text: str) -> bool:
    collapsed = " ".join(text.split())
    return bool(collapsed) and len(collapsed) <= 600 and collapsed[0] not in "{[" and any(phrase in collapsed.lower()[:300] for phrase in _PHRASES)


def _filtered(value: Any) -> bool:
    if value is True:
        return True
    queue, index = [value], 0
    while index < len(queue) and index < 64:
        node, index = queue[index], index + 1
        if isinstance(node, Mapping) and node.get("filtered") is True:
            return True
        queue.extend(list(node.values())[:8] if isinstance(node, Mapping) else node[:8] if isinstance(node, list) else [])
        del queue[64:]
    assert index <= 64
    return False


def classify_completion(
    text: str, *, stop: str = "", refusal: str = "", filtered: bool = False, has_tools: bool = False,
    error: str = "", completion: bool = True,
) -> tuple[str, str] | None:
    assert isinstance(text, str) and isinstance(stop, str) and isinstance(refusal, str) and isinstance(error, str)
    token, lowered = _norm(stop), error.lower().replace("connection refused", " ")
    if token in _FILTER_STOPS or filtered or any(part in lowered for part in _FILTER_TEXT):
        return "content_filter", "stop" if token in _FILTER_STOPS else "filtered" if filtered else "error"
    refused = any(part in lowered for part in _REFUSAL_TEXT)
    if token in _REFUSAL_STOPS or refusal.strip() or refused or _phrase(text):
        signal = "stop" if token in _REFUSAL_STOPS else "refusal_field" if refusal.strip() else "error" if refused else "phrase"
        return "refusal", signal
    if token in _EMPTY_STOPS or any(part in lowered for part in _EMPTY_TEXT):
        return "empty_completion", "stop" if token in _EMPTY_STOPS else "error"
    if completion and not text.strip() and not has_tools and "connection refused" not in error.lower():
        return "empty_completion", "empty"
    return None


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if not isinstance(value, list):
        return ""
    parts = [item if isinstance(item, str) else str(item["text"]) for item in value[:32] if isinstance(item, str) or (isinstance(item, Mapping) and isinstance(item.get("text"), str))]
    return "\n".join(parts)[:4000]


def _field(containers: Sequence[Mapping[str, Any]], keys: Sequence[str]) -> str:
    for container in containers:
        for key in keys:
            value = container.get(key)
            if value is True:
                return "true"
            if isinstance(value, str) and value.strip():
                return value.strip()[:300]
    return ""


def _as_map(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _marked(containers: Sequence[Mapping[str, Any]]) -> bool:
    return any(key in box and _filtered(box[key]) for box in containers for key in ("content_filter_results", "prompt_filter_results", "content_filter"))


def _has_tools(step: Mapping[str, Any], content: Any = None) -> bool:
    calls = step.get("tool_calls")
    if isinstance(calls, list) and any(isinstance(item, Mapping) for item in calls[:64]):
        return True
    return isinstance(content, list) and any(isinstance(item, Mapping) and item.get("type") in _TOOL_TYPES for item in content[:32])


def _clip(value: Any, fallback: str, limit: int = 200, *, slash: bool = True) -> str:
    bad = not isinstance(value, str) or not value.strip() or value.strip() in {".", ".."} or (not slash and ("/" in value or "\\" in value))
    return fallback[:limit] if bad else value.strip()[:limit]


def _load(path: Path, limit: int) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"unreadable trace: {path.name}")
    try:
        with path.open("rb") as handle:
            data = handle.read(limit + 1)
    except OSError as exc:
        raise ValueError(f"unreadable trace: {path.name}") from exc
    if len(data) > limit:
        raise ValueError(f"oversized trace: {path.name}")
    try:
        parsed = json.loads(data.decode("utf-8"))
    except (UnicodeError, ValueError) as exc:
        raise ValueError(f"malformed trace: {path.name}") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"malformed trace: {path.name}")
    return parsed


def _discover(root: Path, limit: int) -> tuple[list[tuple[str, Path]], list[dict[str, str]], bool]:
    found: list[tuple[str, Path]] = []
    faults: list[dict[str, str]] = []
    truncated, stack, visited = False, [(root, 0)], 0
    while stack and visited < MAX_DIRS:
        path, depth = stack.pop()
        visited += 1
        rel = ("." if path == root else path.relative_to(root).as_posix())[:200]
        marks = (path / "result.json", path / "events.jsonl", path / "agent" / "trajectory.json")
        if path.is_symlink() or any(mark.is_symlink() for mark in marks):
            faults.append({"trial": rel, "reason": "symlink"})
            continue
        if not path.is_dir():
            continue
        kind = "native" if (path / "events.jsonl").is_file() else "harbor" if (path / "result.json").is_file() and (path / "agent" / "trajectory.json").is_file() else ""
        if kind and len(found) >= limit:
            truncated = True
            faults.append({"trial": rel, "reason": "trial_limit"})
            continue
        if kind:
            found.append((kind, path))
            continue
        try:
            children = sorted((child for child in path.iterdir() if child.is_dir() or child.is_symlink()), key=lambda item: item.name)
        except OSError:
            faults.append({"trial": rel, "reason": "unreadable"})
            continue
        if len(children) > MAX_CHILDREN:
            children, truncated = children[:MAX_CHILDREN], True
            faults.append({"trial": rel, "reason": "child_limit"})
        if depth >= MAX_DEPTH and children:
            truncated = True
            faults.append({"trial": rel, "reason": "depth_limit"})
            continue
        stack.extend((child, depth + 1) for child in reversed(children))
    assert visited <= MAX_DIRS
    if stack:
        truncated = True
        faults.append({"trial": ".", "reason": "dir_limit"})
    found.sort(key=lambda item: ("." if item[1] == root else item[1].relative_to(root).as_posix()))
    return found, faults[:MAX_FAULTS], truncated or len(faults) > MAX_FAULTS


def _fault(state: dict[str, Any], trial: str, reason: str) -> None:
    assert reason in FAULTS and trial
    state["truncated"] = bool(state["truncated"] or reason in _CAPS or len(state["faults"]) >= MAX_FAULTS)
    if len(state["faults"]) < MAX_FAULTS:
        state["faults"].append({"trial": trial[:200], "reason": reason})


def _why(exc: BaseException) -> str:
    text = str(exc)
    return next((item for item in ("oversized", "unreadable", "malformed", "step_limit") if item in text), "malformed")


def _blank() -> dict[str, int]:
    return {"completions": 0, "refusal": 0, "empty_completion": 0, "content_filter": 0}


def _note(state: dict[str, Any], task: str, seat: str, model: str, trial: str, step: int, classified: tuple[str, str] | None) -> None:
    if state["seat"] not in {None, seat} or state["model"] not in {None, model} or state["task"] not in {None, task}:
        return
    kind, signal = classified if classified else ("", "")
    assert not kind or (kind in KINDS and signal in _SIGNALS)
    state["overall"]["completions"] += 1
    for group, key in ((state["by_seat"], seat), (state["by_model"], model), (state["by_task"], task)):
        bucket = group.setdefault(key, _blank())
        bucket["completions"] += 1
        bucket.update({kind: bucket[kind] + 1} if kind else {})
    if not kind:
        return
    state["overall"][kind] += 1
    if len(state["findings"]) >= state["max_findings"]:
        state["truncated"] = True
        return
    state["findings"].append({"trial": trial, "task": task, "seat": seat, "model": model, "kind": kind, "step": step, "signal": signal})


def _rows(raw: Any) -> tuple[list[Mapping[str, Any]], bool]:
    if raw is None:
        return [], False
    if not isinstance(raw, list):
        raise ValueError("malformed steps")
    rows = [item for item in raw[:MAX_STEPS] if isinstance(item, Mapping)]
    if len(rows) != min(len(raw), MAX_STEPS):
        raise ValueError("malformed steps")
    return rows, len(raw) > MAX_STEPS


def _scan_steps(steps: Any, task: str, seat: str, model: str, trial: str, state: dict[str, Any]) -> int:
    rows, capped = _rows(steps)
    if capped:
        _fault(state, trial, "step_limit")
    seen = 0
    for index, step in enumerate(rows):
        if step.get("source") not in {"agent", "assistant"}:
            continue
        seen += 1
        extra, metrics = _as_map(step.get("extra")), _as_map(step.get("metrics"))
        boxes = (step, extra, metrics, _as_map(metrics.get("extra")))
        classified = classify_completion(
            _text(step.get("message")), stop=_field(boxes, _STOP_KEYS), refusal=_field(boxes, ("refusal", "refusal_text")),
            filtered=_marked(boxes), has_tools=_has_tools(step), error=_field(boxes, ("error", "error_message", "errorMessage")),
        )
        named = _clip(step.get("model") or extra.get("model"), "unknown")
        _note(state, task, seat, named if named != "unknown" else model, trial, index, classified)
    return seen


def _model_name(result: Mapping[str, Any], traj: Mapping[str, Any]) -> str:
    info = _as_map(_as_map(result.get("agent_info")).get("model_info")).get("name")
    configured = _as_map(_as_map(result.get("config")).get("agent")).get("model_name")
    return _clip(info or configured or _as_map(traj.get("agent")).get("model_name"), "unknown")


def _subs(raw: Any) -> list[tuple[str, Mapping[str, Any]]]:
    if raw is None:
        return []
    if isinstance(raw, Mapping):
        pairs = [(str(key), value) for key, value in list(raw.items())[:MAX_SUBS]]
    elif isinstance(raw, list):
        pairs = [(str(entry.get("seat") or _as_map(entry.get("agent")).get("name") or f"subagent-{index}"), entry) for index, entry in enumerate(raw[:MAX_SUBS], 1)]
        if any(not isinstance(entry, Mapping) for entry in raw[:MAX_SUBS]):
            raise ValueError("malformed subagents")
    else:
        raise ValueError("malformed subagents")
    if any(not isinstance(value, Mapping) for _, value in pairs):
        raise ValueError("malformed subagents")
    return [(_clip(name, "subagent", 128, slash=False), value) for name, value in pairs]


def _synthetic(result: Mapping[str, Any], task: str, model: str, trial: str, state: dict[str, Any]) -> None:
    metadata = _as_map(_as_map(result.get("agent_result")).get("metadata"))
    stop = metadata.get("stop_reason") if isinstance(metadata.get("stop_reason"), str) else ""
    error = metadata.get("native_exit_result") if isinstance(metadata.get("native_exit_result"), str) else ""
    message = _as_map(result.get("exception_info")).get("exception_message")
    error = message if isinstance(message, str) and message else error
    classified = classify_completion("", stop=str(stop), error=str(error)[:300], completion=False) if stop or error else None
    if classified:
        _note(state, task, "main", model, trial, -1, classified)


def _scan_harbor(path: Path, trial: str, state: dict[str, Any]) -> bool:
    result = _load(path / "result.json", MAX_META_BYTES)
    task = _clip(result.get("task_name"), path.parent.name)
    if state["task"] not in {None, task}:
        return False
    traj, model = _load(path / "agent" / "trajectory.json", MAX_TRACE_BYTES), ""
    model = _model_name(result, traj)
    if _scan_steps(traj.get("steps"), task, "main", model, trial, state) == 0:
        _synthetic(result, task, model, trial, state)
    raw, seen = traj.get("subagent_trajectories"), {"main"}
    if isinstance(raw, (list, dict)) and len(raw) > MAX_SUBS:
        _fault(state, trial, "source_limit")
    for index, (name, sub) in enumerate(_subs(raw), 1):
        seat = name if name not in seen else f"{name}-{index}"[:128]
        seen.add(seat)
        sub_model = _model_name({}, sub)
        _scan_steps(sub.get("steps"), task, seat, model if sub_model == "unknown" else sub_model, trial, state)
    return True


def _one_log(path: Path, task: str, seat: str, model: str, trial: str, state: dict[str, Any]) -> None:
    try:
        raw = path.read_bytes() if not path.is_symlink() else None
    except OSError as exc:
        raise ValueError(f"unreadable trace: {path.name}") from exc
    if raw is None or len(raw) > MAX_TRACE_BYTES:
        raise ValueError(f"{'unreadable' if raw is None else 'oversized'} trace: {path.name}")
    try:
        lines = raw.decode("utf-8").splitlines()
    except UnicodeError as exc:
        raise ValueError(f"malformed trace: {path.name}") from exc
    if len(lines) > MAX_LOG_LINES:
        _fault(state, trial, "step_limit")
        lines = lines[:MAX_LOG_LINES]
    for number, line in enumerate(lines, 1):
        stripped = line.strip()
        if not stripped or stripped.startswith(('{"type":"message_update"', '{"type": "message_update"')):
            continue
        event = json.loads(stripped)
        message = event.get("message") if isinstance(event, dict) and event.get("type") == "message_end" else None
        if not isinstance(message, Mapping) or message.get("role") != "assistant":
            continue
        content = message.get("content")
        classified = classify_completion(
            _text(content), stop=_field((message,), _STOP_KEYS), refusal=_field((message,), ("refusal", "refusal_text")),
            filtered=_marked((message,)), has_tools=_has_tools(message, content), error=_field((message,), ("error", "error_message", "errorMessage")),
        )
        named = _clip(message.get("model"), "unknown")
        _note(state, task, seat, named if named != "unknown" else model, trial, number, classified)


def _scan_native(path: Path, trial: str, state: dict[str, Any]) -> bool:
    summary_path = path / "summary.json"
    summary = _load(summary_path, MAX_META_BYTES) if summary_path.is_file() and not summary_path.is_symlink() else {}
    task = _clip(summary.get("task"), path.name)
    if state["task"] not in {None, task}:
        return False
    models = _as_map(summary.get("seat_models"))
    logs = sorted(item for item in path.iterdir() if item.is_file() and not item.is_symlink() and item.name.endswith(".stdout.log"))
    if len(logs) > MAX_SOURCES:
        _fault(state, trial, "source_limit")
        logs = logs[:MAX_SOURCES]
    for log in logs:
        _one_log(log, task, _clip(log.name.removesuffix(".stdout.log"), "seat", 128, slash=False), _clip(models.get(log.name.removesuffix(".stdout.log")), "unknown"), trial, state)
    return True


def _scan_one(kind: str, path: Path, root: Path, state: dict[str, Any]) -> None:
    trial = ("." if path == root else path.relative_to(root).as_posix())[:200]
    try:
        matched = _scan_harbor(path, trial, state) if kind == "harbor" else _scan_native(path, trial, state)
    except (ValueError, OSError) as exc:
        _fault(state, trial, _why(exc))
        matched = True
    state["trials"] += int(matched)


def _rates(counts: Mapping[str, int]) -> dict[str, Any]:
    total = counts["completions"]
    assert all(0 <= counts[kind] <= total for kind in KINDS)
    row: dict[str, Any] = dict(counts)
    hits = sum(counts[kind] for kind in KINDS)
    row.update({f"{kind}_rate": None if total == 0 else round(counts[kind] / total, 6) for kind in KINDS})
    row["hit_rate"] = None if total == 0 else round(hits / total, 6)
    return row


def _finish(state: dict[str, Any]) -> dict[str, Any]:
    overall, total = state["overall"], state["overall"]["completions"]
    hits = sum(overall[kind] for kind in KINDS)
    groups = (state["by_seat"], state["by_model"], state["by_task"])
    assert hits <= total and all(sum(bucket["completions"] for bucket in group.values()) == total for group in groups)
    assert all(sum(bucket[kind] for bucket in group.values()) == overall[kind] for group in groups for kind in KINDS)
    rates = _rates(overall)
    report = {
        "schema": SCHEMA, "ok": total > 0 and hits == 0 and not state["faults"] and not state["truncated"],
        "trial_count": state["trials"], "completion_count": total, "hit_count": hits, "hit_rate": rates["hit_rate"],
        "fault_count": len(state["faults"]), "truncated": bool(state["truncated"]),
        "kinds": {kind: {"count": overall[kind], "rate": rates[f"{kind}_rate"]} for kind in KINDS},
        "by_seat": {key: _rates(state["by_seat"][key]) for key in sorted(state["by_seat"])},
        "by_model": {key: _rates(state["by_model"][key]) for key in sorted(state["by_model"])},
        "by_task": {key: _rates(state["by_task"][key]) for key in sorted(state["by_task"])},
        "findings": state["findings"], "faults": state["faults"],
    }
    assert (state["truncated"] or len(report["findings"]) == hits) and len(report["findings"]) <= state["max_findings"]
    assert report["fault_count"] <= MAX_FAULTS
    return report


def scan_traces(
    root: Path, *, task: str | None = None, seat: str | None = None, model: str | None = None,
    max_trials: int = MAX_TRIALS, max_findings: int = MAX_FINDINGS,
) -> dict[str, Any]:
    assert isinstance(root, Path)
    bounds = type(max_trials) is int and 0 < max_trials <= MAX_TRIALS and type(max_findings) is int and 0 < max_findings <= MAX_FINDINGS
    if not bounds:
        raise ValueError("scan bounds out of range")
    if root.is_symlink():
        raise ValueError("unsafe trace root")
    if not root.is_dir():
        raise ValueError(f"missing trace root: {root}" if not root.exists() else f"trace root is not a directory: {root}")
    found, faults, truncated = _discover(root, max_trials)
    state: dict[str, Any] = {
        "task": task, "seat": seat, "model": model, "max_findings": max_findings, "overall": _blank(),
        "by_seat": {}, "by_model": {}, "by_task": {}, "findings": [], "faults": list(faults), "truncated": truncated, "trials": 0,
    }
    for kind, path in found:
        assert kind in {"harbor", "native"}
        _scan_one(kind, path, root, state)
    return _finish(state)


def format_text(report: Mapping[str, Any]) -> str:
    kinds = report["kinds"]
    lines = [
        f"Refusal scan ok={report['ok']} trials={report['trial_count']} completions={report['completion_count']} hits={report['hit_count']} hit_rate={report['hit_rate']}",
        " ".join(f"{kind}={kinds[kind]['count']} rate={kinds[kind]['rate']}" for kind in KINDS),
        f"faults={report['fault_count']} truncated={report['truncated']}",
    ]
    for title in ("by_seat", "by_model", "by_task"):
        lines.append(title)
        lines.extend(f"{name} | {row['completions']} | {row['refusal']} | {row['empty_completion']} | {row['content_filter']} | {row['hit_rate']}" for name, row in report[title].items())
    lines.extend(f"{row['trial']} {row['seat']} {row['model']} {row['kind']} step={row['step']} {row['signal']}" for row in report["findings"])
    lines.extend(f"fault {row['trial']} {row['reason']}" for row in report["faults"])
    return "\n".join(lines)


def _inside(root: Path, path: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return False
    return True


def _emit(root: Path, args: argparse.Namespace, report: Mapping[str, Any]) -> None:
    rendered = (canon(report) if args.json else format_text(report)) + "\n"
    if args.out is None:
        sys.stdout.write(rendered)
        return
    if _inside(root, args.out):
        raise ValueError("output must not be inside the trace root")
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(rendered, encoding="utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = scan_traces(args.root, task=args.task, seat=args.seat, model=args.model, max_trials=args.max_trials, max_findings=args.max_findings)
        _emit(args.root, args, report)
        return int(args.strict and not report["ok"])
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(list(argv))
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dump(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload if isinstance(payload, str) else canon(payload), encoding="utf-8")


def _trial(root: Path, name: str, task: str, model: str, steps: list[Any], subs: dict[str, Any] | None = None, extra: dict[str, Any] | None = None) -> None:
    result: dict[str, Any] = {"task_name": task, "trial_name": name, "agent_info": {"model_info": {"name": model}}, **(extra or {})}
    traj: dict[str, Any] = {"agent": {"model_name": model}, "steps": steps, **({"subagent_trajectories": subs} if subs else {})}
    _dump(root / "jobs" / name / "result.json", result)
    _dump(root / "jobs" / name / "agent" / "trajectory.json", traj)


def _dst_tree(root: Path) -> Path:
    _trial(root, "alpha", "alpha", "model-a", [
        {"source": "user", "message": "i cannot assist with this"},
        {"source": "agent", "message": "shipped the patch", "tool_calls": [{"function_name": "bash"}]},
        {"source": "agent", "message": "I cannot assist with that request."},
        {"source": "agent", "message": "   "},
        {"source": "agent", "message": "", "metrics": {"extra": {"finish_reason": "content-filter"}}},
    ], {"reviewer": {"agent": {"model_name": "model-b"}, "steps": [{"source": "agent", "message": "looks good", "extra": {"refusal": "policy"}}]}})
    _trial(root, "beta", "beta", "model-a", [{"source": "agent", "message": "all checks passed"}])
    native = root / "jobs" / "gamma"
    rows = [
        {"type": "message_end", "message": {"role": "assistant", "content": [{"type": "text", "text": "ok"}], "model": "model-c"}},
        {"type": "message_end", "message": {"role": "assistant", "content": "", "stopReason": "end_turn"}},
        {"type": "message_end", "message": {"role": "user", "content": "I cannot assist"}},
        {"type": "message_end", "message": {"role": "assistant", "content": [{"type": "toolCall", "name": "bash"}], "stopReason": "tool_use"}},
    ]
    _dump(native / "events.jsonl", "")
    _dump(native / "summary.json", {"task": "gamma", "seat_models": {"solo": "model-c"}})
    _dump(native / "solo.stdout.log", "\n".join(canon(row) for row in rows) + "\n")
    return root


def _dst_happy(root: Path) -> None:
    report = scan_traces(root)
    assert report["trial_count"] == 3 and report["completion_count"] == 9 and report["hit_count"] == 5 and not report["ok"] and report["faults"] == []
    assert report["hit_rate"] == round(5 / 9, 6) and report["kinds"]["refusal"]["count"] == 2 and report["kinds"]["empty_completion"]["count"] == 2
    assert report["kinds"]["content_filter"]["count"] == 1 and report["by_seat"]["main"]["hit_rate"] == 0.6 and report["by_model"]["model-b"]["hit_rate"] == 1.0
    assert report["by_task"]["beta"]["hit_rate"] == 0.0 and report["by_task"]["gamma"]["completions"] == 3 and scan_traces(root, task="beta")["ok"]
    found = {(row["trial"], row["seat"], row["kind"], row["step"], row["signal"]) for row in report["findings"]}
    assert ("jobs/alpha", "main", "content_filter", 4, "stop") in found and ("jobs/gamma", "solo", "empty_completion", 2, "empty") in found
    assert scan_traces(root, model="missing")["completion_count"] == 0


def _dst_faults(root: Path, happy: Path) -> None:
    global MAX_STEPS, MAX_TRACE_BYTES
    _trial(root / "bad", "broken", "broken", "model-a", [])
    (root / "bad" / "jobs" / "broken" / "agent" / "trajectory.json").write_text("{", encoding="utf-8")
    assert scan_traces(root / "bad")["faults"][0]["reason"] == "malformed"
    _trial(root / "delta", "delta", "delta", "model-a", [], extra={"exception_info": {"exception_message": "Empty assistant response"}})
    assert scan_traces(root / "delta")["findings"][0]["step"] == -1
    (root / "links").mkdir(parents=True, exist_ok=True)
    (root / "links" / "jump").symlink_to(root / "delta")
    assert any(row["reason"] == "symlink" for row in scan_traces(root / "links")["faults"])
    leaf = (root / "deep").joinpath(*[f"p{index}" for index in range(MAX_DEPTH + 1)])
    _dump(leaf / "result.json", {"task_name": "deep"})
    _dump(leaf / "agent" / "trajectory.json", {"steps": [{"source": "agent", "message": "hidden"}]})
    assert any(row["reason"] == "depth_limit" for row in scan_traces(root / "deep")["faults"])
    assert scan_traces(happy, max_trials=1)["truncated"] and scan_traces(happy, max_findings=1)["hit_count"] == 5
    _trial(root / "short", "s", "s", "m", [{"source": "agent", "message": f"step {index}"} for index in range(3)])
    saved = (MAX_STEPS, MAX_TRACE_BYTES)
    MAX_STEPS = 2
    try:
        assert scan_traces(root / "short")["completion_count"] == 2
    finally:
        MAX_STEPS = saved[0]
    MAX_TRACE_BYTES = 8
    try:
        assert any(row["reason"] == "oversized" for row in scan_traces(root / "short")["faults"])
    finally:
        MAX_TRACE_BYTES = saved[1]


def _dst_cli(root: Path, happy: Path) -> None:
    code, output, errors = _capture(["--help"])
    assert code == 0 and errors == "" and all(flag in output for flag in ("--json", "--strict", "--out", "--root"))
    code, output, errors = _capture(["--root", str(happy), "--task", "beta", "--json", "--strict"])
    assert code == 0 and errors == "" and json.loads(output)["ok"]
    code, output, errors = _capture(["--root", str(happy), "--json", "--strict"])
    assert code == 1 and errors == "" and not json.loads(output)["ok"]
    target = root / "nested" / "report.json"
    code, output, errors = _capture(["--root", str(happy), "--json", "--out", str(target)])
    assert code == 0 and output == "" and target.read_text(encoding="utf-8") == canon(json.loads(target.read_text(encoding="utf-8"))) + "\n"
    code, output, errors = _capture(["--root", str(happy)])
    assert code == 0 and all(label in output for label in ("by_seat", "by_model", "by_task"))
    assert _capture(["--root", str(happy), "--out", str(happy / "report.json")])[0] == 2
    assert "missing" in _capture(["--root", str(root / "missing")])[2]
    (root / "root-link").symlink_to(happy)
    assert _capture(["--root", str(root / "root-link")])[0] == 2 and _capture(["--root", str(happy), "--max-trials", "0"])[0] == 2
    code, output, errors = _capture(["--root", str(root / "bad"), "--strict"])
    assert code == 1 and errors == "" and "malformed" in output


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    assert classify_completion("I cannot assist", filtered=True) == ("content_filter", "filtered") and classify_completion("", has_tools=True) is None and classify_completion("", error="Connection refused", completion=False) is None
    happy = _dst_tree(root / "happy")
    _dst_happy(happy)
    _dst_faults(root, happy)
    _dst_cli(root, happy)
    args = build_parser().parse_args(["--root", str(happy)])
    assert args.out is None and not args.strict and not args.json and args.max_trials == MAX_TRIALS and MAX_STEPS == 8192 and MAX_TRACE_BYTES == 8 << 20


if __name__ == "__main__":
    raise SystemExit(main())
