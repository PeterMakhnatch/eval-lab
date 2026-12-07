from __future__ import annotations

import argparse
import json
import math
import random
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from itertools import pairwise
from pathlib import Path
from typing import Any, NamedTuple

from .rt_common import GENESIS, canon, make_row, read_chain

SCHEMA = 1
CHAIN_NAME = "events.jsonl"
DEFAULT_STALL_SECONDS = 300.0
DEFAULT_STARVE_SECONDS = 300.0
DEFAULT_MAX_CHURN = 3
MAX_CHURN_LIMIT = 1000
MAX_SECONDS = 1e9
MAX_TIMESTAMP = 1e11
MAX_RUNS = 256
MAX_SEATS = 64
MAX_UNITS = 20_000
MAX_NEEDS = 128
DST_SEEDS = 24

Event = tuple[float, str, str | None, dict[str, Any]]
UnitKey = tuple[str, str]


class Limits(NamedTuple):
    stall: float
    starve: float
    churn: int


def _number(low: float, high: float, integer: bool) -> Callable[[str], float]:
    message = f"must be a finite {'integer' if integer else 'number'} from {low} to {high}"

    def parse(raw: str) -> float:
        try:
            value = int(raw) if integer else float(raw)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(message) from exc
        if not math.isfinite(value) or not low <= value <= high:
            raise argparse.ArgumentTypeError(message)
        return value

    return parse


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.stall_detect",
        description="Flag stalled seats, wait-for cycles, and starved queues in runtime event traces.",
    )
    parser.add_argument("paths", nargs="+", type=Path, help="events.jsonl files, run dirs, or parents of run dirs")
    parser.add_argument("--stall-seconds", type=_number(0.001, MAX_SECONDS, False), default=DEFAULT_STALL_SECONDS)
    parser.add_argument("--starve-seconds", type=_number(0.001, MAX_SECONDS, False), default=DEFAULT_STARVE_SECONDS)
    parser.add_argument("--max-churn", type=_number(1, MAX_CHURN_LIMIT, True), default=DEFAULT_MAX_CHURN)
    parser.add_argument("--horizon", type=_number(-MAX_TIMESTAMP, MAX_TIMESTAMP, False), help="analysis end timestamp for live traces")
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--out", type=Path)
    return parser


def discover(paths: Sequence[Path]) -> list[Path]:
    assert 0 < len(paths) <= MAX_RUNS
    found: list[Path] = []
    for path in paths:
        if path.is_file():
            found.append(path)
        elif (path / CHAIN_NAME).is_file():
            found.append(path / CHAIN_NAME)
        elif path.is_dir():
            children = [child / CHAIN_NAME for child in sorted(path.iterdir())
                        if child.is_dir() and not child.is_symlink() and (child / CHAIN_NAME).is_file()]
            if not children:
                raise ValueError(f"no {CHAIN_NAME} traces under {path}")
            found.extend(children)
        else:
            raise ValueError(f"trace path not found: {path}")
        if len(found) > MAX_RUNS:
            raise ValueError(f"too many traces; limit is {MAX_RUNS}")
    return found


def _ts(row: Mapping[str, Any]) -> float:
    value = row["ts"]
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"seq {row['seq']}: ts must be a finite number")
    return float(value)


def _field(row: Mapping[str, Any], key: str) -> str:
    value = row["data"].get(key)
    if not isinstance(value, str) or not value:
        raise ValueError(f"seq {row['seq']}: {row['kind']} needs a nonempty string {key}")
    return value


def _actor(row: Mapping[str, Any]) -> str:
    seat = row["seat"]
    if not isinstance(seat, str) or not seat:
        raise ValueError(f"seq {row['seq']}: {row['kind']} needs a seat")
    return seat


def _round(value: float) -> float:
    return round(value, 3)


class _Replay:
    def __init__(self) -> None:
        self.seats: set[str] = set()
        self.activity: dict[str, list[float]] = {}
        self.claims: set[tuple[str, str]] = set()
        self.units: dict[UnitKey, dict[str, Any]] = {}
        self.closed_at: float | None = None
        self.last = -math.inf

    def add_seat(self, seat: str) -> None:
        if seat not in self.seats and len(self.seats) >= MAX_SEATS:
            raise ValueError(f"too many seats; limit is {MAX_SEATS}")
        self.seats.add(seat)
        self.activity.setdefault(seat, [])

    def apply(self, row: Mapping[str, Any]) -> None:
        at = _ts(row)
        self.last = max(self.last, at)
        seat = row["seat"]
        if isinstance(seat, str) and seat:
            self.add_seat(seat)
            self.activity[seat].append(at)
        handler = _HANDLERS.get(row["kind"])
        if handler is not None:
            handler(self, row, at)

    def add_unit(self, row: Mapping[str, Any], at: float, namespace: str, queue: str) -> None:
        key = (namespace, _field(row, "id"))
        needs = row["data"].get("needs", [])
        if not isinstance(needs, list) or len(needs) > MAX_NEEDS or not all(isinstance(n, str) for n in needs):
            raise ValueError(f"seq {row['seq']}: {row['kind']} needs a list of ids")
        if key in self.units or len(self.units) >= MAX_UNITS:
            raise ValueError(f"seq {row['seq']}: duplicate id or too many units: {key[1]}")
        missing = [need for need in needs if (namespace, need) not in self.units]
        if missing:
            raise ValueError(f"seq {row['seq']}: {row['kind']} names unknown needs {missing}")
        owner = row["data"].get("owner")
        self.units[key] = {
            "queue": queue, "id": key[1], "needs": [(namespace, need) for need in needs],
            "owner": owner if isinstance(owner, str) and owner else None, "added": at,
            "timeline": [(at, "free")], "holder": None, "churn": 0, "done_at": None,
        }

    def transition(self, row: Mapping[str, Any], at: float, namespace: str, state: str) -> None:
        unit = self.units.get((namespace, _field(row, "id")))
        if unit is None:
            raise ValueError(f"seq {row['seq']}: {row['kind']} names unknown id {_field(row, 'id')}")
        actor = _actor(row)
        if state == "free" and unit["timeline"][-1][1] == "held":
            unit["churn"] += 1
        unit["timeline"].append((at, state))
        unit["holder"] = actor if state == "held" else None
        if state == "done" and unit["done_at"] is None:
            unit["done_at"] = at

    def holding(self, seat: str) -> list[str]:
        claims = [f"claim:{path}" for holder, path in self.claims if holder == seat]
        held = [f"{unit['queue']}:{unit['id']}" for unit in self.units.values() if unit["holder"] == seat]
        return sorted(claims + held)

    def owes(self, seat: str) -> list[str]:
        return sorted(
            f"{unit['queue']}:{unit['id']}"
            for unit in self.units.values()
            if unit["owner"] == seat and unit["done_at"] is None and unit["holder"] is None
        )


def _on_started(replay: _Replay, row: Mapping[str, Any], at: float) -> None:
    del at
    seats = row["data"].get("seats")
    if isinstance(seats, list):
        for seat in seats[: MAX_SEATS + 1]:
            if isinstance(seat, str) and seat:
                replay.add_seat(seat)


Handler = Callable[[_Replay, Mapping[str, Any], float], None]
_HANDLERS: dict[str, Handler] = {
    "world_started": _on_started,
    "world_closed": lambda replay, row, at: setattr(replay, "closed_at", at),
    "claim": lambda replay, row, at: replay.claims.add((_actor(row), _field(row, "path"))),
    "release": lambda replay, row, at: replay.claims.discard((_actor(row), _field(row, "path"))),
    "task_add": lambda replay, row, at: replay.add_unit(row, at, "task", "tasks"),
    "task_claim": lambda replay, row, at: replay.transition(row, at, "task", "held"),
    "task_done": lambda replay, row, at: replay.transition(row, at, "task", "done"),
    "q_enqueue": lambda replay, row, at: replay.add_unit(row, at, "item", "queue:" + _field(row, "kind")),
    "q_lease": lambda replay, row, at: replay.transition(row, at, "item", "held"),
    "q_expire": lambda replay, row, at: replay.transition(row, at, "item", "free"),
    "q_release": lambda replay, row, at: replay.transition(row, at, "item", "free"),
    "q_complete": lambda replay, row, at: replay.transition(row, at, "item", "done"),
}


def _stalled(replay: _Replay, start: float, horizon: float, limit: float) -> tuple[list[dict[str, Any]], dict[str, float]]:
    rows: list[dict[str, Any]] = []
    idle: dict[str, float] = {}
    for seat in sorted(replay.seats):
        points = [start, *sorted(replay.activity[seat])]
        gap, gap_from = 0.0, start
        for left, right in pairwise(points):
            if right - left > gap:
                gap, gap_from = right - left, left
        idle[seat] = horizon - points[-1]
        holding, owes = replay.holding(seat), replay.owes(seat)
        trailing = idle[seat] > limit and (bool(holding or owes) or replay.closed_at is None)
        if gap <= limit and not trailing:
            continue
        if trailing and idle[seat] >= gap:
            gap, gap_from = idle[seat], points[-1]
        rows.append({"seat": seat, "max_gap": _round(gap), "gap_from": _round(gap_from - start), "idle": _round(idle[seat]),
                     "trailing": trailing, "events": len(points) - 1, "holding": holding, "owes": owes})
    return rows, idle


def _holder(unit: Mapping[str, Any]) -> str | None:
    return unit["holder"] or unit["owner"]


def _edges(replay: _Replay) -> list[dict[str, Any]]:
    edges: list[dict[str, Any]] = []
    for key in sorted(replay.units):
        unit = replay.units[key]
        waiter = _holder(unit)
        if waiter is None or unit["done_at"] is not None:
            continue
        for need in unit["needs"]:
            other = replay.units[need]
            blocker = _holder(other)
            if other["done_at"] is None and blocker is not None and blocker != waiter:
                edges.append({"from": waiter, "to": blocker, "queue": unit["queue"], "unit": unit["id"], "need": other["id"]})
    return edges


def _cycles(edges: Sequence[Mapping[str, Any]], idle: Mapping[str, float], limit: float) -> list[dict[str, Any]]:
    nodes = sorted({edge["from"] for edge in edges} | {edge["to"] for edge in edges})
    assert len(nodes) <= MAX_SEATS
    index = {node: position for position, node in enumerate(nodes)}
    reach = [[False] * len(nodes) for _ in nodes]
    for edge in edges:
        reach[index[edge["from"]]][index[edge["to"]]] = True
    for middle in range(len(nodes)):
        for source in range(len(nodes)):
            if reach[source][middle]:
                reach[source] = [a or b for a, b in zip(reach[source], reach[middle], strict=True)]
    seen: set[str] = set()
    cycles: list[dict[str, Any]] = []
    for position, node in enumerate(nodes):
        if node in seen or not reach[position][position]:
            continue
        members = [other for slot, other in enumerate(nodes) if reach[position][slot] and reach[slot][position]]
        assert len(members) >= 2 and node in members
        seen.update(members)
        inner = [dict(edge) for edge in edges if edge["from"] in members and edge["to"] in members]
        cycles.append({"seats": members, "edges": inner, "deadlocked": all(idle.get(m, 0.0) > limit for m in members)})
    return cycles


def _wait(unit: Mapping[str, Any], units: Mapping[UnitKey, Mapping[str, Any]], horizon: float) -> float | None:
    ready = unit["added"]
    for need in unit["needs"]:
        done_at = units[need]["done_at"]
        if done_at is None:
            return None
        ready = max(ready, done_at)
    timeline = unit["timeline"]
    worst = 0.0
    for position, (at, state) in enumerate(timeline):
        if state != "free":
            continue
        end = timeline[position + 1][0] if position + 1 < len(timeline) else horizon
        worst = max(worst, end - max(at, ready))
    return worst


def _starved(replay: _Replay, horizon: float, limits: Limits) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    starved: list[dict[str, Any]] = []
    queues: dict[str, dict[str, Any]] = {}
    for key in sorted(replay.units):
        unit = replay.units[key]
        wait = _wait(unit, replay.units, horizon)
        done = unit["done_at"] is not None
        stats = queues.setdefault(unit["queue"], {"units": 0, "done": 0, "blocked": 0, "starved": 0, "max_wait": 0.0})
        stats["units"] += 1
        stats["done"] += int(done)
        stats["blocked"] += int(wait is None and not done)
        reasons = []
        if wait is not None:
            stats["max_wait"] = max(stats["max_wait"], _round(wait))
            if wait > limits.starve:
                reasons.append("wait")
        if not done and unit["churn"] >= limits.churn:
            reasons.append("churn")
        if reasons:
            stats["starved"] += 1
            starved.append({"queue": unit["queue"], "id": unit["id"], "state": unit["timeline"][-1][1],
                            "wait": None if wait is None else _round(wait), "churn": unit["churn"], "reasons": reasons})
    return starved, {name: queues[name] for name in sorted(queues)}


def analyze_trace(path: Path, limits: Limits, horizon: float | None = None) -> dict[str, Any]:
    assert limits.stall > 0 and limits.starve > 0 and limits.churn >= 1
    rows, chain = read_chain(path)
    if chain == "missing":
        raise ValueError(f"trace is not a readable regular file: {path}")
    label = path.parent.name if path.name == CHAIN_NAME else path.name
    replay = _Replay()
    for row in rows:
        replay.apply(row)
    start = _ts(rows[0]) if rows else 0.0
    last = max(replay.last, start)
    if horizon is not None and horizon < last:
        raise ValueError(f"{label}: --horizon {horizon} precedes last event at {last}")
    end = last if horizon is None else horizon
    stalled, idle = _stalled(replay, start, end, limits.stall)
    cycles = _cycles(_edges(replay), idle, limits.stall)
    starved, queues = _starved(replay, end, limits)
    findings = len(stalled) + len(cycles) + len(starved) + int(chain != "")
    return {
        "run": label, "chain": chain or "ok", "rows": len(rows), "closed": replay.closed_at is not None,
        "seats": len(replay.seats), "span": _round(end - start), "stalled_seats": stalled,
        "wait_cycles": cycles, "starved": starved, "starved_queues": sorted({row["queue"] for row in starved}),
        "queues": queues, "findings": findings,
    }


def build_report(paths: Sequence[Path], limits: Limits, horizon: float | None = None) -> dict[str, Any]:
    assert 0 < len(paths) <= MAX_RUNS
    runs = [analyze_trace(path, limits, horizon) for path in paths]
    total = sum(run["findings"] for run in runs)
    thresholds = {"stall_seconds": limits.stall, "starve_seconds": limits.starve, "max_churn": limits.churn}
    return {"schema": SCHEMA, "thresholds": thresholds, "runs": runs, "finding_count": total, "ok": total == 0}


def format_text(report: Mapping[str, Any]) -> str:
    ok = "true" if report["ok"] else "false"
    lines = [f"schema={report['schema']} runs={len(report['runs'])} finding_count={report['finding_count']} ok={ok}"]
    for run in report["runs"]:
        lines.append(f"run={run['run']} chain={run['chain']} rows={run['rows']} seats={run['seats']} span={run['span']} "
                     f"stalled={len(run['stalled_seats'])} cycles={len(run['wait_cycles'])} starved={len(run['starved'])}")
        for row in run["stalled_seats"]:
            held = ",".join(row["holding"] + row["owes"]) or "none"
            lines.append(f"  stalled seat={row['seat']} max_gap={row['max_gap']} idle={row['idle']} holding={held}")
        for cycle in run["wait_cycles"]:
            deadlocked = "true" if cycle["deadlocked"] else "false"
            lines.append(f"  cycle seats={','.join(cycle['seats'])} deadlocked={deadlocked}")
        for row in run["starved"]:
            lines.append(f"  starved queue={row['queue']} id={row['id']} wait={row['wait']} "
                         f"churn={row['churn']} reasons={','.join(row['reasons'])}")
    return "\n".join(lines)


def _emit(args: argparse.Namespace, report: Mapping[str, Any]) -> int:
    rendered = canon(report) if args.json else format_text(report)
    if args.out is None:
        print(rendered)
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    return int(args.strict and not report["ok"])


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    limits = Limits(args.stall_seconds, args.starve_seconds, args.max_churn)
    try:
        return _emit(args, build_report(discover(args.paths), limits, args.horizon))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _write_trace(directory: Path, events: Sequence[Event]) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    prev = GENESIS
    for seq, (at, kind, seat, data) in enumerate(events, start=1):
        row = make_row(prev, seq, at, kind, seat, data)
        lines.append(canon(row) + "\n")
        prev = row["entry_hash"]
    path = directory / CHAIN_NAME
    path.write_text("".join(lines), encoding="utf-8")
    return path


def _healthy_events() -> list[Event]:
    lease = {"id": "i1", "lease_id": "lease-000001", "fence": 1, "expires": 100.0}
    return [
        (0.0, "world_started", None, {"seats": ["a", "b"]}), (1.0, "task_add", None, {"id": "t1", "needs": [], "owner": "a"}),
        (2.0, "task_add", None, {"id": "t2", "needs": ["t1"], "owner": "b"}), (5.0, "claim", "a", {"path": "src/"}),
        (10.0, "task_claim", "a", {"id": "t1"}), (20.0, "task_done", "a", {"id": "t1", "from": None, "result": {}}),
        (25.0, "task_claim", "b", {"id": "t2"}),
        (30.0, "q_enqueue", "a", {"id": "i1", "kind": "batch", "needs": [], "payload_sha256": "0" * 64}),
        (40.0, "q_lease", "b", lease), (50.0, "q_complete", "b", {**lease, "result": {}, "result_sha256": "0" * 64}),
        (60.0, "task_done", "b", {"id": "t2", "from": None, "result": {}}), (70.0, "release", "a", {"path": "src/"}),
        (80.0, "world_closed", None, {}),
    ]


def _faulty_events() -> list[Event]:
    events: list[Event] = [
        (0.0, "world_started", None, {"seats": ["a", "b", "c"]}),
        (1.0, "task_add", None, {"id": "a1", "needs": [], "owner": "a"}), (1.0, "task_add", None, {"id": "b1", "needs": [], "owner": "b"}),
        (2.0, "task_add", None, {"id": "a2", "needs": ["b1"], "owner": "a"}), (2.0, "task_add", None, {"id": "b2", "needs": ["a1"], "owner": "b"}),
        (3.0, "task_add", None, {"id": "c1", "needs": [], "owner": "c"}), (5.0, "claim", "a", {"path": "src/"}),
        (6.0, "task_claim", "a", {"id": "a1"}), (7.0, "task_claim", "b", {"id": "b1"}),
        (10.0, "q_enqueue", "c", {"id": "q1", "kind": "batch", "needs": []}), (10.0, "q_enqueue", "c", {"id": "q2", "kind": "batch", "needs": []}),
    ]
    for fence, (leased, expired) in enumerate(((20.0, 30.0), (31.0, 40.0), (41.0, 50.0)), start=1):
        events.append((leased, "q_lease", "c", {"id": "q2", "lease_id": f"lease-{fence:06d}", "fence": fence}))
        events.append((expired, "q_expire", "c", {"id": "q2", "lease_id": f"lease-{fence:06d}", "fence": fence}))
    for at in (100.0, 150.0, 190.0):
        events.append((at, "send", "c", {"id": f"m{int(at)}", "to": "a", "kind": "note", "text": "ping"}))
    events.append((200.0, "world_closed", None, {}))
    return events


def _dst_fixed(healthy: Path, faulty: Path) -> None:
    limits = Limits(60.0, 60.0, 3)
    clean = build_report((healthy,), limits)
    assert clean["ok"] and clean["finding_count"] == 0 and clean["runs"][0]["closed"]
    assert clean["runs"][0]["queues"]["tasks"] == {"units": 2, "done": 2, "blocked": 0, "starved": 0, "max_wait": 9.0}
    assert build_report((healthy,), Limits(30.0, 60.0, 3))["runs"][0]["stalled_seats"][0]["max_gap"] == 40.0
    run = analyze_trace(faulty, limits)
    assert canon(run) == canon(analyze_trace(faulty, limits))
    assert [row["seat"] for row in run["stalled_seats"]] == ["a", "b"]
    first = run["stalled_seats"][0]
    assert first["holding"] == ["claim:src/", "tasks:a1"] and first["owes"] == ["tasks:a2"]
    assert first["max_gap"] == 194.0 and first["trailing"] and first["gap_from"] == 6.0
    assert len(run["wait_cycles"]) == 1 and run["wait_cycles"][0]["seats"] == ["a", "b"]
    assert run["wait_cycles"][0]["deadlocked"]
    assert {(edge["unit"], edge["need"]) for edge in run["wait_cycles"][0]["edges"]} == {("a2", "b1"), ("b2", "a1")}
    assert [(row["queue"], row["id"], row["reasons"]) for row in run["starved"]] == [
        ("queue:batch", "q1", ["wait"]), ("queue:batch", "q2", ["wait", "churn"]), ("tasks", "c1", ["wait"])]
    assert run["starved"][1]["wait"] == 150.0 and run["starved"][1]["churn"] == 3
    assert run["queues"]["tasks"]["blocked"] == 2 and run["queues"]["tasks"]["max_wait"] == 197.0
    assert run["starved_queues"] == ["queue:batch", "tasks"] and run["findings"] == 6
    relaxed = analyze_trace(faulty, Limits(250.0, 250.0, 4))
    assert relaxed["findings"] == 1 and not relaxed["wait_cycles"][0]["deadlocked"]
    live = analyze_trace(faulty, limits, 260.0)
    assert live["span"] == 260.0 and live["starved"][2]["wait"] == 257.0


def _random_op(rng: random.Random, seat: str, seats: list[str], tasks: list[str], items: list[str]) -> tuple[str, str | None, dict[str, Any]]:
    roll = rng.randrange(7)
    if roll == 0 or (roll in (1, 2) and not tasks):
        needs = rng.sample(tasks, min(len(tasks), rng.randint(0, 2)))
        tasks.append(f"t{len(tasks)}")
        return "task_add", None, {"id": tasks[-1], "needs": needs, "owner": rng.choice([*seats, None])}
    if roll in (1, 2):
        return rng.choice(("task_claim", "task_done")), seat, {"id": rng.choice(tasks)}
    if roll == 3 or (roll == 4 and not items):
        needs = rng.sample(items, min(len(items), rng.randint(0, 2)))
        items.append(f"i{len(items)}")
        return "q_enqueue", seat, {"id": items[-1], "kind": rng.choice(("batch", "rollup")), "needs": needs}
    if roll == 4:
        return rng.choice(("q_lease", "q_lease", "q_expire", "q_release", "q_complete")), seat, {"id": rng.choice(items)}
    if roll == 5:
        return rng.choice(("claim", "release")), seat, {"path": rng.choice(("src/", "tests/"))}
    return "send", seat, {"id": "m", "to": rng.choice(seats), "kind": "note", "text": "x"}


def _random_events(rng: random.Random) -> list[Event]:
    seats = [f"s{index}" for index in range(rng.randint(1, 4))]
    events: list[Event] = [(0.0, "world_started", None, {"seats": seats})]
    tasks: list[str] = []
    items: list[str] = []
    clock = 0.0
    for _ in range(rng.randint(4, 48)):
        clock += rng.choice((0.5, 4.0, 45.0, 150.0))
        events.append((clock, *_random_op(rng, rng.choice(seats), seats, tasks, items)))
    if rng.random() < 0.5:
        events.append((clock + 1.0, "world_closed", None, {}))
    return events


def _check_run(run: Mapping[str, Any], limits: Limits) -> None:
    assert run["findings"] == len(run["stalled_seats"]) + len(run["wait_cycles"]) + len(run["starved"]) + int(run["chain"] != "ok")
    for row in run["stalled_seats"]:
        assert row["max_gap"] > limits.stall and row["idle"] <= run["span"]
    for cycle in run["wait_cycles"]:
        assert len(cycle["seats"]) >= 2 and cycle["seats"] == sorted(cycle["seats"])
        assert all(edge["from"] in cycle["seats"] and edge["to"] in cycle["seats"] for edge in cycle["edges"])
    for row in run["starved"]:
        assert row["reasons"] and ("wait" not in row["reasons"] or row["wait"] > limits.starve)
        assert "churn" not in row["reasons"] or (row["churn"] >= limits.churn and row["state"] != "done")
    assert sum(stats["starved"] for stats in run["queues"].values()) == len(run["starved"])
    assert all(stats["done"] + stats["blocked"] <= stats["units"] for stats in run["queues"].values())


def _dst_tamper(path: Path, rng: random.Random, limits: Limits) -> None:
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    position = rng.randrange(len(lines))
    row = json.loads(lines[position])
    row["data"]["fault"] = rng.randrange(1000)
    tampered = path.with_name("tampered.jsonl")
    tampered.write_text("".join([*lines[:position], canon(row) + "\n", *lines[position + 1:]]), encoding="utf-8")
    run = analyze_trace(tampered, limits)
    assert run["chain"] == f"line {position + 1}" and run["rows"] == position and run["findings"] >= 1
    _check_run(run, limits)
    truncated = path.with_name("truncated.jsonl")
    truncated.write_text("".join(lines)[:-1], encoding="utf-8")
    run = analyze_trace(truncated, limits)
    assert run["chain"] == f"line {len(lines)}" and run["rows"] == len(lines) - 1


def _dst_random(root: Path) -> None:
    tight, loose = Limits(30.0, 30.0, 2), Limits(120.0, 120.0, 4)
    for seed in range(DST_SEEDS):
        rng = random.Random(seed)
        path = _write_trace(root / f"seed-{seed:03d}", _random_events(rng))
        low, high = analyze_trace(path, tight), analyze_trace(path, loose)
        assert canon(low) == canon(analyze_trace(path, tight))
        _check_run(low, tight)
        _check_run(high, loose)
        assert {row["seat"] for row in high["stalled_seats"]} <= {row["seat"] for row in low["stalled_seats"]}
        assert {(r["queue"], r["id"]) for r in high["starved"]} <= {(r["queue"], r["id"]) for r in low["starved"]}
        assert [cycle["seats"] for cycle in high["wait_cycles"]] == [cycle["seats"] for cycle in low["wait_cycles"]]
        _dst_tamper(path, rng, tight)


def _dst_cli_errors(root: Path, healthy: Path, faulty: Path, ghost: Path) -> None:
    (root / "empty-parent").mkdir(exist_ok=True)
    for argv in ((), (str(healthy), "--stall-seconds", "0"), (str(healthy), "--starve-seconds", "nan"),
                 (str(healthy), "--max-churn", "0"), (str(healthy), "--horizon", "inf"), (str(root / "absent"),),
                 (str(root / "empty-parent"),), (str(faulty), "--horizon", "1"), (str(ghost),)):
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and "--stall-seconds" in output and "--max-churn" in output and errors == ""


def _dst_cli(root: Path, healthy: Path, faulty: Path) -> None:
    limits = ("--stall-seconds", "60", "--starve-seconds", "60")
    strict = (str(faulty), *limits, "--json", "--strict")
    code, output, errors = _capture(lambda: main(strict))
    report = json.loads(output)
    assert code == 1 and errors == "" and output == canon(report) + "\n" and report["finding_count"] == 6
    code, output, errors = _capture(lambda: main(strict[:-1]))
    assert code == 0 and json.loads(output) == report
    code, output, errors = _capture(lambda: main((str(healthy), *limits, "--strict")))
    assert code == 0 and errors == "" and "ok=true" in output
    code, output, errors = _capture(lambda: main((str(faulty), *limits)))
    assert code == 0 and "stalled seat=a" in output and "cycle seats=a,b deadlocked=true" in output
    assert "starved queue=queue:batch id=q2 wait=150.0 churn=3 reasons=wait,churn" in output
    target = root / "nested" / "stall.json"
    code, output, errors = _capture(lambda: main((*strict, "--out", str(target))))
    assert code == 1 and output == "" and errors == ""
    assert target.read_text(encoding="utf-8") == canon(report) + "\n"
    code, output, errors = _capture(lambda: main((str(faulty.parent.parent), *limits, "--json")))
    assert code == 0 and [run["run"] for run in json.loads(output)["runs"]] == ["faulty", "healthy"]


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    healthy = _write_trace(root / "fixtures" / "healthy", _healthy_events())
    faulty = _write_trace(root / "fixtures" / "faulty", _faulty_events())
    ghost = _write_trace(root / "broken" / "ghost", [*_healthy_events()[:-1], (90.0, "task_claim", "a", {"id": "ghost"})])
    _dst_fixed(healthy, faulty)
    _dst_random(root / "random")
    _dst_cli_errors(root, healthy, faulty, ghost)
    _dst_cli(root, healthy, faulty)
    args = build_parser().parse_args((str(healthy),))
    assert args.stall_seconds == DEFAULT_STALL_SECONDS and args.starve_seconds == DEFAULT_STARVE_SECONDS
    assert args.max_churn == DEFAULT_MAX_CHURN and args.horizon is None and args.out is None
    assert not args.strict and not args.json


if __name__ == "__main__":
    raise SystemExit(main())
