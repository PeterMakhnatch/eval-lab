from __future__ import annotations

import argparse
import json
import math
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from . import rt_common, trace_audit

MAX_SEATS = 64
MAX_RUNS = 20_000
MAX_DIRECTORIES = 20_000
MAX_DEPTH = 16
MAX_REPORT_BYTES = 16 << 20
TOKEN_KEYS = ("tokens_in", "tokens_out")
REPORT_NAMES = ("summary.json", "report.json")
DEFAULT_EVENT_LIMIT = 20_000


def _report_path(directory: Path) -> Path | None:
    for name in REPORT_NAMES:
        path = directory / name
        if path.is_file() and not path.is_symlink():
            return path
    return None


def _read_report(path: Path) -> dict[str, Any]:
    assert path.is_file() and not path.is_symlink(), path
    with path.open("rb") as handle:
        raw = handle.read(MAX_REPORT_BYTES + 1)
    assert len(raw) <= MAX_REPORT_BYTES, path
    report = json.loads(raw)
    assert isinstance(report, dict), path
    return report


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _seat_names(report: Mapping[str, Any], rows: Sequence[Mapping[str, Any]]) -> list[str]:
    declared = report.get("seats", ())
    assert isinstance(declared, (Mapping, list, tuple)), declared
    started = _mapping(rows[0]["data"]) if rows and rows[0]["kind"] == "world_started" else {}
    world_seats = started.get("seats", ())
    assert isinstance(world_seats, (list, tuple)), world_seats
    models = _mapping(report.get("seat_models"))
    assert max(len(declared), len(world_seats), len(models)) <= MAX_SEATS
    names = set(declared) | set(models) | set(world_seats)
    for row in rows:
        if row["seat"] is not None:
            names.add(row["seat"])
        assert len(names) <= MAX_SEATS
    assert len(names) <= MAX_SEATS
    assert all(isinstance(name, str) and name not in ("", ".", "..") and Path(name).name == name for name in names), names
    ordered = sorted(names or {"main"})
    if "main" in ordered:
        ordered.remove("main")
        ordered.insert(0, "main")
    return ordered


def _model(report: Mapping[str, Any], seat: str) -> str:
    model = _mapping(report.get("seat_models")).get(seat)
    stats = _mapping(_mapping(report.get("seats")).get(seat))
    return str(model or stats.get("model") or report.get("model") or "unknown")


def _timestamp(value: Any) -> datetime:
    if isinstance(value, str):
        date = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return date.replace(tzinfo=UTC) if date.tzinfo is None else date.astimezone(UTC)
    assert type(value) in (int, float) and math.isfinite(value), value
    return datetime.fromtimestamp(value, UTC)


def _times(report: Mapping[str, Any], rows: Sequence[Mapping[str, Any]]) -> tuple[str, str]:
    start = _timestamp(report.get("started_at", rows[0]["ts"] if rows else 0))
    if "finished_at" in report:
        end = _timestamp(report["finished_at"])
    elif "wall_seconds" in report or "total_seconds" in report:
        seconds = report.get("wall_seconds", report.get("total_seconds"))
        assert type(seconds) in (int, float) and math.isfinite(seconds) and seconds >= 0
        end = start + timedelta(seconds=seconds)
    else:
        end = _timestamp(rows[-1]["ts"]) if rows else start
    assert end >= start, (start, end)
    return start.isoformat(), end.isoformat()


def _log_step(step: Mapping[str, Any], number: int) -> dict[str, Any]:
    assert 0 < number <= trace_audit.MAX_STEPS
    kind = step["kind"]
    if kind != "tool":
        return {"step_id": number, "source": "user" if kind == "user" else "agent", "message": step["text"]}
    call_id = f"call-{number}"
    output = str(step["output"])
    if step["is_error"] and "exit code" not in output.lower():
        output += "\n[Tool reported an error; exit code unknown]"
    return {
        "step_id": number, "source": "agent", "message": "",
        "tool_calls": [{"tool_call_id": call_id, "function_name": step["tool"] or "tool",
                        "arguments": {"command": step["command"]}}],
        "observation": {"results": [{"source_call_id": call_id, "content": output}]},
    }


def _tokens(value: Any) -> int:
    assert type(value) is int and value >= 0, value
    return value


def _seat_trajectory(run_dir: Path, report: Mapping[str, Any], seat: str, run_id: str) -> tuple[dict[str, Any], dict[str, int], set[str]]:
    path = run_dir / f"{seat}.stdout.log"
    log = trace_audit.parse_seat_log(path)
    stats = _mapping(_mapping(report.get("seats")).get(seat))
    counts = {key: _tokens(stats.get(key, log[key])) for key in TOKEN_KEYS}
    missing = {key for key in TOKEN_KEYS if key not in stats and not path.is_file()}
    trajectory = {
        "schema_version": "ATIF-v1.5", "trajectory_id": f"{run_id}:{seat}", "seat": seat,
        "agent": {"name": seat, "version": "unknown", "model_name": _model(report, seat)},
        "steps": [_log_step(step, index) for index, step in enumerate(log["steps"], 1)],
    }
    assert len(trajectory["steps"]) <= trace_audit.MAX_STEPS
    return trajectory, counts, missing


def _reconcile_tokens(report: Mapping[str, Any], counts: dict[str, dict[str, int]], missing: Mapping[str, set[str]]) -> dict[str, int]:
    unattributed: dict[str, int] = {}
    for key in TOKEN_KEYS:
        known = sum(values[key] for values in counts.values())
        total = _tokens(report.get(key, known))
        assert total >= known, (key, total, known)
        if total == known:
            continue
        candidates = [seat for seat in counts if key in missing[seat]]
        assert candidates, (key, total, known)
        counts[candidates[0]][key] += total - known
        if len(candidates) > 1:
            unattributed[key] = total - known
    return unattributed


def _append_events(trajectories: Mapping[str, dict[str, Any]], rows: Sequence[Mapping[str, Any]], primary: str) -> None:
    for row in rows:
        seat = row["seat"] or primary
        steps = trajectories[seat]["steps"]
        assert len(steps) < trace_audit.MAX_STEPS, seat
        steps.append({"step_id": len(steps) + 1, "source": "system", "timestamp": _timestamp(row["ts"]).isoformat(),
                      "message": rt_common.canon(row)})


def _trajectories(run_dir: Path, report: Mapping[str, Any], rows: Sequence[Mapping[str, Any]], event_limit: int, run_id: str) -> tuple[dict[str, Any], dict[str, dict[str, int]]]:
    names = _seat_names(report, rows)
    primary = names[0]
    trajectories, counts, missing = {}, {}, {}
    for seat in names:
        trajectories[seat], counts[seat], missing[seat] = _seat_trajectory(run_dir, report, seat, run_id)
    unattributed = _reconcile_tokens(report, counts, missing)
    _append_events(trajectories, rows[:event_limit], primary)
    for seat, trajectory in trajectories.items():
        steps = trajectory["steps"]
        tokens_in, tokens_out = counts[seat]["tokens_in"], counts[seat]["tokens_out"]
        if steps:
            steps[-1]["metrics"] = {"prompt_tokens": tokens_in, "completion_tokens": tokens_out}
        else:
            trajectory["final_metrics"] = {"total_prompt_tokens": tokens_in, "total_completion_tokens": tokens_out}
    main = trajectories.pop(primary)
    main["subagent_trajectories"] = trajectories
    if unattributed:
        main["unattributed_native_tokens"] = unattributed
    return main, counts


def _result(report: Mapping[str, Any], rows: Sequence[Mapping[str, Any]], run_id: str, label: str, model: str) -> dict[str, Any]:
    started = _mapping(rows[0]["data"]) if rows and rows[0]["kind"] == "world_started" else {}
    task = report.get("task") or started.get("task")
    assert isinstance(task, str) and task, task
    reward = report.get("reward")
    assert reward is None or (type(reward) in (int, float) and math.isfinite(reward)), reward
    start, end = _times(report, rows)
    result = {
        "id": run_id, "task_name": task, "trial_name": label, "started_at": start, "finished_at": end,
        "verifier_result": {"rewards": {"reward": reward}}, "agent_info": {"model_info": {"name": model}},
    }
    if report.get("error"):
        result["exception_info"] = {"exception_type": "NativeRunError", "exception_message": str(report["error"])}
    elif reward is None:
        result["exception_info"] = {"exception_type": "NativeRewardMissing"}
    return result


def _write_trial(trial: Path, result: Mapping[str, Any], trajectory: Mapping[str, Any]) -> None:
    assert not trial.is_symlink() and not (trial / "agent").is_symlink(), trial
    files = ((trial / "result.json", result), (trial / "agent" / "trajectory.json", trajectory))
    texts = [(path, rt_common.canon(data) + "\n") for path, data in files]
    for path, text in texts:
        assert not path.is_symlink(), path
        if path.exists() and path.read_text(encoding="utf-8") != text:
            raise FileExistsError(f"different export already exists: {path}")
    (trial / "agent").mkdir(parents=True, exist_ok=True)
    for path, text in texts:
        if not path.exists():
            with path.open("x", encoding="utf-8") as handle:
                handle.write(text)


def _native_report(run_dir: Path) -> dict[str, Any]:
    report_path = _report_path(run_dir)
    if report_path is None:
        raise ValueError("missing native report")
    return _read_report(report_path)


def export_run(run_dir: Path, out_dir: Path, max_events: int = DEFAULT_EVENT_LIMIT, *, atif_v2: bool = False) -> dict[str, Any]:
    assert isinstance(run_dir, Path) and isinstance(out_dir, Path)
    assert 0 < max_events <= rt_common.MAX_ROWS, max_events
    run_dir = run_dir.resolve()
    if atif_v2:
        from . import harbor_v2

        summary = harbor_v2.export([run_dir], out_dir, _native_report, max_events, MAX_SEATS, skip_roster_mismatch=False)
        return summary["trials"][0]
    report_path = _report_path(run_dir)
    assert report_path is not None, run_dir
    report = _read_report(report_path)
    rows, chain_error = rt_common.read_chain(run_dir / "events.jsonl")
    if chain_error:
        raise ValueError(f"invalid native event chain in {run_dir}: {chain_error}")
    label = str(report.get("label") or run_dir.name)
    run_id = str(report.get("run_id") or rt_common.sha256_text(f"{report.get('task')}|{label}")[:24])
    trajectory, counts = _trajectories(run_dir, report, rows, max_events, run_id)
    result = _result(report, rows, run_id, label, trajectory["agent"]["model_name"])
    trial = out_dir.resolve() / run_dir.name
    assert trial != run_dir and not trial.is_relative_to(run_dir), trial
    _write_trial(trial, result, trajectory)
    primary = trajectory["seat"]
    return {
        "source": str(run_dir), "trial_dir": str(trial), "trial_name": label, "task": result["task_name"],
        "reward": result["verifier_result"]["rewards"]["reward"], "primary_seat": primary,
        "seat_names": {seat: "main" if seat == primary else seat for seat in counts},
        "seat_count": len(counts), **{key: sum(values[key] for values in counts.values()) for key in TOKEN_KEYS},
        "events_exported": min(len(rows), max_events), "events_total": len(rows),
        "events_truncated": len(rows) > max_events,
    }


def _is_run(directory: Path) -> bool:
    events = directory / "events.jsonl"
    return _report_path(directory) is not None and events.is_file() and not events.is_symlink()


def _discover(target: Path, limit: int, out_dir: Path) -> list[Path]:
    assert target.is_dir(), target
    queue = [(target, 0)]
    found: list[Path] = []
    for index in range(MAX_DIRECTORIES):
        if index >= len(queue) or len(found) >= limit:
            break
        directory, depth = queue[index]
        if directory == out_dir:
            continue
        if _is_run(directory):
            found.append(directory)
        elif depth < MAX_DEPTH:
            children = []
            for count, child in enumerate(directory.iterdir()):
                assert count < MAX_DIRECTORIES, directory
                if child.is_dir() and not child.is_symlink():
                    children.append(child)
            assert len(queue) + len(children) <= MAX_DIRECTORIES, target
            queue.extend((child, depth + 1) for child in sorted(children))
    return sorted(found)


def export_target(target: Path, out_dir: Path, limit: int | None = None, *, atif_v2: bool = False,
                  skip_roster_mismatch: bool = False, include_team_falsify: bool = False,
                  task_links: bool = False, record_inputs: Path | None = None,
                  replay_inputs: Path | None = None) -> dict[str, Any]:
    assert isinstance(target, Path) and isinstance(out_dir, Path)
    if limit is None:
        limit = MAX_RUNS if replay_inputs is not None else 200
    assert 0 < limit <= MAX_RUNS, limit
    if task_links and not atif_v2:
        raise ValueError("--task-links requires --atif-v2")
    if include_team_falsify and not atif_v2:
        raise ValueError("--include-team-falsify requires --atif-v2")
    if skip_roster_mismatch and not atif_v2:
        raise ValueError("--skip-roster-mismatch requires --atif-v2")
    if atif_v2 and (out_dir.is_symlink() or out_dir.resolve().is_relative_to(target.resolve())):
        raise ValueError("use a separate export directory")
    target, out_dir = target.resolve(), out_dir.resolve()
    assert target != out_dir, target
    if record_inputs is not None or replay_inputs is not None:
        from . import harbor_inputs

        if not atif_v2 or record_inputs is not None and replay_inputs is not None:
            raise ValueError("choose one input receipt option with --atif-v2")
        receipt = record_inputs if record_inputs is not None else replay_inputs
        assert receipt is not None
        options = dict(skip_roster_mismatch=skip_roster_mismatch, include_team_falsify=include_team_falsify, task_links=task_links)
        return harbor_inputs.export(target, out_dir, limit, receipt, replay=replay_inputs is not None, options=options)
    runs = _discover(target, limit, out_dir)
    if atif_v2:
        from . import harbor_v2

        return harbor_v2.export(runs, out_dir, _native_report, DEFAULT_EVENT_LIMIT, MAX_SEATS,
                                skip_roster_mismatch=skip_roster_mismatch, include_team_falsify=include_team_falsify,
                                task_links=task_links)
    if len({run.name for run in runs}) != len(runs):
        raise ValueError("native run directory names must be unique within an export")
    out_dir.mkdir(parents=True, exist_ok=True)
    trials = [export_run(run, out_dir) for run in runs]
    return {"schema": 1, "target": str(target), "out_dir": str(out_dir), "trial_count": len(trials), "trials": trials}


def format_export_md(summary: Mapping[str, Any]) -> str:
    trials = summary["trials"]
    assert isinstance(trials, list) and len(trials) == summary["trial_count"] <= MAX_RUNS
    if summary.get("schema") != 1:
        from . import harbor_v2

        assert summary["schema"] == harbor_v2.SCHEMA
        return harbor_v2.format_summary(trials, summary["selected"], summary["skipped"])
    lines = ["# Harbor export", "", f"Trials: {summary['trial_count']}", "",
             "| Trial | Task | Reward | Seats | Tokens in | Tokens out | Events |",
             "| --- | --- | ---: | ---: | ---: | ---: | ---: |"]
    for trial in trials:
        label = str(trial["trial_name"]).replace("|", "\\|").replace("\n", " ")
        task = str(trial["task"]).replace("|", "\\|").replace("\n", " ")
        lines.append(f"| {label} | {task} | {trial['reward']} | {trial['seat_count']} | {trial['tokens_in']} | {trial['tokens_out']} | {trial['events_exported']}/{trial['events_total']} |")
    return "\n".join(lines) + "\n"


def _write_summary(path: Path, markdown: str, *, atif_v2: bool) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not atif_v2:
        path.write_text(markdown, encoding="utf-8")
        return
    data = markdown.encode()
    if path.is_symlink() or path.exists():
        if not path.is_symlink() and path.is_file() and path.stat().st_size == len(data) and path.read_bytes() == data:
            return
        raise FileExistsError("different or unsafe summary already exists")
    with path.open("xb") as handle:
        handle.write(data)


def _check_summary(path: Path, receipt: Path, out: Path) -> None:
    file = path.resolve()
    for other in (receipt.resolve(), out.resolve()):
        if file.is_relative_to(other) or other.is_relative_to(file):
            raise ValueError("keep the summary separate from the input receipt and output")
    if path.is_symlink() or path.exists():
        raise ValueError("use a new summary path for a pinned export")
    if any(parent.exists() and not parent.is_dir() for parent in file.parents):
        raise ValueError("invalid summary directory")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m repo_suites store harbor-export")
    parser.add_argument("--target", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--limit", type=int, help="maximum selected runs, 200 by default or the whole input receipt")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--record-inputs", type=Path, metavar="FILE",
                       help="with --atif-v2, save a private receipt for every selected log and report, including skips")
    group.add_argument("--replay-inputs", type=Path, metavar="FILE",
                       help="with --atif-v2, find the same input pairs and check the included trials in a new directory")
    parser.add_argument("--atif-v2", action="store_true",
                        help="export accepted hub events per seat, without text, tools, model calls or timing")
    parser.add_argument("--task-links", action="store_true",
                        help="with --atif-v2, preserve declared prerequisites as event numbers without task names or files")
    parser.add_argument("--include-team-falsify", action="store_true",
                        help="with --atif-v2, distinguish writer seats from the falsifier and second-pass processes")
    parser.add_argument("--skip-roster-mismatch", action="store_true",
                        help="with --atif-v2, skip incompatible rosters and report their counts")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--out-md", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.atif_v2 and args.out_md is not None and args.out_md.resolve().is_relative_to(args.target.resolve()):
            raise ValueError("write summaries outside the native evidence")
        receipt = args.record_inputs or args.replay_inputs
        if receipt and not args.atif_v2:
            raise ValueError("input receipts require --atif-v2")
        if receipt and args.out_md is not None:
            _check_summary(args.out_md, receipt, args.out)
        summary = export_target(args.target, args.out, args.limit, atif_v2=args.atif_v2,
                                skip_roster_mismatch=args.skip_roster_mismatch, include_team_falsify=args.include_team_falsify,
                                task_links=args.task_links, record_inputs=args.record_inputs, replay_inputs=args.replay_inputs)
        markdown = format_export_md(summary)
        if args.out_md is not None:
            _write_summary(args.out_md, markdown, atif_v2=args.atif_v2)
    except (AssertionError, OSError, ValueError) as exc:
        if args.atif_v2 and isinstance(exc, (AssertionError, OSError)):
            parser.error("missing, unsafe or conflicting input or output")
        parser.error(str(exc))
    except (RecursionError, OverflowError, TypeError):
        if not args.atif_v2:
            raise
        parser.error("invalid native record")
    print(rt_common.canon(summary) if args.json else markdown, end="\n" if args.json else "")
    return 0


def _dst_native(root: Path, name: str, seats: Sequence[str], reward: float, report_name: str = "summary.json") -> Path:
    assert 0 < len(seats) <= MAX_SEATS
    run = root / name
    run.mkdir(parents=True, exist_ok=True)
    stats = {seat: {"tokens_in": 10 * index, "tokens_out": index} for index, seat in enumerate(seats, 1)}
    report = {"label": name, "run_id": name, "task": "dst", "reward": reward, "seats": stats,
              "seat_models": {seat: f"model-{seat}" for seat in seats},
              **{key: sum(values[key] for values in stats.values()) for key in TOKEN_KEYS}}
    (run / report_name).write_text(rt_common.canon(report), encoding="utf-8")
    rows = [rt_common.make_row(rt_common.GENESIS, 1, 100, "world_started", None, {"seats": list(seats)})]
    for seat in seats:
        rows.append(rt_common.make_row(rows[-1]["entry_hash"], len(rows) + 1, 100 + len(rows), "task_done", seat, {}))
        events = [
            {"type": "message_end", "message": {"role": "assistant", "content": f"Work by {seat}",
             "usage": {"input": stats[seat]["tokens_in"], "output": stats[seat]["tokens_out"]}}},
            {"type": "tool_execution_start", "toolCallId": "c1", "toolName": "bash", "args": {"command": "rs status"}},
            {"type": "tool_execution_end", "toolCallId": "c1", "result": "ready", "isError": False},
        ]
        (run / f"{seat}.stdout.log").write_text("".join(rt_common.canon(event) + "\n" for event in events), encoding="utf-8")
    (run / "events.jsonl").write_text("".join(rt_common.canon(row) + "\n" for row in rows), encoding="utf-8")
    return run


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    from . import _sim_harbor_v2, audit, harbor_import

    native, out = root / "native", root / "harbor"
    cases = (("multi", ("main", "seat-b", "seat-c"), 1.0),
             ("multi-native", ("seat-a", "seat-b"), 0.5), ("single", ("solo",), 0.0))
    for name, seats, reward in cases:
        _dst_native(native, name, seats, reward, "report.json" if name == "single" else "summary.json")
    summary = export_target(native, out)
    assert summary["trial_count"] == len(cases) and summary == export_target(native, out)
    assert audit.audit_harbor(out)["total_findings"] == 0
    for (name, seats, reward), entry in zip(cases, summary["trials"], strict=True):
        trial = out / name
        report, trace = harbor_import.load_harbor_run(trial)
        assert report["reward"] == reward and report["wall_seconds"] == len(seats)
        assert report["tool_calls"] == len(seats)
        assert report["tokens_in"] == sum(10 * i for i in range(1, len(seats) + 1))
        assert report["tokens_out"] == sum(range(1, len(seats) + 1))
        assert set(entry["seat_names"]) == set(seats)
        assert set(report["seats"]) == set(entry["seat_names"].values())
        for index, seat in enumerate(seats, 1):
            imported = entry["seat_names"][seat]
            assert report["seat_models"][imported] == f"model-{seat}"
            assert report["seats"][imported]["tokens_in"] == 10 * index
            assert report["seats"][imported]["tokens_out"] == index
        assert any(record["kind"] == "tool_result" and record["text"] == "ready" for record in trace["records"])
        trajectory = json.loads((trial / "agent" / "trajectory.json").read_text(encoding="utf-8"))
        assert trajectory["seat"] == seats[0]
        assert set(trajectory["subagent_trajectories"]) == set(seats[1:])
    limited = export_run(native / "multi", root / "limited", max_events=1)
    assert limited["events_truncated"] and limited["events_exported"] == 1 and limited["tokens_in"] == 60
    assert export_target(native, root / "one", limit=1)["trial_count"] == 1
    assert "| multi |" in format_export_md(summary)
    _sim_harbor_v2.run_checks(root / "coordination")


if __name__ == "__main__":
    raise SystemExit(main())
