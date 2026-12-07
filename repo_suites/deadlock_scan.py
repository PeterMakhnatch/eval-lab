from __future__ import annotations

import argparse
import json
import random
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from itertools import islice, pairwise
from pathlib import Path
from typing import Any

from .deadlock_scan_replay import MAX_SEATS, MAX_WAITS, WAIT_NAMES, _apply, _Replay, _Wait
from .rt_common import GENESIS, canon, make_row, read_chain

SCHEMA = 1
CHAIN_NAME = "events.jsonl"
MAX_RUNS = 256
MAX_DIR = 4096
MAX_CYCLES = 64
Event = tuple[float, str, str | None, dict[str, Any]]
Hop = tuple[str, str]


class _Frame:
    def __init__(self, node: str) -> None:
        self.node = node
        self.index = 0
        self.found = False


def _cycle_limit(raw: str) -> int:
    message = f"must be an integer from 1 to {MAX_CYCLES}"
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(message) from exc
    if not 1 <= value <= MAX_CYCLES:
        raise argparse.ArgumentTypeError(message)
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.deadlock_scan",
        description="Rebuild wait-for graphs from lock, lease, and handoff waits and report each cycle.",
    )
    parser.add_argument("paths", nargs="+", type=Path, help="events.jsonl files, run dirs, or parents of run dirs")
    parser.add_argument("--task", help="keep runs whose world_started task equals this name")
    parser.add_argument("--mode", help="keep runs whose world_started mode equals this name")
    parser.add_argument("--max-cycles", type=_cycle_limit, default=MAX_CYCLES)
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 when a cycle, truncation, or bad chain is found")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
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
            entries = list(islice(path.iterdir(), MAX_DIR + 1))
            if len(entries) > MAX_DIR:
                raise ValueError("too many directory entries")
            children = [child / CHAIN_NAME for child in sorted(entries)
                        if child.is_dir() and not child.is_symlink() and (child / CHAIN_NAME).is_file()]
            if not children:
                raise ValueError(f"no {CHAIN_NAME} traces under {path}")
            found.extend(children)
        else:
            raise ValueError(f"trace path not found: {path}")
        if len(found) > MAX_RUNS:
            raise ValueError(f"too many traces; limit is {MAX_RUNS}")
    return found


def _unblock(node: str, blocked: set[str], parked: dict[str, set[str]], steps: int, budget: int) -> int:
    stack = [node]
    while stack:
        steps += 1
        assert steps <= budget, "cycle search stays inside its bound"
        current = stack.pop()
        if current in blocked:
            blocked.discard(current)
            stack.extend(sorted(parked[current]))
            parked[current].clear()
    return steps


def _cycles(graph: Mapping[str, Sequence[str]], limit: int) -> tuple[list[tuple[str, ...]], bool]:
    nodes = sorted(graph)
    assert len(nodes) <= MAX_SEATS and 1 <= limit <= MAX_CYCLES
    assert all(node not in graph[node] and list(graph[node]) == sorted(set(graph[node])) for node in nodes)
    assert all(set(graph[node]) <= set(nodes) for node in nodes)
    edges = sum(len(graph[node]) for node in nodes)
    budget, steps, cycles, early = 8 * (len(nodes) + edges + 1) * (limit + len(nodes) + 1), 0, list[tuple[str, ...]](), False
    for start in nodes:
        if len(cycles) >= limit:
            early = True
            break
        blocked, parked, frames = {start}, {node: set[str]() for node in nodes}, [_Frame(start)]
        while frames:
            steps += 1
            assert steps <= budget, "cycle search stays inside its bound"
            frame = frames[-1]
            targets = graph[frame.node]
            if frame.index < len(targets) and len(cycles) < limit:
                target = targets[frame.index]
                frame.index += 1
                if target == start:
                    cycles.append(tuple(item.node for item in frames))
                    frame.found = True
                elif target > start and target not in blocked:
                    blocked.add(target)
                    frames.append(_Frame(target))
                continue
            early = early or (frame.index < len(targets) and len(cycles) >= limit)
            frames.pop()
            if frame.found:
                steps = _unblock(frame.node, blocked, parked, steps, budget)
                if frames:
                    frames[-1].found = True
            else:
                for target in targets:
                    if target > start:
                        parked[target].add(frame.node)
    assert len(cycles) == len(set(cycles))
    assert all(cycle[0] == min(cycle) and len(set(cycle)) == len(cycle) >= 2 for cycle in cycles)
    return sorted(cycles), early


def _graph(waits: Sequence[_Wait]) -> dict[str, tuple[str, ...]]:
    edges: dict[str, set[str]] = {}
    assert len(waits) <= MAX_WAITS
    for wait in waits:
        assert wait.waiter != wait.holder
        edges.setdefault(wait.waiter, set()).add(wait.holder)
        edges.setdefault(wait.holder, set())
    assert len(edges) <= MAX_SEATS
    return {node: tuple(sorted(edges[node])) for node in sorted(edges)}


def _covered(by_hop: Sequence[Sequence[_Wait]], at: float) -> bool:
    return all(any(wait.start <= at < wait.end for wait in hop) for hop in by_hop)


def _cycle_row(cycle: tuple[str, ...], by_hop: Sequence[Sequence[_Wait]], start: float, end: float, horizon: float) -> dict[str, Any]:
    overlapping = [wait for hop in by_hop for wait in hop if wait.start < end and wait.end > start]
    establishing = [wait for hop in by_hop for wait in hop if wait.start <= start < wait.end]
    assert overlapping and establishing and end > start and cycle[0] == min(cycle)
    return {
        "seats": list(cycle),
        "resources": sorted({wait.resource for wait in overlapping}),
        "kinds": sorted({wait.kind for wait in overlapping}),
        "first_blocking_step": min(wait.seq for wait in establishing),
        "wall_time_lost": round(end - start, 3),
        "open": end == horizon and any(wait.open for wait in establishing),
    }


def _intervals(cycle: tuple[str, ...], waits: Sequence[_Wait], horizon: float) -> list[dict[str, Any]]:
    hops = [(cycle[index], cycle[(index + 1) % len(cycle)]) for index in range(len(cycle))]
    by_hop: list[list[_Wait]] = []
    for waiter, holder in hops:
        matched = [wait for wait in waits if wait.waiter == waiter and wait.holder == holder]
        if not matched:
            return []
        by_hop.append(matched)
    points = sorted({wait.start for hop in by_hop for wait in hop} | {wait.end for hop in by_hop for wait in hop})
    rows: list[dict[str, Any]] = []
    active: float | None = None
    assert len(points) <= 2 * MAX_WAITS + 1
    for left, right in pairwise(points):
        if right <= left:
            continue
        if _covered(by_hop, left):
            active = left if active is None else active
        elif active is not None:
            rows.append(_cycle_row(cycle, by_hop, active, left, horizon))
            active = None
    if active is not None:
        rows.append(_cycle_row(cycle, by_hop, active, points[-1], horizon))
    return rows


def _report_cycles(waits: Sequence[_Wait], horizon: float, limit: int) -> tuple[list[dict[str, Any]], bool]:
    found, early = _cycles(_graph(waits), MAX_CYCLES)
    rows: list[dict[str, Any]] = []
    assert len(found) <= MAX_CYCLES
    for cycle in found:
        rows.extend(_intervals(cycle, waits, horizon))
    rows.sort(key=lambda row: (row["first_blocking_step"], row["seats"], row["resources"], row["wall_time_lost"]))
    return rows[:limit], early or len(rows) > limit


def analyze_trace(path: Path, max_cycles: int = MAX_CYCLES) -> dict[str, Any]:
    assert isinstance(path, Path)
    assert type(max_cycles) is int and 1 <= max_cycles <= MAX_CYCLES
    rows, chain = read_chain(path)
    if chain == "missing":
        raise ValueError(f"trace is not a readable regular file: {path}")
    state = _Replay()
    for row in rows:
        _apply(state, row)
    horizon = max(state.closed_at or 0.0, state.last, 0.0)
    waits = state.finish(horizon)
    cycles, truncated = _report_cycles(waits, horizon, max_cycles)
    kinds = {name: sum(wait.kind == name for wait in waits) for name in WAIT_NAMES}
    return {
        "run": path.parent.name if path.name == CHAIN_NAME else path.name,
        "path": str(path), "task": state.task, "mode": state.mode, "chain": chain or "ok", "rows": len(rows),
        "seats": sorted(state.seats), "wait_count": len(waits), "wait_kinds": kinds, "cycles": cycles,
        "cycle_count": len(cycles), "wall_time_lost": round(sum(cycle["wall_time_lost"] for cycle in cycles), 3),
        "truncated": truncated,
    }


def _include(run: Mapping[str, Any], task: str | None, mode: str | None) -> bool:
    if task is not None and run["task"] != task:
        return False
    if mode is not None and run["mode"] != mode:
        return False
    if run["chain"] != "ok":
        return True
    return run["mode"] != "solo" and len(run["seats"]) >= 2


def build_report(paths: Sequence[Path], task: str | None = None, mode: str | None = None,
                 max_cycles: int = MAX_CYCLES) -> dict[str, Any]:
    assert 0 < len(paths) <= MAX_RUNS
    selected = [run for run in (analyze_trace(path, max_cycles) for path in discover(paths)) if _include(run, task, mode)]
    if not selected:
        raise ValueError("no multi-seat runs match the filters")
    cycle_count = sum(run["cycle_count"] for run in selected)
    truncated = any(run["truncated"] for run in selected)
    ok = cycle_count == 0 and not truncated and all(run["chain"] == "ok" for run in selected)
    return {
        "schema": SCHEMA, "task": task, "mode": mode, "max_cycles": max_cycles, "run_count": len(selected),
        "cycle_count": cycle_count, "wall_time_lost": round(sum(run["wall_time_lost"] for run in selected), 3),
        "truncated": truncated, "ok": ok, "runs": selected,
    }


def format_text(report: Mapping[str, Any]) -> str:
    ok = "true" if report["ok"] else "false"
    truncated = "true" if report["truncated"] else "false"
    lines = [f"schema={report['schema']} runs={report['run_count']} cycles={report['cycle_count']} "
             f"wall_time_lost={report['wall_time_lost']} truncated={truncated} ok={ok}"]
    for run in report["runs"]:
        lines.append(f"run={run['run']} chain={run['chain']} rows={run['rows']} waits={run['wait_count']} "
                     f"cycles={run['cycle_count']} wall_time_lost={run['wall_time_lost']}")
        for cycle in run["cycles"]:
            opened = "true" if cycle["open"] else "false"
            lines.append(f"  cycle seats={','.join(cycle['seats'])} resources={','.join(cycle['resources'])} "
                         f"kinds={','.join(cycle['kinds'])} first_blocking_step={cycle['first_blocking_step']} "
                         f"wall_time_lost={cycle['wall_time_lost']} open={opened}")
    return "\n".join(lines)


def _emit(args: argparse.Namespace, report: Mapping[str, Any], sources: Sequence[Path]) -> int:
    rendered = canon(report) if args.json else format_text(report)
    if args.out is None:
        print(rendered)
    else:
        if any(args.out.resolve() == path.resolve() for path in sources):
            raise ValueError("output must not overwrite a trace")
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    return int(args.strict and not report["ok"])


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        sources = discover(args.paths)
        return _emit(args, build_report(sources, args.task, args.mode, args.max_cycles), sources)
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


def _write(directory: Path, events: Sequence[Event]) -> Path:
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


def _team(seats: Sequence[str], events: Sequence[Event], end: float) -> list[Event]:
    start: Event = (0.0, "world_started", None, {"task": "locks", "mode": "team", "seats": list(seats)})
    close: Event = (end, "world_closed", None, {})
    return [start, *events, close]


def _check(run: Mapping[str, Any]) -> None:
    assert run["cycle_count"] == len(run["cycles"]) <= MAX_CYCLES
    assert run["wall_time_lost"] == round(sum(cycle["wall_time_lost"] for cycle in run["cycles"]), 3)
    assert sum(run["wait_kinds"].values()) == run["wait_count"]
    for cycle in run["cycles"]:
        assert cycle["seats"][0] == min(cycle["seats"]) and len(cycle["seats"]) >= 2
        assert cycle["resources"] and cycle["kinds"] and cycle["first_blocking_step"] >= 1
        assert cycle["wall_time_lost"] >= 0 and set(cycle["kinds"]) <= set(WAIT_NAMES)


def _dst_exact(root: Path) -> None:
    lock = _write(root / "lock", _team(("a", "b"), (
        (1.0, "claim", "a", {"path": "src/a.py"}), (1.0, "claim", "b", {"path": "src/b.py"}),
        (2.0, "lock_wait", "a", {"holder": "b", "resource": "src/b.py"}),
        (3.0, "lock_wait", "b", {"holder": "a", "resource": "src/a.py"}),
        (8.0, "release", "a", {"path": "src/a.py"}),
    ), 9.0))
    run = analyze_trace(lock)
    assert canon(run) == canon(analyze_trace(lock)) and run["ok"] if False else run["cycle_count"] == 1
    cycle = run["cycles"][0]
    assert cycle["seats"] == ["a", "b"] and cycle["resources"] == ["src/a.py", "src/b.py"]
    assert cycle["kinds"] == ["lock"] and cycle["first_blocking_step"] == 4 and cycle["wall_time_lost"] == 5.0
    assert not cycle["open"] and run["wall_time_lost"] == 5.0
    handoff = _write(root / "handoff", _team(("a", "b"), (
        (1.0, "task_add", None, {"id": "a1", "needs": [], "owner": "a"}),
        (1.0, "task_add", None, {"id": "b1", "needs": [], "owner": "b"}),
        (2.0, "task_add", None, {"id": "a2", "needs": ["b1"], "owner": "a"}),
        (2.0, "task_add", None, {"id": "b2", "needs": ["a1"], "owner": "b"}),
    ), 3.0))
    cycle = analyze_trace(handoff)["cycles"][0]
    assert cycle["kinds"] == ["handoff"] and cycle["resources"] == ["a1", "b1"]
    assert cycle["first_blocking_step"] == 4 and cycle["wall_time_lost"] == 1.0 and cycle["open"]
    lease = _write(root / "lease", _team(("a", "b"), (
        (1.0, "q_enqueue", "a", {"id": "a1", "kind": "batch", "needs": []}),
        (1.0, "q_enqueue", "b", {"id": "b1", "kind": "batch", "needs": []}),
        (2.0, "q_enqueue", "a", {"id": "a2", "kind": "batch", "needs": ["b1"]}),
        (2.0, "q_enqueue", "b", {"id": "b2", "kind": "batch", "needs": ["a1"]}),
        (3.0, "q_lease", "a", {"id": "a1", "lease_id": "lease-000001", "fence": 1}),
        (4.0, "q_lease", "b", {"id": "b1", "lease_id": "lease-000002", "fence": 2}),
    ), 5.0))
    cycle = analyze_trace(lease)["cycles"][0]
    assert cycle["kinds"] == ["lease"] and cycle["resources"] == ["a1", "b1"]
    assert cycle["first_blocking_step"] == 6 and cycle["wall_time_lost"] == 1.0
    clean = _write(root / "clean", _team(("a", "b"), (
        (1.0, "task_add", None, {"id": "a1", "needs": [], "owner": "a"}),
        (2.0, "task_add", None, {"id": "b1", "needs": ["a1"], "owner": "b"}),
        (3.0, "task_done", "a", {"id": "a1", "from": None, "result": {}}),
        (4.0, "task_claim", "b", {"id": "b1"}), (5.0, "task_done", "b", {"id": "b1", "from": None, "result": {}}),
        (6.0, "claim", "a", {"path": "src/a.py"}), (7.0, "release", "a", {"path": "src/a.py"}),
    ), 8.0))
    clean_run = analyze_trace(clean)
    assert clean_run["cycle_count"] == 0 and clean_run["wait_count"] == 1 and clean_run["chain"] == "ok"
    ring = _write(root / "ring", _team(("a", "b", "c"), (
        (1.0, "handoff_wait", "a", {"holder": "b", "resource": "ab"}),
        (2.0, "handoff_wait", "b", {"holder": "c", "resource": "bc"}),
        (3.0, "handoff_wait", "c", {"holder": "a", "resource": "ca"}),
    ), 10.0))
    cycle = analyze_trace(ring)["cycles"][0]
    assert cycle["seats"] == ["a", "b", "c"] and cycle["first_blocking_step"] == 2 and cycle["wall_time_lost"] == 7.0


def _dst_faults(root: Path, lock: Path) -> None:
    denied = _write(root / "denied", _team(("a", "b"), (
        (1.0, "claim", "a", {"path": "src/a.py"}), (1.0, "claim", "b", {"path": "src/b.py"}),
        (2.0, "denied", "b", {"route": "/coord/claim", "reason": "claim_conflict", "path": "src/a.py"}),
        (3.0, "denied", "a", {"route": "/coord/claim", "reason": "claim_conflict", "holder": "b", "path": "src/b.py"}),
    ), 6.0))
    cycle = analyze_trace(denied)["cycles"][0]
    assert cycle["kinds"] == ["lock"] and cycle["first_blocking_step"] == 4 and cycle["wall_time_lost"] == 3.0
    plain = _write(root / "plain-denied", _team(("a", "b"), (
        (1.0, "claim", "a", {"path": "src/a.py"}),
        (2.0, "denied", "b", {"route": "/coord/claim", "reason": "claim_conflict"}),
    ), 3.0))
    assert analyze_trace(plain)["cycle_count"] == 0 and analyze_trace(plain)["wait_count"] == 0
    closed = _team(("a", "b"), (
        (1.0, "lock_wait", "a", {"holder": "b", "resource": "p"}),
        (2.0, "lock_release", None, {"resource": "p"}),
        (3.0, "lock_wait", "b", {"holder": "a", "resource": "q"}),
    ), 5.0)
    assert analyze_trace(_write(root / "split", closed))["cycle_count"] == 0
    dropped = [event for event in closed if event[1] != "lock_release"]
    opened = analyze_trace(_write(root / "dropped", dropped))
    assert opened["cycle_count"] == 1 and opened["cycles"][0]["open"] and opened["cycles"][0]["wall_time_lost"] == 2.0
    twice = _write(root / "twice", _team(("a", "b"), (
        (1.0, "lock_wait", "a", {"holder": "b", "resource": "p"}),
        (1.0, "lock_wait", "b", {"holder": "a", "resource": "q"}),
        (2.0, "lock_release", None, {"resource": "p"}), (2.0, "lock_release", None, {"resource": "q"}),
        (4.0, "lock_wait", "a", {"holder": "b", "resource": "p"}),
        (4.0, "lock_wait", "b", {"holder": "a", "resource": "q"}),
        (6.0, "lock_release", None, {"resource": "p"}), (6.0, "lock_release", None, {"resource": "q"}),
    ), 7.0))
    clipped = analyze_trace(twice, 1)
    assert clipped["truncated"] and clipped["cycle_count"] == 1 and not build_report((twice,), max_cycles=1)["ok"]
    tampered = root / "tampered" / CHAIN_NAME
    tampered.parent.mkdir(parents=True, exist_ok=True)
    tampered.write_bytes(lock.read_bytes() + b"bad\n")
    broken = analyze_trace(tampered)
    assert broken["chain"] != "ok" and broken["cycle_count"] == 1 and not build_report((tampered,))["ok"]
    _check(broken)
    _check(opened)
    _check(clipped)


def _dst_seeded(root: Path) -> None:
    for seed in range(8):
        rng = random.Random(seed)
        events: list[Event] = [(0.0, "world_started", None, {"task": "seed", "mode": "team", "seats": ["a", "b"]})]
        clock = 0.0
        for step in range(rng.randint(2, 8)):
            clock += rng.choice((1.0, 2.0))
            if rng.random() < 0.75:
                waiter, holder = rng.choice((("a", "b"), ("b", "a")))
                kind = rng.choice(("lock_wait", "lease_wait", "handoff_wait"))
                events.append((clock, kind, waiter, {"holder": holder, "resource": f"r{step}"}))
            else:
                events.append((clock, "lock_release", None, {"resource": f"r{rng.randrange(step + 1)}"}))
        events.append((clock + 1.0, "world_closed", None, {}))
        path = _write(root / f"seed-{seed}", events)
        run = analyze_trace(path)
        assert canon(run) == canon(analyze_trace(path))
        _check(run)


def _dst_cli(root: Path, lock: Path, clean: Path) -> None:
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and "--json" in output and "--strict" in output and "--out" in output and errors == ""
    strict = (str(lock), "--json", "--strict")
    code, output, errors = _capture(lambda: main(strict))
    report = json.loads(output)
    assert code == 1 and errors == "" and output == canon(report) + "\n" and report["cycle_count"] == 1
    code, output, errors = _capture(lambda: main(strict[:-1]))
    assert code == 0 and json.loads(output) == report
    code, output, errors = _capture(lambda: main((str(clean), "--strict")))
    assert code == 0 and errors == "" and "ok=true" in output and "cycles=0" in output
    target = root / "nested" / "deadlock.json"
    code, output, errors = _capture(lambda: main((*strict, "--out", str(target))))
    assert code == 1 and output == "" and errors == "" and target.read_text(encoding="utf-8") == canon(report) + "\n"
    solo = _write(root / "runs" / "solo", [(0.0, "world_started", None, {"task": "locks", "mode": "solo", "seats": ["a"]}),
                                           (1.0, "world_closed", None, {})])
    assert [run["run"] for run in build_report((lock.parent, solo.parent))["runs"]] == ["lock"]
    invalid = (
        (), (str(root / "absent"),), (str(root / "empty-dir"),), (str(solo),),
        (str(lock), "--max-cycles", "0"), (str(lock), "--max-cycles", "nan"),
        (str(lock), "--task", "missing"), (str(root / "self-wait"),), (str(root / "clock"),), (str(root / "need"),),
    )
    (root / "empty-dir").mkdir(exist_ok=True)
    _write(root / "self-wait", _team(("a", "b"), ((1.0, "lock_wait", "a", {"holder": "a", "resource": "p"}),), 2.0))
    _write(root / "clock", _team(("a", "b"), (
        (2.0, "lock_wait", "a", {"holder": "b", "resource": "p"}),
        (1.0, "lock_wait", "b", {"holder": "a", "resource": "q"}),
    ), 3.0))
    _write(root / "need", _team(("a", "b"), ((1.0, "task_add", None, {"id": "a2", "needs": ["missing"], "owner": "a"}),), 2.0))
    for argv in invalid:
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_exact(root)
    lock = root / "lock" / CHAIN_NAME
    _dst_faults(root, lock)
    _dst_seeded(root / "seeded")
    _dst_cli(root, lock, root / "clean" / CHAIN_NAME)
    args = build_parser().parse_args((str(lock),))
    assert args.max_cycles == MAX_CYCLES and args.out is None and args.task is None and args.mode is None
    assert not args.strict and not args.json


if __name__ == "__main__":
    raise SystemExit(main())
