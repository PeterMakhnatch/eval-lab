from __future__ import annotations

import argparse
import io
import json
import math
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from itertools import islice
from pathlib import Path
from random import Random
from typing import Any, TypeGuard

from .rt_common import GENESIS, MAX_ROWS, canon, make_row, read_chain
from .rt_coord import ID_RE

SCHEMA = 1
MAX_RUNS = 256
MAX_DIR_ENTRIES = 4096
MAX_SEATS = 64
DEFAULT_MAX_LATENCY_SEC = 300.0
WAL_PATHS = ("events.jsonl", "logs/world/events.jsonl", "artifacts/logs/world/events.jsonl")


@dataclass(frozen=True)
class Event:
    seq: int
    ts: float
    seat: str | None


@dataclass
class Message:
    sent: Event
    target: str
    received: Event | None = None


@dataclass
class Task:
    added: Event
    owner: str | None
    needs: tuple[str, ...]
    claimed: Event | None = None
    done: Event | None = None


def _valid_id(value: Any) -> TypeGuard[str]:
    return isinstance(value, str) and ID_RE.fullmatch(value) is not None


def _id_list(value: Any) -> TypeGuard[list[str]]:
    return (isinstance(value, list) and len(value) <= MAX_ROWS
            and all(_valid_id(item) for item in value) and len(set(value)) == len(value))


def _seconds(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected seconds") from exc
    if not math.isfinite(value) or value < 0:
        raise argparse.ArgumentTypeError("expected finite nonnegative seconds")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.handoff_audit",
        description="Audit message delivery and task-DAG handoffs in completed repo-suites world logs.",
    )
    parser.add_argument("target", type=Path, help="run directory, events.jsonl, or directory of runs")
    parser.add_argument("--max-latency-sec", type=_seconds, default=DEFAULT_MAX_LATENCY_SEC,
                        help="maximum send-to-receive or ready-to-claim delay in seconds (default: 300)")
    parser.add_argument("--require-task", action="append", default=[], metavar="ID",
                        help="require this task to complete in each team run (repeatable)")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 on findings or unmeasured team runs")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _wal(directory: Path) -> Path | None:
    return next((directory / name for name in WAL_PATHS if (directory / name).is_file()), None)


def _discover(target: Path) -> list[Path]:
    if target.is_file():
        if target.name != "events.jsonl":
            raise ValueError("expected events.jsonl")
        return [target]
    if not target.is_dir():
        raise ValueError(f"not a run or directory: {target}")
    direct = _wal(target)
    if direct is not None:
        return [direct]
    entries = list(islice(target.iterdir(), MAX_DIR_ENTRIES + 1))
    if len(entries) > MAX_DIR_ENTRIES:
        raise ValueError("too many directory entries")
    paths = [path for child in sorted(entries) if child.is_dir() and not child.is_symlink()
             if (path := _wal(child)) is not None]
    if not 0 < len(paths) <= MAX_RUNS:
        raise ValueError(f"expected 1 to {MAX_RUNS} world logs, found {len(paths)}")
    return paths


@dataclass
class Audit:
    seats: set[str]
    max_latency: float
    messages: dict[str, Message] = field(default_factory=dict)
    tasks: dict[str, Task] = field(default_factory=dict)
    findings: list[dict[str, Any]] = field(default_factory=list)
    handoffs: list[dict[str, Any]] = field(default_factory=list)

    def finding(self, code: str, item: str, event: Event | None = None) -> None:
        self.findings.append({"code": code, "id": item, "seq": event.seq if event else None})

    def send(self, event: Event, data: dict[str, Any]) -> None:
        ident, target = data.get("id"), data.get("to")
        if not _valid_id(ident) or not isinstance(target, str) or target not in self.seats or target == event.seat:
            self.finding("invalid_send", "message", event)
        elif ident in self.messages:
            self.finding("duplicate_send", ident, event)
        else:
            self.messages[ident] = Message(event, target)

    def receive(self, event: Event, data: dict[str, Any]) -> None:
        ids = data.get("ids")
        if not _id_list(ids) or not ids:
            self.finding("invalid_receive", "message", event)
            return
        for ident in ids:
            message = self.messages.get(ident)
            if message is None:
                self.finding("receive_before_send", ident, event)
            elif message.target != event.seat:
                self.finding("wrong_recipient", ident, event)
            elif message.received is not None:
                self.finding("duplicate_receive", ident, event)
            else:
                message.received = event

    def add_task(self, event: Event, data: dict[str, Any]) -> None:
        ident, needs, owner = data.get("id"), data.get("needs"), data.get("owner")
        if not _valid_id(ident) or not _id_list(needs) or (
            owner is not None and (not isinstance(owner, str) or owner not in self.seats)
        ):
            self.finding("invalid_task", "task", event)
        elif ident in self.tasks:
            self.finding("duplicate_task", ident, event)
        else:
            for need in needs:
                if need not in self.tasks:
                    self.finding("undeclared_dependency", f"{need}->{ident}", event)
            self.tasks[ident] = Task(event, owner, tuple(needs))

    def advance_task(self, kind: str, event: Event, data: dict[str, Any]) -> None:
        ident = data.get("id")
        if not _valid_id(ident):
            self.finding("invalid_task", "task", event)
            return
        task = self.tasks.get(ident)
        if task is None:
            self.finding("task_event_before_add", ident, event)
            return
        if task.owner is not None and task.owner != event.seat:
            self.finding("wrong_task_owner", ident, event)
            return
        if kind == "task_claim":
            if task.claimed is not None:
                self.finding("duplicate_claim", ident, event)
            else:
                task.claimed = event
        elif task.done is not None:
            self.finding("duplicate_completion", ident, event)
        elif task.claimed is None or task.claimed.seat != event.seat:
            self.finding("completion_without_claim", ident, event)
        else:
            task.done = event

    def pair(self, kind: str, ident: str, source: Event | None, target: Event | None,
             from_seat: str | None, to_seat: str | None, ready_ts: float | None = None) -> None:
        delay = None
        if source is None or target is None:
            status = "incomplete"
        elif source.seq >= target.seq or source.ts > target.ts or (ready_ts is not None and ready_ts > target.ts):
            status = "out_of_order"
        else:
            delay = round(target.ts - (source.ts if ready_ts is None else ready_ts), 6)
            status = "late" if delay > self.max_latency else "complete"
        self.handoffs.append({
            "kind": kind, "id": ident, "from_seat": from_seat, "to_seat": to_seat,
            "source_seq": source.seq if source else None, "target_seq": target.seq if target else None,
            "latency_start_ts": ready_ts if ready_ts is not None else source.ts if source else None,
            "latency_sec": delay, "status": status,
        })
        if status != "complete":
            self.finding(f"{kind}_{status}", ident, target or source)

    def finish_tasks(self, required: Sequence[str]) -> None:
        for ident in required:
            if ident not in self.tasks:
                self.finding("required_task_missing", ident)
        for ident, task in self.tasks.items():
            if task.done is None:
                self.finding("task_incomplete", ident, task.claimed or task.added)
            receiver = task.claimed.seat if task.claimed else task.owner
            if not task.needs and task.added.seat is not None and task.added.seat != receiver and receiver is not None:
                self.pair("assignment", ident, task.added, task.claimed, task.added.seat, receiver)
            dependencies = [self.tasks.get(need) for need in task.needs]
            ready = max((dep.done.ts for dep in dependencies if dep and dep.done), default=task.added.ts)
            ready = max(ready, task.added.ts)
            for need, dep in zip(task.needs, dependencies, strict=True):
                edge = f"{need}->{ident}"
                done = dep.done if dep else None
                sender = done.seat if done else dep.owner if dep else None
                if sender is not None and sender == receiver:
                    if task.claimed and (done is None or done.seq >= task.claimed.seq):
                        self.finding("dependency_out_of_order", edge, task.claimed)
                else:
                    self.pair("dependency", edge, done, task.claimed, sender, receiver, ready)

    def finish(self, required: Sequence[str]) -> None:
        for ident, msg in self.messages.items():
            self.pair("message", ident, msg.sent, msg.received, msg.sent.seat, msg.target)
        self.finish_tasks(required)


def _timestamp(value: Any) -> float | None:
    if type(value) not in (int, float):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) and 0 <= number <= 1e15 else None


def _replay(audit: Audit, rows: Sequence[dict[str, Any]]) -> None:
    assert len(rows) <= MAX_ROWS
    previous = 0.0
    for row in rows:
        seat, kind, data = row["seat"], row["kind"], row["data"]
        ts = _timestamp(row["ts"])
        event = Event(row["seq"], ts if ts is not None else previous, seat)
        if ts is None or ts < previous:
            audit.finding("invalid_timestamp", "world", event)
        if ts is not None:
            previous = max(previous, ts)
        if seat not in audit.seats and not (seat is None and kind == "task_add"):
            if kind in ("send", "recv", "task_add", "task_claim", "task_done"):
                audit.finding("unknown_seat", "world", event)
            continue
        if kind == "send":
            audit.send(event, data)
        elif kind == "recv":
            audit.receive(event, data)
        elif kind == "task_add":
            audit.add_task(event, data)
        elif kind in ("task_claim", "task_done"):
            audit.advance_task(kind, event, data)


def audit_run(path: Path, max_latency: float, required: Sequence[str] = ()) -> dict[str, Any]:
    assert isinstance(path, Path) and math.isfinite(max_latency) and max_latency >= 0
    assert all(_valid_id(item) for item in required)
    try:
        rows, chain_error = read_chain(path)
    except (ValueError, OverflowError):
        rows, chain_error = [], "invalid row encoding"
    started = rows[0]["data"] if rows and rows[0]["kind"] == "world_started" else {}
    mode, seats = started.get("mode"), started.get("seats")
    mode = mode if isinstance(mode, str) else None
    task_name = started.get("task")
    roster = seats if _id_list(seats) else []
    valid_roster = 0 < len(roster) <= MAX_SEATS
    valid_roster = valid_roster and (len(roster) == 1 if mode == "solo" else len(roster) >= 2)
    audit = Audit(set(roster) if valid_roster else set(), max_latency)
    if chain_error:
        audit.finding("chain_invalid", "world")
    if not valid_roster or mode not in ("team", "silent", "solo"):
        audit.finding("invalid_world_start", "world")
    if not rows or rows[-1]["kind"] != "world_closed":
        audit.finding("world_not_closed", "world")
    if any(row["kind"] == "world_closed" for row in rows[:-1]) or any(
        row["kind"] == "world_started" for row in rows[1:]
    ):
        audit.finding("invalid_world_order", "world")
    if valid_roster and mode == "team":
        _replay(audit, rows)
        audit.finish(required)
        if not audit.handoffs:
            audit.finding("no_handoffs_observed", "world")
    status = "fail" if audit.findings else "pass" if mode == "team" else "not_applicable"
    return {"path": str(path), "task": task_name if isinstance(task_name, str) else None, "mode": mode,
            "chain_ok": not chain_error, "chain_error": chain_error, "status": status,
            "ok": status != "fail", "handoffs": audit.handoffs, "findings": audit.findings}


def build_report(target: Path, max_latency: float = DEFAULT_MAX_LATENCY_SEC,
                 required: Sequence[str] = ()) -> dict[str, Any]:
    if (not math.isfinite(max_latency) or max_latency < 0 or len(required) > MAX_ROWS
        or not all(_valid_id(item) for item in required)):
        raise ValueError("invalid latency budget or required task ID")
    runs = [audit_run(path, max_latency, required) for path in _discover(target)]
    handoff_count = sum(len(run["handoffs"]) for run in runs)
    complete_count = sum(item["status"] == "complete" for run in runs for item in run["handoffs"])
    finding_count = sum(len(run["findings"]) for run in runs)
    return {"schema": SCHEMA, "ok": finding_count == 0, "max_latency_sec": max_latency,
            "run_count": len(runs), "passed_runs": sum(run["status"] == "pass" for run in runs),
            "failed_runs": sum(run["status"] == "fail" for run in runs),
            "not_applicable_runs": sum(run["status"] == "not_applicable" for run in runs),
            "handoff_count": handoff_count, "finding_count": finding_count,
            "complete_handoffs": complete_count,
            "runs": runs}


def format_text(report: dict[str, Any]) -> str:
    lines = [f"Handoff audit: {report['run_count']} runs, {report['handoff_count']} handoffs, "
             f"{report['finding_count']} findings (limit {report['max_latency_sec']} s)"]
    for run in report["runs"]:
        lines.append(f"{run['status'].upper()} {run['path']}")
        for item in run["handoffs"]:
            lines.append(f"  {item['kind']} {item['id']} {item['from_seat']} -> {item['to_seat']} "
                         f"{item['status']} latency_sec={item['latency_sec']}")
        for finding in run["findings"]:
            lines.append(f"  {finding['code']} id={finding['id']} seq={finding['seq']}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.target, args.max_latency_sec, args.require_task)
        text = (canon(report) if args.json else format_text(report)) + "\n"
        if args.out is not None:
            if any(args.out.resolve() == Path(run["path"]).resolve() for run in report["runs"]):
                raise ValueError("output must not overwrite world logs")
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
        raise AssertionError("unreachable") from exc
    print(text, end="")
    return int(args.strict and not report["ok"])


FixtureEvent = tuple[float, str, str | None, dict[str, Any]]


def _fixture(root: Path, events: Sequence[FixtureEvent], mode: str = "team") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    seats = ["a", "b"] if mode != "solo" else ["solo"]
    start: FixtureEvent = (1.0, "world_started", None, {"task": "sample", "mode": mode, "seats": seats})
    end: FixtureEvent = (30.0, "world_closed", None, {})
    rows = []
    prev = GENESIS
    for seq, (ts, kind, seat, data) in enumerate((start, *events, end), 1):
        row = make_row(prev, seq, ts, kind, seat, data)
        rows.append(canon(row))
        prev = row["entry_hash"]
    path = root / "events.jsonl"
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return path


def _scenario() -> list[FixtureEvent]:
    return [
        (2.0, "task_add", "a", {"id": "contract", "owner": "a", "needs": []}),
        (3.0, "task_add", "b", {"id": "worker", "owner": "b", "needs": ["contract"]}),
        (4.0, "task_claim", "a", {"id": "contract"}),
        (5.0, "task_done", "a", {"id": "contract"}),
        (6.0, "send", "a", {"id": "m1", "to": "b", "kind": "note", "text": "ready"}),
        (7.0, "recv", "b", {"ids": ["m1"]}),
        (8.0, "task_claim", "b", {"id": "worker"}),
        (9.0, "task_done", "b", {"id": "worker"}),
    ]


def _dst_faults(root: Path, events: list[FixtureEvent]) -> None:
    faults = (
        ("drop-message", [event for event in events if event[1] != "recv"], "message_incomplete"),
        ("early-receive", [*events[:4], (5.5, "recv", "b", {"ids": ["m1"]}), *events[4:]], "receive_before_send"),
        ("wrong-seat", [*events[:5], (7.0, "recv", "a", {"ids": ["m1"]}), *events[6:]], "wrong_recipient"),
        ("duplicate", [*events[:6], events[5], *events[6:]], "duplicate_receive"),
        ("drop-done", events[:-1], "task_incomplete"),
        ("early-claim", [*events[:3], (4.5, "task_claim", "b", {"id": "worker"}), *events[3:6], events[-1]],
         "dependency_out_of_order"),
        ("clock", [*events[:5], (5.5, "recv", "b", {"ids": ["m1"]}), *events[6:]], "invalid_timestamp"),
    )
    for name, changed, expected in faults:
        path = _fixture(root / name, changed)
        report = audit_run(path, 3.0)
        assert not report["ok"] and report["chain_ok"], name
        assert expected in {item["code"] for item in report["findings"]}, name
    corrupt = _fixture(root / "corrupt", events)
    corrupt.write_bytes(corrupt.read_bytes() + b"bad\n")
    assert not audit_run(corrupt, 3.0)["chain_ok"]
    open_run = _fixture(root / "open", events)
    open_run.write_bytes(b"\n".join(open_run.read_bytes().splitlines()[:-1]) + b"\n")
    assert "world_not_closed" in {item["code"] for item in audit_run(open_run, 3.0)["findings"]}


def _dst_seeded(root: Path) -> None:
    rng = Random(20261206)
    for seed in range(12):
        sent = rng.randint(2, 10)
        delay = rng.randint(0, 8)
        events: list[FixtureEvent] = [
            (float(sent), "send", "a", {"id": "m1", "to": "b"}),
            (float(sent), "send", "b", {"id": "m2", "to": "a"}),
            (float(sent + delay), "recv", "a", {"ids": ["m2"]}),
            (float(sent + delay), "recv", "b", {"ids": ["m1"]}),
        ]
        path = _fixture(root / str(seed), events)
        report = audit_run(path, float(delay))
        assert report["ok"]
        assert [(row["id"], row["latency_sec"]) for row in report["handoffs"]] == [
            ("m1", float(delay)), ("m2", float(delay)),
        ]
        dropped = rng.randrange(2)
        del events[2 + dropped]
        report = audit_run(_fixture(root / str(seed), events), float(delay))
        assert not report["ok"]
        incomplete = [row["id"] for row in report["handoffs"] if row["status"] == "incomplete"]
        assert incomplete == ["m2" if dropped == 0 else "m1"]


def _dst_cli(root: Path, target: Path) -> None:
    stream = io.StringIO()
    with redirect_stdout(stream):
        try:
            main(["--help"])
        except SystemExit as exc:
            assert exc.code == 0
        else:
            raise AssertionError("expected help exit")
    assert "--max-latency-sec" in stream.getvalue()
    out = root / "report.json"
    args = [str(target), "--json", "--strict", "--max-latency-sec", "3", "--require-task", "worker"]
    stream = io.StringIO()
    with redirect_stdout(stream):
        assert main([*args, "--out", str(out)]) == 0
    assert stream.getvalue() == out.read_text(encoding="utf-8")
    assert json.loads(stream.getvalue())["ok"]
    for strict in (False, True):
        stream = io.StringIO()
        with redirect_stdout(stream):
            assert main([str(target), "--json", "--max-latency-sec", "2", *(["--strict"] if strict else [])]) == int(strict)
        assert not json.loads(stream.getvalue())["ok"]
    with redirect_stdout(io.StringIO()) as text:
        assert main([str(target)]) == 0
    assert "latency_sec=3.0" in text.getvalue()
    for invalid in ("nan", "-1"):
        with redirect_stderr(io.StringIO()):
            try:
                main([str(target), "--max-latency-sec", invalid])
            except SystemExit as exc:
                assert exc.code == 2
            else:
                raise AssertionError("expected invalid budget exit")


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    events = _scenario()
    target = _fixture(root / "runs" / "good", events)
    _fixture(root / "runs" / "silent", [], "silent")
    _fixture(root / "runs" / "solo", [], "solo")
    report = build_report(root / "runs", 3.0, ("worker",))
    assert report["ok"] and report["run_count"] == 3 and report["not_applicable_runs"] == 2
    assert report["complete_handoffs"] == report["handoff_count"] == 2
    good = audit_run(target, 3.0)
    assert [(item["kind"], item["latency_sec"]) for item in good["handoffs"]] == [("message", 1.0), ("dependency", 3.0)]
    assert good == audit_run(target, 3.0)
    missing = audit_run(target, 3.0, ("absent",))
    assert [item["code"] for item in missing["findings"]] == ["required_task_missing"]
    empty = _fixture(root / "empty-team", [])
    assert not audit_run(empty, 3.0)["ok"]
    _dst_faults(root, events)
    _dst_seeded(root / "seeded")
    _dst_cli(root, target)


if __name__ == "__main__":
    raise SystemExit(main())
