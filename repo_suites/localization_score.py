from __future__ import annotations

import argparse
import io
import json
import re
import shlex
from collections.abc import Mapping, Sequence
from contextlib import redirect_stdout
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import builder, harbor_import, spec, store, trace_audit
from .rt_common import canon, normalize_claim, read_chain

MAX_BYTES = 32 << 20
MAX_CALLS = 64
MAX_COMMAND = 128 << 10
MAX_SEATS = 64
READ_TOOLS = frozenset(("read", "read_file", "view", "view_file"))
EDIT_TOOLS = frozenset(("edit", "edit_file", "write", "write_file", "replace", "create_file"))
READ_COMMANDS = frozenset(("cat", "head", "tail", "less", "more", "nl", "wc", "stat", "file", "sed", "grep", "rg"))
EDIT_COMMANDS = frozenset(("tee", "touch", "rm", "mv", "cp"))
PATCH_PATH = re.compile(r"^(?:\*\*\* (?:Update|Add|Delete|Move to) File: |\*\*\* Move to: )([^\n]+)$", re.M)
FILE_NAME = re.compile(r"[\w.\-/]+\Z")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.localization_score",
        description="Score observable file accesses against the union of reference-fix files.",
    )
    parser.add_argument("target", type=Path, help="Native run, Harbor trial, or parent directory")
    parser.add_argument("--task", help="Override the task name for reference lookup")
    parser.add_argument("--reference", type=Path, help="Override the reference with a JSON array of repo-relative paths")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--strict", action="store_true", help="Fail on missing or invalid evidence, not low scores")
    parser.add_argument("--out", type=Path)
    return parser


def _path(raw: Any, known: set[str], cwd: str = "", *, explicit: bool = False) -> str | None:
    if not isinstance(raw, str) or not raw or raw.startswith("-"):
        return None
    if raw.startswith("/workspace/repo/"):
        raw = raw.removeprefix("/workspace/repo/")
    elif raw.startswith("/"):
        return None
    else:
        raw = cwd + raw.removeprefix("./")
    raw = raw.removeprefix("./")
    path = normalize_claim(raw)
    if path is None or path.endswith("/"):
        return None
    if explicit or path in known or (FILE_NAME.fullmatch(path) and "." in path.rsplit("/", 1)[-1]):
        return path
    return None


def _patch_paths(text: str, known: set[str]) -> set[str]:
    return {p for raw in PATCH_PATH.findall(text) if (p := _path(raw, known, explicit=True)) is not None}


def _segments(script: str) -> list[list[str]]:
    lexer = shlex.shlex(script, posix=True, punctuation_chars=";&|<>")
    lexer.whitespace_split = True
    lexer.whitespace = " \t\r"
    segments: list[list[str]] = [[]]
    for token in lexer:
        if len(segments) > MAX_COMMAND:
            raise ValueError("too many shell segments")
        if token == "\n" or token and all(c in ";&|" for c in token):
            segments.append([])
        else:
            segments[-1].append(token)
    return segments


def _operand_indexes(verb: str, args: Sequence[str]) -> set[int]:
    operands: set[int] = set()
    pattern_needed = verb in ("rg", "grep", "sed")
    skip_value = False
    for index, arg in enumerate(args):
        if skip_value:
            skip_value = False
            continue
        if arg in (">", ">>", ">|", "<", "<<"):
            skip_value = True
            continue
        if arg in ("-e", "--regexp", "-f", "--file", "--expression"):
            pattern_needed = False
            skip_value = True
            continue
        if arg in ("-g", "--glob", "-t", "--type", "-A", "-B", "-C", "-n", "--lines") and verb in ("head", "tail", "rg", "grep"):
            skip_value = arg != "-n" or verb in ("head", "tail")
            continue
        if arg.startswith("-"):
            continue
        if pattern_needed:
            pattern_needed = False
            continue
        operands.add(index)
    return operands



def _shell(command: str, known: set[str]) -> tuple[set[str], set[str]]:
    if len(command) > MAX_COMMAND:
        raise ValueError("oversized tool command")
    script = trace_audit._unwrap_command(command)
    reads: set[str] = set()
    edits = _patch_paths(command, known) if "apply_patch" in script else set()
    cwd = ""
    for tokens in _segments(script.replace("\n", ";")):
        if not tokens:
            continue
        verb, *args = tokens
        if verb == "cd" and len(args) == 1:
            directory = args[0].removesuffix("/")
            if directory == "/workspace/repo":
                cwd = ""
            elif directory != ".":
                relative = directory.removeprefix("/workspace/repo/").removeprefix("./")
                cwd = (relative if directory.startswith("/") else cwd + relative) + "/"
            continue
        if verb == "apply_patch":
            continue
        operands = _operand_indexes(verb, args)
        last_operand = max(operands, default=-1)
        for index, token in enumerate(args):
            previous = args[index - 1] if index else ""
            redirection = previous in (">", ">>", ">|", "<")
            if index not in operands and not redirection:
                continue
            path = _path(token, known, cwd, explicit=redirection and bool(FILE_NAME.fullmatch(token)))
            if path is None:
                continue
            if previous in (">", ">>", ">|"):
                edits.add(path)
            elif previous == "<" or (verb == "cp" and index != last_operand):
                reads.add(path)
            elif verb in EDIT_COMMANDS or (verb == "sed" and any(a.startswith("-i") for a in args)):
                edits.add(path)
            elif verb in READ_COMMANDS:
                reads.add(path)
    return reads, edits


def _access(tool: str, args: Mapping[str, Any], known: set[str]) -> tuple[set[str], set[str]]:
    command = args.get("command") or args.get("cmd")
    if isinstance(command, str):
        return _shell(command, known)
    if tool == "apply_patch":
        patch = args.get("patch") or args.get("input")
        return set(), _patch_paths(patch, known) if isinstance(patch, str) else set()
    raw = args.get("path") or args.get("file_path") or args.get("file")
    path = _path(raw, known, explicit=True)
    if path is not None:
        if tool in READ_TOOLS:
            return {path}, set()
        if tool in EDIT_TOOLS:
            return set(), {path}
    return set(), set()


@dataclass
class Seat:
    model: str
    reference: set[str]
    reads: set[str] = field(default_factory=set)
    edits: set[str] = field(default_factory=set)
    turns: int = 0
    first: int | None = None

    def observe(self, tool: str, args: Mapping[str, Any], known: set[str], turn: int) -> None:
        assert 0 < turn <= self.turns
        reads, edits = _access(tool, args, known)
        self.reads.update(reads)
        self.edits.update(edits)
        if self.reference.intersection(reads | edits):
            self.first = turn if self.first is None else min(self.first, turn)

    def report(self, name: str) -> dict[str, Any]:
        return {
            "seat": name, "model": self.model, "turns": self.turns,
            "turns_to_first_relevant_file": self.first,
            "files_read": sorted(self.reads), "files_edited": sorted(self.edits),
            **_metrics(self.reads | self.edits, self.reference),
            "read": _metrics(self.reads, self.reference), "edit": _metrics(self.edits, self.reference),
        }


def _ratio(numerator: int, denominator: int) -> float:
    assert 0 <= numerator <= denominator
    return round(numerator / denominator, 6) if denominator else 0.0


def _metrics(files: set[str], reference: set[str]) -> dict[str, Any]:
    relevant = len(files & reference)
    return _counts(relevant, len(files), len(reference))


def _counts(relevant: int, observed: int, reference: int) -> dict[str, Any]:
    return {"relevant_count": relevant, "file_count": observed, "reference_count": reference,
            "precision": _ratio(relevant, observed), "recall": _ratio(relevant, reference)}


def _read_text(path: Path) -> str:
    if not path.is_file() or path.is_symlink():
        raise ValueError(f"missing evidence: {path}")
    with path.open("rb") as handle:
        data = handle.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError(f"oversized evidence: {path}")
    return data.decode("utf-8")


def _object(path: Path) -> dict[str, Any]:
    value = json.loads(_read_text(path))
    if not isinstance(value, dict):
        raise ValueError(f"expected JSON object: {path}")
    return value


def _reference(task: str, catalog: Mapping[str, spec.TaskContent], override: set[str] | None) -> tuple[set[str], set[str]]:
    content = catalog.get(task.removeprefix("repo-suites/"))
    if content is None and override is None:
        raise ValueError(f"no reference for task {task!r}; provide --reference")
    known = set(content.seed_files) if content else set()
    gold = {path for files in content.gold_files.values() for path, text in files.items()
            if content.seed_files.get(path) != text} if content else set()
    reference = gold if override is None else override
    if not reference:
        raise ValueError(f"empty reference for task {task!r}")
    return reference, known | reference


def _native_log(path: Path, seat: Seat, known: set[str]) -> None:
    pending: dict[str, tuple[int, str, Mapping[str, Any]]] = {}
    start = seat.turns
    for index, line in enumerate(io.StringIO(_read_text(path)), 1):
        if index > trace_audit.MAX_LOG_LINES:
            raise ValueError(f"too many log lines: {path}")
        if not line.strip():
            continue
        event = json.loads(line)
        if not isinstance(event, dict):
            raise ValueError(f"invalid event: {path}:{index}")
        kind = event.get("type")
        if kind == "message_end" and isinstance(event.get("message"), dict):
            if event["message"].get("role") == "assistant":
                seat.turns += 1
        elif kind == "tool_execution_start":
            args, call_id = event.get("args"), event.get("toolCallId")
            if not isinstance(args, dict) or not isinstance(call_id, str) or call_id in pending:
                raise ValueError(f"invalid tool call: {path}:{index}")
            if len(pending) >= MAX_CALLS or seat.turns == start:
                raise ValueError(f"tool call without bounded assistant turn: {path}:{index}")
            pending[call_id] = (seat.turns, str(event.get("toolName", "")), args)
        elif kind == "tool_execution_end":
            call_id = event.get("toolCallId")
            call = pending.pop(call_id, None) if isinstance(call_id, str) else None
            if call is None:
                raise ValueError(f"missing tool start: {path}:{index}")
            if not event.get("isError", False):
                turn, tool, args = call
                seat.observe(tool, args, known, turn)
    if pending or seat.turns == start:
        raise ValueError(f"incomplete log: {path}")


def _native(path: Path, catalog: Mapping[str, spec.TaskContent], override: set[str] | None,
            task_override: str | None) -> dict[str, Any]:
    summary = _object(path / "summary.json")
    rows, error = read_chain(path / "events.jsonl")
    if error or not rows or rows[0]["kind"] != "world_started":
        raise ValueError(f"invalid event chain: {error or 'missing world_started'}")
    started = rows[0]["data"]
    task = str(task_override or summary.get("task") or started.get("task") or "")
    reference, known = _reference(task, catalog, override)
    models = summary.get("seat_models")
    if not isinstance(models, dict) or not 0 < len(models) <= MAX_SEATS:
        raise ValueError("missing or invalid seat_models")
    seats = []
    findings = []
    for name, model in sorted(models.items()):
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", name) or not isinstance(model, str) or not model:
            raise ValueError("invalid seat or model name")
        seat = Seat(model, reference)
        logs = [path / f"{name}.stdout.log", path / f"{name}.pass2.stdout.log"]
        if name == "writer" and "reviewer" in models:
            logs.append(path / "pass2.stdout.log")
        try:
            _native_log(logs[0], seat, known)
            for log in logs[1:]:
                if log.exists():
                    _native_log(log, seat, known)
        except (OSError, ValueError) as exc:
            findings.append(f"{name}: {exc}")
            continue
        for row in rows:
            if row["kind"] == "push" and row["seat"] == name:
                paths = row["data"].get("paths", [])
                if isinstance(paths, list):
                    seat.edits.update(p for raw in paths if (p := _path(raw, known, explicit=True)) is not None)
        seats.append(seat.report(name))
    return {"label": str(summary.get("label") or path.name), "task": task,
            "reference_files": sorted(reference), "seats": seats, "findings": findings}


def _harbor_seat(traj: Mapping[str, Any], seat: Seat, known: set[str]) -> None:
    steps = traj.get("steps")
    if not isinstance(steps, list) or not 0 < len(steps) <= trace_audit.MAX_STEPS:
        raise ValueError("missing or oversized trajectory steps")
    for step in steps:
        if not isinstance(step, dict):
            raise ValueError("invalid trajectory step")
        if step.get("source") in ("user", "system"):
            continue
        seat.turns += 1
        calls = step.get("tool_calls") or []
        observation = step.get("observation") or {}
        if not isinstance(calls, list) or len(calls) > MAX_CALLS or not isinstance(observation, dict):
            raise ValueError("invalid trajectory tool calls")
        results = observation.get("results") or []
        if not isinstance(results, list) or len(results) > MAX_CALLS:
            raise ValueError("invalid trajectory tool results")
        by_id = {result.get("source_call_id"): result for result in results
                 if isinstance(result, dict) and isinstance(result.get("source_call_id"), str)}
        for call in calls:
            if not isinstance(call, dict) or not isinstance(call.get("arguments"), dict):
                raise ValueError("invalid trajectory tool call")
            call_id = call.get("tool_call_id")
            result = by_id.get(call_id) if isinstance(call_id, str) else None
            if result is None:
                raise ValueError("tool call without matching observation")
            content = str(result.get("content") or "")
            exit_codes = re.findall(r"exit code\s*:?\s*(-?\d+)", content, re.I)
            if result.get("is_error") or any(int(code) != 0 for code in exit_codes):
                continue
            seat.observe(str(call.get("function_name") or ""), call["arguments"], known, seat.turns)
    if not seat.turns:
        raise ValueError("trajectory has no assistant turns")


def _harbor(path: Path, catalog: Mapping[str, spec.TaskContent], override: set[str] | None,
            task_override: str | None) -> dict[str, Any]:
    result = _object(path / "result.json")
    traj = _object(path / "agent" / "trajectory.json")
    task = str(task_override or result.get("task_name") or path.parent.name)
    reference, known = _reference(task, catalog, override)
    default_model = harbor_import._extract_model(result, traj)
    subs = harbor_import._subagent_entries(traj.get("subagent_trajectories"))
    seats = []
    findings = []
    used: set[str] = set()
    for index, (name, entry) in enumerate([("main", traj), *subs]):
        name = f"{name}-{index}" if name in used else name
        if name in used:
            raise ValueError("duplicate seat name")
        used.add(name)
        model = harbor_import._extract_model({}, entry)
        seat = Seat(default_model if model == "unknown" else model, reference)
        try:
            _harbor_seat(entry, seat, known)
        except (OSError, ValueError) as exc:
            findings.append(f"{name}: {exc}")
            continue
        seats.append(seat.report(name))
    return {"label": str(result.get("trial_name") or path.name), "task": task,
            "reference_files": sorted(reference), "seats": seats, "findings": findings}


def _aggregate(seats: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    models: dict[str, list[Mapping[str, Any]]] = {}
    for row in seats:
        models.setdefault(str(row["model"]), []).append(row)
    result = {}
    for model, rows in sorted(models.items()):
        hits = [row["turns_to_first_relevant_file"] for row in rows if row["turns_to_first_relevant_file"] is not None]
        result[model] = {"seat_count": len(rows), "first_relevant_count": len(hits),
                         "turns_to_first_relevant_file": round(sum(hits) / len(hits), 6) if hits else None,
                         **_sum_counts(rows), "read": _sum_counts([row["read"] for row in rows]),
                         "edit": _sum_counts([row["edit"] for row in rows])}
    return result


def _sum_counts(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    return _counts(sum(row["relevant_count"] for row in rows), sum(row["file_count"] for row in rows),
                   sum(row["reference_count"] for row in rows))


def _override(path: Path | None) -> set[str] | None:
    if path is None:
        return None
    value = json.loads(_read_text(path))
    if not isinstance(value, list) or not 0 < len(value) <= spec.MAX_FILES:
        raise ValueError("reference must be a nonempty JSON array of file paths")
    if any(not isinstance(p, str) or normalize_claim(p) != p or p.endswith("/") for p in value):
        raise ValueError("invalid reference path")
    return set(value)


def build_report(target: Path, reference: Path | None = None, task: str | None = None) -> dict[str, Any]:
    assert isinstance(target, Path)
    override = _override(reference)
    catalog = {spec.task_dir_name(content, mode): content for content in builder.all_contents() for mode in content.modes}
    native = store._discover_native(target)
    harbor = harbor_import.discover_harbor_trials(target)
    runs = []
    findings = []
    for path, loader in [(p, _native) for p in native] + [(p, _harbor) for p in harbor]:
        try:
            run = loader(path, catalog, override, task)
            runs.append(run)
            findings.extend(f"{path.name}: {finding}" for finding in run["findings"])
        except (OSError, ValueError) as exc:
            findings.append(f"{path.name}: {exc}")
    if not native and not harbor:
        findings.append(f"no runs found: {target}")
    seats = [row for run in runs for row in run["seats"]]
    return {"schema": 1, "ok": not findings, "run_count": len(runs), "seat_count": len(seats),
            "runs": runs, "by_model": _aggregate(seats), "findings": findings,
            "method": "Estimates from explicit successful tool file accesses and native push paths; "
                      "dynamic shell paths and unobserved accesses are not inferred. First hit uses assistant turns only. "
                      "Model precision/recall pool seat counts; mean first hit excludes seats with no timed hit."}


def format_text(report: Mapping[str, Any]) -> str:
    lines = [f"Localization score: {report['run_count']} runs, {report['seat_count']} seats", report["method"]]
    for run in report["runs"]:
        lines.append(f"{run['label']} task={run['task']} reference={len(run['reference_files'])}")
        for row in run["seats"]:
            lines.append(_format_row(f"  {row['seat']} ({row['model']})", row))
    for model, row in report["by_model"].items():
        lines.append(_format_row(f"model {model} ({row['seat_count']} seats, {row['first_relevant_count']} timed hits)", row))
    lines.extend(f"finding: {finding}" for finding in report["findings"])
    return "\n".join(lines)


def _format_row(label: str, row: Mapping[str, Any]) -> str:
    return (f"{label}: precision={row['precision']:.3f} recall={row['recall']:.3f} "
            f"first_turn={row['turns_to_first_relevant_file']} "
            f"read_precision={row['read']['precision']:.3f} read_recall={row['read']['recall']:.3f} "
            f"edit_precision={row['edit']['precision']:.3f} edit_recall={row['edit']['recall']:.3f}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.target, args.reference, args.task)
        text = canon(report) if args.json else format_text(report)
        if args.out is None:
            print(text)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
        return int(args.strict and not report["ok"])
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _dst_step(turn: int, command: str, exit_code: int = 0) -> dict[str, Any]:
    return {"step_id": turn, "source": "agent", "tool_calls": [{"tool_call_id": str(turn),
            "function_name": "bash", "arguments": {"command": command}}],
            "observation": {"results": [{"source_call_id": str(turn), "content": f"exit code {exit_code}"}]}}


def _dst_harbor(root: Path, reference: Path) -> Path:
    trial = root / "trial"
    (trial / "agent").mkdir(parents=True, exist_ok=True)
    (trial / "result.json").write_text(canon({"task_name": "example", "agent_info": {"model_info": {"name": "m"}}}))
    trajectory = trial / "agent" / "trajectory.json"
    trajectory.write_text(canon({"steps": [_dst_step(1, "cat src/a.py", 1), _dst_step(2, "cat noise.py"),
                                           _dst_step(3, "cat ./src/a.py; echo new > src/b.py"),
                                           _dst_step(4, "cat src/a.py")],
                                 "subagent_trajectories": {"reviewer": {"steps": [_dst_step(1, "rg src/a.py noise.py")]}}}))
    report = build_report(trial, reference)
    assert report["ok"] and report["seat_count"] == 2
    main_row, reviewer = report["runs"][0]["seats"]
    assert main_row["files_read"] == ["noise.py", "src/a.py"] and main_row["files_edited"] == ["src/b.py"]
    assert main_row["precision"] == 0.666667 and main_row["recall"] == 1.0
    assert main_row["turns_to_first_relevant_file"] == 3 and reviewer["turns_to_first_relevant_file"] is None
    assert reviewer["files_read"] == ["noise.py"]
    assert report["by_model"]["m"]["precision"] == 0.5
    assert report["by_model"]["m"]["recall"] == 0.5 and report["by_model"]["m"]["first_relevant_count"] == 1
    return trial


def _dst_native(root: Path, reference: Path) -> None:
    from .rt_common import GENESIS, make_row

    path = root / "native"
    path.mkdir(exist_ok=True)
    row = make_row(GENESIS, 1, 1.0, "world_started", None, {"task": "example", "seats": ["solo"]})
    (path / "events.jsonl").write_text(canon(row) + "\n")
    (path / "summary.json").write_text(canon({"seat_models": {"solo": "n"}}))
    events = [{"type": "message_end", "message": {"role": "assistant"}},
              {"type": "tool_execution_start", "toolCallId": "a", "toolName": "read", "args": {"path": "/workspace/repo/src/a.py"}},
              {"type": "tool_execution_end", "toolCallId": "a", "isError": False}]
    log = path / "solo.stdout.log"
    log.write_text("\n".join(map(canon, events)) + "\n")
    report = build_report(path, reference)
    row = report["runs"][0]["seats"][0]
    assert row["precision"] == 1 and row["recall"] == 0.5 and row["turns_to_first_relevant_file"] == 1
    log.write_text("\n".join(map(canon, events[:-1])) + "\n")
    fault = build_report(path, reference)
    assert not fault["ok"] and fault["seat_count"] == 0 and "incomplete log" in fault["findings"][0]


def _dst_reference() -> None:
    content = builder.all_contents()[0]
    reference, known = _reference(content.name, {content.name: content}, None)
    assert reference
    assert reference <= known
    assert all(any(path in files and files[path] != content.seed_files.get(path)
                   for files in content.gold_files.values()) for path in reference)
    assert _shell("cd /workspace/repo/src && cat ./a.py", {"src/a.py"}) == ({"src/a.py"}, set())
    assert _shell("cp src/a.py src/b.py", known) == ({"src/a.py"}, {"src/b.py"})


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_reference()
    reference = root / "reference.json"
    reference.write_text(canon(["src/a.py", "src/b.py"]))
    trial = _dst_harbor(root, reference)
    _dst_native(root, reference)
    argv = [str(trial), "--reference", str(reference)]
    output = root / "report.json"
    assert main([*argv, "--json", "--strict", "--out", str(output)]) == 0
    assert json.loads(output.read_text())["ok"]
    with redirect_stdout(io.StringIO()) as stream:
        assert main(argv) == 0 and "first_turn=3" in stream.getvalue()
    (trial / "agent" / "trajectory.json").write_text("{")
    with redirect_stdout(io.StringIO()) as stream:
        assert main([*argv, "--json", "--strict"]) == 1
        assert not json.loads(stream.getvalue())["ok"]
    with redirect_stdout(io.StringIO()):
        assert main([*argv, "--json"]) == 0
        try:
            main(["--help"])
        except SystemExit as exc:
            assert exc.code == 0
        else:
            raise AssertionError("expected help exit")


if __name__ == "__main__":
    raise SystemExit(main())
