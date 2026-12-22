from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sqlite3
from collections import deque
from collections.abc import Callable, Generator, Iterable, Iterator, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import dataclass
from datetime import UTC, datetime
from io import StringIO
from itertools import chain, pairwise
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from typing import Any

from . import rt_common
from .rt_common import canon

Row = dict[str, Any]
Rows = Iterable[Row]
Adapter = Callable[[Rows], Rows]
TRACE, V2, EVENTS, E, SFT = "eval_lab_trace", "atif_v2_jsonl", "atif_e_events", "atif_e_jsonl", "rl_sft_jsonl"
NS = "org.evallab.repo-suites.atif"
MAX_LINE, MAX_ROWS, MAX_AGENTS = 32 << 20, 1_000_000, 4096
EPOCH = "1970-01-01T00:00:00Z"
DERIVED = {
    "session": ("start_time", "end_time"),
    "trajectory": ("start_time", "end_time", "step_count", "first_step_id", "parent_step_id",
                   "ancestor_trajectory_ids", "child_trajectory_ids", "trajectory_depth"),
    "step": ("step_id", "event_ids", "original_trajectory_id", "original_trajectory_reason"),
}


def _require(ok: bool, message: str) -> None:
    if not ok:
        raise ValueError(message)


class AdapterGraph:
    def __init__(self) -> None:
        self.edges: dict[str, dict[str, Adapter]] = {}

    def register(self, source: str, target: str, adapter: Adapter) -> None:
        _require(bool(source and target and source != target and callable(adapter)), "invalid adapter")
        edges = self.edges.setdefault(source, {})
        _require(target not in edges, f"duplicate adapter: {source} -> {target}")
        edges[target] = adapter
        self.edges.setdefault(target, {})

    def shortest_path(self, source: str, target: str) -> list[str]:
        queue = deque([source])
        parent = {source: source}
        for _ in range(len(self.edges)):
            if not queue or source not in self.edges:
                break
            node = queue.popleft()
            if node == target:
                path = [node]
                for _ in range(len(parent)):
                    if path[-1] == source:
                        return path[::-1]
                    path.append(parent[path[-1]])
                raise AssertionError("cyclic BFS parent chain")
            for child in sorted(self.edges[node]):
                if child not in parent:
                    parent[child] = node
                    queue.append(child)
        raise ValueError(f"no conversion path: {source} -> {target}; formats: {', '.join(sorted(self.edges))}")

    def convert(self, source: str, target: str, rows: Rows) -> Iterator[Row]:
        for left, right in pairwise(self.shortest_path(source, target)):
            rows = self.edges[left][right](rows)
        return iter(rows)


def _object(pairs: list[tuple[str, Any]]) -> Row:
    result = dict(pairs)
    _require(len(result) == len(pairs), "duplicate JSON key")
    return result


def _finite(text: str) -> float:
    value = float(text)
    _require(math.isfinite(value), "non-finite number")
    return value


def _read(path: Path) -> Generator[Row]:
    with path.open("rb") as stream:
        for line in range(1, MAX_ROWS + 2):
            raw = stream.readline(MAX_LINE + 1)
            if not raw:
                return
            try:
                _require(line <= MAX_ROWS and len(raw) <= MAX_LINE, "JSONL limit exceeded")
                row = json.loads(raw.decode("utf-8"), object_pairs_hook=_object, parse_float=_finite, parse_constant=_finite)
                _require(isinstance(row, dict), "expected JSON object")
            except (ValueError, RecursionError) as exc:
                raise ValueError(f"{path}:{line}: {exc}") from exc
            yield row


def _publish(path: Path, rows: Rows) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    _require(not path.exists(), f"output already exists: {path}")
    count = 0
    with TemporaryDirectory(dir=path.parent) as folder:
        stage = Path(folder) / "stream"
        with stage.open("xb") as stream:
            for count, row in enumerate(rows, 1):
                data = (canon(row) + "\n").encode()
                _require(count <= MAX_ROWS and len(data) <= MAX_LINE, f"line {count}: JSONL limit exceeded")
                stream.write(data)
        os.link(stage, path)
    return count


def _name(value: Any, field: str) -> str:
    _require(isinstance(value, str) and 0 < len(value) <= 2048 and value.isprintable() and bool(value.strip()),
             f"invalid {field}")
    return value


def _time(value: Any) -> tuple[datetime, str]:
    pattern = r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.(\d+))?(?:Z|[+-]\d\d:[0-5]\d)"
    if not isinstance(value, str) or not (match := re.fullmatch(pattern, value)):
        raise ValueError("expected RFC 3339 timestamp with timezone")
    return datetime.fromisoformat(value), (match[1] or "")[6:].rstrip("0")


def _header(row: Row, events: bool) -> Row:
    meta = row.get("meta")
    expected = "events" if events else "trajectories"
    if row.get("type") != "meta" or not isinstance(meta, dict) or meta.get("document_type") != expected:
        raise ValueError(f"expected {expected} meta header")
    _require(bool(re.fullmatch(r"ATIF-v2\.[0-9]+", str(meta.get("schema_version")))), "expected ATIF-v2 schema_version")
    extensions = meta.get("extensions", {})
    if not isinstance(extensions, dict):
        raise ValueError("invalid meta extensions")
    if "create_time" in meta:
        _time(meta["create_time"])
    meta = meta.copy()
    meta["document_type"] = "trajectories" if events else "events"
    if not events and "manifest" in meta:
        _require(isinstance(meta["manifest"], dict) and NS not in extensions, "invalid manifest or reserved namespace")
        saved = dict(manifest=meta.pop("manifest"), extensions_present="extensions" in meta)
        meta["extensions"] = {**extensions, NS: saved}
    elif events and isinstance(extensions.get(NS), dict) and "manifest" in extensions[NS]:
        meta["manifest"] = extensions[NS]["manifest"]
        meta["extensions"] = {k: v for k, v in extensions.items() if k != NS}
        if not meta["extensions"] and not extensions[NS].get("extensions_present"):
            del meta["extensions"]
    return dict(row, meta=meta)


@dataclass
class _Agent:
    name: str
    session: str | None
    first: int
    expected: int | None
    count: int = 0


def _unique(db: sqlite3.Connection, scope: str, value: str, field: str) -> None:
    try:
        db.execute("INSERT INTO ids VALUES (?,?,?)", (scope, value, field))
    except sqlite3.IntegrityError as exc:
        raise ValueError(f"duplicate {field}") from exc


def _step(data: Row, agent: _Agent, key: str, db: sqlite3.Connection) -> None:
    number = data.get("step_id")
    _require(type(number) is int and number == agent.first + agent.count, f"expected step_id {agent.first + agent.count}")
    _require(data.get("source") in ("agent", "system", "user"), "invalid step source")
    _name(data.get("agent_name", agent.name), "agent_name")
    actions, content = data.get("actions", []), data.get("content", [])
    _require(isinstance(actions, list) and isinstance(content, list), "invalid actions or content")
    ids = set()
    for action in actions:
        _require(isinstance(action, dict), "invalid action")
        ident = _name(action.get("action_id"), "action_id")
        _unique(db, key, ident, "action_id")
        ids.add(ident)
    for part in content:
        _require(isinstance(part, dict), "invalid content part")
        fields = part.keys() & {"text", "reasoning", "data", "source", "action_id"}
        _require(len(fields) == 1, "expected one content payload")
        field = fields.pop()
        kind = "action" if field == "action_id" else field
        allowed = ("image", "audio", "video", "document") if field == "source" else (kind,)
        _require(part.get("type", kind) in allowed, "content type mismatch")
        if field == "action_id":
            _require(_name(part[field], field) in ids, "unknown action_id")
        else:
            _require(isinstance(part[field], str if field == "text" else dict), "invalid content payload")
    agent.count += 1
    _require(agent.expected is None or agent.count <= agent.expected, "step_count exceeded")


def _declare(data: Row, session: str | None, key: str, agents: dict[str, _Agent]) -> None:
    _require(key not in agents and len(agents) < MAX_AGENTS, "duplicate or excessive trajectory_id")
    _require(isinstance(data.get("agent"), dict), "missing trajectory agent")
    name = _name(data["agent"].get("name"), "agent.name")
    first, count = data.get("first_step_id", 1), data.get("step_count")
    _require(type(first) is int and first >= 1, "invalid first_step_id")
    _require("step_count" not in data or type(count) is int and count >= 0, "invalid step_count")
    if "status" in data:
        _name(data["status"], "status")
    if "parent_trajectory_id" in data:
        _require(_name(data["parent_trajectory_id"], "parent_trajectory_id") != key, "self parent")
    _require(isinstance(data.get("parent_steps_excluded", False), bool), "invalid parent_steps_excluded")
    if data.get("parent_steps_excluded") is True:
        _require(data.get("parent_trajectory_id") in agents, "missing delta parent")
    else:
        _require(first == 1, "non-delta trajectory must start at step 1")
    agents[key] = _Agent(name, session, first, count)


def _unpack(row: Row, event: Row, agent: _Agent | None) -> Row:
    fields = event.keys() & DERIVED.keys()
    _require(len(fields) == 1 and "branch" not in event and "action" not in event, "expected one session, trajectory or complete step event")
    kind = fields.pop()
    _require(isinstance(event[kind], dict) and isinstance(event.get("extensions", {}), dict), "invalid event payload")
    payload = event[kind].copy()
    saved = event.get("extensions", {}).get(NS)
    if NS in event.get("extensions", {}):
        _require(isinstance(saved, dict) and isinstance(saved.get("derived"), dict), "invalid event provenance")
        derived = saved["derived"]
        _require(derived.keys() <= set(DERIVED[kind]) and not derived.keys() & payload.keys(), "invalid derived fields")
        payload.update(derived)
        if kind == "step":
            _require(agent is not None and saved.get("agent_name") == payload.get("agent_name", agent.name)
                     and saved.get("trajectory_id") == row.get("trajectory_id"), "step agent provenance mismatch")
    else:
        transport = {k: v for k, v in event.items() if k != kind}
        origin: Row = dict(transport=transport, extensions_present="extensions" in payload, inferred=[])
        if kind == "step" and agent is not None:
            for field, value in (("step_id", agent.first + agent.count), ("event_ids", [event["event_id"]])):
                if field not in payload:
                    origin["inferred"].append(field)
                    payload[field] = value
        extensions = payload.get("extensions", {})
        _require(isinstance(extensions, dict) and NS not in extensions, "reserved event namespace")
        payload["extensions"] = {**extensions, NS: origin}
    return {**{k: v for k, v in row.items() if k != "event"}, "type": kind, kind: payload}


def _pack(row: Row, agent: _Agent | None, seq: int, clock: str) -> Row:
    kind = row["type"]
    payload = row[kind].copy()
    envelope = {k: v for k, v in row.items() if k != kind}
    origin = payload.get("extensions", {}).get(NS)
    if isinstance(origin, dict) and "transport" in origin:
        transport, inferred = origin["transport"], origin.get("inferred")
        _require(isinstance(transport, dict) and isinstance(inferred, list), "invalid event transport")
        for field in inferred:
            _require(field in ("step_id", "event_ids") and field in payload, "invalid inferred step field")
            del payload[field]
        extensions = {k: v for k, v in payload.pop("extensions").items() if k != NS}
        if extensions or origin.get("extensions_present"):
            payload["extensions"] = extensions
        return dict(envelope, type="event", event={**transport, kind: payload})
    derived = {field: payload.pop(field) for field in DERIVED[kind] if field in payload}
    provenance: Row = dict(derived=derived)
    if kind == "step":
        assert agent is not None
        provenance.update(agent_name=payload.get("agent_name", agent.name), trajectory_id=row["trajectory_id"])
    start = row[kind].get("start_time")
    if start is not None and _time(start) >= _time(clock):
        clock = start
    else:
        provenance["logical_clock"] = True
    event = {"seq": seq, "event_id": f"ev-{seq}", "timestamp": clock, kind: payload, "extensions": {NS: provenance}}
    return dict(envelope, type="event", event=event)


def _sft(row: Row, event: Row, agent: _Agent) -> Row:
    step = row["step"]
    role = "assistant" if step["source"] == "agent" else step["source"]
    parts = step.get("content", [])
    content = "".join(part["text"] if "text" in part else canon(part) for part in parts)
    if actions := step.get("actions"):
        content += canon({"actions": actions})
    return dict(trajectory_id=row["trajectory_id"], session_id=agent.session, step_id=step["step_id"],
                event_id=event["event_id"], seq=event["seq"], timestamp=event["timestamp"],
                agent_name=step.get("agent_name", agent.name), messages=[dict(role=role, content=content)],
                loss_mask=int(role == "assistant" and any("text" in part for part in parts)))


def _event_order(event: Row, seq: int, clock: str, scope: str, db: sqlite3.Connection) -> tuple[int, str]:
    _require(isinstance(event, dict) and type(event.get("seq")) is int and event["seq"] > seq, "expected increasing event seq")
    stamp = _time(event.get("timestamp"))
    _require(not seq or stamp >= _time(clock), "event timestamp regressed")
    _unique(db, scope, _name(event.get("event_id"), "event_id"), "event_id")
    return event["seq"], event["timestamp"]


def _stream(rows: Rows, source: str, target: str, db: sqlite3.Connection) -> Iterator[Row]:
    agents: dict[str, _Agent] = {}
    sessions: set[str] = set()
    db.execute("CREATE TABLE ids (scope, value, field, PRIMARY KEY(scope,value,field)) WITHOUT ROWID")
    events = source in (E, EVENTS)
    seq, clock = 0, EPOCH
    for line, raw in enumerate(rows, 1):
        try:
            _require(line <= MAX_ROWS and isinstance(raw, dict), "expected bounded object stream")
            if line == 1:
                header = _header(raw, events)
                if target != SFT:
                    yield header if events != (target in (EVENTS, E)) else raw
                continue
            if raw.get("type") == "extension":
                ext = raw.get("extension")
                if not isinstance(ext, dict) or not isinstance(ext.get("data"), dict):
                    raise ValueError("invalid extension")
                _name(ext.get("namespace"), "namespace")
                if target != SFT:
                    yield raw
                continue
            key = _name(raw["trajectory_id"], "trajectory_id") if "trajectory_id" in raw else ""
            session = _name(raw["session_id"], "session_id") if "session_id" in raw else None
            scope = "trajectory:" + key if key else f"session:{session}"
            row = raw
            if events:
                event = raw.get("event")
                if raw.get("type") != "event" or not isinstance(event, dict):
                    raise ValueError("expected event")
                seq, clock = _event_order(event, seq, clock, scope, db)
                row = _unpack(raw, event, agents.get(key))
            kind = row.get("type")
            if kind not in ("session", "trajectory", "step") or not isinstance(row.get(kind), dict):
                raise ValueError("invalid record type or payload")
            _require(row.keys() & {"session", "step", "trajectory", "event", "meta", "extension"} == {kind}, "mixed record")
            data = row[kind]
            _check_payload(data)
            if kind == "session":
                _require(not key and session is not None and session not in sessions and len(sessions) < MAX_AGENTS,
                         "invalid, late or duplicate session")
                sessions.add(_name(session, "session_id"))
            elif kind == "trajectory":
                _require(bool(key), "missing trajectory_id")
                _declare(data, session, key, agents)
                if session is not None:
                    sessions.add(session)
            else:
                _require(key in agents and (session is None or session == agents[key].session), "unknown trajectory or wrong session")
                _step(data, agents[key], key, db)
            if target == SFT:
                if kind == "step":
                    yield _sft(row, raw["event"], agents[key])
            elif not events and target in (E, EVENTS):
                packed = _pack(row, agents.get(key), seq + 1, clock)
                seq, clock = _event_order(packed["event"], seq, clock, scope, db)
                yield packed
            else:
                yield row if target == V2 else raw
        except (ValueError, OverflowError) as exc:
            raise ValueError(f"line {line}: {exc}") from exc
    _require(bool(agents), "missing trajectory")
    for key, agent in agents.items():
        _require(agent.expected is None or agent.count == agent.expected, f"step_count mismatch: {key}")


def _check_payload(data: Row) -> None:
    for field in ("metrics", "extensions", "final_metrics"):
        _require(isinstance(data.get(field, {}), dict), f"invalid {field}")
    times = [_time(data[k]) for k in ("start_time", "end_time") if k in data]
    _require(len(times) < 2 or times[0] <= times[1], "end_time before start_time")
    for name, value in data.get("metrics", {}).items():
        if name.endswith("_tokens"):
            _require(type(value) is int and value >= 0, f"invalid {name}")


def _convert(rows: Rows, source: str, target: str) -> Iterator[Row]:
    with closing(sqlite3.connect("")) as db:
        yield from _stream(rows, source, target, db)


def _trace(rows: Rows) -> Iterator[Row]:
    from .harbor_v2 import HUB_ACTIONS

    previous, closed, clock = rt_common.GENESIS, False, 0
    seats: dict[str, str] = {}
    counts: dict[str, int] = {}
    for seq, row in enumerate(rows, 1):
        _require(seq <= rt_common.MAX_ROWS and not closed and rt_common.check_row(row, seq, previous), f"invalid WAL line {seq}")
        previous, kind, seat, ts = row["entry_hash"], row["kind"], row["seat"], row["ts"]
        _require(type(ts) in (int, float) and clock <= ts < 253402300800, f"invalid WAL timestamp at {seq}")
        clock = ts
        instant = datetime.fromtimestamp(ts, UTC).isoformat()
        if seq == 1:
            names = row["data"].get("seats")
            _require(kind == "world_started" and seat is None and isinstance(names, list) and 0 < len(names) <= MAX_AGENTS, "invalid WAL start")
            seats = {_name(s, "seat"): f"seat-{i}" for i, s in enumerate(names, 1)}
            _require(len(seats) == len(names), "duplicate WAL seat")
            yield dict(type="meta", meta=dict(schema_version="ATIF-v2.0", document_type="trajectories",
                                              extensions={NS: dict(projection="coordination-only", genesis_event=previous)}))
            for name in seats.values():
                counts[name] = 0
                yield dict(type="trajectory", trajectory_id=name, trajectory=dict(agent=dict(name=name), start_time=instant))
        elif kind == "world_closed":
            _require(seat is None, "invalid WAL close")
            closed = True
        elif kind in HUB_ACTIONS and not (kind == "task_add" and seat is None):
            _require(seat in seats, f"unknown WAL agent at {seq}")
            name = seats[seat]
            counts[name] += 1
            action = dict(action_id=f"wal-{seq}", type="internal", name=kind)
            step = dict(step_id=counts[name], source="agent", start_time=instant, actions=[action],
                        content=[dict(type="action", action_id=action["action_id"])])
            yield dict(type="step", trajectory_id=name, step=step)
        else:
            _require(kind != "world_started", "repeated WAL start")
    _require(closed, "missing WAL close")


def default_graph() -> AdapterGraph:
    graph = AdapterGraph()
    graph.register(TRACE, V2, _trace)
    for fmt in (EVENTS, E):
        graph.register(V2, fmt, lambda rows: _convert(rows, V2, EVENTS))
        graph.register(fmt, V2, lambda rows: _convert(rows, EVENTS, V2))
        graph.register(fmt, SFT, lambda rows: _convert(rows, EVENTS, SFT))
    graph.register(E, EVENTS, lambda rows: validate(rows, E))
    graph.register(EVENTS, E, lambda rows: validate(rows, EVENTS))
    return graph


def validate(rows: Rows, fmt: str) -> Iterator[Row]:
    _require(fmt in (V2, E, EVENTS), "expected an ATIF format")
    return _convert(rows, fmt, fmt)


def read_jsonl(path: Path, fmt: str) -> Iterator[Row]:
    return validate(_read(path), fmt)


def write_jsonl(path: Path, rows: Rows, fmt: str) -> int:
    return _publish(path, validate(rows, fmt))


def verify_round_trip(rows: Rows, graph: AdapterGraph | None = None, source: str = V2) -> int:
    graph = graph or default_graph()
    _require(source in (V2, E, EVENTS), "round trip requires ATIF input")
    via = EVENTS if source == V2 else V2
    before, after = hashlib.sha256(), hashlib.sha256()
    exhausted = False

    def measured() -> Iterator[Row]:
        nonlocal exhausted
        for row in rows:
            before.update((canon(row) + "\n").encode())
            yield row
        exhausted = True

    converted = graph.convert(source, via, measured())
    count = 0
    for row in graph.convert(via, source, converted):
        count += 1
        after.update((canon(row) + "\n").encode())
    _require(exhausted and count > 0 and before.digest() == after.digest(), "round trip changed metadata or steps")
    return count


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites.atif_v2", description="Stream Harbor ATIF v2 and sequenced, complete-step ATIF-E JSONL.")
    parser.add_argument("action", choices=("inspect", "convert", "validate", "round-trip"))
    parser.add_argument("--input", type=Path, help="ATIF JSONL or a closed Repo Suites events.jsonl")
    parser.add_argument("--from", dest="source", help="input format (default: detect from first record)")
    parser.add_argument("--to", dest="target", help="output format; rl_sft_jsonl emits one labelled message per step")
    parser.add_argument("--out", type=Path, help="new JSONL file")
    parser.add_argument("--json", action="store_true")
    return parser


def _run(args: argparse.Namespace) -> Row:
    graph = default_graph()
    if args.action == "inspect" and not args.input:
        if args.source and args.target:
            return dict(path=graph.shortest_path(args.source, args.target))
        return dict(formats=sorted(graph.edges), adapters={k: sorted(v) for k, v in graph.edges.items()})
    _require(args.input is not None, "--input is required")
    with closing(_read(args.input)) as records:
        first = next(records, {})
        meta = first.get("meta")
        detected = {"trajectories": V2, "events": E}.get(str(meta.get("document_type"))) if isinstance(meta, dict) else None
        source = detected or (TRACE if first.get("kind") == "world_started" else None)
        if not source:
            raise ValueError("unrecognized input format: expected ATIF meta or WAL world_started")
        _require(args.source in (None, source) or source == E and args.source == EVENTS, "input format mismatch")
        source = args.source or source
        if args.action == "inspect":
            return dict(format=source, targets=sorted(graph.edges[source]))
        rows = chain((first,), records)
        if args.action == "convert":
            _require(bool(args.target and args.out), "conversion requires --to and --out")
            path = graph.shortest_path(source, args.target)
            output = graph.convert(source, args.target, rows) if len(path) > 1 else validate(rows, source)
            return dict(path=path, records=_publish(args.out, output), out=str(args.out))
        if args.action == "round-trip":
            if source == TRACE:
                return dict(format=V2, records=verify_round_trip(_trace(rows), graph))
            return dict(format=source, records=verify_round_trip(rows, graph, source))
        return dict(format=source, records=sum(1 for _ in (_trace(rows) if source == TRACE else validate(rows, source))))


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = _run(args)
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    print(canon(report) if args.json else "\n".join(f"{k}: {v}" for k, v in report.items()))
    return 0


def _harbor_dst(root: Path, graph: AdapterGraph) -> None:
    from .harbor_v2 import _document

    src = root / "trajectory.atif.jsonl"
    steps: list[Row] = [dict(step_id=i, source=role, content=[dict(type="text", text=text)])
                        for i, role, text in ((1, "user", "check"), (2, "agent", "checked\n✓"))]
    src.write_bytes(_document("trial", "trial:a", "a", "completed", steps, dict(seed=26122201)))
    rows = list(read_jsonl(src, V2))
    assert verify_round_trip(rows) == 4
    events = root / "trajectory.atif-e.jsonl"
    assert write_jsonl(events, graph.convert(V2, EVENTS, iter(rows)), E) == 4
    user, answer = graph.convert(E, SFT, read_jsonl(events, E))
    assert user["loss_mask"] == 0 and answer["loss_mask"] == 1
    assert answer["messages"] == [dict(role="assistant", content=steps[1]["content"][0]["text"])]
    assert answer["agent_name"] == "a" and answer["step_id"] == 2
    for invalid in (rows[:-1], [*rows[:2], rows[-1]], [*rows[:-1], dict(rows[-1], session_id="other")]):
        try:
            write_jsonl(root / "invalid", invalid, V2)
        except ValueError:
            assert not (root / "invalid").exists()
            continue
        raise AssertionError("accepted corrupt Harbor steps")
    lossy = AdapterGraph()
    lossy.register(V2, EVENTS, graph.edges[V2][EVENTS])
    lossy.register(EVENTS, V2, lambda stream: (dict(r, extra=True) for r in graph.convert(EVENTS, V2, stream)))
    try:
        verify_round_trip(rows, lossy)
    except ValueError as exc:
        assert "round trip changed" in str(exc)
    else:
        raise AssertionError("missed metadata change")


def run_dst(root: Path) -> None:
    from ._sim_harbor_v2 import PRIVATE, _hub

    root.mkdir(exist_ok=True, parents=True)
    graph = default_graph()
    assert graph.shortest_path(TRACE, SFT) == [TRACE, V2, EVENTS, SFT]
    _harbor_dst(root, graph)
    for seed in (26122201, 26122202):
        wal, _ = _hub(Random(seed))
        src, events, out = (root / f"{seed}.{kind}.jsonl" for kind in (TRACE, E, V2))
        _publish(src, wal)
        for path, target, dest in ((src, E, events), (events, V2, out)):
            with redirect_stdout(StringIO()) as result:
                assert main(["convert", "--input", str(path), "--to", target, "--out", str(dest), "--json"]) == 0
            assert json.loads(result.getvalue())["records"] == 10
        rows = list(read_jsonl(out, V2))
        assert rows == list(_trace(wal)) and PRIVATE not in canon(rows)
        assert verify_round_trip(iter(rows)) == len(rows)
        projected = list(graph.convert(TRACE, SFT, wal))
        assert len(projected) == 6 and all(item["loss_mask"] == 0 for item in projected)
        stream = list(read_jsonl(events, E))
        assert verify_round_trip(stream, graph, E) == len(stream)
        for change in (dict(seq=1), dict(timestamp=EPOCH), dict(event_id=stream[-2]["event"]["event_id"]),
                       dict(step={"agent_name": "other", "source": "agent"})):
            damaged = [*stream[:-1], dict(stream[-1], event={**stream[-1]["event"], **change})]
            try:
                list(validate(damaged, E))
            except ValueError:
                continue
            raise AssertionError((seed, change))
    with redirect_stderr(StringIO()) as errors:
        try:
            main(["convert", "--input", str(out), "--to", TRACE, "--out", str(root / "bad")])
        except SystemExit as exc:
            assert exc.code == 2 and "no conversion path" in errors.getvalue()
        else:
            raise AssertionError("accepted reverse projection")


if __name__ == "__main__":
    raise SystemExit(main())
