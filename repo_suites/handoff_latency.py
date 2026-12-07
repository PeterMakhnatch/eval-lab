from __future__ import annotations

import argparse
import io
import json
import math
import random
import sqlite3
import statistics
from collections.abc import Iterable, Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from itertools import groupby
from pathlib import Path
from typing import Any, NamedTuple, TypeGuard

from . import store
from .rt_common import canon
from .rt_coord import MAX_MESSAGES

MAX_EVENTS = 250_000
DEFAULT_MAX_DELAY_SEC = 60.0
DEFAULT_MAX_DROP_RATE = 0.0
Pair = tuple[str, str]
Event = tuple[str, int, float, str, str, str, int]


class Message(NamedTuple):
    pair: Pair
    ts: float
    size: int


@dataclass
class PairStats:
    sent: int = 0
    payload_bytes: int = 0
    delivered_bytes: int = 0
    delays: list[float] = field(default_factory=list)

    def send(self, size: int) -> None:
        assert 0 <= size <= 8192
        self.sent += 1
        self.payload_bytes += size

    def receive(self, size: int, delay: float) -> None:
        assert 0 <= size <= 8192 and math.isfinite(delay) and delay >= 0
        assert len(self.delays) < self.sent
        self.delivered_bytes += size
        self.delays.append(delay)
        assert self.delivered_bytes <= self.payload_bytes

    def report(self, pair: Pair, max_delay_sec: float, max_drop_rate: float) -> dict[str, Any]:
        assert 0 <= len(self.delays) <= self.sent <= MAX_EVENTS and self.sent > 0
        delays = sorted(self.delays)
        delivered = len(delays)
        dropped = self.sent - delivered
        drop_rate = dropped / self.sent
        max_delay = delays[-1] if delays else None
        return {
            "from_seat": pair[0], "to_seat": pair[1],
            "sent": self.sent, "delivered": delivered, "dropped": dropped,
            "drop_rate": drop_rate, "payload_bytes": self.payload_bytes,
            "mean_payload_bytes": self.payload_bytes / self.sent,
            "delivered_payload_bytes": self.delivered_bytes,
            "mean_delay_sec": statistics.fmean(delays) if delays else None,
            "median_delay_sec": statistics.median(delays) if delays else None,
            "p95_delay_sec": delays[(95 * delivered + 99) // 100 - 1] if delays else None,
            "max_delay_sec": max_delay,
            "ok": drop_rate <= max_drop_rate and (max_delay is None or max_delay <= max_delay_sec),
        }


def _validate(max_delay_sec: float, max_drop_rate: float, filters: Mapping[str, str | None]) -> None:
    if (type(max_delay_sec) not in (int, float) or not math.isfinite(max_delay_sec)
            or max_delay_sec < 0):
        raise ValueError("max delay must be finite and nonnegative")
    if (type(max_drop_rate) not in (int, float) or not math.isfinite(max_drop_rate)
            or not 0 <= max_drop_rate <= 1):
        raise ValueError("max drop rate must be between 0 and 1")
    for name, value in filters.items():
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError(f"{name} filter must be non-empty")


def _events(conn: sqlite3.Connection, filters: Mapping[str, str | None]) -> sqlite3.Cursor:
    sql = """
        SELECT e.run_key,e.seq,e.ts,e.seat,e.kind,e.detail_json,r.chain_ok
        FROM events e JOIN runs r ON r.run_key=e.run_key
        WHERE e.kind IN ('send','recv')
        AND (:task IS NULL OR r.task=:task)
        AND (:mode IS NULL OR r.mode=:mode)
        AND (:run IS NULL OR r.run_key=:run)
        ORDER BY e.run_key,e.seq LIMIT :limit
    """
    return conn.execute(sql, {**filters, "limit": MAX_EVENTS + 1})

def _nonempty(value: Any) -> TypeGuard[str]:
    return isinstance(value, str) and bool(value.strip())


def _decode(row: Event) -> dict[str, Any]:
    key, seq, ts, seat, _, raw, _ = row
    if not _nonempty(key) or type(seq) is not int or seq <= 0 or not _nonempty(seat):
        raise ValueError("invalid handoff event identity")
    if type(ts) not in (int, float) or not math.isfinite(ts):
        raise ValueError(f"invalid handoff timestamp: {key}:{seq}")
    if not isinstance(raw, str):
        raise ValueError(f"invalid handoff detail: {key}:{seq}")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(f"invalid handoff detail: {key}:{seq}")
    return data


def _send(row: Event, data: dict[str, Any], messages: dict[str, Message],
          pairs: dict[Pair, PairStats]) -> None:
    key, seq, ts, seat, _, _, _ = row
    ident, target, text = data.get("id"), data.get("to"), data.get("text")
    if (not _nonempty(ident) or ident in messages or not _nonempty(target)
            or target == seat or not isinstance(text, str)):
        raise ValueError(f"invalid or duplicate send: {key}:{seq}")
    size = len(text.encode("utf-8"))
    if size > 8192:
        raise ValueError(f"oversize message: {key}:{seq}")
    pair = (seat, target)
    messages[ident] = Message(pair, ts, size)
    stats = pairs.get(pair)
    if stats is None:
        stats = PairStats()
        pairs[pair] = stats
    stats.send(size)


def _receive(row: Event, data: dict[str, Any], messages: dict[str, Message],
             received: set[str], pairs: dict[Pair, PairStats]) -> None:
    key, seq, ts, seat, _, _, _ = row
    ids = data.get("ids")
    if not isinstance(ids, list) or not 0 < len(ids) <= MAX_MESSAGES:
        raise ValueError(f"invalid receive batch: {key}:{seq}")
    for ident in ids:
        if not _nonempty(ident) or ident not in messages or ident in received:
            raise ValueError(f"unmatched or duplicate receive: {key}:{seq}")
        message = messages[ident]
        delay = round(ts - message.ts, 6)
        if seat != message.pair[1] or ts < message.ts or not math.isfinite(delay):
            raise ValueError(f"invalid receive recipient or time: {key}:{seq}")
        pairs[message.pair].receive(message.size, delay)
        received.add(ident)
    assert len(received) <= len(messages) <= MAX_EVENTS


def _collect(rows: Iterable[Event]) -> tuple[dict[Pair, PairStats], int, int, int]:
    pairs: dict[Pair, PairStats] = {}
    event_count = run_count = invalid_runs = 0
    for _, group in groupby(rows, key=lambda row: row[0]):
        messages: dict[str, Message] = {}
        received: set[str] = set()
        valid = False
        for row in group:
            event_count += 1
            if event_count > MAX_EVENTS:
                raise ValueError("handoff event limit exceeded; narrow the task, mode or run filter")
            if row[-1] != 1:
                continue
            valid = True
            data = _decode(row)
            if row[4] == "send":
                _send(row, data, messages, pairs)
            else:
                assert row[4] == "recv"
                _receive(row, data, messages, received, pairs)
        run_count += int(valid)
        invalid_runs += int(not valid)
    assert sum(row.sent for row in pairs.values()) <= event_count <= MAX_EVENTS
    return pairs, event_count, run_count, invalid_runs


def analyze_handoffs(
    db_path: Path, task_filter: str | None = None, mode_filter: str | None = None,
    run_filter: str | None = None, max_delay_sec: float = DEFAULT_MAX_DELAY_SEC,
    max_drop_rate: float = DEFAULT_MAX_DROP_RATE,
) -> dict[str, Any]:
    assert isinstance(db_path, Path)
    filters = {"task": task_filter, "mode": mode_filter, "run": run_filter}
    _validate(max_delay_sec, max_drop_rate, filters)
    with closing(store._readonly(db_path)) as conn:
        pairs, event_count, run_count, invalid_runs = _collect(_events(conn, filters))
    reports = [stats.report(pair, max_delay_sec, max_drop_rate) for pair, stats in sorted(pairs.items())]
    sent = sum(row["sent"] for row in reports)
    delivered = sum(row["delivered"] for row in reports)
    assert 0 <= delivered <= sent <= event_count
    return {
        "db": str(db_path), "filters": filters, "max_delay_sec": max_delay_sec,
        "max_drop_rate": max_drop_rate, "run_count": run_count, "invalid_run_count": invalid_runs,
        "event_count": event_count, "pair_count": len(reports), "pairs": reports,
        "sent": sent, "delivered": delivered, "dropped": sent - delivered,
        "drop_rate": (sent - delivered) / sent if sent else None,
        "payload_bytes": sum(row["payload_bytes"] for row in reports),
        "ok": bool(sent) and not invalid_runs and all(row["ok"] for row in reports),
    }


def _number(value: float | None) -> str:
    return "unmeasured" if value is None else f"{value:.6g}"


def format_text(report: Mapping[str, Any]) -> str:
    lines = [
        "Repo suites handoff latency",
        "Delay is send to inbox read; drop means no matching read in the observed log.",
        f"Runs with events: {report['run_count']}; invalid runs excluded: {report['invalid_run_count']}",
        f"Limits: max delay {report['max_delay_sec']} s; max drop rate {report['max_drop_rate']}",
        f"Sent {report['sent']}; delivered {report['delivered']}; dropped {report['dropped']}; "
        f"drop rate {_number(report['drop_rate'])}; payload bytes {report['payload_bytes']}",
    ]
    for row in report["pairs"]:
        status = "PASS" if row["ok"] else "FAIL"
        lines.append(
            f"{status} {row['from_seat']} -> {row['to_seat']}: "
            f"sent={row['sent']} delivered={row['delivered']} dropped={row['dropped']} "
            f"drop_rate={_number(row['drop_rate'])} payload_bytes={row['payload_bytes']} "
            f"mean_payload_bytes={_number(row['mean_payload_bytes'])} "
            f"mean_delay_s={_number(row['mean_delay_sec'])} median_delay_s={_number(row['median_delay_sec'])} "
            f"p95_delay_s={_number(row['p95_delay_sec'])} max_delay_s={_number(row['max_delay_sec'])}"
        )
    lines.append(f"ok={report['ok']}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.handoff_latency",
        description="Report directed seat-pair send-to-inbox-read delays, UTF-8 payload bytes and unread rates.",
    )
    parser.add_argument("--db", required=True, type=Path, help="repo_suites store database")
    parser.add_argument("--task")
    parser.add_argument("--mode")
    parser.add_argument("--run", help="exact run key")
    parser.add_argument("--max-delay-sec", type=float, default=DEFAULT_MAX_DELAY_SEC)
    parser.add_argument("--max-drop-rate", type=float, default=DEFAULT_MAX_DROP_RATE)
    parser.add_argument("--strict", action="store_true", help="exit 1 if limits or evidence requirements fail")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--out", type=Path)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = analyze_handoffs(args.db, args.task, args.mode, args.run, args.max_delay_sec, args.max_drop_rate)
        text = canon(report) if args.json else format_text(report)
        if args.out is not None:
            if args.out.resolve() == args.db.resolve() or (args.out.exists() and args.out.samefile(args.db)):
                raise ValueError("--out must not overwrite the database")
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    if args.out is None:
        print(text)
    return int(args.strict and not report["ok"])


def _dst_seed(db: Path, seed: int) -> None:
    rng = random.Random(seed)
    rows = []
    runs = [("clean", "api", "team", 1), ("fault", "api", "team-guard", 1),
            ("bad-chain", "queue", "team", 0), ("empty", "queue", "solo", 1)]
    for key, _, _, chain_ok in runs[:3]:
        scheduled = [(0, "a", "send", {"id": "m1", "to": "b", "text": "abc", "kind": "note"}),
                     (1, "a", "send", {"id": "m2", "to": "b", "text": "é", "kind": "note"}),
                     (1, "a", "send", {"id": "m3", "to": "c", "text": "é", "kind": "note"}),
                     (2, "b", "send", {"id": "m4", "to": "a", "text": "", "kind": "note"}),
                     (4, "a", "recv", {"ids": ["m4"]})]
        if key == "fault":
            scheduled.append((103, "b", "recv", {"ids": ["m1"]}))
        else:
            scheduled.extend(((3, "b", "recv", {"ids": ["m1", "m2"]}),
                              (5, "c", "recv", {"ids": ["m3"]})))
        start = rng.randint(10_000, 20_000)
        for seq, (tick, seat, kind, detail) in enumerate(sorted(scheduled, key=lambda event: event[0]), 1):
            rows.append((key, seq, start + tick, tick, seat, kind, canon(detail)))
        assert chain_ok in (0, 1)
    rng.shuffle(rows)
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
        conn.executemany("INSERT INTO runs(run_key,task,mode,chain_ok) VALUES (?,?,?,?)", runs)
        conn.executemany("INSERT INTO events VALUES (?,?,?,?,?,?,?)", rows)


def _dst_metrics(db: Path) -> None:
    clean = analyze_handoffs(db, run_filter="clean")
    assert clean["ok"] and clean["sent"] == clean["delivered"] == 4
    assert clean["pair_count"] == 3 and clean["payload_bytes"] == 7
    left, broadcast, reverse = clean["pairs"]
    assert (left["from_seat"], left["to_seat"]) == ("a", "b")
    assert left["mean_delay_sec"] == left["median_delay_sec"] == 2.5
    assert left["p95_delay_sec"] == left["max_delay_sec"] == 3
    assert left["mean_payload_bytes"] == 2.5 and left["delivered_payload_bytes"] == 5
    assert broadcast["max_delay_sec"] == 4 and broadcast["payload_bytes"] == 2
    assert reverse["max_delay_sec"] == 2 and reverse["payload_bytes"] == 0
    fault = analyze_handoffs(db, mode_filter="team-guard")
    assert not fault["ok"] and fault["sent"] == 4 and fault["delivered"] == 2
    left, missing, reverse = fault["pairs"]
    assert left["max_delay_sec"] == 103 and left["drop_rate"] == 0.5 and left["delivered_payload_bytes"] == 3
    assert missing["drop_rate"] == 1 and missing["mean_delay_sec"] is None and missing["p95_delay_sec"] is None
    assert reverse["ok"] and fault["drop_rate"] == 0.5
    both = analyze_handoffs(db, task_filter="api")
    assert both["sent"] == 8 and both["delivered"] == 6 and both["run_count"] == 2
    assert both["pairs"][0]["mean_delay_sec"] == 36 and both["pairs"][0]["drop_rate"] == 0.25
    assert not analyze_handoffs(db, run_filter="fault", max_delay_sec=102, max_drop_rate=1)["ok"]
    assert not analyze_handoffs(db, run_filter="fault", max_delay_sec=103, max_drop_rate=0.9)["ok"]
    assert analyze_handoffs(db, run_filter="fault", max_delay_sec=103, max_drop_rate=1)["ok"]
    all_runs = analyze_handoffs(db)
    assert all_runs["invalid_run_count"] == 1 and all_runs["sent"] == 8
    assert not analyze_handoffs(db, max_delay_sec=103, max_drop_rate=1)["ok"]
    empty = analyze_handoffs(db, mode_filter="solo")
    assert not empty["ok"] and empty["drop_rate"] is None and not empty["pairs"]


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, out.getvalue(), err.getvalue()


def _dst_cli(root: Path, db: Path) -> None:
    code, out, err = _capture(("--help",))
    assert code == 0 and "--strict" in out and "--max-delay-sec" in out and not err
    base = ("--db", str(db), "--json")
    clean_args = (*base, "--run", "clean", "--strict")
    code, out, err = _capture(clean_args)
    assert code == 0 and not err and out == canon(analyze_handoffs(db, run_filter="clean")) + "\n"
    target = root / "nested" / "handoff.json"
    assert _capture((*clean_args, "--out", str(target))) == (0, "", "")
    assert target.read_text(encoding="utf-8") == out
    fault_args = (*base, "--run", "fault")
    code, out, err = _capture((*fault_args, "--strict"))
    assert code == 1 and not err and not json.loads(out)["ok"]
    assert _capture(fault_args) == (0, out, "")
    assert _capture((*fault_args, "--strict", "--max-delay-sec", "103", "--max-drop-rate", "1"))[0] == 0
    code, out, err = _capture(("--db", str(db), "--run", "fault"))
    assert code == 0 and "FAIL a -> b" in out and "unmeasured" in out and not err
    assert _capture((*base, "--run", "empty", "--strict"))[0] == 1
    for flags in (("--max-delay-sec", "nan"), ("--max-delay-sec", "-1"), ("--max-drop-rate", "1.1"),
                  ("--task", ""), ("--out", str(db))):
        code, out, err = _capture((*base, *flags))
        assert code == 2 and not out and "error:" in err


def _dst_invalid(db: Path) -> None:
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("INSERT INTO runs(run_key,chain_ok) VALUES ('bad-recv',1)")
        conn.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?)",
                     ("bad-recv", 1, 10, 0, "b", "recv", canon({"ids": ["m1"]})))
    code, out, err = _capture(("--db", str(db), "--run", "bad-recv"))
    assert code == 2 and not out and "unmatched or duplicate receive" in err


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    import tempfile

    with tempfile.TemporaryDirectory(dir=root) as directory:
        work = Path(directory)
        db = work / "handoff.db"
        _dst_seed(db, 2026)
        original = db.read_bytes()
        _dst_metrics(db)
        _dst_cli(work, db)
        assert db.read_bytes() == original
        _dst_invalid(db)


if __name__ == "__main__":
    raise SystemExit(main())
