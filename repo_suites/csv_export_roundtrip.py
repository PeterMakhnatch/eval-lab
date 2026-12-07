from __future__ import annotations

import argparse
import csv
import io
import json
import sqlite3
from collections.abc import Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any

from . import store
from .rt_common import canon, sha256_text

SCHEMA = 1
MAX_ROWS = 4096
MAX_CELL_CHARS = 8192
MAX_JSON_BYTES = 8 << 20
MAX_CSV_BYTES = 16 << 20
MAX_FINDINGS = 256
MAX_DIR_ENTRIES = 8192
MAX_FILTER_CHARS = 256
COLUMNS = ("label", "run_key", "task", "mode", "reward", "detail")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.csv_export_roundtrip",
        description="Round-trip run labels through a CSV exporter and compare parsed rows and cells.",
    )
    parser.add_argument("--runs", type=Path, help="JSON run list or a directory of summary.json runs")
    parser.add_argument("--db", type=Path, help="warehouse database whose runs table supplies labels")
    parser.add_argument("--task", help="keep runs with this task")
    parser.add_argument("--mode", help="keep runs with this mode")
    parser.add_argument("--csv", type=Path, help="write the quoted CSV export to this file")
    parser.add_argument("--compare", type=Path, help="parse this CSV instead of the export")
    parser.add_argument("--strict", action="store_true", help="exit 1 when the round-trip is not exact")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file")
    return parser


def _one_line(exc: BaseException) -> str:
    text = " ".join(str(exc).splitlines())
    return text or exc.__class__.__name__


def _read_bytes(path: Path, limit: int) -> bytes:
    assert 0 < limit <= MAX_CSV_BYTES
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"not a regular file: {path}")
    with path.open("rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"file exceeds {limit} bytes: {path}")
    return data


def _decode(path: Path, limit: int) -> str:
    try:
        return _read_bytes(path, limit).decode("utf-8")
    except UnicodeError as exc:
        raise ValueError(f"file is not UTF-8: {path}") from exc


def _cell_text(value: Any, field: str) -> str:
    if value is None:
        text = ""
    elif isinstance(value, bool):
        text = "true" if value else "false"
    elif isinstance(value, int):
        text = str(value)
    elif isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError(f"{field} must be finite")
        text = format(value, ".6f").rstrip("0").rstrip(".") or "0"
    elif isinstance(value, str):
        text = value
    else:
        raise ValueError(f"{field} must be a string, number, bool, or null")
    if "\x00" in text or len(text) > MAX_CELL_CHARS:
        raise ValueError(f"{field} exceeds {MAX_CELL_CHARS} characters or contains NUL")
    return text


def _detail(raw: Mapping[str, Any]) -> Any:
    if "detail" in raw:
        return raw["detail"]
    if "note" in raw:
        return raw["note"]
    failures = raw.get("failures", raw.get("failures_json", ""))
    if isinstance(failures, list):
        return canon(failures)
    return failures


def _record(raw: Mapping[str, Any], fallback_label: str) -> dict[str, str]:
    label = raw.get("label", fallback_label)
    if not isinstance(label, str):
        raise ValueError("run label must be a string")
    key = raw.get("run_key", raw.get("run_id", fallback_label))
    cells = {
        "label": _cell_text(label, "label"),
        "run_key": _cell_text(key, "run_key"),
        "task": _cell_text(raw.get("task", ""), "task"),
        "mode": _cell_text(raw.get("mode", ""), "mode"),
        "reward": _cell_text(raw.get("reward", ""), "reward"),
        "detail": _cell_text(_detail(raw), "detail"),
    }
    assert set(cells) == set(COLUMNS)
    return cells


def _filter_name(value: str | None, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_FILTER_CHARS or "\x00" in value:
        raise ValueError(f"{field} filter must be a nonempty bounded string")
    return value


def _filter_rows(
    rows: Sequence[Mapping[str, str]], task: str | None, mode: str | None,
) -> list[dict[str, str]]:
    selected: list[dict[str, str]] = []
    assert len(rows) <= MAX_ROWS
    for row in rows:
        if (task is None or row["task"] == task) and (mode is None or row["mode"] == mode):
            selected.append(dict(row))
        assert len(selected) <= MAX_ROWS
    return selected


def _objects(payload: Any, path: Path) -> list[Any]:
    if isinstance(payload, dict):
        payload = payload.get("runs")
    if not isinstance(payload, list) or len(payload) > MAX_ROWS:
        raise ValueError(f"runs JSON must contain 0..{MAX_ROWS} objects: {path}")
    return payload


def _load_json(path: Path) -> list[dict[str, str]]:
    payload = _objects(json.loads(_read_bytes(path, MAX_JSON_BYTES)), path)
    rows: list[dict[str, str]] = []
    for index, item in enumerate(payload):
        assert index < MAX_ROWS
        if not isinstance(item, dict):
            raise ValueError(f"run {index} must be an object: {path}")
        rows.append(_record(item, f"run-{index}"))
    return rows


def _load_directory(root: Path) -> list[dict[str, str]]:
    assert root.is_dir() and not root.is_symlink()
    children: list[Path] = []
    for index, child in enumerate(root.iterdir()):
        if index >= MAX_DIR_ENTRIES:
            raise ValueError(f"directory entry limit exceeded: {root}")
        summary = child / "summary.json"
        if child.is_dir() and not child.is_symlink() and summary.is_file() and not summary.is_symlink():
            children.append(child)
    children.sort(key=lambda item: item.name)
    if len(children) > MAX_ROWS:
        raise ValueError(f"export exceeds {MAX_ROWS} runs")
    rows = []
    for child in children:
        payload = json.loads(_read_bytes(child / "summary.json", MAX_JSON_BYTES))
        if not isinstance(payload, dict):
            raise ValueError(f"summary must be an object: {child}")
        rows.append(_record(payload, child.name))
    assert len(rows) == len(children) <= MAX_ROWS
    return rows


def _load_runs(path: Path) -> list[dict[str, str]]:
    if path.is_symlink():
        raise ValueError(f"runs path is a symlink: {path}")
    if path.is_dir():
        return _load_directory(path)
    if path.is_file():
        return _load_json(path)
    raise ValueError(f"runs path does not exist: {path}")


def _db_row(row: sqlite3.Row) -> dict[str, str]:
    label = row["label"]
    if not isinstance(label, str):
        raise ValueError("run label must be a string")
    return _record(
        {
            "label": label,
            "run_key": row["run_key"],
            "task": row["task"],
            "mode": row["mode"],
            "reward": row["reward"],
            "detail": row["failures_json"],
        },
        label,
    )


def _load_db(path: Path) -> list[dict[str, str]]:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"not a database file: {path}")
    try:
        conn = store._readonly(path)
    except sqlite3.Error as exc:
        raise ValueError(f"cannot open database: {path}") from exc
    try:
        conn.row_factory = sqlite3.Row
        try:
            fetched = conn.execute(
                "SELECT label, run_key, task, mode, reward, failures_json FROM runs "
                "ORDER BY run_key LIMIT ?",
                (MAX_ROWS + 1,),
            ).fetchall()
        except sqlite3.Error as exc:
            raise ValueError("database has no runs table") from exc
    finally:
        conn.close()
    if len(fetched) > MAX_ROWS:
        raise ValueError(f"export exceeds {MAX_ROWS} runs")
    return [_db_row(row) for row in fetched]


def _load_source(
    runs: Path | None, db: Path | None, task: str | None, mode: str | None,
) -> tuple[list[dict[str, str]], str]:
    if (runs is None) == (db is None):
        raise ValueError("pass exactly one of --runs or --db")
    task_name, mode_name = _filter_name(task, "task"), _filter_name(mode, "mode")
    if db is not None:
        return _filter_rows(_load_db(db), task_name, mode_name), "db"
    assert runs is not None
    return _filter_rows(_load_runs(runs), task_name, mode_name), "runs"


def export_csv(rows: Sequence[Mapping[str, str]]) -> str:
    assert csv.excel.delimiter == "," and csv.excel.quotechar == '"' and csv.excel.doublequote
    assert not csv.excel.skipinitialspace and csv.excel.lineterminator == "\r\n"
    assert COLUMNS and len(COLUMNS) == len(set(COLUMNS)) <= 16 and len(rows) <= MAX_ROWS
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\r\n", quoting=csv.QUOTE_MINIMAL)
    writer.writerow(COLUMNS)
    for index, row in enumerate(rows):
        assert index < MAX_ROWS and set(COLUMNS) <= set(row)
        writer.writerow([row[name] for name in COLUMNS])
    text = buffer.getvalue()
    assert text.endswith("\r\n") and len(text.encode("utf-8")) <= MAX_CSV_BYTES
    return text


def parse_csv(text: str) -> tuple[list[str], list[list[str]], str | None]:
    assert len(text.encode("utf-8")) <= MAX_CSV_BYTES
    reader = csv.reader(io.StringIO(text, newline=""), strict=True)
    header: list[str] = []
    parsed: list[list[str]] = []
    try:
        for index, row in enumerate(reader):
            assert index <= MAX_ROWS + 1
            if index == 0:
                header = list(row)
                continue
            if index > MAX_ROWS:
                return header, parsed, f"CSV exceeds {MAX_ROWS} data rows"
            parsed.append(list(row))
    except csv.Error as exc:
        return header, parsed, _one_line(exc)[:200]
    return header, parsed, None


def _naive_records(text: str) -> int:
    assert len(text) <= MAX_CSV_BYTES
    breaks = 0
    index = 0
    while index < len(text):
        assert breaks <= index + 1
        if text[index] == "\r":
            breaks += 1
            index += 1 + int(index + 1 < len(text) and text[index + 1] == "\n")
            continue
        breaks += int(text[index] == "\n")
        index += 1
    if text and text[-1] not in "\r\n":
        breaks += 1
    return max(0, breaks - 1)


def _embedded(rows: Sequence[Mapping[str, str]]) -> dict[str, int]:
    counts = {"crlf": 0, "comma": 0, "quote": 0}
    for row in rows:
        label = row["label"]
        counts["crlf"] += int("\r\n" in label)
        counts["comma"] += int("," in label)
        counts["quote"] += int('"' in label)
    return counts


def _collect(
    rows: Sequence[Mapping[str, str]], header: Sequence[str], parsed: Sequence[Sequence[str]],
) -> tuple[int, list[dict[str, Any]]]:
    findings: list[dict[str, Any]] = []
    mismatches = 0
    if list(header) != list(COLUMNS):
        findings.append({"kind": "header", "detail": "CSV header does not match export columns"})
    if len(parsed) != len(rows):
        findings.append({"kind": "row_count", "expected": len(rows), "parsed": len(parsed)})
    if len(parsed) > len(rows):
        findings.append({"kind": "split", "detail": "parsed CSV split a run into extra records"})
    for index in range(min(len(rows), len(parsed), MAX_ROWS)):
        parsed_row = parsed[index]
        if len(parsed_row) != len(COLUMNS):
            mismatches += 1
            if len(findings) < MAX_FINDINGS:
                findings.append({"kind": "width", "index": index, "width": len(parsed_row)})
            continue
        bad = [name for name, cell in zip(COLUMNS, parsed_row, strict=True) if cell != rows[index][name]]
        if not bad:
            continue
        mismatches += len(bad)
        if len(findings) < MAX_FINDINGS:
            findings.append({"kind": "cell", "index": index, "columns": bad})
    return mismatches, findings


def roundtrip(
    rows: Sequence[Mapping[str, str]], csv_text: str | None = None,
) -> tuple[dict[str, Any], str]:
    assert len(rows) <= MAX_ROWS
    normalized = [dict(row) for row in rows]
    for row in normalized:
        assert set(COLUMNS) <= set(row)
        for name in COLUMNS:
            assert isinstance(row[name], str) and "\x00" not in row[name] and len(row[name]) <= MAX_CELL_CHARS
    exported = export_csv(normalized)
    compared = exported if csv_text is None else csv_text
    if len(compared.encode("utf-8")) > MAX_CSV_BYTES:
        raise ValueError(f"CSV exceeds {MAX_CSV_BYTES} bytes")
    header, parsed, error = parse_csv(compared)
    embedded = _embedded(normalized)
    if error:
        mismatches, findings = 0, [{"kind": "parse", "detail": error}]
    else:
        mismatches, findings = _collect(normalized, header, parsed)
    held = error is None and len(parsed) == len(normalized)
    report: dict[str, Any] = {
        "schema": SCHEMA,
        "ok": held and mismatches == 0 and not findings,
        "held_records": held,
        "row_count": len(normalized),
        "parsed_count": len(parsed),
        "cell_mismatches": mismatches,
        "checked_cells": 0 if error else min(len(normalized), len(parsed)) * len(COLUMNS),
        "naive_records": _naive_records(compared),
        "embedded_crlf": embedded["crlf"],
        "embedded_comma": embedded["comma"],
        "embedded_quote": embedded["quote"],
        "export_sha256": sha256_text(exported),
        "compared_sha256": sha256_text(compared),
        "columns": list(COLUMNS),
        "findings": findings[:MAX_FINDINGS],
    }
    if report["ok"]:
        assert report["held_records"] and report["cell_mismatches"] == 0 and report["findings"] == []
        assert report["parsed_count"] == report["row_count"] == len(normalized)
    return report, exported


def format_text(report: Mapping[str, Any]) -> str:
    assert report["schema"] == SCHEMA
    pairs = (
        ("source", report.get("source", "")), ("rows", report["row_count"]),
        ("parsed", report["parsed_count"]), ("naive_records", report["naive_records"]),
        ("cell_mismatches", report["cell_mismatches"]), ("embedded_crlf", report["embedded_crlf"]),
        ("embedded_comma", report["embedded_comma"]), ("embedded_quote", report["embedded_quote"]),
        ("held_records", report["held_records"]), ("ok", report["ok"]),
    )
    lines = ["CSV export roundtrip"]
    for name, value in pairs:
        lines.append(f"{name}: {str(value).lower() if isinstance(value, bool) else value}")
    findings = report["findings"]
    assert isinstance(findings, list) and len(findings) <= MAX_FINDINGS
    lines.extend(f"finding: {item['kind']}" for item in findings)
    return "\n".join(lines)


def _emit(out: Path | None, as_json: bool, report: Mapping[str, Any]) -> None:
    rendered = canon(report) if as_json else format_text(report)
    if out is None:
        print(rendered)
        return
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(rendered + "\n", encoding="utf-8")


def _write_export(path: Path, text: str) -> None:
    assert text.endswith("\r\n") and len(text.encode("utf-8")) <= MAX_CSV_BYTES
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")


def _refuse_same(target: Path, sources: Sequence[Path | None]) -> None:
    resolved = target.resolve()
    for source in sources:
        if source is not None and source.resolve() == resolved:
            raise ValueError("refusing to overwrite an input path")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        runs, db = args.runs, args.db
        if not isinstance(runs, Path | None) or not isinstance(db, Path | None):
            raise ValueError("input paths must be paths")
        rows, source = _load_source(runs, db, args.task, args.mode)
        compared = _decode(args.compare, MAX_CSV_BYTES) if args.compare is not None else None
        report, exported = roundtrip(rows, compared)
        report["source"] = source
        if args.csv is not None:
            _refuse_same(args.csv, (runs, db, args.compare, args.out))
            _write_export(args.csv, exported)
        if args.out is not None:
            _refuse_same(args.out, (runs, db, args.compare, args.csv))
        _emit(args.out, bool(args.json), report)
        return int(bool(args.strict) and not report["ok"])
    except (OSError, ValueError) as exc:
        parser.error(_one_line(exc))
    raise AssertionError("unreachable")


def _sample_rows() -> list[dict[str, str]]:
    raw: tuple[dict[str, Any], ...] = (
        {"label": "plain-run", "run_key": "a", "task": "api", "mode": "team", "reward": 1, "detail": ""},
        {"label": 'alpha,"beta"\r\ngamma', "run_key": "b", "task": "api", "mode": "team", "reward": 0.5,
         "detail": 'keep, this "note"\r\ntoo'},
        {"label": "queue,west", "run_key": "c", "task": "queue", "mode": "solo", "reward": None, "note": "comma"},
        {"label": 'say "stop"', "run_key": "d", "task": "queue", "mode": "solo", "reward": "1.0", "detail": "quote"},
        {"label": "line1\nline2", "run_key": "e", "task": "api", "mode": "silent", "reward": 0, "detail": "lf"},
        {"label": "mac\rline", "run_key": "f", "task": "api", "mode": "silent", "reward": False, "detail": "cr"},
        {"label": "  café  ", "run_key": "g", "task": "api", "mode": "team", "reward": "", "detail": "unicode"},
        {"label": "", "run_key": "h", "task": "api", "mode": "team", "reward": "", "failures": ["missing\nlabel"]},
        {"label": "before\r\nafter", "run_key": "i", "task": "api", "mode": "team", "reward": 1, "detail": "split-me"},
    )
    rows = [_record(item, f"sample-{index}") for index, item in enumerate(raw)]
    assert len(rows) == len(raw) <= MAX_ROWS
    return rows


def _dst_preserve(rows: Sequence[Mapping[str, str]]) -> None:
    first, exported = roundtrip(rows)
    second, again = roundtrip(rows)
    assert exported == again and first["export_sha256"] == second["export_sha256"]
    assert first["ok"] and first["checked_cells"] == len(rows) * len(COLUMNS)
    assert first["parsed_count"] == first["row_count"] == len(rows)
    assert first["embedded_crlf"] == 2 and first["embedded_comma"] >= 2 and first["embedded_quote"] >= 2
    assert first["naive_records"] > first["parsed_count"] and first["compared_sha256"] == first["export_sha256"]
    special = next(row for row in rows if row["label"].startswith("alpha,"))
    text = export_csv([special])
    assert text.split("\r\n", 1)[1].startswith('"')
    header, parsed, error = parse_csv(text)
    assert error is None and header == list(COLUMNS) and len(parsed) == 1 and parsed[0][0] == special["label"]
    assert parsed[0][COLUMNS.index("detail")] == special["detail"] and roundtrip([special])[0]["ok"]
    assert _naive_records(text) > 1


def _dst_naive(rows: Sequence[Mapping[str, str]]) -> str:
    assert 0 < len(rows) <= MAX_ROWS
    lines = [",".join(COLUMNS)]
    for index, row in enumerate(rows):
        assert index < MAX_ROWS
        lines.append(",".join(row[name] for name in COLUMNS))
    return "\r\n".join(lines) + "\r\n"


def _dst_faults(rows: Sequence[Mapping[str, str]]) -> None:
    special = [row for row in rows if row["label"] == "before\r\nafter"]
    assert len(special) == 1
    split = roundtrip(special, _dst_naive(special))[0]
    assert not split["ok"] and not split["held_records"] and split["parsed_count"] > split["row_count"]
    assert any(item["kind"] == "split" for item in split["findings"])
    comma = [row for row in rows if row["label"] == "queue,west"]
    width = roundtrip(comma, _dst_naive(comma))[0]
    assert not width["ok"] and width["held_records"] and width["cell_mismatches"] > 0
    quoted = [row for row in rows if row["label"] == 'say "stop"']
    broken = 'label,run_key,task,mode,reward,detail\r\n"say "stop"",d,queue,solo,1.0,quote\r\n'
    assert not roundtrip(quoted, broken)[0]["ok"]
    exported = export_csv(special)
    assert roundtrip(special, exported[: exported.rfind('"')])[0]["findings"][0]["kind"] == "parse"
    bom = roundtrip(rows, "\ufeff" + export_csv(rows))[0]
    assert not bom["ok"] and bom["findings"][0]["kind"] == "header"
    changed = roundtrip(rows, export_csv(rows).replace("plain-run", "plain-run-mutated", 1))[0]
    assert changed["held_records"] and not changed["ok"] and changed["cell_mismatches"] == 1
    assert any(item.get("columns") == ["label"] for item in changed["findings"])


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = io.StringIO(), io.StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_cli(root: Path, rows: Sequence[Mapping[str, str]]) -> None:
    code, output, errors = _capture(("--help",))
    assert code == 0 and errors == "" and all(flag in output for flag in ("--json", "--strict", "--out"))
    for argv in ((), ("--runs", str(root / "missing.json"), "--db", str(root / "missing.db"))):
        code, output, errors = _capture(argv)
        assert code == 2 and output == "" and "error:" in errors
    payload = root / "runs.json"
    payload.write_text(json.dumps([dict(row) for row in rows], ensure_ascii=False), encoding="utf-8")
    target, csv_path = root / "nested" / "report.json", root / "nested" / "runs.csv"
    code, output, errors = _capture((
        "--runs", str(payload), "--json", "--strict", "--out", str(target), "--csv", str(csv_path),
    ))
    saved = target.read_text(encoding="utf-8")
    assert code == 0 and output == "" and errors == "" and saved == canon(json.loads(saved)) + "\n"
    assert json.loads(saved)["ok"] and csv_path.read_bytes() == export_csv(rows).encode("utf-8")
    code, output, errors = _capture(("--runs", str(payload), "--strict", "--task", "queue"))
    assert code == 0 and errors == "" and "rows: 2" in output and "ok: true" in output
    special_rows = [row for row in rows if row["label"] == "before\r\nafter"]
    special_path, bad = root / "special.json", root / "naive.csv"
    special_path.write_text(json.dumps(special_rows), encoding="utf-8")
    bad.write_bytes(_dst_naive(special_rows).encode("utf-8"))
    code, output, errors = _capture(("--runs", str(special_path), "--compare", str(bad), "--strict", "--json"))
    fault = json.loads(output)
    assert code == 1 and errors == "" and not fault["ok"] and fault["parsed_count"] > fault["row_count"]
    assert any(item["kind"] == "split" for item in fault["findings"])
    code, output, errors = _capture(("--runs", str(special_path), "--compare", str(bad), "--json"))
    assert code == 0 and errors == "" and not json.loads(output)["ok"]
    code, output, errors = _capture(("--runs", str(payload), "--task", ""))
    assert code == 2 and output == "" and "error:" in errors
    code, _, errors = _capture(("--runs", str(payload), "--csv", str(payload)))
    assert code == 2 and "error:" in errors


def _dst_directory(root: Path) -> None:
    run_dir = root / "native" / "west"
    run_dir.mkdir(parents=True)
    summary = {"label": 'west,"main"\r\nseat', "task": "queue", "mode": "team", "reward": 1.0, "note": "dir"}
    (run_dir / "summary.json").write_text(canon(summary), encoding="utf-8")
    (root / "native" / "skip.txt").write_text("not a run", encoding="utf-8")
    loaded = _load_runs(root / "native")
    assert len(loaded) == 1 and loaded[0]["label"] == summary["label"] and loaded[0]["reward"] == "1"
    report, _ = roundtrip(loaded)
    assert report["ok"] and report["held_records"] and report["naive_records"] > report["parsed_count"]
    code, output, errors = _capture(("--runs", str(root / "native"), "--json", "--strict", "--mode", "team"))
    assert code == 0 and errors == "" and json.loads(output)["row_count"] == 1


def _dst_db(root: Path) -> None:
    db_path = root / "warehouse.db"
    conn = sqlite3.connect(db_path)
    try:
        store._init_db(conn)
        conn.execute(
            "INSERT INTO runs(run_key, label, task, mode, reward, failures_json) VALUES (?,?,?,?,?,?)",
            ("k", 'db,"label"\r\nrow', "api", "team", 1.0, '["failure\r\nline", "a,b"]'),
        )
        conn.commit()
    finally:
        conn.close()
    loaded = _load_db(db_path)
    assert loaded[0]["label"] == 'db,"label"\r\nrow' and "\r\n" in loaded[0]["detail"]
    report, exported = roundtrip(loaded)
    assert report["ok"] and report["parsed_count"] == 1 and report["naive_records"] > 1
    assert parse_csv(exported)[1][0][0] == loaded[0]["label"]
    empty, _ = roundtrip(_filter_rows(loaded, "missing", None))
    assert empty["ok"] and empty["row_count"] == 0 and empty["naive_records"] == 0
    code, output, errors = _capture(("--db", str(db_path), "--json", "--strict", "--task", "api"))
    assert code == 0 and errors == "" and json.loads(output)["source"] == "db"
    code, output, errors = _capture(("--db", str(root / "absent.db"), "--json"))
    assert code == 2 and output == "" and "error:" in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    rows = _sample_rows()
    _dst_preserve(rows)
    _dst_faults(rows)
    _dst_cli(root, rows)
    _dst_directory(root)
    _dst_db(root)
    args = build_parser().parse_args(("--runs", "runs.json"))
    assert args.runs == Path("runs.json") and args.db is None and args.out is None and args.csv is None
    assert args.compare is None and args.task is None and args.mode is None and not args.strict and not args.json
    number = _record({"label": "n", "reward": 1.0, "failures": ["a,b"]}, "n")
    assert number["reward"] == "1" and number["detail"] == '["a,b"]'
    assert _record({"label": "n", "reward": "1.0"}, "n")["reward"] == "1.0"
    assert roundtrip([number])[0]["ok"]


if __name__ == "__main__":
    raise SystemExit(main())
