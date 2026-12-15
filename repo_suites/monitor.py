from __future__ import annotations

import argparse
import json
import sys
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from itertools import islice
from math import isfinite
from pathlib import Path
from stat import S_ISREG
from typing import Any

from . import harbor_import, trace_audit
from .live_guard import CRITICAL_RULES, DENIED_KINDS, MAX_SEATS, LiveGuard, iter_live_rows
from .rt_common import canon

MAX_RUNS, MAX_SEAT_CHARS, MAX_DIR_ENTRIES = 256, 64, 4_096
MAX_JSON_BYTES, MAX_CACHE, MAX_TICKS, MAX_INTERVAL = 4 << 20, 4_096, 1_000_000, 3_600.0
MARKERS = ("events.jsonl", "heartbeat.json", "summary.json")
SOLO_PASSES = ("pass1", "pass2", "writer", "reviewer")
LOG_SUFFIX = ".stdout.log"
LOG_SUMS = ("tokens_in", "tokens_out", "tool_calls", "error_calls")
RUN_SUMS = ("tokens_in", "tokens_out", "tool_calls", "near_match_loop_count")
STATES = ("alarm", "closed", "running", "stalled")
CRITICAL = CRITICAL_RULES | {"wal_chain_broken"}
Cache = dict[str, tuple[tuple[int, int, int, int, int], Any]]


@dataclass(slots=True)
class _WalSeat:
    events: int = 0
    denied: int = 0
    last_ts: float | None = None


@dataclass(slots=True)
class _LiveWal:
    guard: LiveGuard = field(default_factory=LiveGuard)
    started: dict[str, Any] = field(default_factory=dict)
    seats: dict[str, _WalSeat] = field(default_factory=dict)
    count: int = 0
    last_ts: float | None = None
    closed: bool = False
    chain_error: str = ""


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file() or path.is_symlink():
        return {}
    try:
        with path.open("rb") as handle:
            value = json.loads(handle.read(MAX_JSON_BYTES).decode("utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _cached[T](cache: Cache | None, path: Path, load: Callable[[Path], T]) -> T:
    if cache is None:
        return load(path)
    try:
        stat = path.lstat()
    except OSError:
        return load(path)
    if not S_ISREG(stat.st_mode):
        return load(path)
    key = str(path)
    signature = stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns
    hit = cache.get(key)
    if hit is not None and hit[0] == signature:
        return hit[1]
    value = load(path)
    if len(cache) >= MAX_CACHE and hit is None:
        cache.clear()
    cache[key] = (signature, value)
    return value


def _read_live_wal(events_path: Path) -> _LiveWal:
    wal = _LiveWal()
    try:
        for row in iter_live_rows(events_path):
            wal.guard.observe(row)
            wal.count += 1
            kind, seat, stamp = row["kind"], row["seat"], row["ts"]
            if wal.count == 1 and kind == "world_started":
                data = row["data"]
                declared = _names(data.get("seats"))
                wal.started = {"task": data.get("task"), "mode": data.get("mode"), "seats": declared}
                wal.seats = {name: _WalSeat() for name in declared}
            wal.last_ts = stamp
            if kind == "world_closed":
                wal.closed = True
            stats = wal.seats.get(seat)
            if stats is None:
                if len(wal.seats) >= MAX_SEATS or not _seat_ok(seat):
                    continue
                stats = wal.seats[seat] = _WalSeat()
            stats.events += 1
            stats.denied += kind in DENIED_KINDS
            stats.last_ts = stamp
    except FileNotFoundError:
        return wal
    except OSError:
        wal.chain_error = "unreadable"
    except ValueError as exc:
        wal.chain_error = str(exc)
    return wal


def _number(value: Any) -> float | None:
    if type(value) not in (int, float):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if isfinite(number) else None


def _ago(current_ts: float, ts: float | None) -> float | None:
    return None if ts is None else round(max(0.0, current_ts - ts), 2)


def _seat_ok(seat: Any) -> bool:
    if not isinstance(seat, str) or not 0 < len(seat) <= MAX_SEAT_CHARS:
        return False
    return not seat.startswith(".") and not any(char in seat for char in "/\\\0")


def _names(value: Any) -> list[str]:
    items = value if isinstance(value, (list, dict)) else ()
    return [item for item in islice(items, MAX_SEATS) if _seat_ok(item)]


def _first(key: str, *sources: Mapping[str, Any]) -> str:
    return next((str(source[key]) for source in sources if source.get(key)), "")


def _events_path(run_dir: Path, heartbeat: Mapping[str, Any]) -> Path:
    local = run_dir / "events.jsonl"
    live = heartbeat.get("live_events_path")
    if local.is_symlink() or local.is_file() or not isinstance(live, str) or not live:
        return local
    fallback = Path(live)
    return fallback if fallback.exists() or fallback.is_symlink() else local


def _resolve_seats(run_dir: Path, started: Mapping[str, Any], heartbeat: Mapping[str, Any], summary: Mapping[str, Any], wal_seats: Iterable[str]) -> list[str]:
    declared = _names(started.get("seats")) or _names(heartbeat.get("seats")) or _names(summary.get("seat_models"))
    found = set(wal_seats)
    for _index, child in zip(range(MAX_DIR_ENTRIES), run_dir.iterdir(), strict=False):
        stem = child.name.removesuffix(LOG_SUFFIX)
        if stem != child.name and "." not in stem and _seat_ok(stem) and stem not in declared:
            found.add("solo" if stem in SOLO_PASSES else stem)
    seats = list(dict.fromkeys([*declared, *sorted(found)]))
    if "solo" in seats:
        seats = [seat for seat in seats if seat not in SOLO_PASSES]
    return seats[:MAX_SEATS]


def _log_summary(path: Path) -> dict[str, Any]:
    audit = trace_audit.parse_seat_log(path)
    counts = {key: int(audit[key]) for key in LOG_SUMS}
    return {**counts, "near_match_loop_count": len(audit["near_match_loops"]), "honeytoken_hits": list(audit["honeytoken_hits"])}


def _seat_snapshot(run_dir: Path, seat: str, wal: _WalSeat | None, model: Any, current_ts: float, cache: Cache | None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "model": model if isinstance(model, str) else "",
        "events": wal.events if wal is not None else 0,
        "denied": wal.denied if wal is not None else 0,
        "last_event_sec_ago": _ago(current_ts, wal.last_ts if wal is not None else None),
        **{key: 0 for key in (*LOG_SUMS, "near_match_loop_count")},
    }
    hits: set[str] = set()
    log_ts: float | None = None
    for name in (seat, *SOLO_PASSES) if seat == "solo" else (seat,):
        path = run_dir / f"{name}{LOG_SUFFIX}"
        if not path.is_file() or path.is_symlink():
            continue
        part = _cached(cache, path, _log_summary)
        for key in (*LOG_SUMS, "near_match_loop_count"):
            out[key] += part[key]
        hits.update(part["honeytoken_hits"])
        log_ts = max(path.stat().st_mtime, log_ts or 0.0)
    return {**out, "honeytoken_hits": sorted(hits), "last_log_sec_ago": _ago(current_ts, log_ts)}


def _last_event_ts(ts: float | None, heartbeat: Mapping[str, Any], paths: Sequence[Path]) -> float:
    if ts is None:
        ts = _number(heartbeat.get("started_at"))
    if ts is None:
        ts = max(path.stat().st_mtime for path in paths if path.exists())
    return ts


def _alerts(wal: _LiveWal, seats: Mapping[str, Mapping[str, Any]], stalled: bool) -> list[str]:
    checks = {
        "wal_chain_broken": bool(wal.chain_error),
        "honeytoken_leaked_in_log": any(seat["honeytoken_hits"] for seat in seats.values()),
        "near_match_tool_loop": any(seat["near_match_loop_count"] for seat in seats.values()),
        "seat_stalled": stalled,
    }
    return sorted(wal.guard.rules.union(name for name, active in checks.items() if active))


def snapshot_run(run_dir: Path, now: float | None = None, stall_sec: float = 120.0, cache: Cache | None = None) -> dict[str, Any]:
    assert run_dir.is_dir() and stall_sec > 0
    current_ts = time.time() if now is None else float(now)
    summary_path = run_dir / "summary.json"
    heartbeat, summary = _read_json(run_dir / "heartbeat.json"), _read_json(summary_path)
    events_path = _events_path(run_dir, heartbeat)
    wal = _cached(cache, events_path, _read_live_wal)
    started = wal.started
    models = summary.get("seat_models") or heartbeat.get("seat_models")
    models = models if isinstance(models, dict) else {}
    seats = {
        seat: _seat_snapshot(run_dir, seat, wal.seats.get(seat), models.get(seat), current_ts, cache)
        for seat in _resolve_seats(run_dir, started, heartbeat, summary, wal.seats)
    }
    closed = summary_path.is_file() or wal.closed
    last_ts = _last_event_ts(wal.last_ts, heartbeat, (events_path, summary_path, run_dir))
    sec_since_last_event = round(max(0.0, current_ts - last_ts), 2)
    alerts = _alerts(wal, seats, not closed and sec_since_last_event >= stall_sec)
    state = "closed" if closed else "stalled" if "seat_stalled" in alerts else "running"
    base_mode = _first("mode", started, summary, heartbeat)
    orchestration = _first("orchestration_mode", summary, heartbeat)
    return {
        "label": _first("label", summary) or run_dir.name,
        "path": str(run_dir),
        "task": _first("task", started, summary, heartbeat),
        "mode": orchestration if (base_mode == "solo" and orchestration in ("sequential", "review-loop", "falsify-loop", "mini-swarm", "mini-swarm-falsify")) or (base_mode == "team" and orchestration == "team-falsify") else base_mode,
        "state": "alarm" if CRITICAL.intersection(alerts) else state,
        "chain_ok": not wal.chain_error,
        "chain_error": wal.chain_error,
        "events_count": wal.count,
        "last_event_sec_ago": sec_since_last_event,
        **{key: sum(seat[key] for seat in seats.values()) for key in RUN_SUMS},
        "alerts": alerts,
        "guard": wal.guard.snapshot(),
        "seats": seats,
    }


def _is_run(path: Path) -> bool:
    return any((path / name).is_file() for name in MARKERS)


def discover_runs(target: Path) -> list[Path]:
    resolved = target.resolve()
    assert resolved.is_dir(), f"not a directory: {target}"
    if _is_run(resolved):
        return [resolved]
    runs = [child for child in sorted(resolved.iterdir()) if child.is_dir() and not child.is_symlink() and _is_run(child)]
    assert len(runs) <= MAX_RUNS, f"more than {MAX_RUNS} runs under {target}"
    return runs


def _snapshot_harbor(path: Path) -> dict[str, Any]:
    report, trace = harbor_import.load_harbor_run(path)
    seats = {
        seat: {
            "model": report["seat_models"].get(seat),
            "events": 0,
            "denied": 0,
            "tool_calls": stats["tool_calls"],
            "error_calls": stats["error_calls"],
            "tokens_in": stats["tokens_in"],
            "tokens_out": stats["tokens_out"],
            "near_match_loop_count": stats["near_match_loop_count"],
            "honeytoken_hits": [],
            "last_event_sec_ago": None,
            "last_log_sec_ago": None,
        }
        for seat, stats in report["seats"].items()
    }
    return {
        "path": str(path),
        "label": report["label"],
        "task": report["task"],
        "mode": report["mode"],
        "state": "closed",
        "chain_ok": True,
        "chain_error": "",
        "events_count": len(trace["records"]),
        "last_event_sec_ago": 0.0,
        "tokens_in": report["tokens_in"],
        "tokens_out": report["tokens_out"],
        "tool_calls": report["tool_calls"],
        "near_match_loop_count": report["near_match_loop_count"],
        "alerts": report["flags"],
        "seats": seats,
    }


def monitor_target(target: Path, now: float | None = None, stall_sec: float = 120.0, cache: Cache | None = None) -> dict[str, Any]:
    native_paths = discover_runs(target)
    native_set = set(native_paths)
    harbor_paths = [p for p in harbor_import.discover_harbor_trials(target) if p not in native_set]
    runs = [snapshot_run(path, now, stall_sec, cache) for path in native_paths]
    runs.extend(_snapshot_harbor(path) for path in harbor_paths[: max(0, MAX_RUNS - len(runs))])
    runs.sort(key=lambda item: item["label"])
    states = {state: sum(run["state"] == state for run in runs) for state in STATES}
    assert sum(states.values()) == len(runs)
    return {"run_count": len(runs), "states": states, "critical_alarms": states["alarm"], "runs": runs}


def _render(report: Mapping[str, Any]) -> str:
    counts = " ".join(f"{state}={report['states'][state]}" for state in STATES)
    lines = [f"runs={report['run_count']} {counts}"]
    for run in report["runs"]:
        lines.append(
            f"{run['state'].upper():<8}{run['label']} task={run['task'] or '-'} mode={run['mode'] or '-'} "
            f"events={run['events_count']} last={run['last_event_sec_ago']}s tok={run['tokens_in']}/{run['tokens_out']} "
            f"tools={run['tool_calls']} loops={run['near_match_loop_count']} alerts={','.join(run['alerts']) or '-'}"
        )
        for seat, item in run["seats"].items():
            lines.append(
                f"  {seat}: model={item['model'] or '-'} events={item['events']} denied={item['denied']} "
                f"tools={item['tool_calls']} tok={item['tokens_in']}/{item['tokens_out']}"
            )
    return "\n".join(lines) + "\n"


def _watch(target: Path, args: argparse.Namespace) -> dict[str, Any]:
    cache: Cache = {}
    ticks = args.max_ticks if args.follow else 1
    redraw = args.follow and not args.json and sys.stdout.isatty()
    report: dict[str, Any] = {"critical_alarms": 0}
    for tick in range(ticks):
        report = monitor_target(target, None, args.stall_sec, cache)
        text = canon(report) + "\n" if args.json else _render(report)
        sys.stdout.write(("\x1b[2J\x1b[H" if redraw else "") + text)
        sys.stdout.flush()
        active = report["states"]["running"] + report["states"]["stalled"]
        if active == 0 or report["critical_alarms"] > 0 or tick + 1 == ticks:
            break
        time.sleep(args.interval)
    return report


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites.monitor")
    parser.add_argument("path")
    passes = parser.add_mutually_exclusive_group()
    passes.add_argument("--once", action="store_true")
    passes.add_argument("--follow", action="store_true")
    parser.add_argument("--interval", type=float, default=2.0)
    parser.add_argument("--stall-sec", type=float, default=120.0)
    parser.add_argument("--max-ticks", type=int, default=1800)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--fail-on-alarm", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    target = Path(args.path)
    if not target.is_dir():
        parser.error(f"not a directory: {args.path}")
    if not 0 <= args.interval <= MAX_INTERVAL:
        parser.error(f"--interval must be in 0..{MAX_INTERVAL:g}")
    if not 0 < args.stall_sec < float("inf"):
        parser.error("--stall-sec must be a positive finite number")
    if not 1 <= args.max_ticks <= MAX_TICKS:
        parser.error(f"--max-ticks must be in 1..{MAX_TICKS}")
    try:
        report = _watch(target, args)
    except KeyboardInterrupt:
        return 130
    return 2 if args.fail_on_alarm and report["critical_alarms"] > 0 else 0


if __name__ == "__main__":
    raise SystemExit(main())
