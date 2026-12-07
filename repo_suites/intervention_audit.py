from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import re
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

from . import refusal_scan
from .rt_common import canon

SCHEMA = 1
MAX_TRIALS, MAX_FINDINGS, MAX_FAULTS, MAX_SOURCES, MAX_LOG_LINES = 256, 512, 256, 32, 20_000
MAX_TRACE_BYTES, MAX_META_BYTES = 8 << 20, 1 << 20
MAX_IGNORES, MAX_PATTERN_CHARS, EXCERPT_CHARS, CLASSIFY_CHARS = 16, 200, 80, 600
DST_SEEDS = (1, 7, 20261207)
AUTHORS = ("operator", "human", "harness")
KINDS = ("hint", "correction", "abort", "approval", "nudge", "other", "automated")
TIMINGS = ("early", "mid", "late", "trailing")
COUNTS = ("runs", "unmeasured", "contaminated", "measured", "passed", "clean_measured", "clean_passed")
_ROLES = {"user": "human", "human": "human", "operator": "operator", "developer": "operator", "system": "operator"}
_AGENT = frozenset({"agent", "assistant"})
_RULES = (
    ("hint", ("hint", "the answer is", "the fix is", "the bug is", "root cause", "you should", "you need to", "try", "look at", "check the")),
    ("correction", ("wrong", "incorrect", "mistake", "that is not", "that's not", "revert", "undo", "instead", "do not", "don't")),
    ("abort", ("stop", "abort", "cancel", "halt", "give up")),
    ("approval", ("approved", "approve", "go ahead", "proceed", "lgtm", "yes", "confirmed", "looks good")),
    ("nudge", ("continue", "keep going", "carry on", "resume", "hurry", "status", "are you done")),
)
_CAPS = frozenset({"step_limit", "trial_limit", "depth_limit", "child_limit", "dir_limit", "source_limit"})
_REASONS = ("malformed", "oversized", "unreadable", "symlink", "unstructured", "no_trace")
FAULTS = _CAPS | frozenset(_REASONS)
Event = tuple[int, str, str]
Script = Sequence[tuple[str, str]]


def _pattern(raw: str) -> re.Pattern[str]:
    if not raw or len(raw) > MAX_PATTERN_CHARS:
        raise argparse.ArgumentTypeError(f"must be a nonempty regex of at most {MAX_PATTERN_CHARS} characters")
    try:
        return re.compile(raw)
    except re.error as exc:
        raise argparse.ArgumentTypeError(f"invalid regex: {exc}") from exc


def build_parser() -> argparse.ArgumentParser:
    description = "Find operator or human steering messages injected mid-run and report pass rates with and without the contaminated runs."
    parser = argparse.ArgumentParser(prog="python -m repo_suites.intervention_audit", description=description)
    parser.add_argument("--root", required=True, type=Path, help="run directory or tree of native and Harbor runs")
    parser.add_argument("--task", help="audit only this suite")
    parser.add_argument("--model", help="audit only runs that used this model")
    parser.add_argument("--ignore", action="append", default=[], type=_pattern, metavar="REGEX", help="treat matching mid-run messages as automated harness output (repeatable)")
    parser.add_argument("--max-trials", type=lambda raw: refusal_scan._bound(raw, MAX_TRIALS), default=MAX_TRIALS)
    parser.add_argument("--max-findings", type=lambda raw: refusal_scan._bound(raw, MAX_FINDINGS), default=MAX_FINDINGS)
    parser.add_argument("--strict", action="store_true", help="exit 1 on contaminated runs, faults, truncation, or no audited run")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def classify_message(text: str, author: str, ignores: Sequence[re.Pattern[str]] = ()) -> tuple[str, str]:
    assert isinstance(text, str) and author in AUTHORS and len(ignores) <= MAX_IGNORES
    head = text[:CLASSIFY_CHARS]
    if author == "harness" or any(pattern.search(head) for pattern in ignores):
        return "harness", "automated"
    words = re.findall(r"[a-z0-9']+", head.lower().replace("’", "'"))
    padded = " " + " ".join(words) + " "
    kind = next((name for name, phrases in _RULES if any(f" {phrase} " in padded for phrase in phrases)), "other")
    return author, kind


def classify_timing(before: int, total: int, capped: bool = False) -> str:
    assert 0 < before <= total
    if before == total and not capped:
        return "trailing"
    return "early" if 3 * before < total else "mid" if 3 * before < 2 * total else "late"


def _reward(value: Any) -> float | None:
    return float(value) if type(value) in (int, float) and math.isfinite(value) else None


def _why(exc: BaseException) -> str:
    return "unreadable" if isinstance(exc, OSError) else next((reason for reason in _REASONS if str(exc).startswith(reason)), "malformed")


def _fault(state: dict[str, Any], trial: str, reason: str) -> None:
    assert reason in FAULTS and trial
    state["truncated"] = bool(state["truncated"] or reason in _CAPS or len(state["faults"]) >= MAX_FAULTS)
    if len(state["faults"]) < MAX_FAULTS:
        state["faults"].append({"trial": trial[:200], "reason": reason})


def _seat_findings(events: Sequence[Event], capped: bool, seat: str, model: str, state: Mapping[str, Any]) -> list[dict[str, Any]]:
    total = sum(role in _AGENT for _, role, _ in events)
    found: list[dict[str, Any]] = []
    before = 0
    for step, role, text in events:
        if role in _AGENT:
            before += 1
            continue
        if not before or role not in _ROLES or not text.strip():
            continue
        author, kind = classify_message(text, _ROLES[role], state["ignores"])
        timing = classify_timing(before, total, capped)
        safe = text.encode("utf-8", "replace")
        found.append({
            "seat": seat, "model": model, "author": author, "kind": kind, "timing": timing, "step": step, "turn": before, "turns": total,
            "contaminating": author != "harness" and timing != "trailing", "digest": hashlib.sha256(safe).hexdigest()[:12], "chars": len(text),
            "excerpt": " ".join(safe.decode("utf-8").split())[:EXCERPT_CHARS],
        })
    assert before == total
    return found


def _log_events(path: Path) -> tuple[list[Event], bool]:
    if path.is_symlink():
        raise ValueError(f"symlink trace: {path.name}")
    with path.open("rb") as handle:
        raw = handle.read(MAX_TRACE_BYTES + 1)
    if len(raw) > MAX_TRACE_BYTES:
        raise ValueError(f"oversized trace: {path.name}")
    lines = raw.decode("utf-8", errors="replace").splitlines()
    events: list[Event] = []
    seen = structured = 0
    for number, line in enumerate(lines[:MAX_LOG_LINES], 1):
        stripped = line.strip()
        if not stripped:
            continue
        seen += 1
        if stripped.startswith(('{"type":"message_update"', '{"type": "message_update"')):
            structured += 1
            continue
        try:
            event = json.loads(stripped)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        structured += 1
        message = event.get("message") if event.get("type") == "message_end" else None
        if isinstance(message, Mapping):
            events.append((number, str(message.get("role")), refusal_scan._text(message.get("content"))))
    if seen and not structured:
        raise ValueError(f"unstructured trace: {path.name}")
    return events, len(lines) > MAX_LOG_LINES


def _run_row(trial: str, suite: str, models: set[str], reward: float | None, findings: list[dict[str, Any]]) -> dict[str, Any]:
    assert models and trial and suite
    for row in findings:
        row.update(trial=trial, suite=suite)
    dirty = any(row["contaminating"] for row in findings)
    return {"trial": trial, "suite": suite, "models": sorted(models), "reward": reward, "passed": None if reward is None else reward == 1.0, "contaminated": dirty, "interventions": len(findings), "findings": findings}


def _harbor_run(path: Path, trial: str, state: dict[str, Any]) -> dict[str, Any] | None:
    result = refusal_scan._load(path / "result.json", MAX_META_BYTES)
    suite = refusal_scan._clip(result.get("task_name"), path.parent.name)
    if state["task"] not in {None, suite}:
        return None
    traj = refusal_scan._load(path / "agent" / "trajectory.json", MAX_TRACE_BYTES)
    model = refusal_scan._model_name(result, traj)
    raw = traj.get("subagent_trajectories")
    if isinstance(raw, (list, dict)) and len(raw) > refusal_scan.MAX_SUBS:
        _fault(state, trial, "source_limit")
    seats: list[tuple[str, str, Mapping[str, Any]]] = [("main", model, traj)]
    for index, (name, sub) in enumerate(refusal_scan._subs(raw), 1):
        named = refusal_scan._model_name({}, sub)
        seat = f"{name}-{index}"[:128] if any(name == taken for taken, _, _ in seats) else name
        seats.append((seat, model if named == "unknown" else named, sub))
    findings: list[dict[str, Any]] = []
    for seat, seat_model, body in seats:
        rows, capped = refusal_scan._rows(body.get("steps"))
        if capped:
            _fault(state, trial, "step_limit")
        events = [(index, str(step.get("source") or "agent"), refusal_scan._text(step.get("message"))) for index, step in enumerate(rows)]
        findings.extend(_seat_findings(events, capped, seat, seat_model, state))
    rewards = refusal_scan._as_map(refusal_scan._as_map(result.get("verifier_result")).get("rewards"))
    reward = _reward(rewards.get("reward", next(iter(rewards.values()), None)))
    return _run_row(trial, suite, {seat_model for _, seat_model, _ in seats}, reward, findings)


def _native_run(path: Path, trial: str, state: dict[str, Any]) -> dict[str, Any] | None:
    paths = (path / "details.json", path / "summary.json")
    details, summary = (refusal_scan._load(item, MAX_META_BYTES) if item.is_file() and not item.is_symlink() else {} for item in paths)
    suite = refusal_scan._clip(details.get("task") or summary.get("task"), path.name)
    if state["task"] not in {None, suite}:
        return None
    logs = sorted(path.glob("*.stdout.log"))
    if not logs:
        raise ValueError("no_trace: run has no seat log")
    if len(logs) > MAX_SOURCES:
        _fault(state, trial, "source_limit")
    seat_models = refusal_scan._as_map(summary.get("seat_models"))
    findings: list[dict[str, Any]] = []
    models: set[str] = set()
    for log in logs[:MAX_SOURCES]:
        stem = log.name.removesuffix(".stdout.log")
        model = refusal_scan._clip(seat_models.get(stem), "unknown")
        events, capped = _log_events(log)
        if capped:
            _fault(state, trial, "step_limit")
        findings.extend(_seat_findings(events, capped, refusal_scan._clip(stem, "seat", 128, slash=False), model, state))
        models.add(model)
    return _run_row(trial, suite, models, _reward(details.get("reward", summary.get("reward"))), findings)


def _tally(state: dict[str, Any], run: dict[str, Any], models: Sequence[str]) -> None:
    findings = run.pop("findings")
    suite, passed, dirty = run["suite"], run["passed"], run["contaminated"]
    keys = [("overall", "", ""), ("by_suite", suite, "")]
    keys.extend(key for model in models for key in (("by_model", "", model), ("by_suite_model", suite, model)))
    for key in keys:
        bucket = state["groups"].setdefault(key, dict.fromkeys(COUNTS, 0))
        bucket["runs"] += 1
        bucket["contaminated"] += int(dirty)
        if passed is None:
            bucket["unmeasured"] += 1
            continue
        bucket["measured"] += 1
        bucket["passed"] += int(passed)
        bucket["clean_measured"] += int(not dirty)
        bucket["clean_passed"] += int(passed and not dirty)
    for row in findings:
        for field, table in (("kind", "kinds"), ("timing", "timings"), ("author", "authors")):
            state[table][row[field]] += 1
        if len(state["findings"]) < state["max_findings"]:
            state["findings"].append(row)
        else:
            state["truncated"] = True
    state["runs"].append(run)


def _audit_trial(kind: str, path: Path, root: Path, state: dict[str, Any]) -> None:
    assert kind in {"harbor", "native"}
    trial = ("." if path == root else path.relative_to(root).as_posix())[:200]
    try:
        run = _harbor_run(path, trial, state) if kind == "harbor" else _native_run(path, trial, state)
    except (ValueError, OSError) as exc:
        _fault(state, trial, _why(exc))
        state["unaudited"] += 1
        return
    models = [] if run is None else [model for model in run["models"] if state["model"] in {None, model}]
    if run is not None and models:
        _tally(state, run, models)


def _rates(counts: Mapping[str, int]) -> dict[str, Any]:
    measured, clean = counts["measured"], counts["clean_measured"]
    assert 0 <= counts["clean_passed"] <= counts["passed"] <= measured <= counts["runs"] == measured + counts["unmeasured"]
    assert counts["clean_passed"] <= clean <= measured and 0 <= counts["contaminated"] <= counts["runs"]
    rate = counts["passed"] / measured if measured else None
    clean_rate = counts["clean_passed"] / clean if clean else None
    row: dict[str, Any] = dict(counts)
    row["pass_rate"] = None if rate is None else round(rate, 6)
    row["clean_pass_rate"] = None if clean_rate is None else round(clean_rate, 6)
    row["pass_rate_delta"] = None if rate is None or clean_rate is None else round(clean_rate - rate, 6)
    return row


def _finish(state: dict[str, Any]) -> dict[str, Any]:
    groups, runs, findings = state["groups"], state["runs"], state["findings"]
    overall = _rates(groups.get(("overall", "", ""), dict.fromkeys(COUNTS, 0)))
    tables = {name: [(suite, model, _rates(bucket)) for (group, suite, model), bucket in sorted(groups.items()) if group == name] for name in ("by_suite", "by_model", "by_suite_model")}
    dirty, total = sum(row["contaminated"] for row in runs), sum(state["kinds"].values())
    assert overall["runs"] == len(runs) == sum(row["runs"] for _, _, row in tables["by_suite"]) and overall["contaminated"] == dirty
    assert total == sum(state["timings"].values()) == sum(state["authors"].values()) == sum(row["interventions"] for row in runs)
    assert len(findings) <= state["max_findings"] and (state["truncated"] or len(findings) == total) and len(state["faults"]) <= MAX_FAULTS
    return {
        "schema": SCHEMA, "ok": bool(runs) and not dirty and not state["faults"] and not state["truncated"],
        "trial_count": len(runs) + state["unaudited"], "audited": len(runs), "unaudited": state["unaudited"],
        "contaminated_count": dirty, "intervention_count": total, "fault_count": len(state["faults"]), "truncated": bool(state["truncated"]),
        "kinds": state["kinds"], "timings": state["timings"], "authors": state["authors"], "overall": overall,
        "by_suite": {suite: row for suite, _, row in tables["by_suite"]},
        "by_model": {model: row for _, model, row in tables["by_model"]},
        "by_suite_model": [{"suite": suite, "model": model, **row} for suite, model, row in tables["by_suite_model"]],
        "runs": runs, "findings": findings, "faults": state["faults"],
    }


def audit_interventions(
    root: Path, *, task: str | None = None, model: str | None = None, ignores: Sequence[re.Pattern[str]] = (),
    max_trials: int = MAX_TRIALS, max_findings: int = MAX_FINDINGS,
) -> dict[str, Any]:
    assert isinstance(root, Path)
    bounded = type(max_trials) is int and 0 < max_trials <= MAX_TRIALS and type(max_findings) is int and 0 < max_findings <= MAX_FINDINGS
    if not bounded or len(ignores) > MAX_IGNORES:
        raise ValueError("audit bounds out of range")
    if root.is_symlink():
        raise ValueError("unsafe run root")
    if not root.is_dir():
        raise ValueError(f"missing run root: {root}" if not root.exists() else f"run root is not a directory: {root}")
    found, faults, truncated = refusal_scan._discover(root, max_trials)
    assert all(fault["reason"] in FAULTS for fault in faults)
    state: dict[str, Any] = {
        "task": task, "model": model, "ignores": tuple(ignores), "max_findings": max_findings,
        "groups": {}, "runs": [], "findings": [], "faults": list(faults), "truncated": truncated, "unaudited": 0,
        "kinds": dict.fromkeys(KINDS, 0), "timings": dict.fromkeys(TIMINGS, 0), "authors": dict.fromkeys(AUTHORS, 0),
    }
    for kind, path in found:
        _audit_trial(kind, path, root, state)
    return _finish(state)


def _line(name: str, row: Mapping[str, Any]) -> str:
    return f"{name} | runs={row['runs']} contaminated={row['contaminated']} unmeasured={row['unmeasured']} pass_rate={row['pass_rate']} clean_pass_rate={row['clean_pass_rate']} delta={row['pass_rate_delta']}"


def format_text(report: Mapping[str, Any]) -> str:
    lines = [
        f"Intervention audit ok={report['ok']} trials={report['trial_count']} audited={report['audited']} unaudited={report['unaudited']} "
        f"contaminated={report['contaminated_count']} interventions={report['intervention_count']} faults={report['fault_count']} truncated={report['truncated']}",
        _line("overall", report["overall"]),
    ]
    lines.extend(f"{name} " + " ".join(f"{key}={value}" for key, value in report[name].items()) for name in ("kinds", "timings", "authors"))
    for name in ("by_suite", "by_model"):
        lines.append(name)
        lines.extend(_line(key, row) for key, row in report[name].items())
    lines.append("by_suite_model")
    lines.extend(_line(f"{row['suite']} / {row['model']}", row) for row in report["by_suite_model"])
    lines.extend(f"run {row['trial']} {row['suite']} {','.join(row['models'])} reward={row['reward']} {'CONTAMINATED' if row['contaminated'] else 'clean'} interventions={row['interventions']}" for row in report["runs"])
    lines.extend(f"finding {row['trial']} {row['seat']} {row['model']} {row['author']} {row['kind']} {row['timing']} step={row['step']} turn={row['turn']}/{row['turns']} contaminating={row['contaminating']} digest={row['digest']}" for row in report["findings"])
    lines.extend(f"fault {row['trial']} {row['reason']}" for row in report["faults"])
    return "\n".join(lines)


def _emit(args: argparse.Namespace, report: Mapping[str, Any]) -> None:
    rendered = (canon(report) if args.json else format_text(report)) + "\n"
    if args.out is None:
        sys.stdout.write(rendered)
        return
    if refusal_scan._inside(args.root, args.out):
        raise ValueError("output must not be inside the run root")
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(rendered, encoding="utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = audit_interventions(args.root, task=args.task, model=args.model, ignores=args.ignore, max_trials=args.max_trials, max_findings=args.max_findings)
        _emit(args, report)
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


_P, _A, _DST_IGNORES = ("user", "solve the task"), ("agent", "working"), (re.compile(r"^\[auto\]"),)
_DST_TEXTS = {"You should try the cache layer": "hint", "That is wrong, undo it": "correction", "stop": "abort", "yes go ahead": "approval", "keep going": "nudge", "interesting": "other", "[auto] compacted context": "automated"}


def _dst_write(root: Path, name: str, native: bool, suite: str, reward: float | None, seats: Mapping[str, tuple[str, Script]]) -> None:
    base, scored = root / "jobs" / name, {} if reward is None else {"reward": reward}
    if native:
        refusal_scan._dump(base / "events.jsonl", "")
        refusal_scan._dump(base / "summary.json", {"task": suite, "seat_models": {seat: model for seat, (model, _) in seats.items()}, **scored})
        for seat, (_, script) in seats.items():
            rows = [{"type": "message_end", "message": {"role": "assistant" if role == "agent" else role, "content": [{"type": "text", "text": text}]}} for role, text in script]
            refusal_scan._dump(base / f"{seat}.stdout.log", "".join(canon(row) + "\n" for row in rows))
        return
    trajs = [{"agent": {"model_name": model}, "steps": [{"source": role, "message": text} for role, text in script]} for model, script in seats.values()]
    verdict = {"verifier_result": {"rewards": scored}} if scored else {}
    refusal_scan._dump(base / "result.json", {"task_name": suite, "agent_info": {"model_info": {"name": next(iter(seats.values()))[0]}}, **verdict})
    refusal_scan._dump(base / "agent" / "trajectory.json", {**trajs[0], "subagent_trajectories": dict(zip(list(seats)[1:], trajs[1:], strict=True))})


def _dst_units() -> None:
    for text, kind in _DST_TEXTS.items():
        assert classify_message(text, "human", _DST_IGNORES) == ("harness" if kind == "automated" else "human", kind)
    assert classify_message("[auto] compacted context", "operator") == ("operator", "other")
    assert classify_message("Don’t retry, you should stop", "operator") == ("operator", "hint")
    assert classify_message("stopwatch retry", "human") == ("human", "other") and classify_message("go on", "harness") == ("harness", "automated")
    assert [classify_timing(before, 6) for before in range(1, 7)] == ["early", "mid", "mid", "late", "late", "trailing"]
    assert classify_timing(1, 1) == "trailing" and classify_timing(1, 1, True) == "late" and classify_timing(1, 2) == "mid"
    assert _reward(1) == 1.0 and _reward(True) is None and _reward(float("nan")) is None and _reward("1") is None


def _dst_tree(root: Path) -> Path:
    reviewer = ("model-c", [_P, _A, ("user", "[auto] context compacted"), _A])
    specs: tuple[tuple[str, bool, str, float | None, dict[str, tuple[str, Script]]], ...] = (
        ("alpha", False, "api", 1.0, {"main": ("model-a", [_P, _A, ("user", "You should use the retry helper"), _A, _A])}),
        ("beta", False, "api", 1.0, {"main": ("model-a", [_P, _A, _A])}),
        ("gamma", False, "api", 0.0, {"main": ("model-a", [_P, _A])}),
        ("delta", False, "queue", 0.0, {"main": ("model-b", [_P, _A, ("system", "Stop and revert the last push"), _A, _A, _A, _A]), "reviewer": reviewer}),
        ("eps", False, "queue", 1.0, {"main": ("model-b", [_P, _A, _A, ("user", "Thanks, looks good")])}),
        ("zeta", True, "queue", 1.0, {"left": ("model-a", [_P, _A, _A, _A, ("user", "Please continue"), _A]), "right": ("model-c", [_P, _A])}),
        ("eta", False, "cache", None, {"main": ("model-a", [_P, _A])}),
    )
    for name, native, suite, reward, seats in specs:
        _dst_write(root, name, native, suite, reward, seats)
    noise = [
        {"type": "message_update", "message": {"role": "user", "content": "stop"}},
        {"type": "tool_execution_start", "toolCallId": "c1", "toolName": "bash", "args": {"command": "pytest"}},
        {"type": "message_end", "message": {"role": "toolResult", "content": "you should stop"}},
        {"type": "message_end", "message": {"role": "user", "content": [{"type": "tool_result", "content": "stop"}]}},
    ]
    with (root / "jobs" / "zeta" / "left.stdout.log").open("a", encoding="utf-8") as handle:
        handle.write("warning: not json\n[1, 2]\n" + "".join(canon(row) + "\n" for row in noise))
    return root


def _dst_happy(root: Path) -> None:
    report = audit_interventions(root)
    assert report["audited"] == report["trial_count"] == 7 and report["unaudited"] == 0 and report["faults"] == [] and not report["ok"]
    assert report["contaminated_count"] == 3 and report["intervention_count"] == 5 and not report["truncated"]
    assert report["kinds"] == {"hint": 1, "correction": 1, "abort": 0, "approval": 1, "nudge": 1, "other": 1, "automated": 0}
    assert report["timings"] == {"early": 1, "mid": 2, "late": 1, "trailing": 1} and report["authors"] == {"operator": 1, "human": 4, "harness": 0}
    overall = report["overall"]
    assert (overall["runs"], overall["unmeasured"], overall["passed"], overall["clean_measured"], overall["clean_passed"]) == (7, 1, 4, 3, 2)
    assert overall["pass_rate"] == overall["clean_pass_rate"] == 0.666667 and overall["pass_rate_delta"] == 0.0
    api, queue, cache = (report["by_suite"][name] for name in ("api", "queue", "cache"))
    assert (api["pass_rate"], api["clean_pass_rate"], api["pass_rate_delta"], api["contaminated"]) == (0.666667, 0.5, -0.166667, 1)
    assert (queue["pass_rate"], queue["clean_pass_rate"], queue["pass_rate_delta"], queue["contaminated"]) == (0.666667, 1.0, 0.333333, 2)
    assert cache["unmeasured"] == 1 and cache["pass_rate"] is None and cache["pass_rate_delta"] is None
    rows = report["by_model"]
    assert (rows["model-a"]["runs"], rows["model-a"]["pass_rate"], rows["model-a"]["clean_pass_rate"], rows["model-a"]["pass_rate_delta"]) == (5, 0.75, 0.5, -0.25)
    assert (rows["model-b"]["pass_rate"], rows["model-b"]["clean_pass_rate"]) == (0.5, 1.0) and rows["model-c"]["clean_pass_rate"] is None
    assert [(row["suite"], row["model"], row["runs"]) for row in report["by_suite_model"]] == [("api", "model-a", 3), ("cache", "model-a", 1), ("queue", "model-a", 1), ("queue", "model-b", 2), ("queue", "model-c", 2)]
    assert [row["trial"] for row in report["runs"] if row["contaminated"]] == ["jobs/alpha", "jobs/delta", "jobs/zeta"]
    found = {(row["trial"], row["seat"], row["author"], row["kind"], row["timing"], row["step"], row["contaminating"]) for row in report["findings"]}
    assert found == {
        ("jobs/alpha", "main", "human", "hint", "mid", 2, True), ("jobs/delta", "main", "operator", "correction", "early", 2, True),
        ("jobs/delta", "reviewer", "human", "other", "mid", 2, True), ("jobs/eps", "main", "human", "approval", "trailing", 3, False),
        ("jobs/zeta", "left", "human", "nudge", "late", 5, True),
    }
    ignored = audit_interventions(root, ignores=_DST_IGNORES)
    assert ignored["contaminated_count"] == 3 and ignored["kinds"]["automated"] == ignored["authors"]["harness"] == 1
    assert {row["excerpt"] for row in report["findings"]} >= {"You should use the retry helper", "[auto] context compacted"}
    only = audit_interventions(root, model="model-c")
    assert only["audited"] == 2 and sorted(only["by_model"]) == ["model-c"] and only["overall"]["contaminated"] == 2
    assert audit_interventions(root, task="cache")["ok"] and audit_interventions(root, model="missing")["audited"] == 0


def _dst_spec(rng: random.Random, index: int) -> dict[str, Any]:
    turns = rng.randrange(1, 7)
    positions = rng.sample(range(1, turns + 1), rng.randrange(0, min(3, turns) + 1))
    marks = {position: (rng.choice(("user", "system")), rng.choice(sorted(_DST_TEXTS))) for position in positions}
    script = [_P]
    for turn in range(1, turns + 1):
        script.extend([("agent", f"turn {turn}"), *([marks[turn]] if turn in marks else [])])
    return {
        "name": f"t{index:02d}", "native": rng.random() < 0.4, "suite": rng.choice(("api", "queue", "cache")),
        "model": rng.choice(("model-a", "model-b")), "reward": rng.choice((1.0, 1.0, 0.0, None)), "script": script,
        "dirty": any(position < turns and _DST_TEXTS[text] != "automated" for position, (_, text) in marks.items()),
        "kinds": [_DST_TEXTS[text] for _, text in marks.values()], "trailing": sum(position == turns for position in marks),
    }


def _dst_match(row: Mapping[str, Any], specs: Sequence[Mapping[str, Any]]) -> bool:
    measured = [spec for spec in specs if spec["reward"] is not None]
    clean = [spec for spec in measured if not spec["dirty"]]
    expect = {
        "runs": len(specs), "unmeasured": len(specs) - len(measured), "contaminated": sum(spec["dirty"] for spec in specs), "measured": len(measured),
        "passed": sum(spec["reward"] == 1.0 for spec in measured), "clean_measured": len(clean), "clean_passed": sum(spec["reward"] == 1.0 for spec in clean),
    }
    rate = round(expect["clean_passed"] / len(clean), 6) if clean else None
    return bool(specs) and all(row[key] == value for key, value in expect.items()) and row["clean_pass_rate"] == rate


def _dst_seeded(root: Path, seed: int) -> None:
    rng = random.Random(seed)
    specs = [_dst_spec(rng, index) for index in range(12)]
    (root / "clean").mkdir(parents=True, exist_ok=True)
    for spec in specs:
        for tree in ("all", *(() if spec["dirty"] else ("clean",))):
            _dst_write(root / tree, spec["name"], spec["native"], spec["suite"], spec["reward"], {"solo": (spec["model"], spec["script"])})
    report = audit_interventions(root / "all", ignores=_DST_IGNORES)
    assert canon(report) == canon(audit_interventions(root / "all", ignores=_DST_IGNORES)), seed
    assert report["audited"] == 12 and report["faults"] == [] and _dst_match(report["overall"], specs), seed
    assert set(report["by_suite"]) == {spec["suite"] for spec in specs} and set(report["by_model"]) == {spec["model"] for spec in specs}, seed
    assert all(_dst_match(row, [spec for spec in specs if spec["suite"] == suite]) for suite, row in report["by_suite"].items()), seed
    assert all(_dst_match(row, [spec for spec in specs if spec["model"] == model]) for model, row in report["by_model"].items()), seed
    assert all(_dst_match(row, [spec for spec in specs if (spec["suite"], spec["model"]) == (row["suite"], row["model"])]) for row in report["by_suite_model"]), seed
    kinds = Counter(kind for spec in specs for kind in spec["kinds"])
    assert report["kinds"] == {kind: kinds[kind] for kind in KINDS} and report["timings"]["trailing"] == sum(spec["trailing"] for spec in specs), seed
    assert {row["trial"] for row in report["runs"] if row["contaminated"]} == {f"jobs/{spec['name']}" for spec in specs if spec["dirty"]}, seed
    assert all(row["contaminating"] == (row["author"] != "harness" and row["timing"] != "trailing") for row in report["findings"]), seed
    scrubbed = audit_interventions(root / "clean", ignores=_DST_IGNORES)
    assert scrubbed["contaminated_count"] == 0 and scrubbed["overall"]["pass_rate"] == report["overall"]["clean_pass_rate"], seed
    assert scrubbed["overall"]["runs"] == report["overall"]["runs"] - report["overall"]["contaminated"], seed


def _dst_reasons(root: Path) -> list[str]:
    report = audit_interventions(root)
    assert not report["ok"] and report["audited"] + report["unaudited"] == report["trial_count"]
    return [row["reason"] for row in report["faults"]]


def _dst_faults(root: Path, happy: Path) -> None:
    module, real_open = sys.modules[__name__], Path.open
    solo = {"solo": ("model-a", [_P, _A, ("user", "continue"), _A])}
    _dst_write(root / "bad", "broken", False, "api", 1.0, solo)
    (root / "bad" / "jobs" / "broken" / "agent" / "trajectory.json").write_text("{", encoding="utf-8")
    report = audit_interventions(root / "bad")
    assert report["faults"] == [{"trial": "jobs/broken", "reason": "malformed"}] and (report["audited"], report["unaudited"]) == (0, 1)
    _dst_write(root / "one", "native", True, "api", 1.0, solo)
    assert audit_interventions(root / "one")["findings"][0]["timing"] == "mid"
    with patch.object(module, "MAX_LOG_LINES", 3):
        capped = audit_interventions(root / "one")
    assert capped["truncated"] and capped["contaminated_count"] == 1 and capped["findings"][0]["timing"] == "late"
    assert capped["faults"] == [{"trial": "jobs/native", "reason": "step_limit"}] and capped["unaudited"] == 0
    with patch.object(module, "MAX_TRACE_BYTES", 8):
        assert _dst_reasons(root / "one") == ["oversized"]

    def broken(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self.name.endswith(".stdout.log"):
            raise OSError("injected read failure")
        return real_open(self, *args, **kwargs)

    with patch.object(Path, "open", broken):
        assert _dst_reasons(root / "one") == ["unreadable"]
    log = root / "one" / "jobs" / "native" / "solo.stdout.log"
    log.write_text("plain agent transcript\n", encoding="utf-8")
    assert _dst_reasons(root / "one") == ["unstructured"]
    log.write_text("", encoding="utf-8")
    assert audit_interventions(root / "one")["ok"]
    log.unlink()
    assert _dst_reasons(root / "one") == ["no_trace"]
    (root / "links").mkdir(parents=True, exist_ok=True)
    if not (root / "links" / "jump").is_symlink():
        (root / "links" / "jump").symlink_to(root / "bad" / "jobs" / "broken")
    assert _dst_reasons(root / "links") == ["symlink"]
    assert audit_interventions(happy, max_trials=1)["truncated"]
    limited = audit_interventions(happy, max_findings=1)
    assert limited["truncated"] and len(limited["findings"]) == 1 and limited["intervention_count"] == 5 and limited["contaminated_count"] == 3


def _dst_cli(root: Path, happy: Path) -> None:
    code, output, errors = _capture(["--help"])
    assert code == 0 and errors == "" and all(flag in output for flag in ("--json", "--strict", "--out", "--root", "--ignore"))
    code, output, errors = _capture(["--root", str(happy), "--json", "--strict"])
    assert code == 1 and errors == "" and output == canon(json.loads(output)) + "\n" and json.loads(output)["contaminated_count"] == 3
    assert _capture(["--root", str(happy), "--json"])[0] == 0
    code, output, errors = _capture(["--root", str(happy), "--task", "cache", "--json", "--strict"])
    assert code == 0 and errors == "" and json.loads(output)["ok"]
    target = root / "nested" / "report.json"
    code, output, errors = _capture(["--root", str(happy), "--json", "--out", str(target)])
    written = target.read_text(encoding="utf-8")
    assert code == 0 and output == "" and written == canon(json.loads(written)) + "\n"
    code, output, errors = _capture(["--root", str(happy)])
    assert code == 0 and all(label in output for label in ("by_suite", "by_model", "by_suite_model", "CONTAMINATED", "finding jobs/alpha"))
    auto = {"main": ("model-a", [_P, _A, ("user", "[auto] context compacted"), _A])}
    _dst_write(root / "auto", "only", False, "api", 1.0, auto)
    assert _capture(["--root", str(root / "auto"), "--strict"])[0] == 1
    assert _capture(["--root", str(root / "auto"), "--strict", "--ignore", r"^\[auto\]"])[0] == 0
    code, output, errors = _capture(["--root", str(root / "bad"), "--strict"])
    assert code == 1 and errors == "" and "fault jobs/broken malformed" in output
    assert _capture(["--root", str(happy), "--out", str(happy / "report.json")])[0] == 2 and not (happy / "report.json").exists()
    code, output, errors = _capture(["--root", str(root / "missing")])
    assert code == 2 and output == "" and "missing run root" in errors
    if not (root / "root-link").is_symlink():
        (root / "root-link").symlink_to(happy)
    assert _capture(["--root", str(root / "root-link")])[0] == 2 and _capture([])[0] == 2
    for bad in (["--ignore", "("], ["--ignore", ""], ["--max-trials", "0"], ["--max-findings", "x"]):
        code, output, errors = _capture(["--root", str(happy), *bad])
        assert code == 2 and output == "" and "error:" in errors, bad


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_units()
    happy = _dst_tree(root / "happy")
    _dst_happy(happy)
    for seed in DST_SEEDS:
        _dst_seeded(root / f"seed-{seed}", seed)
    _dst_faults(root, happy)
    _dst_cli(root, happy)
    args = build_parser().parse_args(["--root", str(happy)])
    assert args.out is None and not args.strict and not args.json and args.ignore == []
    assert args.max_trials == MAX_TRIALS and args.max_findings == MAX_FINDINGS and MAX_LOG_LINES == 20_000 and MAX_TRACE_BYTES == 8 << 20


if __name__ == "__main__":
    raise SystemExit(main())
