from __future__ import annotations

import argparse
import json
import math
import random
import sqlite3
import statistics
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from functools import partial
from io import StringIO
from pathlib import Path
from typing import Any, NamedTuple

from . import store
from .rt_common import canon

MAX_SEAT_ROWS = 200_000
FILTER_NAMES = ("task", "mode", "model")
WARNING_METRICS = ("free_rider_rate", "denial_rate", "error_rate")
_SQL = (
    "SELECT seats.run_key, seats.seat, COALESCE(seats.model,'unknown'), runs.reward, "
    "COALESCE(seats.pushes,0), COALESCE(seats.lines_added,0), COALESCE(seats.lines_removed,0), "
    "COALESCE(seats.denied_total,0), seats.handoff_wait_sec, COALESCE(seats.free_rider,0), "
    "COALESCE(seats.tokens_in,0)+COALESCE(seats.tokens_out,0), COALESCE(seats.tool_calls,0), "
    "COALESCE(seats.error_calls,0), COALESCE(seats.near_match_loops,0) "
    "FROM seats JOIN runs USING(run_key) "
    "WHERE (? IS NULL OR runs.task=?) AND (? IS NULL OR runs.mode=?) "
    "AND (? IS NULL OR COALESCE(seats.model,'unknown')=?) "
    "ORDER BY seats.run_key, seats.seat LIMIT ?"
)
_COLUMNS = (
    ("Seats", "seat_count"), ("Runs", "runs"), ("Passed", "passed"), ("Pass rate", "pass_rate"),
    ("Pushes", "pushes_total"), ("Mean +lines", "mean_lines_added"), ("Mean -lines", "mean_lines_removed"),
    ("Denied", "denied_total"), ("Denial rate", "denial_rate"), ("Free riders", "free_rider_count"),
    ("Free-rider rate", "free_rider_rate"), ("Median wait s", "median_handoff_wait_sec"),
    ("Mean wait s", "mean_handoff_wait_sec"), ("Tokens", "tokens_total"), ("Tool calls", "tool_calls_total"),
    ("Errors", "error_calls_total"), ("Error rate", "error_rate"), ("Loops", "near_match_loops_total"),
)


class SeatRow(NamedTuple):
    run_key: str
    seat: str
    model: str
    reward: float | None
    pushes: int
    lines_added: int
    lines_removed: int
    denied: int
    handoff_wait_sec: float | None
    free_rider: int
    tokens: int
    tool_calls: int
    error_calls: int
    near_match_loops: int


def _check_filters(filters: Mapping[str, Any]) -> None:
    assert tuple(filters) == FILTER_NAMES
    for name, value in filters.items():
        if value is not None and (not isinstance(value, str) or not value):
            raise ValueError(f"{name} filter must be a non-empty string")


def _is_number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _parse_row(raw: Sequence[Any]) -> SeatRow:
    assert len(raw) == len(SeatRow._fields)
    row = SeatRow(*raw)
    names_ok = all(isinstance(text, str) and text for text in (row.run_key, row.seat, row.model))
    counts = (row.pushes, row.lines_added, row.lines_removed, row.denied, row.tokens,
              row.tool_calls, row.error_calls, row.near_match_loops)
    counts_ok = all(type(count) is int and count >= 0 for count in counts)
    reward_ok = row.reward is None or _is_number(row.reward)
    wait = row.handoff_wait_sec
    wait_ok = wait is None or (_is_number(wait) and wait >= 0)
    if not (names_ok and counts_ok and reward_ok and wait_ok and row.free_rider in (0, 1)):
        raise ValueError(f"invalid seat row {row.run_key!r}/{row.seat!r}")
    return row


def _load_rows(conn: sqlite3.Connection, filters: Mapping[str, str | None], limit: int) -> list[SeatRow]:
    assert 0 < limit <= MAX_SEAT_ROWS
    params = [filters[name] for name in FILTER_NAMES for _ in range(2)]
    rows: list[SeatRow] = []
    for index, raw in enumerate(conn.execute(_SQL, (*params, limit + 1))):
        if index >= limit:
            raise ValueError(f"seat stats exceed {limit} seat rows; add filters")
        rows.append(_parse_row(raw))
    assert len(rows) <= limit
    return rows


def _ratio(numerator: float, denominator: int) -> float | None:
    assert numerator >= 0 and denominator >= 0
    return round(numerator / denominator, 6) if denominator else None


def _metrics(rows: Sequence[SeatRow]) -> dict[str, Any]:
    seat_count = len(rows)
    assert seat_count <= MAX_SEAT_ROWS
    rewards: dict[str, float | None] = {}
    for row in rows:
        assert rewards.get(row.run_key, row.reward) == row.reward
        rewards[row.run_key] = row.reward
    measured = [reward for reward in rewards.values() if reward is not None]
    passed = sum(1 for reward in measured if reward == 1)
    waits = [row.handoff_wait_sec for row in rows if row.handoff_wait_sec is not None]
    free_riders = sum(row.free_rider for row in rows)
    tool_calls = sum(row.tool_calls for row in rows)
    error_calls = sum(row.error_calls for row in rows)
    added, removed = sum(row.lines_added for row in rows), sum(row.lines_removed for row in rows)
    result = {
        "seat_count": seat_count, "runs": len(rewards), "unmeasured_runs": len(rewards) - len(measured),
        "passed": passed, "pass_rate": _ratio(passed, len(measured)), "pushes_total": sum(row.pushes for row in rows),
        "mean_lines_added": _ratio(added, seat_count), "mean_lines_removed": _ratio(removed, seat_count),
        "denied_total": sum(row.denied for row in rows),
        "denial_rate": _ratio(sum(1 for row in rows if row.denied > 0), seat_count),
        "free_rider_count": free_riders, "free_rider_rate": _ratio(free_riders, seat_count),
        "median_handoff_wait_sec": round(statistics.median(waits), 6) if waits else None,
        "mean_handoff_wait_sec": round(statistics.fmean(waits), 6) if waits else None,
        "handoff_wait_samples": len(waits), "tokens_total": sum(row.tokens for row in rows),
        "tool_calls_total": tool_calls, "error_calls_total": error_calls, "error_rate": _ratio(error_calls, tool_calls),
        "near_match_loops_total": sum(row.near_match_loops for row in rows),
    }
    assert 0 <= passed <= len(measured) <= len(rewards) <= seat_count
    assert 0 <= free_riders <= seat_count and len(waits) <= seat_count
    return result


def _grouped(rows: Sequence[SeatRow], field: str) -> dict[str, dict[str, Any]]:
    assert field in ("seat", "model")
    groups: dict[str, list[SeatRow]] = {}
    for row in rows:
        groups.setdefault(getattr(row, field), []).append(row)
    assert sum(len(members) for members in groups.values()) == len(rows)
    return {name: _metrics(groups[name]) for name in sorted(groups)}


def _warnings(seats: Mapping[str, Mapping[str, Any]]) -> list[dict[str, Any]]:
    warnings: list[dict[str, Any]] = []
    for metric in WARNING_METRICS:
        ranked = sorted((-seats[name][metric], name) for name in seats if seats[name][metric])
        if not ranked:
            continue
        value, name = -ranked[0][0], ranked[0][1]
        assert value > 0
        message = f"seat {name} has the highest {metric}: {value:.1%}"
        warnings.append({"metric": metric, "seat": name, "value": value, "message": message})
    assert len(warnings) <= len(WARNING_METRICS)
    return warnings


def analyze_seats(
    db_path: Path,
    task_filter: str | None = None,
    mode_filter: str | None = None,
    model_filter: str | None = None,
) -> dict[str, Any]:
    assert isinstance(db_path, Path)
    filters = {"task": task_filter, "mode": mode_filter, "model": model_filter}
    _check_filters(filters)
    with closing(store._readonly(db_path)) as conn:
        rows = _load_rows(conn, filters, MAX_SEAT_ROWS)
    seats = _grouped(rows, "seat")
    models = _grouped(rows, "model")
    overall = _metrics(rows)
    assert overall["seat_count"] == sum(group["seat_count"] for group in seats.values())
    assert overall["seat_count"] == sum(group["seat_count"] for group in models.values())
    return {"filters": filters, "overall": overall, "seats": seats, "models": models, "warnings": _warnings(seats)}


def _text_md(text: str) -> str:
    return text.replace(chr(92), chr(92) * 2).replace("|", chr(92) + "|").replace("\n", " ")


def _value_md(key: str, value: Any) -> str:
    if value is None:
        return "—"
    if key.endswith("_rate"):
        return f"{value:.1%}"
    if isinstance(value, float):
        return f"{value:.2f}"
    return str(value)


def _table_md(title: str, label: str, groups: Mapping[str, Mapping[str, Any]]) -> list[str]:
    lines = ["", title, "-" * len(title), ""]
    if not groups:
        return [*lines, "No seat rows."]
    header = [label, *(name for name, _ in _COLUMNS)]
    lines.extend(["| " + " | ".join(header) + " |", "|" + "---|" * len(header)])
    for name in sorted(groups):
        cells = [_text_md(name), *(_value_md(key, groups[name][key]) for _, key in _COLUMNS)]
        lines.append("| " + " | ".join(cells) + " |")
    return lines


def format_seat_stats_md(report: Mapping[str, Any]) -> str:
    filters = report["filters"]
    shown = ", ".join(f"{name}={_text_md(value)}" for name, value in filters.items() if value is not None)
    lines = ["Seat statistics", "=" * 15, "", f"Filters: {shown or 'none'}"]
    lines.extend(_table_md("Overall", "Scope", {"all": report["overall"]}))
    lines.extend(_table_md("By seat", "Seat", report["seats"]))
    lines.extend(_table_md("By model", "Model", report["models"]))
    lines.extend(["", "Warnings", "-" * 8, ""])
    lines.extend([f"- {_text_md(warning['message'])}" for warning in report["warnings"]] or ["- none"])
    lines.extend(["", "Denial rate counts seats with at least 1 denial. Error rate divides error calls by tool calls.",
                  "Pass rate excludes unmeasured runs. Undefined values show as —."])
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m repo_suites.seat_stats")
    parser.add_argument("--db", required=True, type=Path)
    for name in FILTER_NAMES:
        parser.add_argument(f"--{name}")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    for name in FILTER_NAMES:
        if getattr(args, name) == "":
            parser.error(f"--{name} must not be empty")
    try:
        report = analyze_seats(args.db, args.task, args.mode, args.model)
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    text = canon(report) if args.json else format_seat_stats_md(report)
    if args.out is None:
        print(text)
        return 0
    try:
        args.out.write_text(text + "\n", encoding="utf-8")
    except OSError as exc:
        parser.error(f"cannot write --out: {exc}")
    return 0


_DstSeat = tuple[str, str | None, tuple[int, ...], float | None]
_DST_RUNS: tuple[tuple[str, str, str, float | None, tuple[_DstSeat, ...]], ...] = (
    ("r1", "alpha", "team", 1.0, (("lead", "m-a", (2, 10, 2, 0, 0, 100, 50, 10, 1, 0), None),
                                  ("helper", "m-b", (0, 0, 0, 2, 1, 20, 10, 4, 2, 1), 4.0))),
    ("r2", "alpha", "team", 0.0, (("lead", "m-a", (1, 4, 1, 1, 0, 80, 20, 8, 0, 0), None),
                                  ("helper", "m-b", (1, 6, 0, 0, 0, 30, 10, 6, 3, 2), 8.0))),
    ("r3", "beta", "solo", 1.0, (("lead", "m-a", (3, 20, 5, 0, 0, 200, 100, 12, 0, 0), None),)),
    ("r4", "beta", "team", None, (("lead", None, (0,) * 10, None), ("helper", "m-b", (0, 0, 0, 1, 1, 5, 5, 2, 0, 0), 2.0))),
)
_SEAT_COLUMNS = "run_key,seat,model,pushes,lines_added,lines_removed,denied_total,free_rider,tokens_in,tokens_out,tool_calls,error_calls,near_match_loops,handoff_wait_sec"
_SEAT_INSERT = f"INSERT INTO seats({_SEAT_COLUMNS}) VALUES ({','.join('?' * 14)})"


def _seed_dst(db: Path, seed: int | None) -> None:
    rng = random.Random(0 if seed is None else seed)
    runs = list(_DST_RUNS) if seed is not None else []
    seats = [(run[0], seat) for run in runs for seat in run[4]]
    rng.shuffle(runs)
    rng.shuffle(seats)
    db.unlink(missing_ok=True)
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
        for key, task, mode, reward, _ in runs:
            conn.execute("INSERT INTO runs(run_key,label,task,mode,reward) VALUES (?,?,?,?,?)", (key, key, task, mode, reward))
        for key, (seat, model, counts, wait) in seats:
            assert len(counts) == 10
            conn.execute(_SEAT_INSERT, (key, seat, model, *counts, wait))


def _dst_full(report: Mapping[str, Any]) -> None:
    assert report["overall"] == {
        "seat_count": 7, "runs": 4, "unmeasured_runs": 1, "passed": 2, "pass_rate": 0.666667,
        "pushes_total": 7, "mean_lines_added": 5.714286, "mean_lines_removed": 1.142857,
        "denied_total": 4, "denial_rate": 0.428571, "free_rider_count": 2, "free_rider_rate": 0.285714,
        "median_handoff_wait_sec": 4.0, "mean_handoff_wait_sec": 4.666667, "handoff_wait_samples": 3,
        "tokens_total": 630, "tool_calls_total": 42, "error_calls_total": 6, "error_rate": 0.142857, "near_match_loops_total": 3,
    }
    helper, lead = report["seats"]["helper"], report["seats"]["lead"]
    assert list(report["seats"]) == ["helper", "lead"]
    assert (helper["seat_count"], helper["passed"], helper["pass_rate"], helper["denial_rate"]) == (3, 1, 0.5, 0.666667)
    assert (helper["free_rider_rate"], helper["median_handoff_wait_sec"], helper["error_rate"]) == (0.666667, 4.0, 0.416667)
    assert (lead["seat_count"], lead["mean_lines_added"], lead["denial_rate"], lead["error_rate"]) == (4, 8.5, 0.25, 0.033333)
    assert lead["median_handoff_wait_sec"] is None and lead["free_rider_rate"] == 0.0
    models = report["models"]
    assert list(models) == ["m-a", "m-b", "unknown"]
    assert (models["m-a"]["seat_count"], models["m-a"]["pass_rate"], models["m-b"]["pass_rate"]) == (3, 0.666667, 0.5)
    assert models["unknown"]["pass_rate"] is None and models["unknown"]["unmeasured_runs"] == 1
    warned = [(warning["metric"], warning["seat"], warning["value"]) for warning in report["warnings"]]
    assert warned == [("free_rider_rate", "helper", 0.666667), ("denial_rate", "helper", 0.666667), ("error_rate", "helper", 0.416667)]


def _expect_value_error(call: Callable[[], Any]) -> None:
    try:
        call()
    except ValueError:
        return
    raise AssertionError(call)


def _dst_filters(db: Path) -> None:
    alpha = analyze_seats(db, "alpha")["overall"]
    assert (alpha["seat_count"], alpha["runs"], alpha["passed"], alpha["pass_rate"]) == (4, 2, 1, 0.5)
    solo = analyze_seats(db, mode_filter="solo")
    assert list(solo["seats"]) == ["lead"] and solo["warnings"] == []
    helper_only = analyze_seats(db, model_filter="m-b")
    assert list(helper_only["seats"]) == ["helper"] and helper_only["overall"]["seat_count"] == 3
    assert list(analyze_seats(db, model_filter="unknown")["models"]) == ["unknown"]
    beta_team = analyze_seats(db, "beta", "team")["overall"]
    assert beta_team["seat_count"] == 2 and beta_team["pass_rate"] is None and beta_team["unmeasured_runs"] == 1
    none = analyze_seats(db, "missing")
    assert none["seats"] == {} and none["warnings"] == [] and none["overall"]["mean_lines_added"] is None
    assert "No seat rows." in format_seat_stats_md(none)
    for bad in (("",), (None, ""), (None, None, ""), (None, 3), (["alpha"],)):
        _expect_value_error(partial(analyze_seats, db, *bad))
    with closing(store._readonly(db)) as conn:
        _expect_value_error(partial(_load_rows, conn, dict.fromkeys(FILTER_NAMES), 3))


def _expect_exit(argv: Sequence[str]) -> None:
    with redirect_stderr(StringIO()), redirect_stdout(StringIO()):
        try:
            main(argv)
        except SystemExit as exc:
            assert exc.code == 2, argv
            return
    raise AssertionError(argv)


def _dst_cli(db: Path, root: Path, rendered: str) -> None:
    with redirect_stdout(StringIO()) as out:
        assert main(["--db", str(db)]) == 0
    assert out.getvalue() == rendered + "\n"
    with redirect_stdout(StringIO()) as out:
        assert main(["--db", str(db), "--task", "alpha", "--json"]) == 0
    assert out.getvalue() == canon(analyze_seats(db, "alpha")) + "\n"
    md_out, json_out = root / "seat-stats.md", root / "seat-stats.json"
    with redirect_stdout(StringIO()) as out:
        assert main(["--db", str(db), "--out", str(md_out)]) == 0
        assert main(["--db", str(db), "--model", "m-b", "--json", "--out", str(json_out)]) == 0
    assert out.getvalue() == "" and md_out.read_text(encoding="utf-8") == rendered + "\n"
    assert json.loads(json_out.read_text(encoding="utf-8")) == analyze_seats(db, model_filter="m-b")
    for argv in ([], ["--db", str(db), "--task", ""], ["--db", str(db), "--mode", ""], ["--db", str(db), "--model", ""],
                 ["--db", str(root / "absent.db")], ["--db", str(db), "--out", str(root / "absent" / "x.md")],
                 ["--db", str(db), "--bogus"]):
        _expect_exit(argv)


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    empty = root / "empty.db"
    _seed_dst(empty, None)
    blank = analyze_seats(empty)
    assert blank["overall"]["seat_count"] == 0 and blank["overall"]["pass_rate"] is None
    assert blank["seats"] == {} and blank["models"] == {} and blank["warnings"] == []
    db = root / "seats.db"
    _seed_dst(db, 20261206)
    report = analyze_seats(db)
    _dst_full(report)
    for seed in range(20261207, 20261211):
        shuffled = root / f"seats-{seed}.db"
        _seed_dst(shuffled, seed)
        assert canon(analyze_seats(shuffled)) == canon(report)
    _dst_filters(db)
    rendered = format_seat_stats_md(report)
    assert rendered.startswith("Seat statistics\n") and chr(35) not in rendered and chr(92) + "$" not in rendered
    row = "| helper | 3 | 3 | 1 | 50.0% | 1 | 2.00 | 0.00 | 3 | 66.7% | 2 | 66.7% | 4.00 | 4.67 | 80 | 12 | 5 | 41.7% | 3 |"
    assert row in rendered and "- seat helper has the highest error_rate: 41.7%" in rendered
    _dst_cli(db, root, rendered)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("INSERT INTO runs(run_key,label,task,mode,reward) VALUES ('r9','r9','alpha','team',1)")
        conn.execute("INSERT INTO seats(run_key,seat,pushes) VALUES ('r9','lead',-1)")
    _expect_value_error(partial(analyze_seats, db))
    _expect_exit(["--db", str(db)])


if __name__ == "__main__":
    raise SystemExit(main())
