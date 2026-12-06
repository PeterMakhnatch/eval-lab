from __future__ import annotations

import argparse
import math
import random
import re
import sqlite3
from collections.abc import Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from html import escape
from io import StringIO
from pathlib import Path
from typing import Any

from . import store
from .rt_common import GENESIS, canon, make_row

MAX_LIMIT = 200
MAX_QUERY_TOKENS = 32
MAX_GROUP_ROWS = 100_000
MAX_DST_STEPS = 64
NONE_KEY = "(none)"
DST_SEED = 20261206
_DIMENSIONS = ("task", "mode", "kind", "phase", "seat")
_FILTER_COLUMNS = (("task", "u.task"), ("mode", "u.mode"), ("kind", "r.kind"), ("seat", "r.seat"), ("phase", "r.phase"))
_FROM = (
    "FROM records_fts JOIN records AS r ON r.run_key=records_fts.run_key AND r.at=records_fts.at "
    "JOIN runs AS u ON u.run_key=r.run_key"
)
_HITS_SQL = (
    "SELECT records_fts.run_key AS run_key, u.label AS label, records_fts.at AS at, r.kind AS kind, "
    "r.seat AS seat, r.phase AS phase, r.is_error AS is_error, u.task AS task, u.mode AS mode, "
    "u.reward AS reward, snippet(records_fts,5,'[',']','…',24) AS snippet "
    f"{_FROM} WHERE {{where}} ORDER BY records_fts.rank, records_fts.rowid LIMIT ?"
)
_COUNT_SQL = (
    "WITH hits AS MATERIALIZED (SELECT u.task AS task, u.mode AS mode, r.kind AS kind, r.phase AS phase, "
    f"r.seat AS seat, r.is_error AS is_error {_FROM} WHERE {{where}}) "
    "SELECT 'matches', '', COUNT(*) FROM hits UNION ALL "
    "SELECT 'errors', '', COALESCE(SUM(is_error), 0) FROM hits UNION ALL "
    + " UNION ALL ".join(
        f"SELECT '{name}', COALESCE({name}, ''), COUNT(*) FROM hits GROUP BY COALESCE({name}, '')"
        for name in _DIMENSIONS
    )
)
Step = tuple[str, str, str, bool]


def _match_expression(query: str) -> str:
    if not isinstance(query, str):
        raise ValueError("search query must be a string")
    tokens = re.findall(r"\w+", query)
    if not tokens:
        raise ValueError("search query must contain at least one word")
    if len(tokens) > MAX_QUERY_TOKENS:
        raise ValueError(f"search query must have at most {MAX_QUERY_TOKENS} words")
    return " ".join(f'"{token}"' for token in tokens)


def _where(
    expression: str, filters: Mapping[str, str | None], reward_filter: float | None, errors_only: bool
) -> tuple[str, list[Any]]:
    assert expression and len(filters) == len(_FILTER_COLUMNS)
    clauses: list[str] = ["records_fts MATCH ?"]
    params: list[Any] = [expression]
    for name, column in _FILTER_COLUMNS:
        value = filters[name]
        if value is None:
            continue
        if not isinstance(value, str) or not value:
            raise ValueError(f"{name} filter must be a non-empty string")
        clauses.append(f"{column}=?")
        params.append(value)
    if reward_filter is not None:
        if type(reward_filter) not in (int, float) or not math.isfinite(reward_filter):
            raise ValueError("reward filter must be a finite number")
        clauses.append("u.reward=?")
        params.append(float(reward_filter))
    if type(errors_only) is not bool:
        raise ValueError("errors_only must be a boolean")
    if errors_only:
        clauses.append("r.is_error=1")
    assert len(clauses) == len(params) + int(errors_only)
    return " AND ".join(clauses), params


def _aggregate(conn: sqlite3.Connection, where: str, params: Sequence[Any]) -> dict[str, Any]:
    counts: dict[str, dict[str, int]] = {name: {} for name in _DIMENSIONS}
    totals: dict[str, int] = {}
    for index, (dimension, value, count) in enumerate(conn.execute(_COUNT_SQL.format(where=where), params)):
        if index >= MAX_GROUP_ROWS:
            raise ValueError(f"search breakdown exceeds {MAX_GROUP_ROWS} groups")
        assert type(count) is int and count >= 0
        if dimension in counts:
            counts[dimension][str(value) or NONE_KEY] = count
        else:
            totals[dimension] = count
    matches = totals["matches"]
    assert 0 <= totals["errors"] <= matches
    for table in counts.values():
        assert sum(table.values()) == matches
    breakdowns = {f"counts_by_{name}": dict(sorted(table.items())) for name, table in counts.items()}
    return {"matches": matches, "error_matches": totals["errors"], **breakdowns}


def _hits(conn: sqlite3.Connection, where: str, params: Sequence[Any], limit: int) -> list[dict[str, Any]]:
    assert 0 < limit <= MAX_LIMIT
    cursor = conn.execute(_HITS_SQL.format(where=where), [*params, limit])
    names = [column[0] for column in cursor.description]
    rows = cursor.fetchmany(limit + 1)
    assert len(rows) <= limit
    hits = [dict(zip(names, row, strict=True)) for row in rows]
    for hit in hits:
        assert hit["is_error"] in (0, 1)
        hit["is_error"] = bool(hit["is_error"])
    return hits


def search_records(
    db_path: Path,
    query: str,
    task_filter: str | None = None,
    mode_filter: str | None = None,
    kind_filter: str | None = None,
    seat_filter: str | None = None,
    phase_filter: str | None = None,
    reward_filter: float | None = None,
    errors_only: bool = False,
    limit: int = 25,
) -> dict[str, Any]:
    assert isinstance(db_path, Path)
    if type(limit) is not int or not 0 < limit <= MAX_LIMIT:
        raise ValueError(f"search limit must be between 1 and {MAX_LIMIT}")
    expression = _match_expression(query)
    filters = {"task": task_filter, "mode": mode_filter, "kind": kind_filter, "seat": seat_filter, "phase": phase_filter}
    where, params = _where(expression, filters, reward_filter, errors_only)
    with closing(store._readonly(db_path)) as conn:
        conn.execute("BEGIN")
        summary = _aggregate(conn, where, params)
        hits = _hits(conn, where, params, limit)
        conn.execute("COMMIT")
    assert len(hits) == min(limit, summary["matches"])
    reward = None if reward_filter is None else float(reward_filter)
    return {
        "db": str(db_path), "query": query, "match_expression": expression,
        "filters": {**filters, "reward": reward, "errors_only": errors_only}, "limit": limit,
        **summary, "returned": len(hits), "truncated": summary["matches"] > len(hits), "hits": hits,
    }


def _cell(value: Any) -> str:
    return escape(str(value)).replace("\\", "&#92;").replace("|", "&#124;").replace("\r", " ").replace("\n", " ")


def _hit_row(hit: Mapping[str, Any]) -> str:
    reward = "unmeasured" if hit["reward"] is None else f"{hit['reward']:g}"
    cells = (hit["mode"], reward, hit["at"], hit["kind"], hit["seat"] or NONE_KEY, hit["phase"] or NONE_KEY)
    return (
        f"| `{_cell(hit['task'])}` | `{_cell(hit['run_key'])}` | "
        + " | ".join(_cell(cell) for cell in cells)
        + f" | {'yes' if hit['is_error'] else 'no'} | {_cell(hit['snippet'])} |"
    )


def _breakdown_lines(name: str, counts: Mapping[str, int]) -> list[str]:
    lines = ["", f"### Matches by {name}", "", f"| {name.title()} | Matches |", "| --- | ---: |"]
    lines.extend(f"| {_cell(key)} | {count} |" for key, count in counts.items())
    return lines


def format_search_md(report: Mapping[str, Any]) -> str:
    active = [f"{name}={value}" for name, value in report["filters"].items() if value is not None and value is not False]
    shown = f"{report['returned']}{' (truncated)' if report['truncated'] else ''}"
    lines = [
        "## Trace search",
        "",
        f"Query: `{_cell(report['query'])}`; filters: {_cell(', '.join(active)) if active else 'none'}.",
        "",
        f"Matches: {report['matches']}; errors: {report['error_matches']}; shown: {shown}.",
        "",
    ]
    if report["hits"]:
        lines.append("| Task | Run | Mode | Reward | At | Kind | Seat | Phase | Error | Snippet |")
        lines.append("| --- | --- | --- | ---: | --- | --- | --- | --- | --- | --- |")
        lines.extend(_hit_row(hit) for hit in report["hits"])
    else:
        lines.append("No matching records.")
    for name in _DIMENSIONS:
        lines.extend(_breakdown_lines(name, report[f"counts_by_{name}"]))
    return "\n".join(lines)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites.search")
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--query", required=True)
    for name in ("task", "mode", "kind", "seat", "phase"):
        parser.add_argument(f"--{name}")
    parser.add_argument("--reward", type=float)
    parser.add_argument("--errors-only", action="store_true")
    parser.add_argument("--limit", type=int, default=25)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--out", type=Path)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if not args.db.is_file():
        parser.error(f"database not found: {args.db}")
    try:
        report = search_records(
            args.db, args.query, args.task, args.mode, args.kind, args.seat, args.phase,
            args.reward, args.errors_only, args.limit,
        )
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    text = canon(report) if args.json else format_search_md(report)
    if args.out is None:
        print(text)
        return 0
    try:
        args.out.write_text(text + "\n", encoding="utf-8")
    except OSError as exc:
        parser.error(f"cannot write {args.out}: {exc}")
    return 0


def _log_text(steps: Sequence[Step], rng: random.Random) -> str:
    assert 0 < len(steps) <= MAX_DST_STEPS
    events: list[dict[str, Any]] = []
    for index, (kind, text, output, is_error) in enumerate(steps):
        if kind == "say":
            tokens_in = rng.randint(10, 90)
            usage = {"input": tokens_in, "output": 100 - tokens_in}
            events.append({"type": "message_end", "message": {"role": "assistant", "content": text, "usage": usage}})
            continue
        assert kind == "tool"
        call = f"c{index}"
        events.append({"type": "tool_execution_start", "toolCallId": call, "toolName": "bash", "args": {"command": text}})
        events.append({"type": "tool_execution_end", "toolCallId": call, "isError": is_error,
                       "result": {"content": [{"text": output}]}})
    return "\n".join(canon(event) for event in events) + "\n"


def _synth_run(path: Path, task: str, mode: str, reward: float | None, logs: Mapping[str, Sequence[Step]], rng: random.Random) -> None:
    path.mkdir(parents=True)
    seats = sorted(logs)
    start = make_row(GENESIS, 1, 1.0, "world_started", None, {"task": task, "mode": mode, "seats": seats})
    end = make_row(start["entry_hash"], 2, 9.0, "world_closed", None, {})
    (path / "events.jsonl").write_text(canon(start) + "\n" + canon(end) + "\n", encoding="utf-8")
    (path / "summary.json").write_text(canon({"label": path.name, "reward": reward}), encoding="utf-8")
    for seat in seats:
        (path / f"{seat}.stdout.log").write_text(_log_text(logs[seat], rng), encoding="utf-8")


def _seed_dst(root: Path, rng: random.Random) -> Path:
    cases: list[tuple[str, str, str, float | None, dict[str, list[Step]]]] = [
        ("r0", "alpha", "team", 1.0, {
            "s0": [("say", "investigating flaky quokka", "", False), ("tool", "pytest -q tests", "quokka assertion failed", True)],
            "s1": [("tool", "grep -rn quokka src", "src/quokka.py:1", False)],
        }),
        ("r1", "beta", "solo", 0.0, {"solo": [
            ("say", "quokka patch next", "", False), ("tool", "sed -i s/a/b/ quokka.py", "patched", False),
            ("tool", "pytest -q", "quokka regression", True),
        ]}),
        ("r2", "alpha", "solo", None, {"solo": [("tool", "rs claim quokka.py", "denied quokka", True)]}),
    ]
    rng.shuffle(cases)
    for name, task, mode, reward, logs in cases:
        _synth_run(root / "runs" / name, task, mode, reward, logs, rng)
    db_path = root / "search.db"
    assert store.ingest_path(db_path, root / "runs")["runs_ingested"] == len(cases)
    return db_path


def _matches(db_path: Path, **options: Any) -> int:
    return search_records(db_path, "quokka", **options)["matches"]


def _expect_invalid(db_path: Path, query: str, **options: Any) -> None:
    try:
        search_records(db_path, query, **options)
    except ValueError:
        return
    raise AssertionError((query, options))


def _expect_cli_error(argv: Sequence[str]) -> None:
    stderr = StringIO()
    try:
        with redirect_stderr(stderr), redirect_stdout(StringIO()):
            main(argv)
    except SystemExit as exc:
        assert exc.code == 2 and "error:" in stderr.getvalue(), argv
        return
    raise AssertionError(argv)


def _check_report(db_path: Path) -> dict[str, Any]:
    report = search_records(db_path, "quokka")
    assert report["matches"] == 9 and report["error_matches"] == 3 and report["returned"] == 9
    variant = search_records(db_path, "Quokka!!")
    assert not report["truncated"] and {**variant, "query": "quokka", "match_expression": '"quokka"'} == report
    assert report["counts_by_task"] == {"alpha": 6, "beta": 3}
    assert report["counts_by_mode"] == {"solo": 5, "team": 4}
    assert report["counts_by_kind"] == {"assistant": 2, "tool_input": 3, "tool_result": 4}
    assert report["counts_by_phase"] == {NONE_KEY: 6, "coord": 1, "edit": 1, "search": 1}
    assert report["counts_by_seat"] == {"s0": 2, "s1": 2, "solo": 5}
    assert all("[quokka]" in hit["snippet"] for hit in report["hits"])
    assert {hit["reward"] for hit in report["hits"]} == {None, 0.0, 1.0}
    assert sum(hit["is_error"] for hit in report["hits"]) == 3
    assert {hit["label"] for hit in report["hits"]} == {"r0", "r1", "r2"}
    truncated = search_records(db_path, "quokka", limit=2)
    assert truncated["returned"] == 2 and truncated["truncated"] and truncated["matches"] == 9
    assert truncated["hits"] == report["hits"][:2] and truncated["counts_by_seat"] == report["counts_by_seat"]
    exact = search_records(db_path, "quokka regression")
    assert exact["matches"] == 1 and exact["hits"][0]["kind"] == "tool_result" and exact["hits"][0]["is_error"]
    tests = search_records(db_path, "pytest", phase_filter="test")
    assert tests["matches"] == 2 and tests["counts_by_kind"] == {"tool_input": 2}
    wal = search_records(db_path, "world_started")
    assert wal["matches"] == 3 and wal["counts_by_kind"] == {"wal": 3} and wal["counts_by_seat"] == {NONE_KEY: 3}
    empty = search_records(db_path, "zzznothing")
    assert empty["matches"] == 0 and empty["hits"] == [] and empty["counts_by_task"] == {}
    return report


def _check_filters(db_path: Path) -> None:
    assert _matches(db_path, task_filter="alpha") == 6 and _matches(db_path, task_filter="gamma") == 0
    assert _matches(db_path, mode_filter="team") == 4 and _matches(db_path, kind_filter="tool_input") == 3
    assert _matches(db_path, seat_filter="solo") == 5 and _matches(db_path, phase_filter="edit") == 1
    assert _matches(db_path, reward_filter=1.0) == 4 and _matches(db_path, reward_filter=0) == 3
    assert _matches(db_path, errors_only=True) == 3
    assert _matches(db_path, task_filter="alpha", errors_only=True) == 2
    assert _matches(db_path, mode_filter="solo", kind_filter="tool_result") == 2
    filtered = search_records(db_path, "quokka", mode_filter="team", errors_only=True)
    assert filtered["matches"] == 1 and filtered["hits"][0]["seat"] == "s0" and filtered["hits"][0]["reward"] == 1.0
    for query in ("", "   ", "!!!", " ".join(["w"] * (MAX_QUERY_TOKENS + 1))):
        _expect_invalid(db_path, query)
    for limit in (0, MAX_LIMIT + 1, -1, True):
        _expect_invalid(db_path, "quokka", limit=limit)
    for reward in (math.nan, math.inf, -math.inf, True):
        _expect_invalid(db_path, "quokka", reward_filter=reward)
    for option in ("task_filter", "mode_filter", "kind_filter", "seat_filter", "phase_filter"):
        _expect_invalid(db_path, "quokka", **{option: ""})
    _expect_invalid(db_path, "quokka", errors_only=1)


def _check_cli(root: Path, db_path: Path, report: Mapping[str, Any]) -> None:
    base = ["--db", str(db_path), "--query", "quokka"]
    with redirect_stdout(StringIO()) as output:
        assert main([*base, "--json"]) == 0
    assert output.getvalue() == canon(report) + "\n"
    rendered = format_search_md(search_records(db_path, "quokka", task_filter="alpha", errors_only=True))
    assert rendered.startswith("## Trace search\n") and "filters: task=alpha, errors_only=True." in rendered
    assert "| Task | Run |" in rendered and "### Matches by phase" in rendered and "| yes |" in rendered
    with redirect_stdout(StringIO()) as output:
        assert main([*base, "--task", "alpha", "--errors-only"]) == 0
    assert output.getvalue() == rendered + "\n"
    full = format_search_md(report)
    assert "unmeasured" in full and "| alpha | 6 |" in full and "[quokka]" in full
    assert "No matching records." in format_search_md(search_records(db_path, "zzznothing"))
    zero = format_search_md(search_records(db_path, "quokka", reward_filter=0.0))
    assert "filters: reward=0.0." in zero
    out = root / "out" / "search.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    with redirect_stdout(StringIO()) as output:
        assert main([*base, "--json", "--out", str(out), "--limit", "3", "--seat", "solo"]) == 0
    assert output.getvalue() == ""
    expected = search_records(db_path, "quokka", seat_filter="solo", limit=3)
    assert out.read_text(encoding="utf-8") == canon(expected) + "\n" and expected["truncated"]
    for extra in (["--limit", "0"], ["--limit", "201"], ["--limit", "x"], ["--reward", "nan"], ["--reward", "inf"],
                  ["--task", ""], ["--query", "!!!"], ["--out", str(root / "missing" / "x.json")]):
        _expect_cli_error([*base, *extra])
    _expect_cli_error(["--db", str(root / "absent.db"), "--query", "quokka"])
    _expect_cli_error(["--db", str(db_path)])


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    rng = random.Random(DST_SEED)
    db_path = _seed_dst(root, rng)
    report = _check_report(db_path)
    _check_filters(db_path)
    _check_cli(root, db_path, report)


if __name__ == "__main__":
    raise SystemExit(main())
