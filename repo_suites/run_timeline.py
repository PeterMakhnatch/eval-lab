from __future__ import annotations

import argparse
import io
import json
import math
import sqlite3
from collections import Counter
from collections.abc import Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from itertools import pairwise
from pathlib import Path
from random import Random
from typing import Any

from . import rt_common, store
from .rt_common import canon

SCHEMA = 1
MAX_SEATS = 128
MAX_LINKS = 4 * rt_common.MAX_ROWS
MILLISECONDS = 1000
BASIS = "WAL seat event spans, not measured agent execution or utilization"
PATH_BASIS = "Longest elapsed causal path over seat order, message receipts and task dependencies"


@dataclass(frozen=True)
class Event:
    seq: int
    ms: int
    seat: str | None
    kind: str
    data: Mapping[str, Any]


@dataclass
class Task:
    added: Event
    needs: tuple[str, ...]
    claimed: Event | None = None
    done: Event | None = None


@dataclass
class Graph:
    tasks: dict[str, Task] = field(default_factory=dict)
    messages: dict[str, Event] = field(default_factory=dict)
    seats: dict[str, list[Event]] = field(default_factory=dict)
    links: dict[int, list[tuple[int, str]]] = field(default_factory=dict)
    counts: Counter[str] = field(default_factory=Counter)
    link_count: int = 0

    def link(self, before: Event, after: Event, kind: str) -> None:
        assert before.seq < after.seq and before.ms <= after.ms
        if self.link_count >= MAX_LINKS:
            raise ValueError("causal link limit exceeded")
        self.links.setdefault(after.seq, []).append((before.seq, kind))
        self.counts[kind] += 1
        self.link_count += 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.run_timeline",
        description="Reconstruct observed seat concurrency and causal critical paths from run events.",
    )
    parser.add_argument("path", nargs="?", type=Path, help="native run directory or events.jsonl")
    parser.add_argument("--db", type=Path, help="read-only repo suites store")
    parser.add_argument("--run", help="exact run key or unique label in the store")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 for incomplete or invalid evidence")
    parser.add_argument("--out", type=Path, help="write report to this file instead of stdout")
    return parser


def _seconds(ms: int) -> float:
    assert ms >= 0
    return ms / MILLISECONDS


def _events(rows: Sequence[Mapping[str, Any]]) -> list[Event]:
    if not 0 < len(rows) <= rt_common.MAX_ROWS:
        raise ValueError("missing events or event limit exceeded")
    events: list[Event] = []
    previous = -1.0
    origin = 0
    for seq, row in enumerate(rows, 1):
        ts, seat, kind, data = (row.get(key) for key in ("ts", "seat", "kind", "data"))
        if type(row.get("seq")) is not int or row["seq"] != seq:
            raise ValueError(f"sequence gap at {seq}")
        if not isinstance(ts, (int, float)) or isinstance(ts, bool) or not 0 <= ts <= 1e12 or ts < previous:
            raise ValueError(f"invalid or decreasing timestamp at {seq}")
        if seat is not None and (not isinstance(seat, str) or not seat):
            raise ValueError(f"invalid seat at {seq}")
        if not isinstance(kind, str) or not kind or not isinstance(data, dict):
            raise ValueError(f"invalid event at {seq}")
        previous = ts
        tick = round(ts * MILLISECONDS)
        if seq == 1:
            origin = tick
        events.append(Event(seq, tick - origin, seat, kind, data))
    return events


def _ident(value: Any, event: Event) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"invalid identifier at {event.seq}")
    return value


def _ids(value: Any, event: Event, limit: int = rt_common.MAX_ROWS) -> tuple[str, ...]:
    if not isinstance(value, list) or len(value) > limit:
        raise ValueError(f"invalid identifier list at {event.seq}")
    ids = tuple(_ident(item, event) for item in value)
    if len(set(ids)) != len(ids):
        raise ValueError(f"duplicate identifier at {event.seq}")
    return ids


def _task_event(graph: Graph, event: Event) -> None:
    task_id = _ident(event.data.get("id"), event)
    if event.kind == "task_add":
        needs = _ids(event.data.get("needs"), event)
        if task_id in graph.tasks or any(need not in graph.tasks for need in needs):
            raise ValueError(f"invalid task definition at {event.seq}")
        graph.tasks[task_id] = Task(event, needs)
        return
    task = graph.tasks.get(task_id)
    if task is None or event.seat is None or task.done is not None:
        raise ValueError(f"invalid task transition at {event.seq}")
    if event.kind == "task_claim":
        if task.claimed is not None:
            raise ValueError(f"duplicate task claim at {event.seq}")
        for need in task.needs:
            done = graph.tasks[need].done
            if done is None:
                raise ValueError(f"unmet task dependency at {event.seq}")
            graph.link(done, event, "task_dependency")
        if task.added.seat is not None:
            graph.link(task.added, event, "task_created")
        task.claimed = event
    else:
        if task.claimed is None or task.claimed.seat != event.seat:
            raise ValueError(f"task completion without matching claim at {event.seq}")
        task.done = event


def _message_event(graph: Graph, event: Event) -> None:
    if event.seat is None:
        raise ValueError(f"message without seat at {event.seq}")
    if event.kind == "send":
        message_id = _ident(event.data.get("id"), event)
        recipient = _ident(event.data.get("to"), event)
        if message_id in graph.messages or recipient == event.seat:
            raise ValueError(f"invalid message send at {event.seq}")
        graph.messages[message_id] = event
        return
    for message_id in _ids(event.data.get("ids"), event):
        send = graph.messages.get(message_id)
        if send is None or send.kind != "send" or send.data["to"] != event.seat:
            raise ValueError(f"receipt without matching send at {event.seq}")
        graph.link(send, event, "message_receipt")
        graph.messages[message_id] = event


def _graph(events: Sequence[Event]) -> Graph:
    graph = Graph()
    declared = events[0].data.get("seats") if events[0].kind == "world_started" else None
    if declared is not None:
        graph.seats = {seat: [] for seat in _ids(declared, events[0], MAX_SEATS)}
    for event in events:
        if event.seat is not None:
            if declared is not None and event.seat not in graph.seats:
                raise ValueError(f"undeclared seat at {event.seq}")
            history = graph.seats.setdefault(event.seat, [])
            if len(graph.seats) > MAX_SEATS:
                raise ValueError("seat limit exceeded")
            if history:
                graph.link(history[-1], event, "seat_order")
            history.append(event)
        if event.kind in ("task_add", "task_claim", "task_done"):
            _task_event(graph, event)
        elif event.kind in ("send", "recv"):
            _message_event(graph, event)
    return graph


def _brief(event: Event) -> dict[str, Any]:
    return {"seq": event.seq, "seat": event.seat, "kind": event.kind, "offset_sec": _seconds(event.ms)}


def _critical_path(events: Sequence[Event], graph: Graph) -> dict[str, Any]:
    scores: dict[int, int] = {}
    parents: dict[int, tuple[int, str]] = {}
    for event in events:
        if event.seat is None:
            continue
        score = 0
        for prev, kind in graph.links.get(event.seq, ()):
            candidate = scores[prev] + event.ms - events[prev - 1].ms
            if candidate > score or (candidate == score and event.seq not in parents):
                score = candidate
                parents[event.seq] = (prev, kind)
        scores[event.seq] = score
    if not scores:
        return {"seconds": 0, "seat_order_seconds": 0, "dependency_seconds": 0, "events": [], "edges": []}
    cursor = max(scores, key=lambda seq: (scores[seq], seq))
    length = scores[cursor]
    path = [_brief(events[cursor - 1])]
    edges: list[dict[str, Any]] = []
    by_kind: Counter[str] = Counter()
    for _ in range(len(events)):
        parent = parents.get(cursor)
        if parent is None:
            break
        prev, kind = parent
        elapsed = events[cursor - 1].ms - events[prev - 1].ms
        edges.append({"from_seq": prev, "to_seq": cursor, "kind": kind, "seconds": _seconds(elapsed)})
        by_kind[kind] += elapsed
        path.append(_brief(events[prev - 1]))
        cursor = prev
    assert cursor not in parents and sum(by_kind.values()) == length <= events[-1].ms
    return {"seconds": _seconds(length), "seat_order_seconds": _seconds(by_kind["seat_order"]),
            "dependency_seconds": _seconds(length - by_kind["seat_order"]),
            "events": path[::-1], "edges": edges[::-1]}


def _concurrency(graph: Graph, wall: int) -> dict[str, Any]:
    starts: dict[int, set[str]] = {}
    ends: dict[int, set[str]] = {}
    seats: dict[str, Any] = {}
    seat_ms = 0
    for seat, history in sorted(graph.seats.items()):
        first, last = (history[0].ms, history[-1].ms) if history else (None, None)
        span = last - first if first is not None and last is not None else None
        if first is not None and last is not None and first < last:
            starts.setdefault(first, set()).add(seat)
            ends.setdefault(last, set()).add(seat)
            seat_ms += last - first
        seats[seat] = {"event_count": len(history), "first_sec": None if first is None else _seconds(first),
                       "last_sec": None if last is None else _seconds(last),
                       "span_seconds": None if span is None else _seconds(span)}
    boundaries = sorted({0, wall, *starts, *ends})
    active: set[str] = set()
    durations: Counter[int] = Counter()
    segments = []
    for left, right in pairwise(boundaries):
        active.difference_update(ends.get(left, ()))
        active.update(starts.get(left, ()))
        count = len(active)
        durations[count] += right - left
        segments.append({"start_sec": _seconds(left), "end_sec": _seconds(right), "active_seats": sorted(active)})
    assert sum(durations.values()) == wall and sum(n * ms for n, ms in durations.items()) == seat_ms
    overlap = sum(ms for n, ms in durations.items() if n >= 2)
    return {"seats": seats, "seat_span_seconds": _seconds(seat_ms), "overlap_seconds": _seconds(overlap),
            "peak_concurrency": max(durations, default=0), "mean_concurrency": seat_ms / wall if wall else None,
            "seconds_by_concurrency": {str(n): _seconds(ms) for n, ms in sorted(durations.items())},
            "segments": segments}


def reconstruct(rows: Sequence[Mapping[str, Any]], source_error: str = "") -> dict[str, Any]:
    report: dict[str, Any] = {"schema": SCHEMA, "concurrency_basis": BASIS, "critical_path_basis": PATH_BASIS,
                             "ok": False, "findings": [], "event_count": len(rows), "timeline": None}
    if source_error:
        report["findings"] = [source_error]
        return report
    try:
        events = _events(rows)
        graph = _graph(events)
    except ValueError as exc:
        report["findings"] = [str(exc)]
        return report
    findings = []
    if events[0].kind != "world_started":
        findings.append("missing world_started")
    if events[-1].kind != "world_closed":
        findings.append("missing terminal world_closed")
    if not any(graph.seats.values()):
        findings.append("no observed seat events")
    wall = events[-1].ms
    report.update(ok=not findings, findings=findings, timeline={
        "wall_seconds": _seconds(wall), **_concurrency(graph, wall),
        "critical_path": _critical_path(events, graph), "causal_links": dict(graph.counts),
        "events": [_brief(event) for event in events],
        "unreceived_messages": sum(event.kind == "send" for event in graph.messages.values()),
        "unfinished_tasks": sorted(key for key, task in graph.tasks.items() if task.done is None),
    })
    return report


def build_run_timeline(path: Path) -> dict[str, Any]:
    assert isinstance(path, Path)
    wal = path / "events.jsonl" if path.is_dir() else path
    try:
        rows, error = rt_common.read_chain(wal)
    except (ValueError, OverflowError):
        rows, error = [], "invalid WAL encoding"
    return {"source": str(wal), **reconstruct(rows, f"WAL: {error}" if error else "")}


def _store_rows(conn: sqlite3.Connection, key: str) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT seq,ts,seat,kind,detail_json FROM events WHERE run_key=? ORDER BY seq LIMIT ?",
                        (key, rt_common.MAX_ROWS + 1)).fetchall()
    if len(rows) > rt_common.MAX_ROWS:
        raise ValueError("event limit exceeded")
    return [{"seq": seq, "ts": ts, "seat": seat, "kind": kind, "data": json.loads(detail)}
            for seq, ts, seat, kind, detail in rows]


def build_store_timeline(db: Path, run: str) -> dict[str, Any]:
    assert isinstance(db, Path)
    if not run:
        raise ValueError("--run must be non-empty")
    with closing(store._readonly(db)) as conn:
        conn.execute("BEGIN")
        matches = conn.execute("SELECT run_key,label,chain_ok FROM runs WHERE run_key=?", (run,)).fetchall()
        if not matches:
            matches = conn.execute("SELECT run_key,label,chain_ok FROM runs WHERE label=? LIMIT 2", (run,)).fetchall()
        if len(matches) != 1:
            raise ValueError("run not found or ambiguous; specify an exact run key")
        key, label, chain_ok = matches[0]
        try:
            rows = _store_rows(conn, key)
            error = "" if chain_ok == 1 else "store reports an invalid or unknown WAL chain"
        except (ValueError, TypeError):
            rows, error = [], "invalid store event data or event limit exceeded"
    return {"source": str(db), "run_key": key, "label": label, **reconstruct(rows, error)}


def format_text(report: Mapping[str, Any]) -> str:
    lines = [f"Run timeline: {report['source']}", BASIS, PATH_BASIS, f"ok={report['ok']} events={report['event_count']}"]
    lines.extend(f"finding: {finding}" for finding in report["findings"])
    timeline = report["timeline"]
    if timeline is not None:
        path = timeline["critical_path"]
        lines.append(f"wall={timeline['wall_seconds']}s overlap={timeline['overlap_seconds']}s "
                     f"peak={timeline['peak_concurrency']} critical_path={path['seconds']}s")
        for seat, stats in timeline["seats"].items():
            lines.append(f"seat={seat} events={stats['event_count']} span={stats['span_seconds']}s")
        for segment in timeline["segments"]:
            lines.append(f"{segment['start_sec']}..{segment['end_sec']}s: {', '.join(segment['active_seats']) or 'none'}")
        for edge in path["edges"]:
            lines.append(f"critical: {edge['from_seq']} -> {edge['to_seq']} {edge['kind']} {edge['seconds']}s")
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.db is not None and args.path is None and args.run is not None:
            report = build_store_timeline(args.db, args.run)
        elif args.path is not None and args.db is None and args.run is None:
            report = build_run_timeline(args.path)
        else:
            raise ValueError("specify a native path or --db PATH --run KEY_OR_LABEL")
        text = canon(report) + "\n" if args.json else format_text(report)
        if args.out is None:
            print(text, end="")
        else:
            source = Path(report["source"])
            if args.out.resolve() == source.resolve() or (args.out.exists() and source.exists() and args.out.samefile(source)):
                raise ValueError("output must not overwrite the input evidence")
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _fixture() -> list[dict[str, Any]]:
    specs = (
        (0, None, "world_started", {"seats": ["a", "b", "c", "idle"]}),
        (0, None, "task_add", {"id": "up", "needs": []}),
        (0, None, "task_add", {"id": "down", "needs": ["up"]}),
        (1, "a", "task_claim", {"id": "up"}),
        (2, "b", "claim", {}),
        (3, "a", "send", {"id": "m1", "to": "b"}),
        (4, "b", "recv", {"ids": ["m1"]}),
        (5, "a", "task_done", {"id": "up"}),
        (6, "b", "push", {}),
        (7, "c", "task_claim", {"id": "down"}),
        (10, "c", "task_done", {"id": "down"}),
        (11, None, "world_closed", {}),
    )
    rows = []
    head = rt_common.GENESIS
    for seq, (ts, seat, kind, data) in enumerate(specs, 1):
        row = rt_common.make_row(head, seq, 1_700_000_000 + ts, kind, seat, data)
        rows.append(row)
        head = row["entry_hash"]
    return rows


def _dst_happy(rows: list[dict[str, Any]]) -> None:
    report = reconstruct(rows)
    assert report["ok"]
    timeline = report["timeline"]
    assert timeline["wall_seconds"] == 11
    assert timeline["seat_span_seconds"] == 11 and timeline["overlap_seconds"] == 3
    assert timeline["peak_concurrency"] == 2 and timeline["mean_concurrency"] == 1
    assert timeline["seconds_by_concurrency"] == {"0": 3, "1": 5, "2": 3}
    assert timeline["seats"]["idle"]["span_seconds"] is None
    assert timeline["causal_links"] == {"seat_order": 5, "message_receipt": 1, "task_dependency": 1}
    path = timeline["critical_path"]
    assert path["seconds"] == 9 and path["dependency_seconds"] == 2 and path["seat_order_seconds"] == 7
    assert [event["seq"] for event in path["events"]] == [4, 6, 8, 10, 11]
    assert timeline["unreceived_messages"] == 0 and timeline["unfinished_tasks"] == []
    assert reconstruct(rows) == report
    message_path = reconstruct(rows[:9])["timeline"]["critical_path"]
    assert message_path["seconds"] == 5 and message_path["dependency_seconds"] == 1
    assert [event["seq"] for event in message_path["events"]] == [4, 6, 7, 9]
    rng = Random(9271)
    for _ in range(32):
        shifts = sorted(rng.randrange(30) for _ in rows)
        shifted = [{**row, "ts": row["ts"] + shift} for row, shift in zip(rows, shifts, strict=True)]
        result = reconstruct(shifted)["timeline"]
        assert result["critical_path"]["seconds"] == shifted[10]["ts"] - shifted[3]["ts"]
        assert result["peak_concurrency"] == 2
        assert result["overlap_seconds"] == shifted[7]["ts"] - shifted[4]["ts"]


def _dst_faults(rows: list[dict[str, Any]]) -> None:
    faults = ((6, {"data": {"ids": ["absent"]}}), (7, {"seat": "b"}), (9, {"ts": rows[1]["ts"]}),
              (9, {"seq": 13}), (9, {"ts": math.inf}), (9, {"data": {"id": "absent"}}),
              (5, {"data": {"id": "m1", "to": "c"}}), (0, {"data": {"seats": ["a", "a"]}}))
    for index, change in faults:
        damaged = [*rows[:index], {**rows[index], **change}, *rows[index + 1:]]
        report = reconstruct(damaged)
        assert not report["ok"] and report["timeline"] is None and report["findings"]
    early = [{**row, "seq": seq, "ts": float(seq)} for seq, row in enumerate(
        [*rows[:7], rows[9], rows[7], rows[8], *rows[10:]], 1)]
    duplicate_receipt = [*rows[:8], {**rows[8], "kind": "recv", "data": {"ids": ["m1"]}}, *rows[9:]]
    assert "receipt without matching send" in reconstruct(duplicate_receipt)["findings"][0]
    assert "unmet task dependency" in reconstruct(early)["findings"][0]
    assert not reconstruct([])["ok"]
    prefix = reconstruct(rows[:-1])
    assert not prefix["ok"] and prefix["timeline"] is not None
    tied = [{**row, "ts": 1.0} for row in rows]
    timeline = reconstruct(tied)["timeline"]
    assert timeline["peak_concurrency"] == 0 and timeline["mean_concurrency"] is None
    assert timeline["critical_path"]["seconds"] == 0 and timeline["segments"] == []


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = io.StringIO(), io.StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_store(root: Path, rows: list[dict[str, Any]]) -> None:
    db = root / "timeline.sqlite"
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
        conn.execute("INSERT OR REPLACE INTO runs(run_key,label,chain_ok) VALUES ('a','example',1)")
        conn.execute("INSERT OR REPLACE INTO runs(run_key,label,chain_ok) VALUES ('b','example',0)")
        conn.executemany("INSERT OR REPLACE INTO events VALUES (?,?,?,?,?,?,?)", (
            ("a", row["seq"], row["ts"], row["ts"] - rows[0]["ts"], row["seat"], row["kind"], canon(row["data"]))
            for row in reversed(rows)
        ))
    before = db.read_bytes()
    code, text, errors = _capture(("--db", str(db), "--run", "a", "--json", "--strict"))
    assert code == 0 and not errors and json.loads(text)["timeline"] == reconstruct(rows)["timeline"]
    assert db.read_bytes() == before
    assert _capture(("--db", str(db), "--run", "example"))[0] == 2
    assert _capture(("--db", str(db), "--run", "b", "--strict"))[0] == 1
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE events SET detail_json='{' WHERE run_key='a' AND seq=4")
    assert _capture(("--db", str(db), "--run", "a", "--strict"))[0] == 1


def _dst_cli(root: Path, rows: list[dict[str, Any]]) -> None:
    wal = root / "events.jsonl"
    raw = "".join(canon(row) + "\n" for row in rows)
    wal.write_text(raw, encoding="utf-8")
    args = (str(root), "--json", "--strict")
    code, text, errors = _capture(args)
    assert code == 0 and not errors and json.loads(text)["timeline"] == reconstruct(rows)["timeline"]
    assert text == canon(json.loads(text)) + "\n"
    out = root / "reports" / "timeline.json"
    assert _capture((*args, "--out", str(out))) == (0, "", "")
    assert out.read_text(encoding="utf-8") == text
    assert "critical_path=9.0s" in _capture((str(wal),))[1]
    assert _capture((*args, "--out", str(wal)))[0] == 2
    assert wal.read_text(encoding="utf-8") == raw
    for argv in ((), ("--db", str(root)), (str(root), "--run", "a")):
        assert _capture(argv)[0] == 2
    code, text, errors = _capture(("--help",))
    assert code == 0 and "--strict" in text and "--db" in text and not errors
    wal.write_text(raw + "{", encoding="utf-8")
    code, text, errors = _capture(args)
    assert code == 1 and not errors and json.loads(text)["timeline"] is None
    assert _capture((str(root), "--json"))[0] == 0


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    rows = _fixture()
    _dst_happy(rows)
    _dst_faults(rows)
    _dst_cli(root, rows)
    _dst_store(root, rows)


if __name__ == "__main__":
    raise SystemExit(main())
