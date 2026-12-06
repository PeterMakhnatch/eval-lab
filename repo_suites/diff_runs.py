from __future__ import annotations

import argparse
import json
import math
import sqlite3
from collections.abc import Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from html import escape
from io import StringIO
from pathlib import Path
from typing import Any

from . import store
from .rt_common import canon

MAX_DIFF_RECORDS = 100_000
MAX_DIFF_SEATS = 256
MAX_DIFF_PHASES = 64
MAX_ERROR_SNIPPETS = 50
SNIPPET_CHARS = 160
_RUN_COLUMNS = (
    "run_key", "label", "task", "mode", "reward", "wall_seconds", "tokens_in", "tokens_out",
    "tool_calls", "near_match_loops", "flags_json", "failures_json",
)
_METRICS = ("reward", "wall_seconds", "tokens_in", "tokens_out", "tokens_total", "tool_calls", "near_match_loops")
_METRIC_DIGITS = {"reward": 4, "wall_seconds": 2}
_SEAT_FIELDS = ("pushes", "lines_added", "lines_removed", "denied_total", "tokens_total", "tool_calls", "error_calls")
_IDENTITY = ("run_key", "label", "task", "mode")


def _number(value: Any, digits: int | None) -> float | int | None:
    if value is None:
        return None
    assert isinstance(value, (int, float)) and math.isfinite(value)
    return round(float(value), digits) if digits is not None else int(value)


def _pair(a: Any, b: Any, digits: int | None = None) -> dict[str, Any]:
    if a is None or b is None:
        return {"a": a, "b": b, "delta": None}
    delta = round(b - a, digits) if digits is not None else b - a
    return {"a": a, "b": b, "delta": delta}


def _json_list(text: Any, field: str) -> list[Any]:
    value = json.loads(text or "[]")
    if not isinstance(value, list):
        raise ValueError(f"invalid {field}: expected a list")
    return value


def _resolve(conn: sqlite3.Connection, ref: str) -> tuple[Any, ...]:
    assert isinstance(ref, str)
    if not ref:
        raise ValueError("empty run reference")
    columns = ",".join(_RUN_COLUMNS)
    row = conn.execute(f"SELECT {columns} FROM runs WHERE run_key=?", (ref,)).fetchone()
    if row is not None:
        return tuple(row)
    rows = conn.execute(f"SELECT {columns} FROM runs WHERE label=? ORDER BY run_key LIMIT 2", (ref,)).fetchall()
    if not rows:
        raise ValueError(f"unknown run: {ref}")
    if len(rows) > 1:
        raise ValueError(f"ambiguous run label: {ref}")
    return tuple(rows[0])


def _run_summary(row: Sequence[Any]) -> dict[str, Any]:
    assert len(row) == len(_RUN_COLUMNS)
    data = dict(zip(_RUN_COLUMNS, row, strict=True))
    assert isinstance(data["run_key"], str) and data["run_key"]
    tokens_in, tokens_out = _number(data["tokens_in"], None), _number(data["tokens_out"], None)
    flags = _json_list(data["flags_json"], "flags_json")
    if not all(isinstance(flag, str) for flag in flags):
        raise ValueError(f"invalid flags_json for run {data['run_key']}")
    return {
        **{name: data[name] for name in _IDENTITY},
        "reward": _number(data["reward"], 4), "wall_seconds": _number(data["wall_seconds"], 2),
        "tokens_in": tokens_in, "tokens_out": tokens_out,
        "tokens_total": None if tokens_in is None or tokens_out is None else tokens_in + tokens_out,
        "tool_calls": _number(data["tool_calls"], None), "near_match_loops": _number(data["near_match_loops"], None),
        "flags": flags, "failures": _json_list(data["failures_json"], "failures_json"),
    }


def _load_seats(conn: sqlite3.Connection, key: str) -> dict[str, dict[str, Any]]:
    rows = conn.execute(
        "SELECT seat,model,pushes,lines_added,lines_removed,denied_total,tokens_in,tokens_out,tool_calls,error_calls "
        "FROM seats WHERE run_key=? ORDER BY seat LIMIT ?",
        (key, MAX_DIFF_SEATS + 1),
    ).fetchall()
    if len(rows) > MAX_DIFF_SEATS:
        raise ValueError(f"run {key} exceeds {MAX_DIFF_SEATS} seats")
    seats: dict[str, dict[str, Any]] = {}
    for seat, model, pushes, added, removed, denied, tokens_in, tokens_out, calls, errors in rows:
        assert isinstance(seat, str) and seat and seat not in seats
        seats[seat] = {
            "model": model, "pushes": int(pushes or 0), "lines_added": int(added or 0),
            "lines_removed": int(removed or 0), "denied_total": int(denied or 0),
            "tokens_total": int(tokens_in or 0) + int(tokens_out or 0),
            "tool_calls": int(calls or 0), "error_calls": int(errors or 0),
        }
    return seats


def _phase_counts(conn: sqlite3.Connection, key: str) -> tuple[dict[str, int], int]:
    total = int(conn.execute("SELECT COUNT(*) FROM records WHERE run_key=?", (key,)).fetchone()[0])
    if total > MAX_DIFF_RECORDS:
        raise ValueError(f"run {key} exceeds {MAX_DIFF_RECORDS} records")
    rows = conn.execute(
        "SELECT COALESCE(phase,'unknown'),COUNT(*) FROM records WHERE run_key=? GROUP BY 1 ORDER BY 1 LIMIT ?",
        (key, MAX_DIFF_PHASES + 1),
    ).fetchall()
    if len(rows) > MAX_DIFF_PHASES:
        raise ValueError(f"run {key} exceeds {MAX_DIFF_PHASES} phases")
    counts = {str(phase): int(count) for phase, count in rows}
    assert sum(counts.values()) == total
    return counts, total


def _error_snippets(conn: sqlite3.Connection, key: str) -> dict[str, Any]:
    count = int(conn.execute("SELECT COUNT(*) FROM records WHERE run_key=? AND is_error=1", (key,)).fetchone()[0])
    rows = conn.execute(
        "SELECT r.at,r.seat,COALESCE(r.phase,'unknown'),COALESCE(p.text,'')||COALESCE(r.suffix_text,'') "
        "FROM records r LEFT JOIN prefixes p ON p.digest=r.prefix_digest "
        "WHERE r.run_key=? AND r.is_error=1 ORDER BY r.at LIMIT ?",
        (key, MAX_ERROR_SNIPPETS),
    ).fetchall()
    snippets = [
        {"at": at, "seat": seat, "phase": phase, "text": " ".join(str(text).split())[:SNIPPET_CHARS]}
        for at, seat, phase, text in rows
    ]
    assert len(snippets) <= min(count, MAX_ERROR_SNIPPETS)
    return {"count": count, "snippets": snippets, "truncated": count > len(snippets)}


def _load_side(conn: sqlite3.Connection, row: Sequence[Any]) -> dict[str, Any]:
    summary = _run_summary(row)
    key = summary["run_key"]
    phases, records = _phase_counts(conn, key)
    return {"summary": summary, "seats": _load_seats(conn, key), "phases": phases,
            "records": records, "errors": _error_snippets(conn, key)}


def _list_diff(a: Sequence[Any], b: Sequence[Any]) -> dict[str, Any]:
    a_map = {canon(item): item for item in a}
    b_map = {canon(item): item for item in b}
    return {"a": list(a), "b": list(b),
            "added": [b_map[k] for k in sorted(b_map.keys() - a_map.keys())],
            "removed": [a_map[k] for k in sorted(a_map.keys() - b_map.keys())]}


def _seat_diff(a: Mapping[str, Mapping[str, Any]], b: Mapping[str, Mapping[str, Any]]) -> list[dict[str, Any]]:
    result = []
    for seat in sorted(a.keys() | b.keys()):
        left, right = a.get(seat), b.get(seat)
        row: dict[str, Any] = {"seat": seat, "present": {"a": left is not None, "b": right is not None},
                               "model": {"a": left["model"] if left else None, "b": right["model"] if right else None}}
        for field in _SEAT_FIELDS:
            row[field] = _pair(left[field] if left else None, right[field] if right else None)
        result.append(row)
    assert len(result) <= 2 * MAX_DIFF_SEATS
    return result


def diff_runs(db_path: Path, run_a: str, run_b: str) -> dict[str, Any]:
    assert isinstance(db_path, Path) and isinstance(run_a, str) and isinstance(run_b, str)
    if not db_path.is_file():
        raise ValueError(f"warehouse not found: {db_path}")
    with closing(store._readonly(db_path)) as conn:
        row_a, row_b = _resolve(conn, run_a), _resolve(conn, run_b)
        if row_a[0] == row_b[0]:
            raise ValueError(f"run-a and run-b resolve to the same run: {row_a[0]}")
        left, right = _load_side(conn, row_a), _load_side(conn, row_b)
    la, ra = left["summary"], right["summary"]
    phases = sorted(left["phases"].keys() | right["phases"].keys())
    report = {
        "a": {name: la[name] for name in _IDENTITY},
        "b": {name: ra[name] for name in _IDENTITY},
        "metrics": {name: _pair(la[name], ra[name], _METRIC_DIGITS.get(name)) for name in _METRICS},
        "flags": _list_diff(sorted(la["flags"]), sorted(ra["flags"])),
        "failures": _list_diff(la["failures"], ra["failures"]),
        "seats": _seat_diff(left["seats"], right["seats"]),
        "phases": {p: _pair(left["phases"].get(p, 0), right["phases"].get(p, 0)) for p in phases},
        "records": _pair(left["records"], right["records"]),
        "errors": {"a": left["errors"], "b": right["errors"],
                   "delta": right["errors"]["count"] - left["errors"]["count"]},
    }
    assert report["a"]["run_key"] != report["b"]["run_key"]
    return report


def _cell(value: Any) -> str:
    text = " ".join(str(value).split())
    return escape(text.replace("\\", "\\\\")).replace("|", "\\|").replace("`", "'")


def _fmt(value: Any) -> str:
    return "n/a" if value is None else _cell(value)


def _fmt_delta(value: Any) -> str:
    return "n/a" if value is None else f"{value:+}"


def _md_list_diff(title: str, diff: Mapping[str, Any]) -> list[str]:
    added = ", ".join(_cell(canon(item) if not isinstance(item, str) else item) for item in diff["added"])
    removed = ", ".join(_cell(canon(item) if not isinstance(item, str) else item) for item in diff["removed"])
    return [f"## {title}", "", f"- Added: {added or 'none'}", f"- Removed: {removed or 'none'}", ""]


def _md_errors(side: str, errors: Mapping[str, Any]) -> list[str]:
    more = " (truncated)" if errors["truncated"] else ""
    lines = [f"### Run {side} errors: {errors['count']}{more}", ""]
    for item in errors["snippets"]:
        lines.append(f"- {_cell(item['at'])} {_cell(item['seat'])} {_cell(item['phase'])}: {_cell(item['text'])}")
    return [*lines, ""] if errors["snippets"] else lines


def format_diff_md(report: Mapping[str, Any]) -> str:
    a, b = report["a"], report["b"]
    lines = [f"# Run diff: {_cell(a['label'])} vs {_cell(b['label'])}", "",
             "| Side | Run key | Label | Task | Mode |", "| --- | --- | --- | --- | --- |"]
    for side, run in (("A", a), ("B", b)):
        lines.append(f"| {side} | {_fmt(run['run_key'])} | {_fmt(run['label'])} | {_fmt(run['task'])} | {_fmt(run['mode'])} |")
    lines.extend(["", "## Metrics", "", "| Metric | A | B | Delta |", "| --- | ---: | ---: | ---: |"])
    for name, pair in report["metrics"].items():
        lines.append(f"| {name} | {_fmt(pair['a'])} | {_fmt(pair['b'])} | {_fmt_delta(pair['delta'])} |")
    lines.append("")
    lines.extend(_md_list_diff("Flags", report["flags"]))
    lines.extend(_md_list_diff("Failures", report["failures"]))
    header = " | ".join(_SEAT_FIELDS)
    lines.extend(["## Seats", "", f"| Seat | Model A | Model B | {header} |",
                  "| --- | --- | --- |" + " ---: |" * len(_SEAT_FIELDS)])
    for seat in report["seats"]:
        cells = " | ".join(f"{_fmt(seat[f]['a'])} / {_fmt(seat[f]['b'])} ({_fmt_delta(seat[f]['delta'])})" for f in _SEAT_FIELDS)
        lines.append(f"| {_cell(seat['seat'])} | {_fmt(seat['model']['a'])} | {_fmt(seat['model']['b'])} | {cells} |")
    lines.extend(["", "## Phases", "", "| Phase | A | B | Delta |", "| --- | ---: | ---: | ---: |"])
    for phase, pair in report["phases"].items():
        lines.append(f"| {_cell(phase)} | {pair['a']} | {pair['b']} | {_fmt_delta(pair['delta'])} |")
    records = report["records"]
    lines.extend(["", f"Records: {records['a']} / {records['b']} ({_fmt_delta(records['delta'])}).", "",
                  f"## Errors ({_fmt_delta(report['errors']['delta'])})", ""])
    lines.extend(_md_errors("A", report["errors"]["a"]))
    lines.extend(_md_errors("B", report["errors"]["b"]))
    return "\n".join(lines).rstrip("\n")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites.diff_runs")
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--run-a", required=True)
    parser.add_argument("--run-b", required=True)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--out", type=Path)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        report = diff_runs(args.db, args.run_a, args.run_b)
        text = canon(report) if args.json else format_diff_md(report)
        if args.out is None:
            print(text)
        else:
            args.out.write_text(text + "\n", encoding="utf-8")
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    return 0


_DST_RUNS = (
    ("run-key-a", "alpha", 0.0, 120.5, 1000, 200, 30, 2, ["ownership_violation", "startup_claim_friction"], ["test_patch_route"]),
    ("run-key-b", "beta", 1.0, 90.25, 800, 300, 25, 0, ["startup_claim_friction", "late_push"], []),
    ("dup-1", "dup", 1.0, 10.0, 1, 1, 1, 0, [], []),
    ("dup-2", "dup", 0.0, 11.0, 1, 1, 1, 0, [], []),
)
_DST_SEATS = (
    ("run-key-a", "main", "model-x", 2, 40, 5, 1, 600, 100, 18, 2),
    ("run-key-a", "helper", "model-y", 1, 10, 2, 3, 400, 100, 12, 4),
    ("run-key-b", "main", "model-x", 3, 55, 9, 0, 500, 200, 15, 1),
    ("run-key-b", "reviewer", "model-z", 0, 0, 0, 0, 300, 100, 10, 0),
)
_DST_PREFIX = ("abcdef012345", "pytest -q tests/test_api.py ::")
_DST_RECORDS = (
    ("run-key-a", "a-1", "main", None, "apply patch", 0, "edit"),
    ("run-key-a", "a-2", "helper", None, "rewrite handler", 0, "edit"),
    ("run-key-a", "a-3", "main", _DST_PREFIX[0], " FAILED test_patch_route", 1, "test"),
    ("run-key-b", "b-1", "main", None, "grep route", 0, "search"),
    ("run-key-b", "b-2", "main", None, "apply patch", 0, "edit"),
    ("run-key-b", "b-3", "reviewer", None, "Traceback:  KeyError | id", 1, "test"),
    ("run-key-b", "b-4", "reviewer", None, "pytest ok", 0, "test"),
)


def _seed_dst(db_path: Path) -> None:
    with closing(sqlite3.connect(db_path)) as conn, conn:
        store._init_db(conn)
        for key, label, reward, wall, t_in, t_out, calls, loops, flags, failures in _DST_RUNS:
            conn.execute(
                "INSERT INTO runs(run_key,label,task,mode,reward,wall_seconds,tokens_in,tokens_out,tool_calls,"
                "near_match_loops,flags_json,failures_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (key, label, "api", "team", reward, wall, t_in, t_out, calls, loops, canon(flags), canon(failures)),
            )
        for key, seat, model, pushes, added, removed, denied, t_in, t_out, calls, errors in _DST_SEATS:
            conn.execute(
                "INSERT INTO seats VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (key, seat, model, pushes, added, removed, denied, 0.0, 0, t_in, t_out, calls, errors, 0, "{}"),
            )
        conn.execute("INSERT INTO prefixes VALUES (?,?,?)", (*_DST_PREFIX, len(_DST_PREFIX[1].encode())))
        for key, at, seat, digest, suffix, is_error, phase in _DST_RECORDS:
            conn.execute("INSERT INTO records VALUES (?,?,?,?,?,?,?,?,?)",
                         (key, at, "tool", "agent", seat, digest, suffix, is_error, phase))


def _expect_value_error(db_path: Path, run_a: str, run_b: str) -> None:
    try:
        diff_runs(db_path, run_a, run_b)
    except ValueError:
        return
    raise AssertionError((run_a, run_b))


def _expect_exit(argv: Sequence[str]) -> None:
    try:
        with redirect_stderr(StringIO()), redirect_stdout(StringIO()):
            main(argv)
    except SystemExit as exc:
        assert exc.code == 2, (argv, exc.code)
        return
    raise AssertionError(argv)


def _check_report(report: Mapping[str, Any]) -> None:
    metrics = report["metrics"]
    assert metrics["reward"] == {"a": 0.0, "b": 1.0, "delta": 1.0}
    assert metrics["wall_seconds"]["delta"] == -30.25
    assert metrics["tokens_total"] == {"a": 1200, "b": 1100, "delta": -100}
    assert metrics["tool_calls"]["delta"] == -5 and metrics["near_match_loops"]["delta"] == -2
    assert report["flags"]["added"] == ["late_push"] and report["flags"]["removed"] == ["ownership_violation"]
    assert report["failures"]["added"] == [] and report["failures"]["removed"] == ["test_patch_route"]
    seats = {seat["seat"]: seat for seat in report["seats"]}
    assert list(seats) == ["helper", "main", "reviewer"]
    assert seats["main"]["pushes"] == {"a": 2, "b": 3, "delta": 1}
    assert seats["main"]["tokens_total"] == {"a": 700, "b": 700, "delta": 0}
    assert seats["helper"]["present"] == {"a": True, "b": False} and seats["helper"]["error_calls"]["delta"] is None
    assert seats["reviewer"]["model"] == {"a": None, "b": "model-z"}
    assert report["phases"] == {"edit": {"a": 2, "b": 1, "delta": -1}, "search": {"a": 0, "b": 1, "delta": 1},
                                "test": {"a": 1, "b": 2, "delta": 1}}
    assert report["records"] == {"a": 3, "b": 4, "delta": 1}
    errors = report["errors"]
    assert errors["delta"] == 0 and errors["a"]["count"] == 1 and not errors["b"]["truncated"]
    assert errors["a"]["snippets"][0]["text"] == "pytest -q tests/test_api.py :: FAILED test_patch_route"
    assert errors["b"]["snippets"][0] == {"at": "b-3", "seat": "reviewer", "phase": "test", "text": "Traceback: KeyError | id"}


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    db_path = root / "diff.db"
    _seed_dst(db_path)
    report = diff_runs(db_path, "alpha", "beta")
    _check_report(report)
    assert diff_runs(db_path, "run-key-a", "run-key-b") == report
    assert diff_runs(db_path, "alpha", "run-key-b") == report
    assert diff_runs(db_path, "beta", "alpha")["metrics"]["reward"]["delta"] == -1.0
    assert diff_runs(db_path, "dup-1", "dup-2")["metrics"]["wall_seconds"]["delta"] == 1.0
    for run_a, run_b in (("alpha", "alpha"), ("alpha", "run-key-a"), ("dup", "alpha"), ("alpha", "nope"), ("", "beta")):
        _expect_value_error(db_path, run_a, run_b)
    _expect_value_error(root / "missing.db", "alpha", "beta")
    rendered = format_diff_md(report)
    assert rendered.startswith("# Run diff: alpha vs beta\n")
    assert "| reward | 0.0 | 1.0 | +1.0 |" in rendered and "| edit | 2 | 1 | -1 |" in rendered
    assert "- Added: late_push" in rendered and "KeyError \\| id" in rendered
    with redirect_stdout(StringIO()) as output:
        assert main(["--db", str(db_path), "--run-a", "alpha", "--run-b", "beta", "--json"]) == 0
    assert output.getvalue() == canon(report) + "\n"
    with redirect_stdout(StringIO()) as output:
        assert main(["--db", str(db_path), "--run-a", "alpha", "--run-b", "beta"]) == 0
    assert output.getvalue() == rendered + "\n"
    out_path = root / "diff.json"
    with redirect_stdout(StringIO()) as output:
        assert main(["--db", str(db_path), "--run-a", "run-key-a", "--run-b", "beta", "--json", "--out", str(out_path)]) == 0
    assert output.getvalue() == "" and json.loads(out_path.read_text(encoding="utf-8")) == report
    md_path = root / "diff.md"
    assert main(["--db", str(db_path), "--run-a", "alpha", "--run-b", "beta", "--out", str(md_path)]) == 0
    assert md_path.read_text(encoding="utf-8") == rendered + "\n"
    base = ["--db", str(db_path), "--run-a", "alpha"]
    for argv in ([*base, "--run-b", "dup"], [*base, "--run-b", "alpha"], [*base, "--run-b", "nope"], base,
                 ["--db", str(root / "missing.db"), "--run-a", "alpha", "--run-b", "beta"],
                 [*base, "--run-b", "beta", "--out", str(root)]):
        _expect_exit(argv)


if __name__ == "__main__":
    raise SystemExit(main())
