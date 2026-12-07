from __future__ import annotations

import argparse
import json
import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import dataclass
from io import StringIO
from itertools import islice
from pathlib import Path
from typing import Any

from . import harbor_import, store, trace_audit
from .latency_hist import _timestamp
from .rt_common import canon

SCHEMA = 1
PHASES = ("explore", "edit", "verify")
MAX_RUNS = 256
MAX_TURNS = 1_000_000
MAX_FILE_BYTES = 32 << 20
MAX_TOTAL_BYTES = 512 << 20


@dataclass(frozen=True)
class Run:
    key: str
    path: Path
    task: str
    mode: str


@dataclass
class Turn:
    micros: int | None
    phase: str | None
    tokens: tuple[int, int] | None


def _read(path: Path, budget: list[int]) -> str:
    assert len(budget) == 1 and budget[0] >= 0
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"missing or linked trace: {path}")
    limit = min(MAX_FILE_BYTES, budget[0])
    with path.open("rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"trace byte limit exceeded: {path}")
    budget[0] -= len(data)
    return data.decode("utf-8")


def _object(value: Any) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError("expected a trace object")
    return value


def _phase(tool: Any, arguments: Any) -> str | None:
    args = _object(arguments) if arguments is not None else {}
    name = str(tool or "").lower()
    command = args.get("command")
    phase = trace_audit.classify_phase(command) if isinstance(command, str) else "other"
    if phase == "edit" or name in ("write", "edit", "apply_patch", "replace", "str_replace"):
        return "edit"
    if phase == "test" or name in ("test", "verify", "run_tests"):
        return "verify"
    if phase == "search" or name in ("read", "grep", "glob", "search", "list_files"):
        return "explore"
    return None


def _merge_phase(left: str | None, right: str | None) -> str | None:
    for phase in ("edit", "verify", "explore"):
        if phase in (left, right):
            return phase
    return None


def _count(value: Any) -> int | None:
    return value if type(value) is int and 0 <= value <= (1 << 53) else None


def _pair(first: Any, second: Any) -> tuple[int, int] | None:
    a, b = _count(first), _count(second)
    return (a, b) if a is not None and b is not None else None


def _atif_turns(trajectory: Mapping[str, Any]) -> Iterable[Turn]:
    steps = trajectory.get("steps")
    if not isinstance(steps, list) or len(steps) > trace_audit.MAX_STEPS:
        raise ValueError("invalid or oversized trajectory steps")
    for raw in steps:
        step = _object(raw)
        if step.get("source") != "agent":
            continue
        calls = step.get("tool_calls") or []
        if not isinstance(calls, list) or len(calls) > 64:
            raise ValueError("invalid or oversized tool calls")
        phase = None
        for item in calls:
            call = _object(item)
            phase = _merge_phase(phase, _phase(call.get("function_name"), call.get("arguments")))
        metrics = _object(step.get("metrics") or {})
        yield Turn(_timestamp(step.get("timestamp")), phase,
                   _pair(metrics.get("prompt_tokens"), metrics.get("completion_tokens")))


def _native_tokens(event: Mapping[str, Any], message: Mapping[str, Any]) -> tuple[int, int] | None:
    usage = _object(message.get("usage") or {})
    return _pair(usage.get("input", usage.get("input_tokens", message.get("tokens_in", event.get("tokens_in")))),
                 usage.get("output", usage.get("output_tokens", message.get("tokens_out", event.get("tokens_out")))))


def _native_turns(text: str) -> Iterable[Turn]:
    pending: Turn | None = None
    assistant = False
    for index, line in enumerate(StringIO(text)):
        if index >= trace_audit.MAX_LOG_LINES:
            raise ValueError("seat log exceeds line limit")
        if not line.strip():
            continue
        event = _object(json.loads(line))
        kind = event.get("type")
        if kind == "message_end":
            message = _object(event.get("message"))
            if message.get("role") != "assistant":
                continue
            if pending is not None:
                yield pending
            stamp = event.get("timestamp", message.get("timestamp"))
            pending = Turn(_timestamp(stamp, millis=True), None, _native_tokens(event, message))
            assistant = True
        elif kind == "tool_execution_start":
            phase = _phase(event.get("toolName"), event.get("args"))
            micros = _timestamp(event.get("timestamp"), millis=True)
            if pending is not None and assistant:
                pending.phase = _merge_phase(pending.phase, phase)
                if pending.micros is None:
                    pending.micros = micros
            else:
                if pending is not None:
                    yield pending
                pending = Turn(micros, phase, None)
                assistant = False
    if pending is not None:
        yield pending


def _sources(run: Run, budget: list[int]) -> Iterable[tuple[str, Iterable[Turn]]]:
    if run.mode in ("harbor", "harbor-multi"):
        trajectory = _object(json.loads(_read(run.path / "agent" / "trajectory.json", budget)))
        yield "main", _atif_turns(trajectory)
        raw = trajectory.get("subagent_trajectories")
        if raw is not None and (not isinstance(raw, (list, dict)) or len(raw) > 64):
            raise ValueError("invalid or oversized subagent trajectories")
        subs = harbor_import._subagent_entries(raw)
        if raw is not None and len(subs) != len(raw):
            raise ValueError("invalid subagent trajectory")
        seats = {"main"}
        for index, (name, sub) in enumerate(subs, 1):
            seat = f"{name}-{index}" if name in seats else name
            if not seat or seat in seats:
                raise ValueError("invalid or duplicate seat name")
            seats.add(seat)
            yield seat, _atif_turns(sub)
    else:
        paths = sorted(islice(run.path.glob("*.stdout.log"), trace_audit.MAX_SOURCES + 1))
        if len(paths) > trace_audit.MAX_SOURCES:
            raise ValueError("seat log limit exceeded")
        for path in paths:
            yield path.name.removesuffix(".stdout.log"), _native_turns(_read(path, budget))


def _bucket() -> dict[str, int]:
    return dict(turns=0, timed_intervals=0, micros=0, token_turns=0, tokens_in=0, tokens_out=0)


def _buckets() -> dict[str, dict[str, int]]:
    return {phase: _bucket() for phase in PHASES}


def _add(target: dict[str, int], source: Mapping[str, int]) -> None:
    assert target.keys() == source.keys()
    for key in target:
        target[key] += source[key]


def _metrics(buckets: Mapping[str, Mapping[str, int]]) -> dict[str, Any]:
    total = _bucket()
    for bucket in buckets.values():
        _add(total, bucket)
    tokens = total["tokens_in"] + total["tokens_out"]
    phases = {}
    for phase, bucket in buckets.items():
        phase_tokens = bucket["tokens_in"] + bucket["tokens_out"]
        phases[phase] = {**bucket, "seconds": bucket["micros"] / 1_000_000,
                         "tokens": phase_tokens,
                         "time_share": bucket["micros"] / total["micros"] if total["micros"] else None,
                         "token_share": phase_tokens / tokens if tokens else None}
    return {**total, "seconds": total["micros"] / 1_000_000, "tokens": tokens, "phases": phases}


def _segment(phase: str, index: int) -> dict[str, Any]:
    return {"phase": phase, "first_turn": index, "last_turn": index, **_bucket()}


def _profile(turns: Iterable[Turn], remaining: list[int]) -> dict[str, Any]:
    buckets = _buckets()
    segments: list[dict[str, Any]] = []
    first = previous = None
    first_edit = None
    edit_seen = False
    missing_time = invalid_intervals = missing_tokens = 0
    phase = "explore"
    for index, turn in enumerate(turns, 1):
        if index > trace_audit.MAX_STEPS or remaining[0] <= 0:
            raise ValueError("turn limit exceeded")
        remaining[0] -= 1
        if index == 1:
            first = turn.micros
        if turn.micros is None:
            missing_time += 1
        if previous is not None and turn.micros is not None:
            elapsed = turn.micros - previous
            if elapsed < 0:
                invalid_intervals += 1
            else:
                for bucket in (buckets[phase], segments[-1]):
                    bucket["micros"] += elapsed
                    bucket["timed_intervals"] += 1
        if turn.phase is not None:
            phase = turn.phase
        if phase == "edit" and not edit_seen:
            edit_seen = True
            if first is not None and turn.micros is not None and not invalid_intervals and turn.micros >= first:
                first_edit = (turn.micros - first) / 1_000_000
        if not segments or segments[-1]["phase"] != phase:
            segments.append(_segment(phase, index))
        segments[-1]["last_turn"] = index
        for bucket in (buckets[phase], segments[-1]):
            bucket["turns"] += 1
            if turn.tokens is not None:
                bucket["token_turns"] += 1
                bucket["tokens_in"] += turn.tokens[0]
                bucket["tokens_out"] += turn.tokens[1]
        missing_tokens += int(turn.tokens is None)
        previous = turn.micros
    metrics = _metrics(buckets)
    assert metrics["turns"] == sum(s["turns"] for s in segments)
    assert metrics["tokens"] == sum(s["tokens_in"] + s["tokens_out"] for s in segments)
    assert metrics["micros"] == sum(s["micros"] for s in segments)
    ok = bool(metrics["timed_intervals"]) and not (missing_time or missing_tokens or invalid_intervals)
    return {**metrics, "segments": segments, "ok": ok, "edit_seen": edit_seen,
            "time_to_first_edit_sec": first_edit, "missing_timestamps": missing_time,
            "invalid_intervals": invalid_intervals, "missing_token_turns": missing_tokens}


def _db_runs(db: Path, task: str | None, mode: str | None, label: str | None) -> list[Run]:
    with closing(store._readonly(db)) as conn:
        rows = conn.execute(
            "SELECT run_key,path,task,mode FROM runs WHERE (? IS NULL OR task=?) "
            "AND (? IS NULL OR mode=?) AND (? IS NULL OR label=?) ORDER BY run_key LIMIT ?",
            (task, task, mode, mode, label, label, MAX_RUNS + 1),
        ).fetchall()
    if len(rows) > MAX_RUNS:
        raise ValueError("run limit exceeded; narrow filters")
    result = []
    for key, path, task_name, run_mode in rows:
        if not all(isinstance(value, str) and value for value in (key, path, task_name, run_mode)):
            raise ValueError("run lacks source path, task, or mode")
        result.append(Run(key, Path(path), task_name, run_mode))
    return result


def _disk_runs(target: Path, budget: list[int]) -> list[Run]:
    native = store._discover_native(target)
    harbor = harbor_import.discover_harbor_trials(target)
    if len(native) + len(harbor) > MAX_RUNS or len(native) == MAX_RUNS or len(harbor) == MAX_RUNS:
        raise ValueError("discovery limit exceeded; select a smaller directory")
    runs = []
    for path in native:
        summary = path / "summary.json"
        metadata = _object(json.loads(_read(summary, budget))) if summary.is_file() else {}
        runs.append(Run(str(path), path, str(metadata.get("task") or "unknown"),
                        str(metadata.get("mode") or "unknown")))
    for path in harbor:
        metadata = _object(json.loads(_read(path / "result.json", budget)))
        runs.append(Run(str(path), path, str(metadata.get("task_name") or path.parent.name), "harbor"))
    return runs


def _aggregate(profiles: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    buckets = _buckets()
    edits: list[float] = []
    for profile in profiles:
        for phase in PHASES:
            _add(buckets[phase], {key: profile["phases"][phase][key] for key in buckets[phase]})
        if profile["time_to_first_edit_sec"] is not None:
            edits.append(profile["time_to_first_edit_sec"])
    edited = sum(bool(profile["edit_seen"]) for profile in profiles)
    assert 0 <= len(edits) <= edited <= len(profiles)
    return {**_metrics(buckets), "seat_count": len(profiles), "edited_seats": edited,
            "timed_edits": len(edits), "no_edit_seats": len(profiles) - edited,
            "unmeasured_edit_seats": edited - len(edits),
            "time_to_first_edit_sec": sum(edits) / len(edits) if edits else None,
            "min_time_to_first_edit_sec": min(edits) if edits else None,
            "ok": bool(profiles) and all(profile["ok"] for profile in profiles)}


def _report(runs: Sequence[Run], budget: list[int]) -> dict[str, Any]:
    assert len(runs) <= MAX_RUNS
    remaining = [MAX_TURNS]
    suites: dict[str, list[dict[str, Any]]] = {}
    all_profiles: list[dict[str, Any]] = []
    run_reports = []
    for run in runs:
        seats = {seat: _profile(turns, remaining) for seat, turns in _sources(run, budget)}
        profiles = list(seats.values())
        all_profiles.extend(profiles)
        suites.setdefault(run.task, []).extend(profiles)
        run_reports.append({"run_key": run.key, "task": run.task, "mode": run.mode,
                            "seats": seats, **_aggregate(profiles)})
    overall = _aggregate(all_profiles)
    return {"schema": SCHEMA, "ok": bool(run_reports) and all(row["ok"] for row in run_reports),
            "run_count": len(run_reports), "overall": overall, "runs": run_reports,
            "suites": {task: _aggregate(profiles) for task, profiles in sorted(suites.items())},
            "time_basis": "adjacent turn timestamps; preceding phase; final duration unknown",
            "first_edit_basis": "first edit turn minus first observed agent turn; suite mean over measured seats",
            "token_basis": "recorded prompt and completion tokens per turn; no allocation of run-level totals",
            "phase_basis": "turn tools; edit before verify before explore; unclassified turns inherit prior phase"}


def build_report(db: Path | None = None, *, target: Path | None = None, task: str | None = None,
                 mode: str | None = None, label: str | None = None) -> dict[str, Any]:
    if (db is None) == (target is None):
        raise ValueError("select exactly one database or trace target")
    budget = [MAX_TOTAL_BYTES]
    if db is not None:
        runs = _db_runs(db, task, mode, label)
    else:
        assert target is not None
        if label is not None:
            raise ValueError("--label requires --db")
        runs = [run for run in _disk_runs(target, budget)
                if (task is None or run.task == task) and (mode is None or run.mode == mode)]
    return _report(runs, budget)


def _line(name: str, profile: Mapping[str, Any]) -> str:
    first = profile["time_to_first_edit_sec"]
    timing = "n/a" if first is None else f"{first:.3f}s"
    fields = [f"{name}: first_edit={timing} ok={profile['ok']}"]
    for phase in PHASES:
        bucket = profile["phases"][phase]
        time_share, token_share = bucket["time_share"], bucket["token_share"]
        time_text = "n/a" if time_share is None else f"{time_share:.1%}"
        token_text = "n/a" if token_share is None else f"{token_share:.1%}"
        fields.append(f"{phase}: {bucket['seconds']:.3f}s ({time_text}), {bucket['tokens']} tokens ({token_text})")
    return " | ".join(fields)


def format_text(report: Mapping[str, Any]) -> str:
    lines = [f"Phase profile: runs={report['run_count']} ok={report['ok']}",
             report["time_basis"], report["first_edit_basis"], report["token_basis"], report["phase_basis"],
             _line("overall", report["overall"])]
    for task, suite in report["suites"].items():
        lines.append(_line(f"suite={task} measured_edits={suite['timed_edits']}/{suite['seat_count']}", suite))
    for run in report["runs"]:
        lines.append(_line(f"run={run['run_key']}", run))
        for seat, profile in run["seats"].items():
            lines.append(_line(f"  seat={seat}", profile))
            lines.append(f"    missing_time={profile['missing_timestamps']} invalid_intervals={profile['invalid_intervals']} "
                         f"missing_tokens={profile['missing_token_turns']} edit_seen={profile['edit_seen']}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites.phase_profile",
                                     description="Profile explore, edit and verify phases of seat traces.")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--db", type=Path, help="repo_suites store database")
    source.add_argument("--target", type=Path, help="run, trial or parent directory")
    parser.add_argument("--task")
    parser.add_argument("--mode")
    parser.add_argument("--label", help="run label filter for indexed traces")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--strict", action="store_true", help="exit 1 on incomplete or absent evidence")
    parser.add_argument("--out", type=Path, help="write to a new file instead of stdout")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.db, target=args.target, task=args.task, mode=args.mode, label=args.label)
        text = canon(report) if args.json else format_text(report)
        if args.out is None:
            print(text)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            with args.out.open("x", encoding="utf-8") as handle:
                handle.write(text + "\n")
        return int(args.strict and not report["ok"])
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _step(second: int, command: str, tokens: int) -> dict[str, Any]:
    return {"source": "agent", "timestamp": f"2026-01-01T00:00:{second:02d}Z",
            "tool_calls": [{"function_name": "bash", "arguments": {"command": command}}],
            "metrics": {"prompt_tokens": tokens, "completion_tokens": tokens}}


def _fixture(root: Path) -> tuple[Path, Path]:
    trial = root / "trial"
    agent = trial / "agent"
    agent.mkdir(parents=True, exist_ok=True)
    trace = agent / "trajectory.json"
    main_steps = [_step(0, "ls", 10), _step(2, "apply_patch", 20), _step(8, "pytest", 30),
                  _step(10, "apply_patch", 40), _step(14, "pytest", 50)]
    sub_steps = [_step(1, "ls", 5), _step(5, "pytest", 5)]
    trace.write_text(canon({"steps": main_steps, "subagent_trajectories": {"reviewer": {"steps": sub_steps}}}))
    (trial / "result.json").write_text(canon({"task_name": "demo", "trial_name": "t1"}))
    db = root / "index.db"
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("CREATE TABLE runs(run_key TEXT,path TEXT,task TEXT,mode TEXT,label TEXT)")
        conn.execute("INSERT INTO runs VALUES(?,?,?,?,?)", ("t1", str(trial), "demo", "harbor-multi", "trial"))
    return db, trace


def _dst_harbor(db: Path, trial: Path) -> None:
    report = build_report(db)
    seats = report["runs"][0]["seats"]
    main_seat = seats["main"]
    assert report["ok"] and report["run_count"] == 1
    assert main_seat["time_to_first_edit_sec"] == 2 and main_seat["tokens"] == 300
    assert [s["phase"] for s in main_seat["segments"]] == ["explore", "edit", "verify", "edit", "verify"]
    assert [main_seat["phases"][p]["seconds"] for p in PHASES] == [2, 10, 2]
    assert main_seat["phases"]["edit"]["token_share"] == 0.4
    assert main_seat["phases"]["edit"]["time_share"] == 10 / 14
    assert seats["reviewer"]["time_to_first_edit_sec"] is None
    suite = report["suites"]["demo"]
    assert suite["seat_count"] == 2 and suite["no_edit_seats"] == 1 and suite["timed_edits"] == 1
    assert suite["seconds"] == 18 and suite["tokens"] == 320 and suite["time_to_first_edit_sec"] == 2
    assert build_report(target=trial)["overall"] == report["overall"]
    assert not build_report(db, task="missing")["ok"]


def _dst_native(root: Path) -> None:
    native = root / "native"
    native.mkdir(exist_ok=True)
    (native / "events.jsonl").touch()
    (native / "summary.json").write_text(canon({"task": "native", "mode": "team"}))
    events: list[dict[str, Any]] = []
    for index, command in enumerate(("ls", "apply_patch", "pytest", "pytest")):
        events.extend(({"type": "message_end", "message": {"role": "assistant", "timestamp": index * 2000,
                                                          "usage": {"input": 4, "output": 1}}},
                       {"type": "tool_execution_start", "toolName": "bash", "args": {"command": command}}))
    log = native / "a.stdout.log"
    log.write_text("\n".join(map(canon, events)))
    report = build_report(target=native)
    seat = report["runs"][0]["seats"]["a"]
    assert report["ok"] and seat["time_to_first_edit_sec"] == 2
    assert seat["tokens"] == 20 and seat["seconds"] == 6
    assert seat["phases"]["verify"]["token_share"] == 0.5
    events[2]["message"].pop("timestamp")
    log.write_text("\n".join(map(canon, events)))
    faulty = build_report(target=native)["runs"][0]["seats"]["a"]
    assert not faulty["ok"] and faulty["missing_timestamps"] == 1
    assert faulty["time_to_first_edit_sec"] is None and faulty["seconds"] == 2


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_cli(root: Path, db: Path, trace: Path) -> None:
    code, text, errors = _capture(("--help",))
    assert code == 0 and "--strict" in text and not errors
    args = ("--db", str(db), "--task", "demo", "--label", "trial", "--json")
    code, text, errors = _capture((*args, "--strict"))
    assert code == 0 and not errors and text == canon(json.loads(text)) + "\n"
    out = root / "report.json"
    assert _capture((*args, "--out", str(out))) == (0, "", "")
    assert out.read_text() == text
    assert _capture((*args, "--out", str(out)))[0] == 2 and out.read_text() == text
    assert "seat=main" in _capture(("--db", str(db)))[1]
    data = json.loads(trace.read_text())
    data["steps"][2]["timestamp"] = data["steps"][0]["timestamp"]
    data["steps"][3].pop("metrics")
    trace.write_text(canon(data))
    code, text, errors = _capture((*args, "--strict"))
    assert code == 1 and not errors and not json.loads(text)["ok"]
    row = json.loads(text)["runs"][0]["seats"]["main"]
    assert row["invalid_intervals"] == 1 and row["missing_token_turns"] == 1
    assert _capture(args)[0] == 0
    trace.write_text("{")
    assert _capture(args)[0] == 2


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    db, trace = _fixture(root)
    _dst_harbor(db, trace.parent.parent)
    _dst_native(root)
    _dst_cli(root, db, trace)
    empty = _profile([], [MAX_TURNS])
    assert not empty["ok"] and empty["time_to_first_edit_sec"] is None
    assert all(row["time_share"] is None for row in empty["phases"].values())


if __name__ == "__main__":
    raise SystemExit(main())
