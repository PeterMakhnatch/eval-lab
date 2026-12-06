from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from html import escape
from io import StringIO
from pathlib import Path
from typing import Any

from . import store
from .rt_common import canon

MAX_COORD_EVENTS = 250_000
DENIAL_BURST = 3
Edge = tuple[str, str, str]


def _validate(task: str | None, mode: str | None, limit: int) -> None:
    if type(limit) is not int or not 0 < limit <= 200:
        raise ValueError("limit must be an integer between 1 and 200")
    for name, value in (("task", task), ("mode", mode)):
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError(f"{name} filter must be non-empty")


def _events(conn: sqlite3.Connection, task: str | None, mode: str | None) -> sqlite3.Cursor:
    sql = """
        SELECT e.run_key,e.seq,r.task,r.mode,r.chain_ok,e.seat,e.kind,e.detail_json
        FROM events e JOIN runs r ON r.run_key=e.run_key
    """
    clauses: list[str] = []
    params: list[str | int] = []
    for column, value in (("task", task), ("mode", mode)):
        if value is not None:
            clauses.append(f"r.{column}=?")
            params.append(value)
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    params.append(MAX_COORD_EVENTS)
    return conn.execute(sql + " ORDER BY e.run_key,e.seq LIMIT ?", params)


def _paths(raw: Any) -> set[str]:
    if not isinstance(raw, str):
        return set()
    try:
        detail = json.loads(raw)
    except (ValueError, RecursionError):
        return set()
    if not isinstance(detail, dict):
        return set()
    return {value for key in ("path", "file") if isinstance(value := detail.get(key), str) and value.strip()}


def _edge(previous: tuple[str | None, str], current: tuple[str | None, str]) -> Edge:
    left, right = previous[0], current[0]
    if left and right:
        return "seat", left, right
    return "kind", previous[1], current[1]


def _rank_edges(counts: Counter[Edge], limit: int) -> list[dict[str, Any]]:
    assert 0 < limit <= 200 and len(counts) <= MAX_COORD_EVENTS
    ordered = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    return [
        {f"from_{axis}": source, f"to_{axis}": target, "count": count}
        for (axis, source, target), count in ordered[:limit]
    ]


def _stalled(run: Mapping[str, Any]) -> bool:
    return run["denied_count"] >= DENIAL_BURST or run["chain_ok"] is False or run["error_count"] > 0


def _summarize(rows: sqlite3.Cursor, limit: int) -> dict[str, Any]:
    kinds: Counter[str] = Counter()
    edges: Counter[Edge] = Counter()
    paths: Counter[str] = Counter()
    conflicts: Counter[str] = Counter()
    stalled: list[dict[str, Any]] = []
    run: dict[str, Any] = {}
    previous: tuple[str | None, str] | None = None
    event_count = run_count = 0
    last_seq = -1
    for key, seq, task, mode, chain_ok, seat, kind, detail in rows:
        assert event_count < MAX_COORD_EVENTS and isinstance(seq, int) and seq >= 0
        assert isinstance(key, str) and key and isinstance(kind, str) and kind
        assert isinstance(task, str) and task and isinstance(mode, str) and mode
        assert seat is None or isinstance(seat, str)
        assert chain_ok in (None, 0, 1)
        if key != run.get("run_key"):
            if run and _stalled(run):
                stalled.append(run)
            run = {"run_key": key, "task": task, "mode": mode, "chain_ok": None if chain_ok is None else bool(chain_ok),
                   "denied_count": 0, "error_count": 0}
            run_count += 1
            previous = None
            last_seq = -1
        assert seq > last_seq
        last_seq = seq
        event_count += 1
        kinds[kind] += 1
        if previous is not None:
            edges[_edge(previous, (seat, kind))] += 1
        previous = (seat, kind)
        normalized = kind.lower()
        denied = "denied" in normalized
        run["denied_count"] += int(denied)
        run["error_count"] += int("error" in normalized or "broken_chain" in normalized)
        if denied or "ownership" in normalized or "claim" in normalized:
            conflicts[task] += 1
            paths.update(_paths(detail))
    if run and _stalled(run):
        stalled.append(run)
    assert 0 <= len(stalled) <= run_count <= event_count <= MAX_COORD_EVENTS
    assert sum(kinds.values()) == event_count and sum(edges.values()) == event_count - run_count
    return {
        "run_count": run_count, "event_count": event_count, "kind_counts": dict(kinds),
        "edges": _rank_edges(edges, limit), "denied_paths": dict(paths),
        "conflict_hotspots": dict(conflicts), "stalled_runs": stalled,
        "event_limit_reached": event_count == MAX_COORD_EVENTS,
    }


def build_coord_graph(db_path: Path, task_filter: str | None = None, mode_filter: str | None = None,
                      limit: int = 20) -> dict[str, Any]:
    assert isinstance(db_path, Path)
    _validate(task_filter, mode_filter, limit)
    with closing(store._readonly(db_path)) as conn:
        report = _summarize(_events(conn, task_filter, mode_filter), limit)
    return {"db": str(db_path), "task_filter": task_filter, "mode_filter": mode_filter,
            "limit": limit, **report}


def _cell(value: Any) -> str:
    return (escape(" ".join(str(value).split())).replace("|", "&#124;")
            .replace(chr(92), "&#92;").replace("`", "&#96;").replace("$", "&#36;"))


def _counts_md(lines: list[str], title: str, column: str, counts: Mapping[str, int]) -> None:
    assert len(counts) <= 2 * MAX_COORD_EVENTS
    lines.extend(("", f"### {title}", "", f"| {column} | Count |", "| --- | ---: |"))
    for value, count in sorted(counts.items(), key=lambda item: (-item[1], item[0])):
        lines.append(f"| {_cell(value)} | {count} |")


def format_coord_graph_md(report: Mapping[str, Any]) -> str:
    assert 0 <= report["run_count"] <= report["event_count"] <= MAX_COORD_EVENTS
    lines = ["## Coordination graph", "", f"Runs: {report['run_count']}; events: {report['event_count']}."]
    if report["event_limit_reached"]:
        lines.append(f"Event limit reached ({MAX_COORD_EVENTS}); coverage may be incomplete.")
    _counts_md(lines, "Event kinds", "Kind", report["kind_counts"])
    lines.extend(("", "### Transitions", "", "| Axis | From | To | Count |", "| --- | --- | --- | ---: |"))
    for edge in report["edges"]:
        axis = "seat" if "from_seat" in edge else "kind"
        lines.append(f"| {axis} | {_cell(edge[f'from_{axis}'])} | {_cell(edge[f'to_{axis}'])} | {edge['count']} |")
    _counts_md(lines, "Denied paths", "Path", report["denied_paths"])
    _counts_md(lines, "Conflict hotspots (denial, ownership and claim events)", "Task", report["conflict_hotspots"])
    lines.extend(("", "### Stalled runs", "", "| Run | Task | Mode | Denials | Errors | Chain OK |",
                  "| --- | --- | --- | ---: | ---: | --- |"))
    for run in report["stalled_runs"]:
        chain = "unknown" if run["chain_ok"] is None else "yes" if run["chain_ok"] else "no"
        lines.append(f"| {_cell(run['run_key'])} | {_cell(run['task'])} | {_cell(run['mode'])} | "
                     f"{run['denied_count']} | {run['error_count']} | {chain} |")
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m repo_suites.coord_graph")
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--task")
    parser.add_argument("--mode")
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    try:
        report = build_coord_graph(args.db, args.task, args.mode, args.limit)
        text = canon(report) + "\n" if args.json else format_coord_graph_md(report)
        if args.out is None:
            sys.stdout.write(text)
        else:
            args.out.write_text(text, encoding="utf-8")
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    return 0


def _seed_dst(db_path: Path) -> None:
    cases = (
        ("a", "api", "team", 1, (
            ("s0", "claim", canon({"path": "src/a|b.py"})),
            ("s1", "denied", canon({"file": "src/a|b.py"})),
            ("s0", "push_denied", "{"),
            ("s1", "denied", canon({"path": "src/a|b.py", "file": "src/a|b.py"})),
        )),
        ("b", "api", "solo", 1, (
            ("s1", "claim", "[]"), ("s0", "push", canon({"path": "ignored"})),
        )),
        ("c", "queue", "team", 0, (
            (None, "start", "{}"), ("s0", "ownership_error", canon({"file": "queue.py"})),
        )),
        ("d", "queue", "team", 1, (("s1", "error", "{}"),)),
        ("e", "queue", "solo", 0, (("s1", "start", "{}"),)),
    )
    with closing(sqlite3.connect(db_path)) as conn, conn:
        store._init_db(conn)
        for key, task, mode, chain_ok, events in reversed(cases):
            conn.execute("INSERT INTO runs(run_key,task,mode,chain_ok) VALUES (?,?,?,?)",
                         (key, task, mode, chain_ok))
            for seq, (seat, kind, detail) in reversed(tuple(enumerate(events, 1))):
                conn.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?)",
                             (key, seq, float(seq), float(seq - 1), seat, kind, detail))


def _invalid_dst(db_path: Path) -> None:
    for limit in (0, -1, 201, True, False):
        try:
            build_coord_graph(db_path, limit=limit)
        except ValueError:
            pass
        else:
            raise AssertionError(limit)
    for task, mode in (("", None), (None, ""), ("  ", "team")):
        try:
            build_coord_graph(db_path, task, mode)
        except ValueError:
            pass
        else:
            raise AssertionError((task, mode))
    for args in ([], ["--db", str(db_path), "--limit", "201"],
                 ["--db", str(db_path), "--task", ""], ["--db", str(db_path), "--mode", " "]):
        with redirect_stderr(StringIO()) as output:
            try:
                main(args)
            except SystemExit as exc:
                assert exc.code == 2
            else:
                raise AssertionError(args)
        assert "error:" in output.getvalue()


def _cli_dst(root: Path, db_path: Path, report: Mapping[str, Any]) -> None:
    rendered = format_coord_graph_md(report)
    assert "| src/a&#124;b.py | 3 |" in rendered and "### Stalled runs" in rendered
    base = ["--db", str(db_path)]
    with redirect_stdout(StringIO()) as output:
        assert main(base) == 0
    assert output.getvalue() == rendered
    with redirect_stdout(StringIO()) as output:
        assert main([*base, "--json"]) == 0
    assert json.loads(output.getvalue()) == report
    out = root / "graph.json"
    with redirect_stdout(StringIO()) as output:
        assert main([*base, "--task", "api", "--mode", "team", "--limit", "1", "--json", "--out", str(out)]) == 0
    assert output.getvalue() == ""
    assert json.loads(out.read_text(encoding="utf-8")) == build_coord_graph(db_path, "api", "team", 1)
    out = root / "graph.md"
    assert main([*base, "--out", str(out)]) == 0
    assert out.read_text(encoding="utf-8") == rendered


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    db_path = root / "coord.db"
    _seed_dst(db_path)
    report = build_coord_graph(db_path)
    assert report["run_count"] == 5 and report["event_count"] == 10
    assert report["kind_counts"] == {"claim": 2, "denied": 2, "push_denied": 1, "push": 1,
                                    "start": 2, "ownership_error": 1, "error": 1}
    assert report["edges"] == [
        {"from_seat": "s0", "to_seat": "s1", "count": 2},
        {"from_seat": "s1", "to_seat": "s0", "count": 2},
        {"from_kind": "start", "to_kind": "ownership_error", "count": 1},
    ]
    assert report["denied_paths"] == {"src/a|b.py": 3, "queue.py": 1}
    assert report["conflict_hotspots"] == {"api": 5, "queue": 1}
    assert [run["run_key"] for run in report["stalled_runs"]] == ["a", "c", "d", "e"]
    assert report["stalled_runs"][0]["denied_count"] == 3
    assert report["stalled_runs"][1]["chain_ok"] is False
    assert report["stalled_runs"][2]["error_count"] == 1
    assert not report["event_limit_reached"]
    assert build_coord_graph(db_path, task_filter="api")["run_count"] == 2
    assert build_coord_graph(db_path, mode_filter="team")["event_count"] == 7
    filtered = build_coord_graph(db_path, "api", "team", 1)
    assert filtered["run_count"] == 1 and filtered["event_count"] == 4
    assert filtered["edges"] == report["edges"][:1]
    empty = build_coord_graph(db_path, task_filter="' OR 1=1 --")
    assert empty["run_count"] == empty["event_count"] == 0 and empty["edges"] == []
    assert not _paths(None) and not _paths("null") and not _paths('{"path": 3, "file": []}')
    _cli_dst(root, db_path, report)
    _invalid_dst(db_path)


if __name__ == "__main__":
    raise SystemExit(main())
