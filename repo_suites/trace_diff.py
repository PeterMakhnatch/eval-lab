from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from . import analyze, store
from .rt_common import canon, read_chain

DEFAULT_MAX_EVENTS = 10_000
MAX_EVENTS = 200_000
_RUN_COLUMNS = ("run_key", "label", "path", "reward", "wall_seconds", "tokens_in", "tokens_out")
_METRICS = ("reward", "wall_seconds", "tokens_in", "tokens_out", "tokens_total")
_EVENT_FIELDS = ("seq", "offset_sec", "seat", "kind", "path_or_tool", "is_error")
Event = tuple[int, float | None, str | None, str, str | None, bool]


def _pair(a: Any, b: Any) -> dict[str, Any]:
    delta = b - a if a is not None and b is not None else None
    if isinstance(delta, float):
        delta = round(delta, 6)
    return {"a": a, "b": b, "delta": delta}


def _verdict(reward: Any) -> str | None:
    if reward is None:
        return None
    return "pass" if reward == 1 else "fail"


def _finite_float(value: Any, field: str) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid {field}: {value!r}") from exc
    if not math.isfinite(result):
        raise ValueError(f"invalid {field}: {value!r}")
    return result


def _listed_paths(detail: Mapping[str, Any]) -> list[str]:
    raw = detail.get("paths")
    if not isinstance(raw, list):
        return []
    return sorted({value.strip() for value in raw if isinstance(value, str) and value.strip()})


def _path_or_tool(detail: Mapping[str, Any]) -> str | None:
    for key in ("path", "file", "route", "tool"):
        value = detail.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    paths = _listed_paths(detail)
    if len(paths) == 1:
        return paths[0]
    return canon(paths) if paths else None


def _is_denied(kind: str) -> bool:
    return kind == "denied" or kind.endswith("_denied")


def _is_error(kind: str, detail: Mapping[str, Any]) -> bool:
    kind_error = kind == "error" or kind.endswith("_error") or _is_denied(kind)
    explicit = detail.get("is_error") is True or bool(detail.get("error")) or bool(detail.get("errors"))
    return kind_error or explicit


def _make_event(seq: Any, offset: Any, seat: Any, kind: Any, detail: Mapping[str, Any]) -> Event:
    if type(seq) is not int or seq < 1:
        raise ValueError(f"invalid event seq: {seq!r}")
    if seat is not None and not isinstance(seat, str):
        raise ValueError(f"invalid event seat: {seat!r}")
    if not isinstance(kind, str) or not kind:
        raise ValueError(f"invalid event kind: {kind!r}")
    offset_sec = None if offset is None else _finite_float(offset, "offset_sec")
    return (seq, offset_sec, seat, kind, _path_or_tool(detail), _is_error(kind, detail))


def _normalize_disk(rows: Sequence[Mapping[str, Any]], max_events: int) -> tuple[list[Event], list[Mapping[str, Any]], bool]:
    if not rows:
        raise ValueError("run has no events")
    t0 = _finite_float(rows[0]["ts"], "ts")
    events, details = [], []
    for row in rows[:max_events]:
        detail = row["data"]
        offset = round(_finite_float(row["ts"], "ts") - t0, 6)
        events.append(_make_event(row["seq"], offset, row["seat"], row["kind"], detail))
        details.append(detail)
    return events, details, len(rows) > max_events


def _normalize_db(rows: Sequence[Sequence[Any]], max_events: int) -> tuple[list[Event], list[Mapping[str, Any]], bool]:
    if not rows:
        raise ValueError("run has no events")
    loaded = rows[:max_events]
    first_ts = _finite_float(loaded[0][1], "ts")
    events, details = [], []
    for seq, ts, offset, seat, kind, detail_json in loaded:
        detail = json.loads(detail_json or "{}")
        if not isinstance(detail, dict):
            raise ValueError(f"event {seq} detail is not an object")
        actual_offset = offset if offset is not None else round(_finite_float(ts, "ts") - first_ts, 6)
        events.append(_make_event(seq, actual_offset, seat, kind, detail))
        details.append(detail)
    return events, details, len(rows) > max_events


def _tokens_total(tokens_in: Any, tokens_out: Any) -> int | None:
    if tokens_in is None or tokens_out is None:
        return None
    return int(tokens_in) + int(tokens_out)


def _read_object(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"expected an object: {path}")
    return value


def _wal_summary(run_dir: Path, rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    details = _read_object(run_dir / "details.json")
    metadata = _read_object(run_dir / "summary.json")
    wall = round(_finite_float(rows[-1]["ts"], "ts") - _finite_float(rows[0]["ts"], "ts"), 2)
    return {
        "source": "disk", "run_key": None, "path": str(run_dir),
        "label": str(details.get("label") or metadata.get("label") or run_dir.name),
        "reward": details.get("reward", metadata.get("reward")), "wall_seconds": wall,
        "tokens_in": metadata.get("tokens_in"), "tokens_out": metadata.get("tokens_out"),
    }


def _load_disk(run_dir: Path, max_events: int) -> dict[str, Any]:
    jsonl_path, wal_path = run_dir / "events.jsonl", run_dir / "events.wal"
    chain_path = wal_path if not jsonl_path.is_file() and wal_path.is_file() else jsonl_path
    rows, chain_error = read_chain(chain_path)
    if chain_error:
        raise ValueError(f"cannot load events for {run_dir}: {chain_error}")
    events, details, truncated = _normalize_disk(rows, max_events)
    if chain_path == wal_path:
        summary = _wal_summary(run_dir, rows)
    else:
        report = analyze.analyze_run(run_dir)
        summary = {
            "source": "disk", "run_key": None, "label": report["label"], "path": str(run_dir),
            "reward": report["reward"], "wall_seconds": report["wall_seconds"],
            "tokens_in": report["tokens_in"], "tokens_out": report["tokens_out"],
        }
    return {"summary": summary, "events": events, "details": details, "truncated": truncated}


def _resolve_db(conn: sqlite3.Connection, ref: str) -> dict[str, Any]:
    columns = ",".join(_RUN_COLUMNS)
    row = conn.execute(f"SELECT {columns} FROM runs WHERE run_key=?", (ref,)).fetchone()
    if row is None:
        matches = conn.execute(
            f"SELECT {columns} FROM runs WHERE label=? ORDER BY run_key LIMIT 2", (ref,)
        ).fetchall()
        if not matches:
            raise ValueError(f"unknown or unloaded run: {ref}")
        if len(matches) != 1:
            raise ValueError(f"ambiguous run label: {ref}")
        row = matches[0]
    return dict(zip(_RUN_COLUMNS, row, strict=True))


def _load_db(db_path: Path, ref: str, max_events: int) -> dict[str, Any]:
    if not db_path.is_file():
        raise ValueError(f"warehouse not found: {db_path}")
    with closing(store._readonly(db_path)) as conn:
        summary = _resolve_db(conn, ref)
        rows = conn.execute(
            "SELECT seq,ts,offset_sec,seat,kind,detail_json FROM events "
            "WHERE run_key=? ORDER BY seq LIMIT ?",
            (summary["run_key"], max_events + 1),
        ).fetchall()
        record_count, record_errors = conn.execute(
            "SELECT COUNT(*),COALESCE(SUM(CASE WHEN is_error=1 THEN 1 ELSE 0 END),0) FROM ("
            "SELECT is_error FROM records WHERE run_key=? ORDER BY at LIMIT ?)",
            (summary["run_key"], MAX_EVENTS),
        ).fetchone()
    summary["record_count"], summary["record_errors"] = int(record_count), int(record_errors)
    events, details, truncated = _normalize_db(rows, max_events)
    return {"summary": {"source": "db", **summary}, "events": events, "details": details, "truncated": truncated}


def _load_side(ref: str, db_path: Path | None, max_events: int) -> dict[str, Any]:
    if not ref:
        raise ValueError("empty run reference")
    run_dir = Path(ref)
    if run_dir.is_dir():
        return _load_disk(run_dir, max_events)
    if db_path is None:
        raise ValueError(f"run directory not found and no --db supplied: {ref}")
    return _load_db(db_path, ref, max_events)


def _signature(event: Event) -> tuple[Any, ...]:
    return (event[0], *event[2:])


def _full_event(event: Event | None, detail: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if event is None:
        return None
    assert detail is not None
    return {**dict(zip(_EVENT_FIELDS, event, strict=True)), "detail": detail}


def _first_divergence(a: Sequence[Event], a_details: Sequence[Mapping[str, Any]],
                      b: Sequence[Event], b_details: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    for index in range(max(len(a), len(b))):
        left = a[index] if index < len(a) else None
        right = b[index] if index < len(b) else None
        if left is not None and right is not None and _signature(left) == _signature(right):
            continue
        basis = left if left is not None else right
        assert basis is not None
        return {
            "index": index, "seq": basis[0], "seat": basis[2], "kind": basis[3],
            "a": _full_event(left, a_details[index] if left is not None else None),
            "b": _full_event(right, b_details[index] if right is not None else None),
        }
    return None


def _kind_deltas(a: Sequence[Event], b: Sequence[Event]) -> dict[str, dict[str, Any]]:
    left, right = Counter(event[3] for event in a), Counter(event[3] for event in b)
    return {kind: _pair(left[kind], right[kind]) for kind in sorted(left.keys() | right.keys())}


def _handoffs(events: Sequence[Event]) -> list[dict[str, str]]:
    transitions, previous = [], None
    for event in events:
        seat = event[2]
        if seat is not None and previous is not None and seat != previous:
            transitions.append({"from_seat": previous, "to_seat": seat})
        if seat is not None:
            previous = seat
    return transitions


def _sequence_delta(a: Sequence[Any], b: Sequence[Any]) -> list[dict[str, Any]]:
    changes = []
    for index in range(max(len(a), len(b))):
        left = a[index] if index < len(a) else None
        right = b[index] if index < len(b) else None
        if left != right:
            changes.append({"index": index, "a": left, "b": right})
    return changes


def _denied_paths(events: Sequence[Event], details: Sequence[Mapping[str, Any]]) -> set[str]:
    paths = set()
    for event, detail in zip(events, details, strict=True):
        if not _is_denied(event[3]):
            continue
        for key in ("path", "file", "route"):
            value = detail.get(key)
            if isinstance(value, str) and value.strip():
                paths.add(value.strip())
        paths.update(_listed_paths(detail))
    return paths


def _public_side(side: Mapping[str, Any]) -> dict[str, Any]:
    summary = side["summary"]
    tokens_in, tokens_out = summary["tokens_in"], summary["tokens_out"]
    return {
        **summary, "verdict": _verdict(summary["reward"]),
        "tokens_total": _tokens_total(tokens_in, tokens_out),
        "event_count": len(side["events"]), "truncated": side["truncated"],
    }


def build_report(run_a: str, run_b: str, db: Path | None = None,
                 max_events: int = DEFAULT_MAX_EVENTS) -> dict[str, Any]:
    assert isinstance(run_a, str) and isinstance(run_b, str) and (db is None or isinstance(db, Path))
    if type(max_events) is not int or not 0 < max_events <= MAX_EVENTS:
        raise ValueError(f"max-events must be between 1 and {MAX_EVENTS}")
    left, right = _load_side(run_a, db, max_events), _load_side(run_b, db, max_events)
    a_events, b_events = left["events"], right["events"]
    a_handoffs, b_handoffs = _handoffs(a_events), _handoffs(b_events)
    denied_a = _denied_paths(a_events, left["details"])
    denied_b = _denied_paths(b_events, right["details"])
    public_a, public_b = _public_side(left), _public_side(right)
    return {
        "a": public_a, "b": public_b, "max_events": max_events,
        "verdict": {"a": public_a["verdict"], "b": public_b["verdict"],
                    "changed": public_a["verdict"] != public_b["verdict"]},
        "metrics": {name: _pair(public_a[name], public_b[name]) for name in _METRICS},
        "event_kind_counts": _kind_deltas(a_events, b_events),
        "seat_handoffs": {"a": a_handoffs, "b": b_handoffs,
                          "delta": _sequence_delta(a_handoffs, b_handoffs)},
        "denied_paths": {"a": sorted(denied_a), "b": sorted(denied_b),
                         "added": sorted(denied_b - denied_a), "removed": sorted(denied_a - denied_b)},
        "first_divergence": _first_divergence(a_events, left["details"], b_events, right["details"]),
    }


def _value(value: Any) -> str:
    return "n/a" if value is None else str(value)


def format_report(report: Mapping[str, Any]) -> str:
    a, b = report["a"], report["b"]
    lines = [f"Trace diff: {a['label']} vs {b['label']}"]
    for side, run in (("A", a), ("B", b)):
        truncated = " (truncated)" if run["truncated"] else ""
        lines.append(f"{side}: {run['source']} {run['path']}; verdict={_value(run['verdict'])}; "
                     f"events={run['event_count']}{truncated}")
    for name in _METRICS:
        pair = report["metrics"][name]
        delta = _value(pair["delta"])
        lines.append(f"{name}: {_value(pair['a'])} -> {_value(pair['b'])}; delta={delta}")
    for kind, pair in report["event_kind_counts"].items():
        lines.append(f"kind {kind}: {pair['a']} -> {pair['b']}; delta={pair['delta']}")
    lines.append(f"seat handoff changes: {len(report['seat_handoffs']['delta'])}")
    denied = report["denied_paths"]
    lines.append(f"denied paths added: {canon(denied['added'])}; removed: {canon(denied['removed'])}")
    divergence = report["first_divergence"]
    if divergence is None:
        lines.append("first divergence: none")
    else:
        lines.append(f"first divergence: index={divergence['index']} seq={divergence['seq']} "
                     f"seat={_value(divergence['seat'])} kind={divergence['kind']}")
    return "\n".join(lines) + "\n"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites.trace_diff")
    parser.add_argument("--run-a", required=True)
    parser.add_argument("--run-b", required=True)
    parser.add_argument("--db", type=Path)
    parser.add_argument("--max-events", type=int, default=DEFAULT_MAX_EVENTS)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--out", type=Path)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.run_a, args.run_b, args.db, args.max_events)
        text = canon(report) + "\n" if args.json else format_report(report)
        if args.out is None:
            sys.stdout.write(text)
        else:
            args.out.write_text(text, encoding="utf-8")
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    return 0


def _insert_db_run(conn: sqlite3.Connection, key: str, label: str, source: Path,
                   reward: float, tokens_in: int, tokens_out: int, record_errors: int) -> None:
    rows, chain_error = read_chain(source / "events.jsonl")
    assert not chain_error and rows and record_errors in (0, 1)
    t0 = float(rows[0]["ts"])
    wall = round(float(rows[-1]["ts"]) - t0, 6)
    conn.execute(
        "INSERT INTO runs(run_key,label,path,reward,wall_seconds,tokens_in,tokens_out) VALUES (?,?,?,?,?,?,?)",
        (key, label, str(source), reward, wall, tokens_in, tokens_out),
    )
    for row in rows:
        offset = round(float(row["ts"]) - t0, 6)
        conn.execute(
            "INSERT INTO events(run_key,seq,ts,offset_sec,seat,kind,detail_json) VALUES (?,?,?,?,?,?,?)",
            (key, row["seq"], row["ts"], offset, row["seat"], row["kind"], canon(row["data"])),
        )
    for index in (1, 2):
        conn.execute(
            "INSERT INTO records(run_key,at,kind,source,seat,prefix_digest,suffix_text,is_error,phase) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (key, f"{key}-{index}", "tool", "agent", "a", None, f"record {index}",
             int(index <= record_errors), "test"),
        )


def _dst_entries(shift: float, final_path: str) -> tuple[tuple[float, str, str | None, dict[str, Any]], ...]:
    return (
        (100.0 + shift, "world_started", None, {"task": "api", "mode": "team"}),
        (101.0 + shift, "claim", "a", {"path": "src/a.py"}),
        (102.0 + shift, "send", "a", {"tool": "send"}),
        (103.0 + shift, "recv", "b", {}),
        (104.0 + shift, "denied", "b", {"paths": ["src/z.py", "src/a.py"]}),
        (105.0 + shift, "push", "b", {"path": final_path}),
    )


def _check_db_dst(root: Path, wal_a: Path, wal_b: Path) -> None:
    db_path = root / "traces.db"
    with closing(sqlite3.connect(db_path)) as conn, conn:
        store._init_db(conn)
        _insert_db_run(conn, "key-a", "db-a", wal_a, 0.0, 100, 20, 1)
        _insert_db_run(conn, "key-b", "db-b", wal_b, 1.0, 80, 30, 0)
    report = build_report("db-a", "db-b", db_path)
    assert report["first_divergence"]["index"] == 5
    assert report["a"]["record_count"] == report["b"]["record_count"] == 2
    assert report["a"]["record_errors"] == 1 and report["b"]["record_errors"] == 0
    assert report["metrics"]["reward"]["delta"] == 1.0
    assert report["metrics"]["tokens_total"] == {"a": 120, "b": 110, "delta": -10}
    assert build_report("key-a", "key-a", db_path)["first_divergence"] is None
    assert build_report("key-a", "db-b", db_path) == report
    with redirect_stderr(StringIO()):
        try:
            main(["--db", str(db_path), "--run-a", "missing", "--run-b", "db-b"])
        except SystemExit as exc:
            assert exc.code == 2
        else:
            raise AssertionError("missing run did not exit 2")


def _check_cli_dst(root: Path, wal_a: Path, wal_b: Path, report: Mapping[str, Any]) -> None:
    base = ["--run-a", str(wal_a), "--run-b", str(wal_b), "--json"]
    expected = canon(report) + "\n"
    with redirect_stdout(StringIO()) as output:
        assert main(base) == 0
    assert output.getvalue() == expected
    out = root / "trace.json"
    with redirect_stdout(StringIO()) as output:
        assert main([*base, "--out", str(out)]) == 0
    assert output.getvalue() == "" and out.read_text(encoding="utf-8") == expected
    with redirect_stdout(StringIO()) as output:
        assert main(["--run-a", str(wal_a), "--run-b", str(wal_b)]) == 0
    assert output.getvalue() == format_report(report)


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    from . import _sim_platform
    wal_a, wal_b, wal_same = root / "wal-a", root / "wal-b", root / "wal-same"
    wal_fallback = root / "wal-fallback"
    _sim_platform.synth_wal(wal_a, _dst_entries(0.0, "src/a.py"))
    _sim_platform.synth_wal(wal_b, _dst_entries(0.0, "src/b.py"))
    _sim_platform.synth_wal(wal_same, _dst_entries(50.0, "src/a.py"))
    _sim_platform.synth_wal(wal_fallback, _dst_entries(100.0, "src/a.py"))
    (wal_fallback / "events.jsonl").rename(wal_fallback / "events.wal")
    (wal_fallback / "summary.json").write_text(
        canon({"label": "fallback", "reward": 1.0, "tokens_in": 7, "tokens_out": 3}), encoding="utf-8"
    )
    fallback = build_report(str(wal_fallback), str(wal_fallback))
    assert fallback["a"]["label"] == "fallback" and fallback["a"]["reward"] == 1.0
    assert fallback["metrics"]["wall_seconds"]["a"] == 5.0
    assert fallback["metrics"]["tokens_total"] == {"a": 10, "b": 10, "delta": 0}
    assert fallback["first_divergence"] is None
    report = build_report(str(wal_a), str(wal_b))
    assert report["first_divergence"]["index"] == 5
    assert report["denied_paths"] == {"a": ["src/a.py", "src/z.py"], "b": ["src/a.py", "src/z.py"],
                                      "added": [], "removed": []}
    assert build_report(str(wal_a), str(wal_same))["first_divergence"] is None
    assert build_report(str(wal_a), str(wal_a))["first_divergence"] is None
    truncated = build_report(str(wal_a), str(wal_same), max_events=2)
    assert truncated["a"]["truncated"] and truncated["b"]["truncated"]
    assert truncated["a"]["event_count"] == 2 and truncated["first_divergence"] is None
    assert build_report(str(wal_a), str(wal_b)) == report
    assert canon(build_report(str(wal_a), str(wal_b))) == canon(report)
    _check_db_dst(root, wal_a, wal_b)
    _check_cli_dst(root, wal_a, wal_b, report)


if __name__ == "__main__":
    raise SystemExit(main())
