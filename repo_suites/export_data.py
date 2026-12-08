from __future__ import annotations

import argparse
import csv
import json
import sqlite3
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from . import store
from .rt_common import canon

MAX_EXPORT_ROWS = 200_000
RUN_COLUMNS = (
    "run_key", "label", "task", "mode", "reward", "chain_ok", "wall_seconds",
    "tokens_in", "tokens_out", "tokens_total", "tool_calls", "near_match_loops",
    "flags", "failures", "models",
)
SEAT_COLUMNS = (
    "run_key", "label", "task", "mode", "seat", "model", "pushes", "lines_added",
    "lines_removed", "denied_total", "handoff_wait_sec", "free_rider", "tokens_in",
    "tokens_out", "tool_calls", "error_calls", "near_match_loops",
)


def _where(filters: Mapping[str, str | None]) -> tuple[str, tuple[str, ...]]:
    assert set(filters) == {"task", "mode", "model"}
    predicates = []
    values = []
    for name, expression in (
        ("task", "r.task = ?"),
        ("mode", "r.mode = ?"),
        ("model", "EXISTS (SELECT 1 FROM seats m WHERE m.run_key = r.run_key AND m.model = ?)"),
    ):
        value = filters[name]
        if value is None:
            continue
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{name} filter must be non-empty")
        predicates.append(expression)
        values.append(value)
    assert len(predicates) == len(values) <= 3
    return (" WHERE " + " AND ".join(predicates) if predicates else ""), tuple(values)


def _bounded_rows(
    conn: sqlite3.Connection, sql: str, values: tuple[str, ...], table: str,
) -> list[sqlite3.Row]:
    assert table in ("runs", "seats") and MAX_EXPORT_ROWS > 0
    rows = conn.execute(sql + " LIMIT ?", (*values, MAX_EXPORT_ROWS + 1)).fetchall()
    if len(rows) > MAX_EXPORT_ROWS:
        raise ValueError(f"export exceeds {MAX_EXPORT_ROWS} {table} rows")
    return rows


def _load_rows(
    db_path: Path, filters: Mapping[str, str | None],
) -> tuple[list[sqlite3.Row], list[sqlite3.Row]]:
    where, values = _where(filters)
    with closing(store._readonly(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        runs = _bounded_rows(
            conn,
            "SELECT r.run_key,r.label,r.task,r.mode,r.reward,r.chain_ok,r.wall_seconds,"
            "r.tokens_in,r.tokens_out,r.tokens_in+r.tokens_out AS tokens_total,"
            "r.tool_calls,r.near_match_loops,r.flags_json AS flags,r.failures_json AS failures "
            "FROM runs r" + where + " ORDER BY r.run_key",
            values, "runs",
        )
        seats = _bounded_rows(
            conn,
            "SELECT r.run_key,r.label,r.task,r.mode," + ",".join(
                f"s.{name}" for name in SEAT_COLUMNS[4:]
            ) + " FROM runs r JOIN seats s ON s.run_key = r.run_key" + where
            + " ORDER BY r.run_key,s.seat",
            values, "seats",
        )
    return runs, seats


def _models_by_run(seats: Sequence[sqlite3.Row]) -> dict[str, list[str]]:
    assert len(seats) <= MAX_EXPORT_ROWS
    models: dict[str, set[str]] = {}
    for row in seats:
        key, model = row["run_key"], row["model"]
        assert isinstance(key, str) and key
        if model is not None:
            assert isinstance(model, str)
            if model:
                models.setdefault(key, set()).add(model)
    return {key: sorted(names) for key, names in models.items()}


def _decode_list(value: str | None, field: str) -> list[Any]:
    result = json.loads(value or "[]")
    if not isinstance(result, list):
        raise ValueError(f"{field} must contain a JSON array")
    return result


def _run_records(
    runs: Sequence[sqlite3.Row], models: Mapping[str, list[str]],
) -> Iterator[dict[str, Any]]:
    assert len(runs) <= MAX_EXPORT_ROWS
    for row in runs:
        record = dict(row)
        assert isinstance(record["run_key"], str) and record["run_key"]
        if record["chain_ok"] is not None:
            assert record["chain_ok"] in (0, 1)
            record["chain_ok"] = bool(record["chain_ok"])
        for field in ("flags", "failures"):
            record[field] = _decode_list(record[field], field)
        record["models"] = models.get(record["run_key"], [])
        yield record


def _seat_records(seats: Sequence[sqlite3.Row]) -> Iterator[dict[str, Any]]:
    assert len(seats) <= MAX_EXPORT_ROWS
    for row in seats:
        record = dict(row)
        assert isinstance(record["seat"], str) and record["seat"]
        if record["free_rider"] is not None:
            assert record["free_rider"] in (0, 1)
            record["free_rider"] = bool(record["free_rider"])
        yield record


def _write_records(
    path: Path, fmt: str, columns: Sequence[str], records: Iterable[dict[str, Any]],
) -> int:
    assert fmt in ("csv", "jsonl") and columns
    count = 0
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns)
        if fmt == "csv":
            writer.writeheader()
        for record in records:
            assert set(record) == set(columns) and count < MAX_EXPORT_ROWS
            if fmt == "csv":
                writer.writerow({
                    key: canon(value) if isinstance(value, list) else value
                    for key, value in record.items()
                })
            else:
                handle.write(canon(record) + "\n")
            count += 1
    return count


def export_dataset(
    db_path: Path, out_dir: Path, fmt: str = "csv", task_filter: str | None = None,
    mode_filter: str | None = None, model_filter: str | None = None,
) -> dict[str, Any]:
    assert isinstance(db_path, Path) and isinstance(out_dir, Path)
    if fmt not in ("csv", "jsonl"):
        raise ValueError("format must be csv or jsonl")
    filters = {"mode": mode_filter, "model": model_filter, "task": task_filter}
    runs, seats = _load_rows(db_path, filters)
    runs_file, seats_file = out_dir / f"runs.{fmt}", out_dir / f"seats.{fmt}"
    for path in (runs_file, seats_file):
        if path.resolve() == db_path.resolve() or (path.exists() and path.samefile(db_path)):
            raise ValueError("export file must not overwrite the database")
    out_dir.mkdir(parents=True, exist_ok=True)
    models = _models_by_run(seats)
    runs_count = _write_records(runs_file, fmt, RUN_COLUMNS, _run_records(runs, models))
    seats_count = _write_records(seats_file, fmt, SEAT_COLUMNS, _seat_records(seats))
    assert runs_count == len(runs) and seats_count == len(seats)
    return {
        "filters": filters,
        "fmt": fmt,
        "out_dir": str(out_dir),
        "runs_file": str(runs_file),
        "runs_rows": runs_count,
        "seats_file": str(seats_file),
        "seats_rows": seats_count,
    }


def format_export_data_md(report: Mapping[str, Any]) -> str:
    assert report["fmt"] in ("csv", "jsonl")
    filters = report["filters"]
    return "\n".join([
        "## Dataset export",
        "",
        f"- Format: {report['fmt']}",
        f"- Output directory: {report['out_dir']}",
        f"- Runs: {report['runs_rows']} ({report['runs_file']})",
        f"- Seats: {report['seats_rows']} ({report['seats_file']})",
        f"- Filters: {canon(filters)}",
    ])


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m repo_suites store export")
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--out-dir", required=True, type=Path)
    parser.add_argument("--format", choices=("csv", "jsonl"), default="csv")
    parser.add_argument("--task")
    parser.add_argument("--mode")
    parser.add_argument("--model", help="select runs with this model in any seat")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        report = export_dataset(args.db, args.out_dir, args.format, args.task, args.mode, args.model)
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    print(canon(report) if args.json else format_export_data_md(report))
    return 0


def _seed_dst(db_path: Path) -> None:
    assert not db_path.exists()
    with closing(sqlite3.connect(db_path)) as conn, conn:
        store._init_db(conn)
        for key, task, mode, reward, chain_ok in (
            ("c", "api", "solo", 0.0, 0), ("b", "queue", "team", None, None),
            ("a", "api", "team", 1.0, 1),
        ):
            conn.execute(
                "INSERT INTO runs(run_key,label,task,mode,reward,chain_ok,wall_seconds,"
                "tokens_in,tokens_out,tool_calls,near_match_loops,flags_json,failures_json) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (key, f"label,{key}", task, mode, reward, chain_ok, 2.5, 12, 8, 4, 1,
                 canon(["flag,é"]), canon(["failure\nline"]) if key == "c" else "[]"),
            )
        for key, seat, model, free_rider in (
            ("c", "solo", "alpha", 0), ("a", "z", "beta", 1),
            ("a", "b", "alpha", 0), ("a", "a", "beta", 0),
        ):
            conn.execute(
                "INSERT INTO seats VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (key, seat, model, 2, 7, 3, 1, 0.5, free_rider, 6, 4, 2, 1, 0, "{}"),
            )


def _read_csv(path: Path, columns: Sequence[str]) -> list[dict[str, str]]:
    with path.open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        assert reader.fieldnames == list(columns)
        return list(reader)


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _check_roundtrip(csv_report: Mapping[str, Any], json_report: Mapping[str, Any]) -> None:
    for table, columns in (("runs", RUN_COLUMNS), ("seats", SEAT_COLUMNS)):
        csv_rows = _read_csv(Path(csv_report[f"{table}_file"]), columns)
        json_rows = _read_jsonl(Path(json_report[f"{table}_file"]))
        assert len(csv_rows) == len(json_rows) == csv_report[f"{table}_rows"]
        for csv_row, json_row in zip(csv_rows, json_rows, strict=True):
            assert set(json_row) == set(columns)
            for key, value in json_row.items():
                if isinstance(value, list):
                    assert json.loads(csv_row[key]) == value
                else:
                    assert csv_row[key] == ("" if value is None else str(value))
        if table == "runs":
            assert [row["run_key"] for row in json_rows] == ["a", "b", "c"]
            assert json_rows[0]["models"] == ["alpha", "beta"]
            assert json_rows[0]["tokens_total"] == 20 and json_rows[0]["chain_ok"] is True
            assert json_rows[0]["flags"] == ["flag,é"] and json_rows[0]["label"] == "label,a"
            assert json_rows[1]["reward"] is None and json_rows[1]["models"] == []
            assert json_rows[2]["failures"] == ["failure\nline"]
        else:
            assert [(row["run_key"], row["seat"]) for row in json_rows] == [
                ("a", "a"), ("a", "b"), ("a", "z"), ("c", "solo"),
            ]
            assert json_rows[2]["free_rider"] is True and json_rows[0]["lines_added"] == 7


def _check_filters(db_path: Path, out_dir: Path) -> None:
    for task, mode, model, keys, seats in (
        ("api", None, None, ["a", "c"], 4), (None, "team", None, ["a", "b"], 3),
        (None, None, "beta", ["a"], 3), ("api", "solo", "alpha", ["c"], 1),
        ("api", "solo", "beta", [], 0), ("' OR 1=1 --", None, None, [], 0),
    ):
        report = export_dataset(db_path, out_dir, "jsonl", task, mode, model)
        run_rows = _read_jsonl(Path(report["runs_file"]))
        seat_rows = _read_jsonl(Path(report["seats_file"]))
        assert [row["run_key"] for row in run_rows] == keys
        assert all(row["run_key"] in keys for row in seat_rows)
        assert report["runs_rows"] == len(keys) and report["seats_rows"] == len(seat_rows) == seats
    report = export_dataset(db_path, out_dir, task_filter="missing")
    assert _read_csv(Path(report["runs_file"]), RUN_COLUMNS) == []
    assert _read_csv(Path(report["seats_file"]), SEAT_COLUMNS) == []


def _check_invalid(db_path: Path, out_dir: Path) -> None:
    for kwargs in (
        {"fmt": "xml"}, {"task_filter": ""}, {"mode_filter": " "}, {"model_filter": ""},
    ):
        try:
            export_dataset(db_path, out_dir, **kwargs)
        except ValueError:
            continue
        raise AssertionError(kwargs)
    base = ["--db", str(db_path), "--out-dir", str(out_dir)]
    for args in ([], base + ["--format", "xml"], base + ["--task", ""],
                 base + ["--mode", " "], base + ["--model", ""],
                 ["--db", str(db_path.with_name("missing.db")), "--out-dir", str(out_dir)]):
        with redirect_stderr(StringIO()) as errors:
            try:
                main(args)
            except SystemExit as exc:
                assert exc.code == 2 and "error:" in errors.getvalue()
                continue
        raise AssertionError(args)


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    db_path = root / "export.db"
    _seed_dst(db_path)
    out_dir = root / "data"
    csv_report = export_dataset(db_path, out_dir)
    json_report = export_dataset(db_path, out_dir, "jsonl")
    _check_roundtrip(csv_report, json_report)
    for fmt, report in (("csv", csv_report), ("jsonl", json_report)):
        paths = [Path(report["runs_file"]), Path(report["seats_file"])]
        before = [path.read_bytes() for path in paths]
        assert export_dataset(db_path, out_dir, fmt) == report
        assert [path.read_bytes() for path in paths] == before
    _check_filters(db_path, root / "filtered")
    args = ["--db", str(db_path), "--out-dir", str(out_dir), "--format", "jsonl"]
    with redirect_stdout(StringIO()) as output:
        assert main(args + ["--json"]) == 0
    assert json.loads(output.getvalue()) == json_report
    with redirect_stdout(StringIO()) as output:
        assert main(args) == 0
    assert output.getvalue() == format_export_data_md(json_report) + "\n"
    _check_invalid(db_path, root / "invalid")


if __name__ == "__main__":
    raise SystemExit(main())
