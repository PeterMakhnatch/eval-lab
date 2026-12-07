from __future__ import annotations

import argparse
import json
import random
from bisect import bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import rt_common, wal_verify
from .rt_common import canon

SCHEMA = 1
HUB = "<hub>"
DEFAULT_LIMIT = 5000
DEFAULT_MAX_VIOLATIONS = 200
MAX_LIMIT = 100_000
MAX_VIOLATIONS = 10_000
MAX_SKEW_MS = 86_400_000
MAX_REFS = 10_000
MAX_EDGES = 2_000_000
MAX_TS = 1e11
MAX_LABEL_CHARS = 120
CAUSAL_KINDS = frozenset(("send", "recv", "task_add", "task_claim", "task_done", "claim", "release"))
_TOTALS = ("checked", "ok_count", "violating_runs", "unreadable_runs", "violation_count", "skewed_pairs")
Key = tuple[str, ...]
Need = tuple[Key, str]
Entry = tuple[float, str, str | None, dict[str, Any]]


class EdgeLimitError(ValueError):
    pass


@dataclass(frozen=True)
class _Event:
    kind: str
    provides: Key | None = None
    requires: tuple[Need, ...] = ()
    consumes: bool = False
    malformed: bool = False


@dataclass
class _Bound:
    edges: int = 0
    low: int | None = None
    high: int | None = None


@dataclass
class _Analysis:
    seqs: list[int]
    streams: list[str]
    stamps: list[int | None]
    tolerance: int
    cap: int
    max_edges: int
    edges: int = 0
    total: int = 0
    counts: dict[str, int] = field(default_factory=dict)
    violations: list[dict[str, Any]] = field(default_factory=list)
    bounds: dict[tuple[str, str], _Bound] = field(default_factory=dict)

    def violate(
        self, code: str, effect: int, cause: int | None, relation: str, detail: str,
        delta: int | None = None,
    ) -> None:
        assert code and relation and detail and 0 <= effect < len(self.seqs)
        self.total += 1
        self.counts[code] = self.counts.get(code, 0) + 1
        if len(self.violations) >= self.cap:
            return
        self.violations.append({
            "code": code, "seq": self.seqs[effect], "seat": self.streams[effect],
            "cause_seq": None if cause is None else self.seqs[cause],
            "cause_seat": None if cause is None else self.streams[cause],
            "relation": relation, "delta_ms": delta, "detail": detail,
        })

    def edge(self, cause: int, effect: int, relation: str) -> None:
        assert 0 <= cause < effect < len(self.seqs)
        self.edges += 1
        if self.edges > self.max_edges:
            raise EdgeLimitError(f"causal edge count exceeds {self.max_edges}")
        before, after = self.stamps[cause], self.stamps[effect]
        if before is None or after is None:
            return
        delta = after - before
        left, right = self.streams[cause], self.streams[effect]
        if left == right:
            if relation == "seat_order" and delta < -self.tolerance:
                detail = f"{left} clock moved back {-delta} ms"
                self.violate("clock_regression", effect, cause, relation, detail, delta)
            return
        bound = self.bounds.setdefault((left, right) if left < right else (right, left), _Bound())
        bound.edges += 1
        if left < right:
            bound.high = delta if bound.high is None else min(bound.high, delta)
        else:
            bound.low = -delta if bound.low is None else max(bound.low, -delta)
        if delta < -self.tolerance:
            detail = f"{right} clock reads {-delta} ms before its cause on {left}"
            self.violate("timestamp_inversion", effect, cause, relation, detail, delta)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.causality_check",
        description="Detect clock skew and happens-before violations across seat event logs.",
    )
    parser.add_argument("--runs-dir", type=Path, required=True, help="run directory or tree of runs")
    parser.add_argument("--max-skew-ms", type=int, default=0, help="tolerated timestamp inversion")
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help="maximum runs to check")
    parser.add_argument("--max-violations", type=int, default=DEFAULT_MAX_VIOLATIONS,
                        help="violations listed per run; counts stay exact")
    parser.add_argument("--max-edges", type=int, default=MAX_EDGES, help="causal edges allowed per run")
    parser.add_argument("--strict", action="store_true", help="exit 1 unless every run is ok")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file")
    return parser


def _require(name: str, value: Any, low: int, high: int) -> None:
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{name} must be an integer from {low} to {high}")


def _stamp(value: Any) -> int | None:
    if type(value) not in (int, float) or not abs(value) < MAX_TS:
        return None
    return round(value * 1000)


def _strings(value: Any) -> list[str] | None:
    if not isinstance(value, list) or len(value) > MAX_REFS:
        return None
    if not all(isinstance(item, str) for item in value):
        return None
    return value


def _row_ok(row: Mapping[str, Any]) -> bool:
    seat = row.get("seat")
    return (
        type(row.get("seq")) is int and "ts" in row and isinstance(row.get("kind"), str)
        and isinstance(row.get("data"), dict) and (seat is None or isinstance(seat, str))
    )


def _event(row: Mapping[str, Any]) -> _Event:
    kind, seat, data = row["kind"], row["seat"], row["data"]
    ident, path = data.get("id"), data.get("path")
    if kind == "recv":
        ids = _strings(data.get("ids"))
        if ids is not None:
            return _Event(kind, requires=tuple((("msg", item), "message") for item in ids))
    elif kind == "task_add" and isinstance(ident, str):
        needs = _strings(data.get("needs", []))
        if needs is not None:
            wanted = tuple((("task_add", need), "task_need") for need in needs)
            return _Event(kind, ("task_add", ident), wanted)
    elif kind == "send" and isinstance(ident, str):
        return _Event(kind, ("msg", ident))
    elif kind == "task_claim" and isinstance(ident, str):
        return _Event(kind, ("task_claim", ident), ((("task_add", ident), "task_claim"),))
    elif kind == "task_done" and isinstance(ident, str):
        return _Event(kind, ("task_done", ident), ((("task_claim", ident), "task_done"),))
    elif kind == "claim" and isinstance(seat, str) and isinstance(path, str):
        return _Event(kind, ("claim", seat, path))
    elif kind == "release" and isinstance(seat, str) and isinstance(path, str):
        return _Event(kind, requires=((("claim", seat, path), "claim_release"),), consumes=True)
    return _Event(kind, malformed=kind in CAUSAL_KINDS)


def _index(
    events: Sequence[_Event],
) -> tuple[dict[Key, list[int]], dict[str, tuple[str, ...]], int | None]:
    providers: dict[Key, list[int]] = {}
    needs: dict[str, tuple[str, ...]] = {}
    start: int | None = None
    for at, event in enumerate(events):
        if event.kind == "world_started" and start is None:
            start = at
        if event.provides is None:
            continue
        providers.setdefault(event.provides, []).append(at)
        if event.kind == "task_add":
            needs.setdefault(event.provides[1], tuple(key[1] for key, _ in event.requires))
    return providers, needs, start


def _resolve(
    state: _Analysis, providers: Mapping[Key, Sequence[int]], latest: dict[Key, int],
    at: int, need: Need, consumes: bool,
) -> None:
    key, relation = need
    cause = latest.pop(key, None) if consumes else latest.get(key)
    if cause is not None:
        state.edge(cause, at, relation)
        return
    label = " ".join(key)[:MAX_LABEL_CHARS]
    known = () if consumes else providers.get(key, ())
    spot = bisect_right(known, at)
    if spot < len(known):
        detail = f"{label} is caused only later at seq {state.seqs[known[spot]]}"
        state.violate("effect_before_cause", at, known[spot], relation, detail)
    else:
        state.violate("missing_cause", at, None, relation, f"no earlier cause for {label}")


def _order_checks(state: _Analysis, at: int, start: int | None, closed: int | None) -> None:
    if state.stamps[at] is None:
        state.violate("bad_timestamp", at, None, "timestamp", "ts is not a finite number of seconds")
    if start is not None and at < start:
        state.violate("event_before_start", at, start, "world_start", "event precedes world_started")
    if closed is not None:
        state.violate("event_after_close", at, closed, "world_close", "event follows world_closed")


def _scan(events: Sequence[_Event], state: _Analysis) -> None:
    assert len(events) == len(state.seqs) == len(state.streams) == len(state.stamps)
    providers, needs, start = _index(events)
    latest: dict[Key, int] = {}
    last: dict[str, int] = {}
    closed: int | None = None
    for at, event in enumerate(events):
        stream = state.streams[at]
        _order_checks(state, at, start, closed)
        if stream in last:
            state.edge(last[stream], at, "seat_order")
        elif start is not None and start < at:
            state.edge(start, at, "world_start")
        if event.kind == "world_closed" and closed is None:
            closed = at
            for other, prior in last.items():
                if other != stream:
                    state.edge(prior, at, "world_close")
        last[stream] = at
        if event.malformed:
            state.violate("malformed_event", at, None, "event", f"{event.kind} has malformed causal fields")
            continue
        wanted = event.requires
        if event.kind == "task_claim" and event.provides is not None:
            unmet = needs.get(event.provides[1], ())
            wanted += tuple((("task_done", need), "needs_met") for need in unmet)
        for need in wanted:
            _resolve(state, providers, latest, at, need, event.consumes)
        if event.provides is not None:
            latest[event.provides] = at


def _skew_rows(state: _Analysis) -> list[dict[str, Any]]:
    rows = []
    for (left, right), bound in sorted(state.bounds.items()):
        low, high = bound.low, bound.high
        skew = max(0, low or 0, -(high or 0))
        consistent = low is None or high is None or low <= high
        lagging = None
        if consistent and low is not None and low > 0:
            lagging = left
        elif consistent and high is not None and high < 0:
            lagging = right
        rows.append({
            "a": left, "b": right, "edges": bound.edges, "offset_min_ms": low, "offset_max_ms": high,
            "skew_ms": skew, "skewed": skew > state.tolerance, "consistent": consistent,
            "lagging": lagging,
        })
    return rows


def check_rows(
    rows: Sequence[Mapping[str, Any]], max_skew_ms: int = 0,
    max_violations: int = DEFAULT_MAX_VIOLATIONS, max_edges: int = MAX_EDGES,
) -> dict[str, Any]:
    _require("max_skew_ms", max_skew_ms, 0, MAX_SKEW_MS)
    _require("max_violations", max_violations, 1, MAX_VIOLATIONS)
    _require("max_edges", max_edges, 1, MAX_EDGES)
    assert len(rows) <= rt_common.MAX_ROWS
    assert all(_row_ok(row) for row in rows)
    state = _Analysis(
        seqs=[row["seq"] for row in rows],
        streams=[HUB if row["seat"] is None else row["seat"] for row in rows],
        stamps=[_stamp(row["ts"]) for row in rows],
        tolerance=max_skew_ms, cap=max_violations, max_edges=max_edges,
    )
    _scan([_event(row) for row in rows], state)
    skew = _skew_rows(state)
    assert state.total == sum(state.counts.values()) >= len(state.violations)
    assert len(state.violations) == min(state.total, max_violations)
    return {
        "events": len(rows),
        "seats": sorted(set(state.streams)),
        "edges": state.edges,
        "violation_count": state.total,
        "violations_truncated": state.total > len(state.violations),
        "counts": dict(sorted(state.counts.items())),
        "skewed_pairs": sum(row["skewed"] for row in skew),
        "skew": skew,
        "violations": state.violations,
    }


def _run_report(run_dir: Path, max_skew_ms: int, max_violations: int, max_edges: int) -> dict[str, Any]:
    rows, chain_error, issues = wal_verify._read_wal(run_dir)
    error = issues[0]["detail"] if issues else ("" if rows else "event log is empty")
    assert bool(chain_error) <= bool(error)
    try:
        analysis = check_rows(rows, max_skew_ms, max_violations, max_edges)
    except EdgeLimitError as exc:
        error = error or str(exc)
        analysis = check_rows((), max_skew_ms, max_violations, max_edges)
    status = "unreadable" if error else "violations" if analysis["violation_count"] else "ok"
    return {"run": str(run_dir), "status": status, "error": error, **analysis}


def check_runs(
    runs_dir: Path, max_skew_ms: int = 0, limit: int = DEFAULT_LIMIT,
    max_violations: int = DEFAULT_MAX_VIOLATIONS, max_edges: int = MAX_EDGES,
) -> dict[str, Any]:
    assert isinstance(runs_dir, Path)
    _require("max_skew_ms", max_skew_ms, 0, MAX_SKEW_MS)
    _require("limit", limit, 1, MAX_LIMIT)
    _require("max_violations", max_violations, 1, MAX_VIOLATIONS)
    _require("max_edges", max_edges, 1, MAX_EDGES)
    run_dirs = sorted(wal_verify._discover_runs(runs_dir, limit), key=str)
    if not run_dirs:
        raise ValueError(f"no runs found under {runs_dir}")
    runs = [_run_report(run_dir, max_skew_ms, max_violations, max_edges) for run_dir in run_dirs]
    report = {
        "schema": SCHEMA,
        "max_skew_ms": max_skew_ms,
        "checked": len(runs),
        "ok_count": sum(run["status"] == "ok" for run in runs),
        "violating_runs": sum(run["violation_count"] > 0 for run in runs),
        "unreadable_runs": sum(run["status"] == "unreadable" for run in runs),
        "violation_count": sum(run["violation_count"] for run in runs),
        "skewed_pairs": sum(run["skewed_pairs"] for run in runs),
        "runs": runs,
    }
    assert 0 < report["checked"] <= limit
    assert report["ok_count"] + report["unreadable_runs"] <= report["checked"]
    assert report["ok_count"] + report["violating_runs"] <= report["checked"]
    return report


def format_text(report: Mapping[str, Any]) -> str:
    lines = [f"{key}: {report[key]}" for key in _TOTALS]
    for run in report["runs"]:
        name = run["run"]
        head = (
            f"{name}: status={run['status']} events={run['events']} seats={len(run['seats'])} "
            f"edges={run['edges']} violations={run['violation_count']}"
        )
        lines.append(head + (f" error={' '.join(run['error'].split())}" if run["error"] else ""))
        for pair in run["skew"]:
            if pair["skewed"]:
                lines.append(
                    f"{name}: clock_skew {pair['a']}~{pair['b']} skew_ms={pair['skew_ms']} "
                    f"lagging={pair['lagging'] or 'unknown'}"
                )
        for item in run["violations"]:
            detail = " ".join(f"{item['relation']}: {item['detail']}".split())
            lines.append(f"{name}: seq {item['seq']} {item['code']}: {detail}")
        hidden = run["violation_count"] - len(run["violations"])
        if hidden:
            lines.append(f"{name}: {hidden} more violations not listed")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = check_runs(
            args.runs_dir, args.max_skew_ms, args.limit, args.max_violations, args.max_edges
        )
        text = canon(report) if args.json else format_text(report)
        if args.out is None:
            print(text)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
    except (ValueError, OSError) as exc:
        parser.error(str(exc) or type(exc).__name__)
    return int(args.strict and report["ok_count"] != report["checked"])


_DST_SEATS = ("a", "b", "c")
_DST_EPOCH_MS = 1_700_000_000_000


def _dst_entries(seed: int, rounds: int = 6) -> list[Entry]:
    assert 0 < rounds <= 64
    rng = random.Random(seed)
    plan: list[tuple[str, str | None, dict[str, Any]]] = [("world_started", None, {"task": "dst"})]
    for step in range(rounds):
        needs = [f"t{step - 1}"] if step else []
        plan.append(("task_add", None, {"id": f"t{step}", "needs": needs, "owner": None}))
    for step in range(rounds):
        seat, peer = _DST_SEATS[step % 3], _DST_SEATS[(step + 1) % 3]
        path, task, message = f"src/{seat}/", f"t{step}", f"m{step + 1}"
        plan.extend((
            ("claim", seat, {"path": path}),
            ("task_claim", seat, {"id": task}),
            ("push", seat, {"paths": [path + "mod.py"]}),
            ("task_done", seat, {"id": task, "from": None, "result": {}}),
            ("send", seat, {"id": message, "to": peer, "kind": "note", "text": "done"}),
            ("release", seat, {"path": path}),
            ("recv", peer, {"ids": [message]}),
        ))
        if rng.random() < 0.5:
            data = {"route": "/coord/claim", "reason": "claim_conflict"}
            plan.append(("denied", rng.choice(_DST_SEATS), data))
    plan.append(("world_closed", None, {"refs": {}, "service": {}}))
    clock = _DST_EPOCH_MS
    entries: list[Entry] = []
    for kind, seat, data in plan:
        clock += rng.randrange(1, 40)
        entries.append((clock / 1000, kind, seat, data))
    return entries


def _dst_rows(entries: Sequence[Entry]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    prev = rt_common.GENESIS
    for seq, (ts, kind, seat, data) in enumerate(entries, start=1):
        rows.append(rt_common.make_row(prev, seq, ts, kind, seat, data))
        prev = rows[-1]["entry_hash"]
    return rows


def _dst_shift(entries: Sequence[Entry], seat: str, offset_ms: int) -> list[Entry]:
    return [
        ((round(ts * 1000) + offset_ms) / 1000 if who == seat else ts, kind, who, data)
        for ts, kind, who, data in entries
    ]


def _dst_find(entries: Sequence[Entry], kind: str, seat: str | None = None) -> int:
    return next(
        at for at, entry in enumerate(entries) if entry[1] == kind and seat in (None, entry[2])
    )


def _dst_single(entries: Sequence[Entry], code: str, relation: str) -> dict[str, Any]:
    report = check_rows(_dst_rows(entries))
    assert report["counts"] == {code: 1}, report["counts"]
    assert report["violations"][0]["relation"] == relation and report["skewed_pairs"] == 0
    return report["violations"][0]


def _dst_happy() -> None:
    for seed in range(8):
        rows = _dst_rows(_dst_entries(seed))
        report = check_rows(rows)
        assert rows == _dst_rows(_dst_entries(seed)) and canon(report) == canon(check_rows(rows))
        assert report["violation_count"] == 0 and report["counts"] == {} and not report["violations"]
        assert report["events"] == len(rows) < report["edges"]
        assert report["seats"] == [HUB, *_DST_SEATS] and report["skewed_pairs"] == 0
        assert len(report["skew"]) == 6
        assert all(pair["skew_ms"] == 0 and pair["consistent"] for pair in report["skew"])
        assert all(pair["lagging"] is None and pair["edges"] > 0 for pair in report["skew"])


def _dst_skew(entries: Sequence[Entry]) -> None:
    behind = _dst_rows(_dst_shift(entries, "b", -5000))
    report = check_rows(behind)
    assert set(report["counts"]) == {"timestamp_inversion"} and report["violation_count"] > 2
    assert all(
        item["seat"] == "b" and item["cause_seat"] != "b" and -5000 < item["delta_ms"] < 0
        for item in report["violations"]
    )
    flagged = {(pair["a"], pair["b"]): pair for pair in report["skew"] if pair["skewed"]}
    assert set(flagged) == {(HUB, "b"), ("a", "b")} and report["skewed_pairs"] == 2
    assert all(
        pair["lagging"] == "b" and pair["consistent"] and 4000 < pair["skew_ms"] < 5000
        for pair in flagged.values()
    )
    tolerant = check_rows(behind, max_skew_ms=5000)
    assert tolerant["violation_count"] == 0 and tolerant["skewed_pairs"] == 0
    assert [pair["skew_ms"] for pair in tolerant["skew"]] == [pair["skew_ms"] for pair in report["skew"]]
    ahead = check_rows(_dst_rows(_dst_shift(entries, "b", 5000)))
    assert set(ahead["counts"]) == {"timestamp_inversion"}
    assert all(item["cause_seat"] == "b" for item in ahead["violations"])
    lagging = {(pair["a"], pair["b"]): pair["lagging"] for pair in ahead["skew"] if pair["skewed"]}
    assert lagging == {(HUB, "b"): HUB, ("b", "c"): "c"}
    capped = check_rows(behind, max_violations=1)
    assert len(capped["violations"]) == 1 and capped["violations_truncated"]
    assert capped["violation_count"] == report["violation_count"] and not report["violations_truncated"]


def _dst_order_faults(entries: Sequence[Entry]) -> None:
    send, recv = _dst_find(entries, "send"), _dst_find(entries, "recv")
    assert send < recv
    early = [*entries[:send], entries[recv], *entries[send:recv], *entries[recv + 1:]]
    found = _dst_single(early, "effect_before_cause", "message")
    assert (found["seq"], found["cause_seq"]) == (send + 1, send + 2)
    assert (found["seat"], found["cause_seat"]) == ("b", "a")
    lost = _dst_single([*entries[:send], *entries[send + 1:]], "missing_cause", "message")
    assert lost["seq"] == recv and lost["cause_seq"] is None and "m1" in lost["detail"]
    release = _dst_find(entries, "release")
    twice = [*entries[:release + 1], *entries[release:]]
    assert _dst_single(twice, "missing_cause", "claim_release")["seq"] == release + 2
    done = _dst_find(entries, "task_done")
    unmet = _dst_single([*entries[:done], *entries[done + 1:]], "missing_cause", "needs_met")
    assert unmet["seat"] == "b" and "t0" in unmet["detail"]
    push = _dst_find(entries, "push", "a")
    ts, kind, seat, data = entries[push]
    stepped = [*entries[:push], (ts - 2.0, kind, seat, data), *entries[push + 1:]]
    regression = _dst_single(stepped, "clock_regression", "seat_order")
    assert regression["seq"] == push + 1 and -2040 < regression["delta_ms"] <= -1961
    assert check_rows(_dst_rows(stepped), max_skew_ms=2040)["violation_count"] == 0


def _dst_shape_faults(entries: Sequence[Entry]) -> None:
    bracket: list[Entry] = [
        (1.0, "denied", "a", {}), (2.0, "world_started", None, {}),
        (3.0, "world_closed", None, {}), (4.0, "denied", "a", {}),
    ]
    report = check_rows(_dst_rows(bracket))
    assert report["counts"] == {"event_after_close": 1, "event_before_start": 1}
    assert [(item["seq"], item["cause_seq"]) for item in report["violations"]] == [(1, 2), (4, 3)]
    drift: list[Entry] = [
        (10.0, "send", "a", {"id": "m1", "to": "b"}), (5.0, "recv", "b", {"ids": ["m1"]}),
        (6.0, "send", "b", {"id": "m2", "to": "a"}), (3.0, "recv", "a", {"ids": ["m2"]}),
    ]
    report = check_rows(_dst_rows(drift))
    assert report["counts"] == {"clock_regression": 1, "timestamp_inversion": 2}
    pair, = report["skew"]
    assert (pair["offset_min_ms"], pair["offset_max_ms"], pair["skew_ms"]) == (3000, -5000, 5000)
    assert pair["skewed"] and not pair["consistent"] and pair["lagging"] is None
    malformed: list[Entry] = [
        (1.0, "recv", "a", {"ids": "m1"}), (2.0, "task_add", None, {"id": "t0", "needs": [7]}),
        (3.0, "send", "a", {"id": 1}), (4.0, "release", None, {"path": "src/"}),
        (5.0, "task_add", None, {"id": "t1", "needs": ["t1"]}),
    ]
    report = check_rows(_dst_rows(malformed))
    assert report["counts"] == {"malformed_event": 4, "missing_cause": 1}
    rows = _dst_rows(entries)
    for value in ("soon", float("nan"), float("inf"), True, None, 1e12, 10**400):
        broken = [dict(row) for row in rows]
        broken[3]["ts"] = value
        report = check_rows(broken)
        assert report["counts"] == {"bad_timestamp": 1} and report["violations"][0]["seq"] == 4
        json.loads(canon(report))
    invalid: tuple[dict[str, Any], ...] = (
        {"max_skew_ms": -1}, {"max_skew_ms": 1.5}, {"max_violations": 0}, {"max_edges": 0},
    )
    for kwargs in invalid:
        try:
            check_rows(rows, **kwargs)
        except ValueError:
            continue
        raise AssertionError(kwargs)
    try:
        check_rows(rows, max_edges=3)
    except EdgeLimitError:
        return
    raise AssertionError("edge limit must fail closed")


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    entries = _dst_entries(11)
    _dst_happy()
    _dst_skew(entries)
    _dst_order_faults(entries)
    _dst_shape_faults(entries)
    args = build_parser().parse_args(["--runs-dir", str(root)])
    assert args.max_skew_ms == 0 and args.limit == DEFAULT_LIMIT and args.out is None
    assert args.max_violations == DEFAULT_MAX_VIOLATIONS and args.max_edges == MAX_EDGES
    assert not args.strict and not args.json


if __name__ == "__main__":
    raise SystemExit(main())
