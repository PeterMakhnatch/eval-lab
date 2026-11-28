from __future__ import annotations

import json
import math
import os
import statistics
from collections import Counter
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from typing import Any

TIME_TOLERANCE_SEC = 0.5
MAX_EVENTS = 1_000_000
MAX_TRIALS = 100_000
MAX_WALK_DIRS = 1_000_000
EVENT_LOGS = ("verifier/events.jsonl", "artifacts/logs/world/events.jsonl")
SKIPPED_DIRS = frozenset({"_lost", "_incomplete"})
WORLD = "world"
ROUND = 6


class TimelineError(Exception):
    pass


@dataclass(frozen=True)
class Trial:
    directory: Path
    host: dict[str, Any]
    real: tuple[str, ...]
    log: Path
    events: list[dict[str, Any]]


def _typed(data: dict[str, Any], where: str) -> None:
    if type(data.get("seq")) is not int:
        raise TimelineError(f"{where}: 'seq' is not an integer")
    moment = data.get("t")
    if isinstance(moment, bool) or not isinstance(moment, (int, float)) or not math.isfinite(moment):
        raise TimelineError(f"{where}: 't' is not a finite number")
    seat = data.get("seat", ...)
    if seat is not None and (not isinstance(seat, str) or not seat or seat == WORLD):
        raise TimelineError(f"{where}: 'seat' is missing, empty, '{WORLD}' or not a string")
    for key in ("kind", "method"):
        if not isinstance(data.get(key), str) or not data[key]:
            raise TimelineError(f"{where}: '{key}' is missing or not a string")
    if type(data.get("ok")) is not bool:
        raise TimelineError(f"{where}: 'ok' is not true or false")
    if type(data.get("status")) is not int:
        raise TimelineError(f"{where}: 'status' is not an integer")


def parse_event(line: str, name: str, number: int) -> dict[str, Any]:
    assert number >= 1 and name
    where = f"{name}:{number}"
    try:
        data = json.loads(line)
    except json.JSONDecodeError as error:
        raise TimelineError(f"{where}: malformed event line: {error.msg}") from error
    if not isinstance(data, dict):
        raise TimelineError(f"{where}: malformed event line: not a JSON object")
    _typed(data, where)
    keys = ("seq", "t", "seat", "kind", "method", "ok", "status")
    event = {key: data[key] for key in keys}
    event["request"] = data.get("request")
    event["response"] = data.get("response")
    return event


def order(events: list[dict[str, Any]], name: str) -> list[dict[str, Any]]:
    if len(events) > MAX_EVENTS:
        raise TimelineError(f"{name}: more than {MAX_EVENTS} events")
    rows: list[dict[str, Any]] = []
    clock = 0.0
    for number, event in enumerate(events, 1):
        if rows and event["seq"] <= rows[-1]["seq"]:
            raise TimelineError(f"{name}:{number}: seq {event['seq']} is not above the previous seq "
                                f"{rows[-1]['seq']}")
        if rows and event["t"] < clock - TIME_TOLERANCE_SEC:
            raise TimelineError(f"{name}:{number}: t {event['t']} is more than {TIME_TOLERANCE_SEC} s "
                                f"below an earlier t {clock}")
        clock = float(event["t"]) if not rows else max(clock, float(event["t"]))
        rows.append({**event, "clock": clock})
    assert all(left["clock"] <= right["clock"] for left, right in pairwise(rows))
    return rows


def parse_log(text: str, name: str) -> list[dict[str, Any]]:
    lines = text.splitlines()
    if len(lines) > MAX_EVENTS:
        raise TimelineError(f"{name}: more than {MAX_EVENTS} events")
    return order([parse_event(line, name, number) for number, line in enumerate(lines, 1)], name)


def _read_host(directory: Path) -> dict[str, Any]:
    path = directory / "host.json"
    if not path.is_file():
        raise TimelineError(f"{directory}: no host.json; this is not a muster host trial directory")
    try:
        host = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise TimelineError(f"{path}: unreadable: {error}") from error
    if not isinstance(host, dict):
        raise TimelineError(f"{path}: not a JSON object")
    seats = host.get("seats")
    if not isinstance(seats, list) or not seats or not all(isinstance(seat, str) and seat for seat in seats):
        raise TimelineError(f"{path}: no 'seats' list of real seats; real and scripted seats cannot be told apart")
    return host


def load_trial(directory: Path) -> Trial:
    host = _read_host(directory)
    log = next((directory / name for name in EVENT_LOGS if (directory / name).is_file()), None)
    if log is None:
        raise TimelineError(f"{directory}: no event log ({' or '.join(EVENT_LOGS)})")
    try:
        text = log.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise TimelineError(f"{log}: unreadable: {error}") from error
    real = tuple(dict.fromkeys(host["seats"]))
    return Trial(directory, host, real, log, parse_log(text, str(log)))


def role(seat: str | None, real: tuple[str, ...]) -> str:
    if seat is None:
        return WORLD
    return "real" if seat in real else "scripted"


def event_rows(events: list[dict[str, Any]], real: tuple[str, ...], seats: frozenset[str],
               first: int | None, last: int | None) -> list[dict[str, Any]]:
    start = events[0]["clock"] if events else 0.0
    rows: list[dict[str, Any]] = []
    for event in events:
        if seats and event["seat"] not in seats:
            continue
        if (first is not None and event["seq"] < first) or (last is not None and event["seq"] > last):
            continue
        rows.append({"at": round(event["clock"] - start, ROUND), "seq": event["seq"], "seat": event["seat"],
                     "role": role(event["seat"], real), "kind": event["kind"], "method": event["method"],
                     "ok": event["ok"], "status": event["status"], "t": event["t"],
                     "request": event["request"], "response": event["response"]})
    assert all(row["at"] >= 0 for row in rows)
    assert len(rows) <= len(events)
    return rows


def _difference(now: Counter, then: Counter) -> dict[str, int]:
    counts = {kind: now[kind] - then[kind] for kind in sorted(now)}
    assert all(count >= 0 for count in counts.values())
    return {kind: count for kind, count in counts.items() if count > 0}


def _act_row(event: dict[str, Any], start: float, read: tuple[dict[str, Any], Counter] | None,
             others: Counter) -> dict[str, Any]:
    row: dict[str, Any] = {
        "seq": event["seq"], "at": round(event["clock"] - start, ROUND), "seat": event["seat"],
        "kind": event["kind"], "method": event["method"], "ok": event["ok"], "status": event["status"],
        "read_seq": None, "read_age": None, "missed": None, "missed_kinds": None, "burst": None, "burst_len": None}
    if read is not None:
        seen, counts = read
        kinds = _difference(others, counts)
        row |= {"read_seq": seen["seq"], "read_age": round(event["clock"] - seen["clock"], ROUND),
                "missed": sum(kinds.values()), "missed_kinds": kinds}
        assert row["read_age"] >= 0 and row["missed"] >= 0 and seen["seq"] < event["seq"]
    return row


def _close(run: list[dict[str, Any]], bursts: Counter, seat: str) -> None:
    if len(run) < 2:
        return
    bursts[seat] += 1
    for row in run:
        row["burst"] = bursts[seat]
        row["burst_len"] = len(run)


def _seat_row(seat: str, reads: int, rows: list[dict[str, Any]], bursts: int) -> dict[str, Any]:
    ages = [row["read_age"] for row in rows if row["read_age"] is not None]
    lengths = [row["burst_len"] for row in rows if row["burst"] is not None]
    inside = [row["missed"] for row in rows if row["burst"] is not None and row["missed"] is not None]
    summary = {"seat": seat, "reads": reads, "acts": len(rows),
               "acts_missed": sum(1 for row in rows if (row["missed"] or 0) > 0),
               "read_age_median": round(statistics.median(ages), ROUND) if ages else None,
               "read_age_max": max(ages) if ages else None, "bursts": bursts,
               "longest_burst": max(lengths) if lengths else 0,
               "burst_missed_max": max(inside) if inside else None}
    assert 0 <= summary["acts_missed"] <= summary["acts"] and reads >= 0
    assert summary["longest_burst"] == 0 or summary["longest_burst"] >= 2
    return summary


def stale(events: list[dict[str, Any]], real: tuple[str, ...]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    assert real and len(set(real)) == len(real)
    start = events[0]["clock"] if events else 0.0
    totals: Counter = Counter()
    own: dict[str, Counter] = {}
    latest: dict[str, tuple[dict[str, Any], Counter]] = {}
    runs: dict[str, list[dict[str, Any]]] = {}
    bursts: Counter = Counter()
    reads: Counter = Counter()
    acts: list[dict[str, Any]] = []
    for event in events:
        seat = event["seat"]
        if seat is None:
            continue
        mine = own.setdefault(seat, Counter())
        if event["method"] == "GET":
            if event["ok"]:
                reads[seat] += 1
                latest[seat] = (event, totals - mine)
                _close(runs.pop(seat, []), bursts, seat)
            continue
        if seat in real:
            acts.append(_act_row(event, start, latest.get(seat), totals - mine))
            runs.setdefault(seat, []).append(acts[-1])
        totals[event["kind"]] += 1
        mine[event["kind"]] += 1
    for seat in sorted(runs):
        _close(runs[seat], bursts, seat)
    seats = [_seat_row(seat, reads[seat], [row for row in acts if row["seat"] == seat], bursts[seat])
             for seat in real]
    assert sum(row["acts"] for row in seats) == len(acts)
    return acts, seats


def find_trials(root: Path) -> list[Path]:
    found: list[Path] = []
    for walked, (base, dirs, files) in enumerate(os.walk(root), 1):
        if walked > MAX_WALK_DIRS:
            raise TimelineError(f"{root}: more than {MAX_WALK_DIRS} directories")
        dirs[:] = sorted(name for name in dirs if name not in SKIPPED_DIRS)
        if "host.json" in files:
            found.append(Path(base))
            dirs[:] = []
        if len(found) > MAX_TRIALS:
            raise TimelineError(f"{root}: more than {MAX_TRIALS} trials")
    return sorted(found)


def _label(value: Any) -> str:
    return str(value) if isinstance(value, (str, int)) and not isinstance(value, bool) else "-"


def _agent(host: dict[str, Any]) -> str:
    agent = host.get("agent")
    return _label(agent.get("name")) if isinstance(agent, dict) else "-"


def _reward(host: dict[str, Any]) -> float | None:
    value = host.get("reward")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _mean(values: list[float]) -> float | None:
    return round(statistics.fmean(values), ROUND) if values else None


def group_row(key: tuple[str, str, str], items: list[tuple[float | None, list[dict[str, Any]]]]) -> dict[str, Any]:
    assert items
    seats = [seat for _, rows in items for seat in rows]
    shares = [seat["acts_missed"] / seat["acts"] for seat in seats if seat["acts"] > 0]
    maxima = [seat["read_age_max"] for seat in seats if seat["read_age_max"] is not None]
    rewards = [reward for reward, _ in items if reward is not None]
    row = {"family": key[0], "condition": key[1], "agent": key[2], "trials": len(items),
           "real_seats": len(seats), "acts": sum(seat["acts"] for seat in seats),
           "acts_missed": sum(seat["acts_missed"] for seat in seats),
           "missed_share_mean": _mean(shares),
           "read_age_max_median": round(statistics.median(maxima), ROUND) if maxima else None,
           "longest_burst_mean": _mean([float(seat["longest_burst"]) for seat in seats]),
           "reward_mean": _mean(rewards), "no_reward": len(items) - len(rewards)}
    assert 0 <= row["acts_missed"] <= row["acts"] and 0 <= row["no_reward"] <= row["trials"]
    return row


def summary(root: Path) -> dict[str, Any]:
    if not root.is_dir():
        raise TimelineError(f"{root}: not a directory")
    directories = find_trials(root)
    if not directories:
        raise TimelineError(f"{root}: no host.json under this directory")
    groups: dict[tuple[str, str, str], list[tuple[float | None, list[dict[str, Any]]]]] = {}
    skipped = []
    for directory in directories:
        try:
            trial = load_trial(directory)
        except TimelineError as error:
            skipped.append({"trial": str(directory), "reason": str(error)})
            continue
        _, seats = stale(trial.events, trial.real)
        key = (_label(trial.host.get("family")), _label(trial.host.get("condition")), _agent(trial.host))
        groups.setdefault(key, []).append((_reward(trial.host), seats))
    rows = [group_row(key, groups[key]) for key in sorted(groups)]
    assert sum(row["trials"] for row in rows) + len(skipped) == len(directories)
    return {"root": str(root), "trials": len(directories), "groups": rows, "skipped": skipped}
