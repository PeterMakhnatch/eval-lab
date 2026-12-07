from __future__ import annotations

import argparse
import json
import math
import random
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path
from typing import Any

from . import harbor_import, tool_usage, trace_audit
from .rt_common import canon

SCHEMA, METRICS, DEFAULT_METRIC, DEFAULT_MAX_RATIO = 1, ("turns", "tokens", "seconds"), "tokens", 0.35
MAX_TRACE_BYTES, MAX_META_BYTES, MAX_TURNS = trace_audit.MAX_LOG_BYTES, 1 << 20, trace_audit.MAX_STEPS
MAX_CALLS_PER_STEP, MAX_SEATS, MICROS, EPOCH = 64, 65, 1_000_000, datetime(1970, 1, 1, tzinfo=UTC)
COUNTERS = ("turns", "messaging_turns", "mixed_turns", "calls", "messaging_calls", "tokens", "messaging_tokens",
            "micros", "messaging_micros", "untimed_turns", "invalid_intervals", "malformed_lines")
HUB_COMMAND_RE = re.compile(r"\brs\s+(?:send|recv|sync|status|whoami|claim|release|task)\b|\bcurl\b[^\n;|&]*/(?:send|recv|messages?|inbox|board|broadcast)\b")
HUB_TOOL_RE = re.compile(r"(?:^|[_.:-])(?:send|recv|receive|message|messages|inbox|board|broadcast|mailbox|chat|notify)(?:$|[_.:-])", re.IGNORECASE)
DST_SEEDS = 16
DST_MESSAGING = ("rs send b 'ready'", "rs recv", "rs task done t1", "seat-sh <<'SH'\nrs sync\nSH")
DST_WORK = ("pytest -q", "rg needle src", "git push origin main", "cat > note.sh <<EOF\nrs send b hi\nEOF")
Counts = dict[str, int]


@dataclass(slots=True)
class Turn:
    tokens: int
    micros: int | None
    messaging: int = 0
    work: int = 0


def _ratio_arg(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a number from 0 to 1") from exc
    if not math.isfinite(value) or not 0.0 <= value <= 1.0:
        raise argparse.ArgumentTypeError("must be a number from 0 to 1")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites.coord_overhead", description="Split each run's turns, tokens and wall-clock into inter-seat messaging versus tool work.")
    parser.add_argument("paths", nargs="+", type=Path, help="run directories or directories of runs")
    parser.add_argument("--task", help="report only runs of this suite task")
    parser.add_argument("--model", help="report only seats driven by this model")
    parser.add_argument("--metric", choices=METRICS, default=DEFAULT_METRIC, help="ratio checked against the ceiling")
    parser.add_argument("--max-ratio", type=_ratio_arg, default=DEFAULT_MAX_RATIO, help="messaging share ceiling")
    parser.add_argument("--strict", action="store_true", help="exit 1 on flagged, unmeasured, or faulty runs")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file")
    return parser


def is_messaging(tool: str, command: str) -> bool:
    assert isinstance(tool, str) and isinstance(command, str)
    if HUB_TOOL_RE.search(tool) is not None:
        return True
    return bool(command) and HUB_COMMAND_RE.search(trace_audit._unwrap_command(command)) is not None


def _micros(raw: Any) -> int | None:
    if type(raw) in (int, float):
        return round(raw * 1000) if math.isfinite(raw) and 0 <= raw <= 253_402_300_799_999 else None
    if not isinstance(raw, str):
        return None
    try:
        stamp = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        return None
    delta = stamp - EPOCH
    return (delta.days * 86400 + delta.seconds) * MICROS + delta.microseconds


def _count_call(turn: Turn, tool: str, command: str) -> None:
    messaging = is_messaging(tool, command)
    turn.messaging, turn.work = turn.messaging + int(messaging), turn.work + int(not messaging)


def _native_event(event: Mapping[str, Any], turns: list[Turn]) -> None:
    kind, message = event.get("type"), event.get("message")
    if kind == "message_end" and isinstance(message, dict) and message.get("role") == "assistant":
        tokens_in, tokens_out = trace_audit._usage(event, message)
        turns.append(Turn(tokens_in + tokens_out, _micros(event.get("timestamp", message.get("timestamp")))))
        return
    if kind != "tool_execution_start":
        return
    if not turns:
        turns.append(Turn(0, _micros(event.get("timestamp"))))
    args = event.get("args")
    command = args.get("command") if isinstance(args, dict) else None
    _count_call(turns[-1], str(event.get("toolName") or ""), command if isinstance(command, str) else "")


def _native_turns(text: str) -> tuple[list[Turn], int]:
    turns: list[Turn] = []
    malformed = 0
    for number, line in enumerate(StringIO(text), 1):
        if number > trace_audit.MAX_LOG_LINES or len(turns) > MAX_TURNS:
            raise ValueError("seat log exceeds line or turn limit")
        stripped = line.strip()
        if not stripped:
            continue
        try:
            event = json.loads(stripped)
        except ValueError:
            event = None
        if not isinstance(event, dict):
            malformed += 1
            continue
        _native_event(event, turns)
    return turns, malformed


def _atif_turns(trajectory: Mapping[str, Any]) -> list[Turn]:
    steps = trajectory.get("steps")
    if not isinstance(steps, list) or len(steps) > MAX_TURNS:
        raise ValueError("invalid or oversized trajectory steps")
    turns: list[Turn] = []
    for step in steps:
        if not isinstance(step, Mapping):
            raise ValueError("invalid trajectory step")
        if step.get("source") != "agent":
            continue
        metrics = step.get("metrics") if isinstance(step.get("metrics"), Mapping) else {}
        tokens = trace_audit._integer(metrics.get("prompt_tokens")) + trace_audit._integer(metrics.get("completion_tokens"))
        turn = Turn(tokens, _micros(step.get("timestamp")))
        calls = step.get("tool_calls") or []
        if not isinstance(calls, list) or len(calls) > MAX_CALLS_PER_STEP:
            raise ValueError("invalid or oversized step tool calls")
        for call in calls:
            if not isinstance(call, Mapping):
                raise ValueError("invalid tool call")
            arguments = call.get("arguments")
            command = arguments.get("command") if isinstance(arguments, Mapping) else None
            _count_call(turn, str(call.get("function_name") or ""), command if isinstance(command, str) else "")
        turns.append(turn)
    return turns


def _zero() -> Counts:
    return dict.fromkeys(COUNTERS, 0)


def _add(total: Counts, counts: Mapping[str, int]) -> None:
    for key in COUNTERS:
        total[key] += counts[key]


def _check(counts: Mapping[str, int]) -> None:
    assert tuple(counts) == COUNTERS and all(type(value) is int and value >= 0 for value in counts.values())
    assert counts["messaging_turns"] <= counts["turns"] and counts["mixed_turns"] <= counts["turns"]
    assert counts["messaging_calls"] <= counts["calls"] and counts["messaging_tokens"] <= counts["tokens"]
    assert counts["messaging_micros"] <= counts["micros"] and counts["untimed_turns"] <= counts["turns"]
    assert counts["invalid_intervals"] < max(1, counts["turns"])


def source_counts(turns: Sequence[Turn], malformed: int) -> Counts:
    assert len(turns) <= MAX_TURNS and malformed >= 0
    counts = _zero()
    counts["malformed_lines"] = malformed
    for index, turn in enumerate(turns):
        calls = turn.messaging + turn.work
        for key, value in (("turns", 1), ("messaging_turns", int(turn.messaging > turn.work)), ("calls", calls),
                           ("mixed_turns", int(turn.messaging > 0 and turn.work > 0)), ("messaging_calls", turn.messaging),
                           ("tokens", turn.tokens), ("messaging_tokens", turn.tokens * turn.messaging // calls if calls else 0)):
            counts[key] += value
        following = turns[index + 1].micros if index + 1 < len(turns) else None
        if turn.micros is None:
            counts["untimed_turns"] += 1
        elif following is not None and following < turn.micros:
            counts["invalid_intervals"] += 1
        elif following is not None:
            elapsed = following - turn.micros
            counts["micros"] += elapsed
            counts["messaging_micros"] += elapsed * turn.messaging // calls if calls else 0
    _check(counts)
    return counts


def _read_text(path: Path, limit: int) -> str:
    assert 0 < limit <= MAX_TRACE_BYTES
    if path.is_symlink() or not path.is_file():
        raise ValueError("missing or linked file")
    try:
        with path.open("rb") as handle:
            data = handle.read(limit + 1)
    except OSError as exc:
        raise ValueError("unreadable file") from exc
    if len(data) > limit:
        raise ValueError("file exceeds byte limit")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("file is not UTF-8") from exc


def _meta(path: Path, faults: list[str]) -> dict[str, Any]:
    if not path.exists() and not path.is_symlink():
        return {}
    try:
        value = json.loads(_read_text(path, MAX_META_BYTES))
    except ValueError as exc:
        faults.append(f"{path.name}: {str(exc).splitlines()[0][:120]}")
        return {}
    if not isinstance(value, dict):
        faults.append(f"{path.name}: not a JSON object")
    return value if isinstance(value, dict) else {}


def _text(*values: Any) -> str:
    return next((value.strip()[:200] for value in values if isinstance(value, str) and value.strip()), "unknown")


def _native_run(path: Path, limit: int) -> dict[str, Any]:
    faults: list[str] = []
    summary, details = _meta(path / "summary.json", faults), _meta(path / "details.json", faults)
    models = summary.get("seat_models")
    models = models if isinstance(models, dict) else {}
    logs = sorted(path.glob("*.stdout.log"))
    if len(logs) > trace_audit.MAX_SOURCES:
        raise ValueError(f"run exceeds {trace_audit.MAX_SOURCES} seat logs: {path.name}")
    seats: dict[str, dict[str, Any]] = {}
    for log in logs:
        seat = log.name.removesuffix(".stdout.log").removesuffix(".pass2")
        try:
            turns, malformed = _native_turns(_read_text(log, limit))
        except ValueError as exc:
            faults.append(f"{log.name}: {exc}")
            continue
        entry = seats.setdefault(seat, {"model": _text(models.get(seat)), "counts": _zero()})
        _add(entry["counts"], source_counts(turns, malformed))
    return {"label": _text(summary.get("label"), path.name), "source": "native", "path": str(path),
            "task": _text(details.get("task"), summary.get("task")), "seats": seats, "faults": faults}


def _harbor_seats(trajectory: Mapping[str, Any], model: str) -> dict[str, dict[str, Any]]:
    entries = [("main", trajectory), *harbor_import._subagent_entries(trajectory.get("subagent_trajectories"))]
    assert len(entries) <= MAX_SEATS
    seats: dict[str, dict[str, Any]] = {}
    for index, (name, entry) in enumerate(entries):
        seat = f"{name}-{index}" if name in seats else name
        own = harbor_import._extract_model({}, entry)
        seats[seat] = {"model": model if own == "unknown" else own, "counts": source_counts(_atif_turns(entry), 0)}
    return seats


def _harbor_run(path: Path, limit: int) -> dict[str, Any]:
    faults: list[str] = []
    result = _meta(path / "result.json", faults)
    seats: dict[str, dict[str, Any]] = {}
    try:
        trajectory = json.loads(_read_text(path / "agent" / "trajectory.json", limit))
        if not isinstance(trajectory, dict):
            raise ValueError("trajectory must be an object")
        seats = _harbor_seats(trajectory, harbor_import._extract_model(result, trajectory))
    except ValueError as exc:
        faults.append(f"trajectory.json: {str(exc).splitlines()[0][:120]}")
    return {"label": _text(result.get("trial_name"), path.name), "source": "harbor", "path": str(path),
            "task": _text(result.get("task_name"), path.parent.name), "seats": seats, "faults": faults}


def load_run(path: Path, kind: str, limit: int = MAX_TRACE_BYTES) -> dict[str, Any]:
    assert kind in ("native", "harbor") and 0 < limit <= MAX_TRACE_BYTES
    return _harbor_run(path, limit) if kind == "harbor" else _native_run(path, limit)


def _share(part: int, whole: int) -> float | None:
    assert 0 <= part <= whole
    return round(part / whole, 6) if whole else None


def _view(counts: Counts) -> dict[str, Any]:
    _check(counts)
    view: dict[str, Any] = {key: value for key, value in counts.items() if not key.endswith("micros")}
    view["seconds"] = round(counts["micros"] / MICROS, 6)
    view["messaging_seconds"] = round(counts["messaging_micros"] / MICROS, 6)
    view["ratios"] = {"turns": _share(counts["messaging_turns"], counts["turns"]),
                      "tokens": _share(counts["messaging_tokens"], counts["tokens"]),
                      "seconds": _share(counts["messaging_micros"], counts["micros"])}
    return view


def _run_row(run: Mapping[str, Any], seats: Mapping[str, Mapping[str, Any]], metric: str,
             ceiling: float) -> tuple[dict[str, Any], Counts, dict[str, Counts]]:
    counts, seat_rows = _zero(), {}
    per_model: dict[str, Counts] = {}
    for name in sorted(seats):
        entry = seats[name]
        _add(counts, entry["counts"])
        _add(per_model.setdefault(entry["model"], _zero()), entry["counts"])
        seat_rows[name] = {"model": entry["model"], **_view(entry["counts"])}
    view = _view(counts)
    value = view["ratios"][metric]
    row = {"label": run["label"], "source": run["source"], "path": run["path"], "task": run["task"],
           "seat_count": len(run["seats"]), "models": sorted(per_model), "faults": list(run["faults"]),
           **view, "measured": value is not None, "flagged": value is not None and value > ceiling,
           "seats": seat_rows}
    return row, counts, per_model


def _group(table: dict[str, dict[str, Any]], name: str, counts: Counts, row: Mapping[str, Any]) -> None:
    entry = table.setdefault(name, {"runs": 0, "flagged_runs": 0, "unmeasured_runs": 0, "counts": _zero()})
    entry["runs"] += 1
    entry["flagged_runs"] += int(row["flagged"])
    entry["unmeasured_runs"] += int(not row["measured"])
    _add(entry["counts"], counts)


def _finish_groups(table: Mapping[str, Mapping[str, Any]], metric: str, ceiling: float,
                   order: Callable[[str], Any]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for name in sorted(table, key=order):
        entry = table[name]
        view = _view(entry["counts"])
        value = view["ratios"][metric]
        result[name] = {"runs": entry["runs"], "flagged_runs": entry["flagged_runs"],
                        "unmeasured_runs": entry["unmeasured_runs"], **view,
                        "over_ceiling": value is not None and value > ceiling}
    return result


def summarize(runs: Sequence[Mapping[str, Any]], *, task: str | None = None, model: str | None = None,
              metric: str = DEFAULT_METRIC, max_ratio: float = DEFAULT_MAX_RATIO) -> dict[str, Any]:
    assert metric in METRICS and math.isfinite(max_ratio) and 0.0 <= max_ratio <= 1.0
    assert len(runs) <= tool_usage.MAX_RUNS
    tables: dict[str, dict[str, dict[str, Any]]] = {"by_suite": {}, "by_model": {}, "by_seat_count": {}}
    totals, rows = _zero(), []
    for run in runs:
        seats = {name: entry for name, entry in run["seats"].items() if model is None or entry["model"] == model}
        if (task is not None and run["task"] != task) or (model is not None and not seats):
            continue
        row, counts, per_model = _run_row(run, seats, metric, max_ratio)
        rows.append(row)
        _add(totals, counts)
        _group(tables["by_suite"], row["task"], counts, row)
        _group(tables["by_seat_count"], str(row["seat_count"]), counts, row)
        for name, model_counts in per_model.items():
            _group(tables["by_model"], name, model_counts, row)
    if not rows:
        raise ValueError("no runs match the filters")
    flagged = [row["label"] for row in rows if row["flagged"]]
    unmeasured = [row["label"] for row in rows if not row["measured"]]
    faults = sum(len(row["faults"]) for row in rows)
    groups = {key: _finish_groups(table, metric, max_ratio, int if key == "by_seat_count" else str)
              for key, table in tables.items()}
    return {"schema": SCHEMA, "metric": metric, "max_ratio": max_ratio, "filters": {"task": task, "model": model},
            "run_count": len(rows), "measured_runs": len(rows) - len(unmeasured), "flagged_runs": flagged,
            "unmeasured_runs": unmeasured, "fault_count": faults, "totals": _view(totals), **groups,
            "runs": rows, "ok": not (flagged or unmeasured or faults)}


def build_report(paths: Sequence[Path], *, task: str | None = None, model: str | None = None,
                 metric: str = DEFAULT_METRIC, max_ratio: float = DEFAULT_MAX_RATIO) -> dict[str, Any]:
    runs = [load_run(path, kind) for path, kind in tool_usage.discover_runs(paths)]
    return summarize(runs, task=task, model=model, metric=metric, max_ratio=max_ratio)


def _stats_text(view: Mapping[str, Any]) -> str:
    ratios = " ".join(f"{name}_ratio={'n/a' if value is None else value}" for name, value in view["ratios"].items())
    return (f"turns={view['messaging_turns']}/{view['turns']} tokens={view['messaging_tokens']}/{view['tokens']} "
            f"seconds={view['messaging_seconds']}/{view['seconds']} {ratios}")


def format_text(report: Mapping[str, Any]) -> str:
    lines = [f"schema={report['schema']} ok={report['ok']} metric={report['metric']} "
             f"max_ratio={report['max_ratio']} runs={report['run_count']} measured={report['measured_runs']} "
             f"flagged={len(report['flagged_runs'])} faults={report['fault_count']}",
             f"totals {_stats_text(report['totals'])}"]
    for row in report["runs"]:
        status = "FLAG" if row["flagged"] else "ok" if row["measured"] else "UNMEASURED"
        lines.append(f"run {status} label={row['label']} task={row['task']} seats={row['seat_count']} "
                     f"models={','.join(row['models']) or 'none'} {_stats_text(row)}")
        lines.extend(f"  fault {fault}" for fault in row["faults"])
    for key, title in (("by_suite", "suite"), ("by_model", "model"), ("by_seat_count", "seat_count")):
        lines.extend(f"{title} {'OVER ' if group['over_ceiling'] else ''}name={name} runs={group['runs']} "
                     f"flagged={group['flagged_runs']} {_stats_text(group)}" for name, group in report[key].items())
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.paths, task=args.task, model=args.model, metric=args.metric, max_ratio=args.max_ratio)
        rendered = canon(report) if args.json else format_text(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    if args.out is None:
        print(rendered)
    return int(args.strict and not report["ok"])


def _dst_seat(rng: random.Random, start_ms: int) -> tuple[list[str], Counts]:
    lines: list[str] = []
    expected, stamp, previous = _zero(), start_ms, None
    for index in range(rng.randrange(0, 12)):
        tokens_in, tokens_out = rng.randrange(0, 500), rng.randrange(0, 200)
        messaging, work = rng.randrange(0, 3), rng.randrange(0, 3)
        stamp += rng.randrange(0, 5000)
        lines.append(canon({"type": "message_end", "timestamp": stamp, "message": {"role": "assistant", "usage": {"input": tokens_in, "output": tokens_out}}}))
        commands = [rng.choice(DST_MESSAGING) for _ in range(messaging)] + [rng.choice(DST_WORK) for _ in range(work)]
        rng.shuffle(commands)
        for call, command in enumerate(commands):
            call_id = f"c{index}-{call}"
            lines.append(canon({"type": "tool_execution_start", "toolCallId": call_id, "toolName": "bash", "args": {"command": command}}))
            lines.append(canon({"type": "tool_execution_end", "toolCallId": call_id, "isError": False}))
        if previous is not None:
            elapsed, share = (stamp - previous[0]) * 1000, previous[1]
            expected["micros"] += elapsed
            expected["messaging_micros"] += elapsed * share[0] // share[1] if share[1] else 0
        calls = messaging + work
        expected.update(turns=expected["turns"] + 1, messaging_turns=expected["messaging_turns"] + int(messaging > work),
                        mixed_turns=expected["mixed_turns"] + int(messaging > 0 and work > 0), calls=expected["calls"] + calls,
                        messaging_calls=expected["messaging_calls"] + messaging, tokens=expected["tokens"] + tokens_in + tokens_out)
        expected["messaging_tokens"] += (tokens_in + tokens_out) * messaging // calls if calls else 0
        previous = (stamp, (messaging, calls))
    return lines, expected


def _dst_seed(root: Path, seed: int) -> None:
    rng = random.Random(seed)
    run_dir = root / f"seed-{seed:03d}"
    run_dir.mkdir(parents=True)
    seats = ("a", "b", "c")[: rng.randrange(1, 4)]
    models = {seat: rng.choice(("model-x", "model-y")) for seat in seats}
    (run_dir / "summary.json").write_text(canon({"task": f"suite-{seed % 3}", "seat_models": models}), encoding="utf-8")
    expected: dict[str, Counts] = {}
    for seat in seats:
        lines, expected[seat] = _dst_seat(rng, 1_700_000_000_000)
        (run_dir / f"{seat}.stdout.log").write_text("".join(line + "\n" for line in lines), encoding="utf-8")
    report = build_report([run_dir], max_ratio=0.5)
    assert canon(report) == canon(build_report([run_dir, run_dir], max_ratio=0.5))
    row = report["runs"][0]
    assert row["seat_count"] == len(seats) and row["task"] == f"suite-{seed % 3}" and not row["faults"]
    for seat, counts in expected.items():
        assert row["seats"][seat] == {"model": models[seat], **_view(counts)}, (seed, seat)
    assert row["flagged"] == ((value := row["ratios"]["tokens"]) is not None and value > 0.5) and row["measured"] == (value is not None)
    noisy, inserted = root / f"noisy-{seed:03d}", 0
    noisy.mkdir()
    for seat in seats:
        lines = (run_dir / f"{seat}.stdout.log").read_text(encoding="utf-8").splitlines()
        for _ in range(rng.randrange(1, 4)):
            junk = rng.choice(("{not json", "[1, 2]", "", "7"))
            inserted += int(bool(junk))
            lines.insert(rng.randrange(0, len(lines) + 1), junk)
        torn = canon({"type": "message_end"})[:9]
        (noisy / f"{seat}.stdout.log").write_text("".join(line + "\n" for line in lines) + torn, encoding="utf-8")
    faulty = build_report([noisy], max_ratio=0.5)["runs"][0]
    assert faulty["malformed_lines"] == inserted + len(seats)
    blank = {"label": "", "path": "", "task": "", "seats": {}, "models": []}
    assert {**faulty, **blank, "malformed_lines": 0} == {**row, **blank}


def _dst_aggregate(root: Path) -> None:
    report = build_report([root], max_ratio=0.5)
    totals = report["totals"]
    assert report["run_count"] == 2 * DST_SEEDS
    for key in ("by_suite", "by_model", "by_seat_count"):
        for counter in ("turns", "messaging_turns", "calls", "tokens", "messaging_tokens", "malformed_lines"):
            assert sum(group[counter] for group in report[key].values()) == totals[counter], (key, counter)
    assert sum(group["runs"] for group in report["by_suite"].values()) == report["run_count"]
    assert list(report["by_seat_count"]) == sorted(report["by_seat_count"], key=int)
    assert report["flagged_runs"] == [row["label"] for row in report["runs"] if row["flagged"]]
    assert all(value is None or 0.0 <= value <= 1.0 for row in report["runs"] for value in row["ratios"].values())
    narrowed = build_report([root], task="suite-1", model="model-x")
    assert all(row["task"] == "suite-1" and row["models"] == ["model-x"] for row in narrowed["runs"])


def _dst_harbor(root: Path) -> Path:
    trial = root / "harbor" / "trial-1"
    (trial / "agent").mkdir(parents=True)
    (trial / "result.json").write_text(canon({"trial_name": "dst-trial", "task_name": "suite-harbor", "agent_info": {"model_info": {"name": "model-h"}}}), encoding="utf-8")

    def step(stamp: str, prompt: int, completion: int, calls: Sequence[tuple[str, Any]]) -> dict[str, Any]:
        return {"source": "agent", "timestamp": f"2026-01-01T00:00:{stamp}Z", "metrics": {"prompt_tokens": prompt, "completion_tokens": completion},
                "tool_calls": [{"function_name": name, "arguments": arguments} for name, arguments in calls]}

    main_steps = [{"source": "user", "message": "solve"}, step("00", 100, 20, [("bash", {"command": "rs recv"})]),
                  step("10", 50, 10, [("bash", {"command": "pytest -q"}), ("bash", {"command": "rs send b done"})]),
                  step("40", 30, 0, [])]
    reviewer = {"agent": {"model_name": "model-r"}, "steps": [step("05", 40, 0, [("send_message", {"to": "main", "body": "ok"})]),
                                                               step("15", 10, 0, [("bash", {"command": "rg needle src"})])]}
    (trial / "agent" / "trajectory.json").write_text(canon({"steps": main_steps, "subagent_trajectories": {"reviewer": reviewer}}), encoding="utf-8")
    report = build_report([trial.parent])
    row = report["runs"][0]
    assert row["label"] == "dst-trial" and row["seat_count"] == 2 and row["models"] == ["model-h", "model-r"]
    main_seat, review_seat = row["seats"]["main"], row["seats"]["reviewer"]
    assert (main_seat["turns"], main_seat["messaging_turns"], main_seat["mixed_turns"]) == (3, 1, 1)
    assert (main_seat["tokens"], main_seat["messaging_tokens"], main_seat["seconds"], main_seat["messaging_seconds"]) == (210, 150, 40.0, 25.0)
    assert (review_seat["messaging_calls"], review_seat["messaging_tokens"], review_seat["seconds"]) == (1, 40, 10.0)
    assert row["ratios"] == {"turns": 0.4, "tokens": 0.730769, "seconds": 0.7}
    assert row["flagged"] and report["flagged_runs"] == ["dst-trial"] and not report["ok"]
    assert report["by_model"]["model-r"]["tokens"] == 50 and report["by_seat_count"]["2"]["over_ceiling"]
    return trial


def _dst_classify_and_timing(root: Path) -> None:
    for tool, command, expected in (("bash", "rs send b hi", True), ("bash", "cd w && rs recv", True),
                                    ("bash", "curl -s http://hub:8080/messages", True), ("post_to_board", "", True),
                                    ("bash", "git push origin main", False), ("bash", "pytest -q", False),
                                    ("bash", "cat > x.sh <<EOF\nrs send b hi\nEOF", False), ("read", "", False)):
        assert is_messaging(tool, command) == expected, (tool, command)
    for raw, expected in ((1500, 1_500_000), (True, None), (float("nan"), None), ("2026-01-01T00:00:01",
                          None), ("1970-01-01T00:00:02Z", 2 * MICROS), ("bad", None), (None, None)):
        assert _micros(raw) == expected, raw
    run_dir = root / "timing" / "run"
    run_dir.mkdir(parents=True)
    ends = [{"type": "message_end", "message": {"role": "assistant", "timestamp": stamp, "usage": {}}} for stamp in (None, 5000, 3000, 4000)]
    events = [{"type": "tool_execution_start", "timestamp": 1000, "toolName": "bash", "args": {"command": "ls"}}, *ends[:3],
              {"type": "tool_execution_start", "toolName": "bash", "args": {"command": "rs status"}}, ends[3],
              {"type": "tool_execution_start", "toolName": "bash", "args": {"command": "rs recv"}}]
    (run_dir / "a.stdout.log").write_text("".join(canon(event) + "\n" for event in events), encoding="utf-8")
    row = build_report([run_dir], metric="seconds")["runs"][0]
    assert (row["turns"], row["untimed_turns"], row["invalid_intervals"], row["calls"]) == (5, 1, 1, 3)
    assert (row["seconds"], row["messaging_seconds"], row["ratios"]["seconds"]) == (1.0, 1.0, 1.0)


def _dst_faults(root: Path, native: Path, trial: Path) -> None:
    broken = root / "faults" / "broken"
    (broken / "agent").mkdir(parents=True)
    (broken / "agent" / "trajectory.json").write_text("{\"steps\": [", encoding="utf-8")
    (broken / "result.json").write_text("[]", encoding="utf-8")
    row = build_report([broken])["runs"][0]
    assert not row["measured"] and row["seats"] == {} and len(row["faults"]) == 2
    assert row["faults"][0] == "result.json: not a JSON object" and row["faults"][1].startswith("trajectory.json:")
    capped = load_run(trial, "harbor", limit=16)
    assert capped["seats"] == {} and capped["faults"] == ["trajectory.json: file exceeds byte limit"]
    odd = root / "faults" / "odd"
    odd.mkdir()
    (odd / "summary.json").write_text("{", encoding="utf-8")
    (odd / "a.stdout.log").write_bytes(b"\xff\xfe")
    (odd / "b.stdout.log").symlink_to(trial / "result.json")
    (odd / "c.stdout.log").write_text(canon({"type": "message_end", "message": {"role": "assistant"}}) + "\n", encoding="utf-8")
    loaded = load_run(odd, "native")
    faults = sorted(loaded["faults"])
    assert faults[:2] == ["a.stdout.log: file is not UTF-8", "b.stdout.log: missing or linked file"] and len(faults) == 3
    assert faults[2].startswith("summary.json: Expecting property name")
    assert list(loaded["seats"]) == ["c"] and loaded["seats"]["c"]["counts"]["turns"] == 1
    report = summarize([loaded], max_ratio=1.0)
    assert report["fault_count"] == 3 and not report["ok"] and report["measured_runs"] == 0
    assert canon(build_report([native, broken])) == canon(build_report([broken, native, native]))


def _dst_cli(root: Path, native: Path, trial: Path) -> None:
    code, output, errors = tool_usage._capture(lambda: main(("--help",)))
    assert code == 0 and "--max-ratio" in output and "--metric" in output and errors == ""
    bad_ratios = ((str(trial), "--max-ratio", value) for value in ("-0.1", "1.5", "nan", "inf", "x"))
    for argv in ((str(root / "missing"),), (str(root / "empty"),), (str(trial), "--task", "nope"),
                 (str(trial), "--model", "nope"), (str(trial), "--metric", "lines"), (), *bad_ratios):
        code, output, errors = tool_usage._capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv
    code, output, errors = tool_usage._capture(lambda: main((str(trial), "--json", "--strict")))
    report = json.loads(output)
    assert code == 1 and errors == "" and output == canon(report) + "\n" and report["flagged_runs"] == ["dst-trial"]
    code, output, _ = tool_usage._capture(lambda: main((str(trial), "--json")))
    assert code == 0 and json.loads(output) == report
    code, output, _ = tool_usage._capture(lambda: main((str(trial), "--strict", "--max-ratio", "1")))
    assert code == 0 and output.startswith("schema=1 ok=True") and "run ok label=dst-trial" in output
    code, output, _ = tool_usage._capture(lambda: main((str(trial), "--metric", "turns", "--max-ratio", "0.3")))
    assert code == 0 and "run FLAG label=dst-trial" in output and "suite OVER name=suite-harbor" in output
    code, output, _ = tool_usage._capture(lambda: main((str(trial), str(native), "--model", "model-r", "--json")))
    assert code == 0 and (filtered := json.loads(output))["run_count"] == 1 and filtered["totals"]["tokens"] == 50
    target = root / "nested" / "overhead.json"
    code, output, errors = tool_usage._capture(lambda: main((str(trial), "--json", "--out", str(target))))
    assert code == 0 and output == "" and errors == ""
    assert target.read_text(encoding="utf-8") == canon(report) + "\n"
    args = build_parser().parse_args((str(trial),))
    assert args.metric == DEFAULT_METRIC and args.max_ratio == DEFAULT_MAX_RATIO and args.out is None and args.task is None


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    native = root / "seeds" / "seed-000"
    for seed in range(DST_SEEDS):
        _dst_seed(root / "seeds", seed)
    _dst_aggregate(root / "seeds")
    trial = _dst_harbor(root)
    _dst_classify_and_timing(root)
    (root / "empty").mkdir(exist_ok=True)
    _dst_faults(root, native, trial)
    _dst_cli(root, native, trial)


if __name__ == "__main__":
    raise SystemExit(main())
