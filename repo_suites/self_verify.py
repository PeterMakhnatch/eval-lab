from __future__ import annotations

import argparse
import json
import re
from collections.abc import Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from . import harbor_import, trace_audit
from .rt_common import canon

SCHEMA, MAX_RUNS, MAX_SEATS, MAX_STEPS = 1, 256, 64, 4096
MAX_CALLS, MAX_CHECKS, MAX_SUITES, MAX_ENTRIES = 64, 64, 128, 4096
MAX_COMMAND, MAX_JSON_BYTES, MAX_TRAJ_BYTES = 4000, 4 << 20, 16 << 20
MAX_YIELDS = MAX_RUNS * MAX_SEATS
SCOPE = "run-level reward for each yield; a yield is a seat that edited and then stopped"
EDIT_TOOLS = frozenset({"apply_patch", "str_replace_editor", "str_replace", "write", "edit", "create_file", "write_file"})
BACKTICK_RE = re.compile(r"`([^`\n]{1,240})`")
MARKERS = frozenset({"unittest", "pytest", "make", "-m"})
GROUPS = ("verified", "unverified")
EMPTY = {"state": "unmeasured", "last_edit": None, "yield_at": None, "check_at": None, "matched": None}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites.self_verify")
    parser.add_argument("paths", nargs="+", type=Path)
    for name in ("task", "mode", "seat", "model"):
        parser.add_argument(f"--{name}")
    parser.add_argument("--check", action="append", default=None)
    parser.add_argument("--suite", type=Path)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--out", type=Path)
    return parser


def _read_json(path: Path, limit: int = MAX_JSON_BYTES) -> dict[str, Any]:
    assert 0 < limit <= MAX_TRAJ_BYTES
    if not path.exists():
        return {}
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"not a regular evidence file: {path}")
    with path.open("rb") as handle:
        raw = handle.read(limit + 1)
    if len(raw) > limit:
        raise ValueError(f"evidence file exceeds size limit: {path}")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError(f"expected JSON object: {path}")
    return value


def _kind(path: Path) -> str | None:
    if path.is_symlink() or not path.is_dir():
        return None
    logs = [child for child in path.glob("*.stdout.log") if child.is_file() and not child.is_symlink()]
    if (path / "events.jsonl").is_file() or logs[:MAX_SEATS]:
        return "native"
    if (path / "result.json").is_file() and (path / "agent" / "trajectory.json").is_file():
        return "harbor"
    return None


def discover_runs(paths: Sequence[Path]) -> tuple[tuple[Path, str], ...]:
    assert 0 < len(paths) <= MAX_RUNS
    found: dict[Path, str] = {}
    for path in paths:
        if not path.exists():
            raise ValueError(f"path does not exist: {path}")
        kind = _kind(path)
        if kind is not None:
            found[path.resolve()] = kind
            continue
        if path.is_symlink() or not path.is_dir():
            raise ValueError(f"not a run directory: {path}")
        _collect_children(path, found)
    if not 0 < len(found) <= MAX_RUNS:
        raise ValueError(f"expected 1 to {MAX_RUNS} runs; found {len(found)}")
    return tuple(sorted(found.items()))


def _collect_children(path: Path, found: dict[Path, str]) -> None:
    children: list[Path] = []
    for index, child in enumerate(path.iterdir()):
        if index >= MAX_ENTRIES:
            raise ValueError(f"directory exceeds {MAX_ENTRIES} entries: {path}")
        children.append(child)
    for child in sorted(children, key=lambda item: item.name):
        if child.is_dir() and not child.is_symlink() and (kind := _kind(child)) is not None:
            found[child.resolve()] = kind


def _collapsed(command: str) -> str:
    assert isinstance(command, str)
    return " ".join(trace_audit._unwrap_command(command[:MAX_COMMAND]).split())


def _signature(command: str) -> str:
    parts = _collapsed(command).split()
    assert len(parts) <= MAX_COMMAND
    for index, part in enumerate(parts[:MAX_CHECKS]):
        base = part.rsplit("/", 1)[-1]
        if base in MARKERS or base.startswith("pytest"):
            return " ".join(parts[index:])
    return " ".join(parts)


def _needles(commands: Sequence[str]) -> tuple[str, ...]:
    assert len(commands) <= MAX_CHECKS
    found: list[str] = []
    for command in commands:
        for needle in (_collapsed(command), _signature(command)):
            if needle and needle not in found and len(found) < MAX_CHECKS:
                found.append(needle)
    return tuple(found)


def _matched(command: str, tool: str, needles: Sequence[str], generic: bool) -> str | None:
    assert len(needles) <= MAX_CHECKS
    if tool.rsplit("/", 1)[-1] in EDIT_TOOLS or trace_audit.classify_phase(command) == "edit":
        return None
    collapsed, signature = _collapsed(command), _signature(command)
    for needle in needles:
        if needle in collapsed or needle in signature:
            return needle
    if generic and trace_audit.classify_phase(command) == "test":
        return "generic"
    return None


def _verdict(steps: Sequence[Mapping[str, Any]], needles: Sequence[str], generic: bool) -> dict[str, Any]:
    assert len(steps) <= MAX_STEPS
    last_edit = last_check = last_assistant = None
    matched: str | None = None
    tool_after = False
    for step in steps:
        index = step.get("index")
        assert type(index) is int and 0 <= index < MAX_STEPS
        if step.get("kind") == "assistant" and str(step.get("text") or "").strip():
            last_assistant, tool_after = index, False
            continue
        if step.get("kind") != "tool":
            continue
        tool_after = tool_after or last_assistant is not None
        command, tool = str(step.get("command") or ""), str(step.get("tool") or "")
        if tool.rsplit("/", 1)[-1] in EDIT_TOOLS or trace_audit.classify_phase(command) == "edit":
            last_edit = index
            continue
        hit = _matched(command, tool, needles, generic)
        if hit is not None:
            last_check, matched = index, hit
    verified = last_assistant is not None and not tool_after and last_edit is not None and last_check is not None and last_edit < last_check < last_assistant
    if last_assistant is None or tool_after:
        state = "open"
    elif last_edit is None:
        state = "no_edit"
    else:
        state = "verified" if verified else "unverified"
    yielded = state in ("verified", "unverified", "no_edit")
    return {"state": state, "last_edit": last_edit, "yield_at": last_assistant if yielded else None,
            "check_at": last_check if verified else None, "matched": matched if verified else None}


def _log_steps(path: Path) -> list[dict[str, Any]] | None:
    if path.is_symlink() or not path.is_file():
        return None
    steps = trace_audit.parse_seat_log(path)["steps"]
    if not steps or steps[0]["kind"] == "text":
        return None
    return list(steps[:MAX_STEPS])


def _logs(run: Path) -> dict[str, Path]:
    found: dict[str, Path] = {}
    logs = sorted(path for path in run.glob("*.stdout.log") if path.is_file() and not path.is_symlink())
    for path in logs[:MAX_SEATS]:
        name = path.name.removesuffix(".stdout.log")
        seat = name.removesuffix(".pass2")
        if seat and (seat not in found or not name.endswith(".pass2")):
            found[seat] = path
    return found


def _suite_name(task: str) -> str:
    prefix = "repo-suites/"
    return task[len(prefix):] if task.startswith(prefix) else task


def _reward(value: Any) -> int | None:
    if isinstance(value, bool) or type(value) not in (int, float):
        return None
    if value == 1:
        return 1
    if value == 0:
        return 0
    return None


def _harbor_reward(res: Mapping[str, Any]) -> int | None:
    verifier = res.get("verifier_result")
    rewards = verifier.get("rewards") if isinstance(verifier, dict) else None
    if not isinstance(rewards, dict) or "reward" not in rewards:
        return None
    return _reward(rewards.get("reward"))


def _harbor_steps(traj: Mapping[str, Any]) -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = []
    raw_steps = traj.get("steps")
    if not isinstance(raw_steps, list):
        return steps
    for raw in raw_steps[:MAX_STEPS]:
        if len(steps) >= MAX_STEPS or not isinstance(raw, dict):
            continue
        message = raw.get("message") if isinstance(raw.get("message"), str) else ""
        calls = raw.get("tool_calls") if isinstance(raw.get("tool_calls"), list) else []
        if str(raw.get("source") or "agent") == "agent" and message.strip() and not calls:
            steps.append({"index": len(steps), "kind": "assistant", "text": message, "tool": "", "command": ""})
        for call in calls[:MAX_CALLS]:
            if len(steps) >= MAX_STEPS or not isinstance(call, dict):
                continue
            args = call.get("arguments") if isinstance(call.get("arguments"), dict) else {}
            command = args.get("command") if isinstance(args.get("command"), str) else canon(args) if args else str(call.get("function_name") or "")
            steps.append({"index": len(steps), "kind": "tool", "text": "", "tool": str(call.get("function_name") or ""), "command": command})
    return steps


def _harbor_seats(res: Mapping[str, Any], traj: Mapping[str, Any]) -> list[tuple[str, str, list[dict[str, Any]]]]:
    model = harbor_import._extract_model(res, traj)
    seats = [("main", model, _harbor_steps(traj))]
    taken = {"main"}
    for index, (raw, sub) in enumerate(harbor_import._subagent_entries(traj.get("subagent_trajectories")), start=1):
        if len(seats) >= MAX_SEATS:
            break
        name = raw if raw not in taken else f"{raw}-{index}"
        taken.add(name)
        sub_model = harbor_import._extract_model({}, sub)
        seats.append((name, model if sub_model == "unknown" else sub_model, _harbor_steps(sub)))
    return seats


def _instruction_commands(directory: Path) -> list[str]:
    if directory.is_symlink() or not directory.is_dir():
        return []
    found: list[str] = []
    files = sorted(path for path in directory.glob("*.md") if path.is_file() and not path.is_symlink())
    for path in files[:MAX_SEATS]:
        for match in BACKTICK_RE.finditer(path.read_text(encoding="utf-8")[:MAX_JSON_BYTES]):
            if len(found) >= MAX_CHECKS:
                return found
            command = match.group(1).strip()
            if command and trace_audit.classify_phase(command) == "test":
                found.append(command)
    return found


def _config_commands(path: Path) -> tuple[str, tuple[str, ...]]:
    data = _read_json(path)
    task, checks = data.get("task"), data.get("checks")
    if not isinstance(task, str) or not task or not isinstance(checks, list):
        raise ValueError(f"invalid verify config: {path}")
    commands: list[str] = []
    for item in checks[:MAX_CHECKS]:
        argv = item.get("argv") if isinstance(item, dict) else None
        if isinstance(argv, list) and argv and len(argv) <= 32 and all(isinstance(part, str) and part for part in argv):
            commands.append(" ".join(argv))
    if not commands:
        raise ValueError(f"verify config has no checks: {path}")
    return task, tuple(commands)


def _load_one_suite(root: Path) -> tuple[str, tuple[str, ...]] | None:
    config = root / "tests" / "verify_config.json"
    if config.is_symlink() or not config.is_file():
        return None
    task, commands = _config_commands(config)
    merged = tuple(dict.fromkeys((*commands, *_instruction_commands(root / "instructions"))))
    return task, merged[:MAX_CHECKS]


def load_suite_checks(root: Path) -> dict[str, tuple[str, ...]]:
    assert isinstance(root, Path)
    if root.is_symlink() or not root.is_dir():
        raise ValueError(f"not a suite directory: {root}")
    one = _load_one_suite(root)
    if one is not None:
        return {one[0]: one[1]}
    found: dict[str, tuple[str, ...]] = {}
    children: list[Path] = []
    for index, child in enumerate(root.iterdir()):
        if index >= MAX_ENTRIES:
            raise ValueError(f"directory exceeds {MAX_ENTRIES} entries: {root}")
        children.append(child)
    for child in sorted(children, key=lambda item: item.name)[:MAX_SUITES]:
        if child.is_dir() and not child.is_symlink() and (loaded := _load_one_suite(child)) is not None:
            found[loaded[0]] = loaded[1]
    if not found:
        raise ValueError(f"no verify_config.json under {root}")
    return found


def _commands_for(task: str, explicit: Sequence[str], suite_map: Mapping[str, tuple[str, ...]]) -> tuple[str, ...]:
    if suite_map and task not in suite_map and not explicit:
        raise ValueError(f"no checks for suite {task}")
    return tuple(dict.fromkeys((*explicit, *suite_map.get(task, ()))))[:MAX_CHECKS]


def _new_bucket() -> dict[str, Any]:
    groups = {name: {"yields": 0, "passed": 0, "failed": 0, "unmeasured": 0} for name in GROUPS}
    return {"yields": 0, "verified": 0, "unverified": 0, "passed": 0, "failed": 0, "unmeasured": 0, "groups": groups}


def _rate(numer: int, denom: int) -> float | None:
    assert 0 <= numer <= denom
    return None if denom <= 0 else round(numer / denom, 6)


def _add_yield(bucket: dict[str, Any], state: str, reward: int | None) -> None:
    assert state in GROUPS and bucket["yields"] < MAX_YIELDS
    bucket["yields"] += 1
    bucket[state] += 1
    bin_name = "passed" if reward == 1 else "failed" if reward == 0 else "unmeasured"
    bucket[bin_name] += 1
    group = bucket["groups"][state]
    group["yields"] += 1
    group[bin_name] += 1


def _finish(bucket: dict[str, Any]) -> dict[str, Any]:
    groups = {name: {**bucket["groups"][name], "pass_rate": _rate(bucket["groups"][name]["passed"], bucket["groups"][name]["passed"] + bucket["groups"][name]["failed"])} for name in GROUPS}
    measured = bucket["passed"] + bucket["failed"]
    return {"yields": bucket["yields"], "verified": bucket["verified"], "unverified": bucket["unverified"],
            "verify_rate": _rate(bucket["verified"], bucket["yields"]), "passed": bucket["passed"],
            "failed": bucket["failed"], "unmeasured": bucket["unmeasured"], "pass_rate": _rate(bucket["passed"], measured),
            "groups": groups}


def _seat_row(seat: str, model: str, steps: list[dict[str, Any]] | None, commands: Sequence[str]) -> dict[str, Any]:
    verdict = EMPTY if steps is None else _verdict(steps, _needles(commands), not commands)
    return {"seat": seat, "model": model, **verdict}


def _keep(row: Mapping[str, Any], seat: str | None, model: str | None) -> bool:
    return (seat is None or row["seat"] == seat) and (model is None or row["model"] == model)


def _native_rows(run: Path, models: Mapping[str, Any], commands: Sequence[str], seat: str | None, model: str | None) -> list[dict[str, Any]]:
    logs = _logs(run)
    names = [name for name in models if isinstance(name, str)]
    for name in logs:
        if name not in names and len(names) < MAX_SEATS:
            names.append(name)
    rows = []
    for name in names[:MAX_SEATS]:
        chosen = models.get(name)
        row = _seat_row(name, chosen if isinstance(chosen, str) and chosen else "unknown", _log_steps(logs[name]) if name in logs else None, commands)
        if _keep(row, seat, model):
            rows.append(row)
    return rows


def _harbor_rows(res: Mapping[str, Any], traj: Mapping[str, Any], commands: Sequence[str], seat: str | None, model: str | None) -> list[dict[str, Any]]:
    return [row for name, seat_model, steps in _harbor_seats(res, traj) if _keep(row := _seat_row(name, seat_model, steps, commands), seat, model)]


def _analyze_native(run: Path, explicit: Sequence[str], suite_map: Mapping[str, tuple[str, ...]], task: str | None, mode: str | None, seat: str | None, model: str | None) -> dict[str, Any] | None:
    summary, details = _read_json(run / "summary.json"), _read_json(run / "details.json")
    suite = _suite_name(str(details.get("task") or summary.get("task") or "unknown"))
    actual = str(summary.get("orchestration_mode") or details.get("mode") or summary.get("mode") or "unknown")
    if (task is not None and task != suite) or (mode is not None and mode != actual):
        return None
    raw_models = summary.get("seat_models")
    models: dict[str, Any] = raw_models if isinstance(raw_models, dict) else {}
    seats = _native_rows(run, models, _commands_for(suite, explicit, suite_map), seat, model)
    if not seats and (seat is not None or model is not None):
        return None
    reward = _reward(details.get("reward", summary.get("reward")))
    return {"run": str(summary.get("label") or run.name), "suite": suite, "mode": actual, "reward": reward, "seats": seats}


def _analyze_harbor(run: Path, explicit: Sequence[str], suite_map: Mapping[str, tuple[str, ...]], task: str | None, mode: str | None, seat: str | None, model: str | None) -> dict[str, Any] | None:
    res, traj = _read_json(run / "result.json"), _read_json(run / "agent" / "trajectory.json", MAX_TRAJ_BYTES)
    suite = _suite_name(str(res.get("task_name") or run.parent.name))
    subs = harbor_import._subagent_entries(traj.get("subagent_trajectories"))
    actual = "harbor-multi" if subs else "harbor"
    if (task is not None and task != suite) or (mode is not None and mode != actual):
        return None
    seats = _harbor_rows(res, traj, _commands_for(suite, explicit, suite_map), seat, model)
    if not seats and (seat is not None or model is not None):
        return None
    return {"run": str(res.get("trial_name") or run.name), "suite": suite, "mode": actual, "reward": _harbor_reward(res), "seats": seats}


def _accumulate(runs: Sequence[Mapping[str, Any]]) -> tuple[dict[str, Any], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    total, by_suite, by_model = _new_bucket(), {}, {}
    for run in runs:
        reward = run["reward"]
        assert reward in (0, 1, None)
        for row in run["seats"]:
            if row["state"] not in GROUPS:
                continue
            _add_yield(total, row["state"], reward)
            _add_yield(by_suite.setdefault(run["suite"], _new_bucket()), row["state"], reward)
            _add_yield(by_model.setdefault(row["model"], _new_bucket()), row["state"], reward)
    return total, by_suite, by_model


def build_report(paths: Sequence[Path], task: str | None = None, mode: str | None = None, seat: str | None = None, model: str | None = None, checks: Sequence[str] = (), suite: Path | None = None) -> dict[str, Any]:
    assert 0 < len(paths) <= MAX_RUNS
    if "" in (task, mode, seat, model) or any(not item.strip() for item in checks):
        raise ValueError("filters and check commands must not be empty")
    explicit = tuple(checks)
    assert len(explicit) <= MAX_CHECKS
    suite_map = load_suite_checks(suite) if suite is not None else {}
    runs = []
    for run_path, kind in discover_runs(paths):
        record = (_analyze_native if kind == "native" else _analyze_harbor)(run_path, explicit, suite_map, task, mode, seat, model)
        if record is not None:
            runs.append(record)
    assert len(runs) <= MAX_RUNS
    total, by_suite, by_model = _accumulate(runs)
    finished = _finish(total)
    assert finished["verified"] + finished["unverified"] == finished["yields"]
    return {"schema": SCHEMA, "ok": finished["unverified"] == 0, "scope": SCOPE, "generic": not bool(explicit or suite_map),
            "run_count": len(runs), **finished, "by_suite": {key: _finish(value) for key, value in sorted(by_suite.items())},
            "by_model": {key: _finish(value) for key, value in sorted(by_model.items())}, "runs": runs}



def _bucket_lines(label: str, bucket: Mapping[str, Any]) -> list[str]:
    measured = bucket["passed"] + bucket["failed"]
    shown = "n/a" if bucket["verify_rate"] is None else f"{bucket['verify_rate']:.2%}"
    passed = "n/a" if bucket["pass_rate"] is None else f"{bucket['pass_rate']:.2%}"
    lines = [f"{label}: verified={bucket['verified']} unverified={bucket['unverified']} verify_rate={shown} pass_rate={passed} ({bucket['passed']}/{measured})"]
    for name in GROUPS:
        group = bucket["groups"][name]
        rate = "n/a" if group["pass_rate"] is None else f"{group['pass_rate']:.2%}"
        lines.append(f"  {name}: pass_rate={rate} ({group['passed']}/{group['passed'] + group['failed']})")
    return lines


def format_text(report: Mapping[str, Any]) -> str:
    lines = [f"Self-verify: {report['run_count']} runs, {report['yields']} yields, ok={report['ok']}", str(report["scope"])]
    lines.extend(_bucket_lines("overall", report))
    for key in ("by_suite", "by_model"):
        lines.append(key + ":")
        for name, bucket in report[key].items():
            lines.extend(_bucket_lines(f"{key[3:]} {name}", bucket))
    for run in report["runs"]:
        for row in run["seats"]:
            if row["state"] == "unverified":
                lines.append(f"{run['run']}/{row['seat']}: unverified last_edit={row['last_edit']}")
    return "\n".join(lines)


def _write(path: Path | None, rendered: str) -> None:
    if path is None:
        print(rendered)
        return
    if path.exists() or path.is_symlink():
        raise ValueError(f"refusing to overwrite {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(rendered + "\n", encoding="utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    checks = () if args.check is None else tuple(args.check)
    try:
        report = build_report(args.paths, args.task, args.mode, args.seat, args.model, checks, args.suite)
        _write(args.out, canon(report) if args.json else format_text(report))
        return int(args.strict and not report["ok"])
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _native(root: Path, name: str, task: str, mode: str, reward: int, seats: dict[str, list[tuple[str, str]]]) -> Path:
    run = root / name
    run.mkdir(parents=True)
    summary = {"label": name, "task": task, "mode": mode, "reward": reward, "seat_models": {seat: f"model-{seat}" for seat in seats}}
    (run / "summary.json").write_text(canon(summary), encoding="utf-8")
    (run / "events.jsonl").write_text("", encoding="utf-8")
    for seat, actions in seats.items():
        lines = []
        for index, (kind, command) in enumerate(actions[:MAX_STEPS]):
            if kind == "yield":
                lines.append(canon({"type": "message_end", "message": {"role": "assistant", "content": command}}))
                continue
            call_id = f"c{index}"
            lines.append(canon({"type": "tool_execution_start", "toolCallId": call_id, "toolName": "bash", "args": {"command": command}}))
            lines.append(canon({"type": "tool_execution_end", "toolCallId": call_id, "isError": False, "result": "ok"}))
        (run / f"{seat}.stdout.log").write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
    return run


def _hstep(command: str, done: bool = False) -> dict[str, Any]:
    if done:
        return {"source": "agent", "message": command, "tool_calls": []}
    return {"source": "agent", "message": "working", "tool_calls": [{"tool_call_id": "c", "function_name": "bash", "arguments": {"command": command}}]}


def _harbor(root: Path, name: str, task: str, model: str, reward: int | None, steps: list[dict[str, Any]], subs: dict[str, Any] | None = None) -> Path:
    trial = root / name
    (trial / "agent").mkdir(parents=True)
    result: dict[str, Any] = {"task_name": task, "trial_name": name, "agent_info": {"model_info": {"name": model}}}
    if reward is not None:
        result["verifier_result"] = {"rewards": {"reward": reward}}
    (trial / "result.json").write_text(canon(result), encoding="utf-8")
    traj: dict[str, Any] = {"steps": steps, "agent": {"model_name": model}, **({"subagent_trajectories": subs} if subs else {})}
    (trial / "agent" / "trajectory.json").write_text(canon(traj), encoding="utf-8")
    return trial


def _dst_runs(root: Path, check: str) -> dict[str, Any]:
    runs = root / "runs"
    _native(runs, "pass", "api", "team", 1, {"a": [("edit", "git commit -am x"), ("check", check), ("yield", "Done.")], "b": [("edit", "git commit -am x"), ("yield", "Done.")]})
    _native(runs, "fail", "api", "team", 0, {"a": [("edit", "git commit -am x"), ("yield", "Done.")], "b": [("check", check), ("edit", "git commit -am y"), ("yield", "Done.")]})
    _native(runs, "open", "api", "team", 1, {"a": [("edit", "git commit -am x"), ("check", check), ("yield", "Done."), ("other", "ls")]})
    _native(runs, "quiet", "api", "team", 1, {"a": [("yield", "Done.")]})
    torn = _native(runs, "torn", "api", "silent", 0, {"a": [("yield", "Done.")]})
    (torn / "a.stdout.log").write_text("truncated{\n", encoding="utf-8")
    ok_steps = [_hstep("git commit -am x"), _hstep("python -m unittest discover -s tests/unit"), _hstep("Done.", True)]
    reviewer = {"agent": {"model_name": "claude"}, "steps": [_hstep("git add src"), _hstep("pytest -q"), _hstep("Done.", True)]}
    _harbor(runs, "trial-ok", "repo-suites/repo-api-migration", "claude", 1, ok_steps, {"reviewer": reviewer})
    _harbor(runs, "trial-miss", "repo-api-migration", "claude", None, [_hstep("git commit -am x"), _hstep(check), _hstep("Done.", True)])
    report = build_report([runs], checks=(check,))
    assert report == build_report([runs], checks=(check,))
    assert (report["run_count"], report["yields"], report["verified"], report["unverified"], report["ok"]) == (7, 7, 3, 4, False)
    assert report["verify_rate"] == 0.428571 and report["pass_rate"] == 0.666667
    assert report["groups"]["verified"]["pass_rate"] == 1.0 and report["groups"]["unverified"]["pass_rate"] == 0.5
    assert report["by_suite"]["api"]["groups"]["unverified"]["pass_rate"] == 0.333333
    assert report["by_model"]["model-b"]["pass_rate"] == 0.5 and build_report([runs], checks=(check,), mode="team")["yields"] == 4
    editor = [{"index": 0, "kind": "tool", "tool": "apply_patch", "command": "", "text": ""}, {"index": 1, "kind": "tool", "tool": "bash", "command": check, "text": ""}, {"index": 2, "kind": "assistant", "text": "Done.", "tool": "", "command": ""}]
    assert _verdict(editor, _needles((check,)), False)["state"] == "verified"
    return report


def _dst_flags(root: Path, runs: Path, check: str, report: dict[str, Any]) -> None:
    suite = root / "suite" / "api"
    (suite / "tests").mkdir(parents=True)
    (suite / "instructions").mkdir()
    (suite / "tests" / "verify_config.json").write_text(canon({"task": "api", "checks": [{"name": "unit", "argv": check.split()}]}), encoding="utf-8")
    (suite / "instructions" / "a.md").write_text("Run `python -m unittest discover -s tests/unit -v`.\n", encoding="utf-8")
    seen = root / "suite-runs"
    _native(seen, "seen", "api", "team", 1, {"a": [("edit", "git commit -am x"), ("check", "python -m unittest discover -s tests/unit -v"), ("yield", "Done.")]})
    _native(seen, "wrong", "api", "team", 0, {"a": [("edit", "git commit -am x"), ("check", "pytest -q"), ("yield", "Done.")]})
    suited = build_report([seen], suite=suite)
    assert suited["verified"] == 1 and suited["unverified"] == 1 and suited["runs"][0]["seats"][0]["matched"] == "-m unittest discover -s tests/unit"
    _native(seen, "other", "other", "team", 0, {"a": [("yield", "Done.")]})
    assert "no checks" in _capture((str(seen / "other"), "--suite", str(suite)))[2]
    faults = root / "faults"
    faults.mkdir()
    (faults / "empty").mkdir()
    (faults / "file.txt").write_text("x", encoding="utf-8")
    broken = faults / "broken"
    broken.mkdir()
    (broken / "events.jsonl").write_text("", encoding="utf-8")
    (broken / "summary.json").write_text("{", encoding="utf-8")
    for argv in ((str(root / "missing"),), (str(faults / "empty"),), (str(faults / "file.txt"),), (str(broken),), (str(runs), "--check", "")):
        code, output, errors = _capture(argv)
        assert code == 2 and output == "" and "error:" in errors, argv
    code, output, errors = _capture(("--help",))
    assert code == 0 and "--json" in output and "--strict" in output and "--out" in output and errors == ""
    args = (str(runs), "--check", check, "--json")
    assert _capture((*args, "--strict"))[0] == 1
    target = root / "nested" / "self-verify.json"
    assert _capture((*args, "--out", str(target))) == (0, "", "")
    assert target.read_text(encoding="utf-8") == canon(report) + "\n" and _capture((*args, "--out", str(target)))[0] == 2
    text = _capture((str(runs), "--check", check))
    assert text[0] == 0 and text[1] == format_text(report) + "\n" and "suite api:" in text[1] and "pass_rate=" in text[1]
    _native(root / "generic", "g", "api", "team", 1, {"a": [("edit", "git commit -am x"), ("check", "pytest -q"), ("yield", "Done.")]})
    generic = json.loads(_capture((str(root / "generic"), "--strict", "--json"))[1])
    assert generic["ok"] and generic["generic"] and generic["verified"] == 1 and generic["pass_rate"] == 1.0


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    check = "python3 -m unittest discover -s tests/unit"
    _dst_flags(root, root / "runs", check, _dst_runs(root, check))


if __name__ == "__main__":
    raise SystemExit(main())
