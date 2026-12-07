from __future__ import annotations

import argparse
import json
import sqlite3
import tempfile
from collections.abc import Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

from . import store
from .rt_common import GENESIS, canon, make_row

SCHEMA = 1
MAX_IDS = 32
MAX_ID_BYTES = 64
ROLES = ("run", "task")
AFFINITIES = ("text", "numeric", "literal")
EXAMPLES = ("007", "1e5", "0x10")
DEFAULT_IDS = ("007", "7", "1e5", "1E5", "100000", "0x10", "0X10", "16")
_ROW_CAP = MAX_IDS * len(ROLES)
_TEXT_DDL = (
    "CREATE TABLE ids("
    "role TEXT NOT NULL, identifier TEXT NOT NULL, PRIMARY KEY(role, identifier)) STRICT"
)
_SCHEMAS = {
    "text": _TEXT_DDL,
    "numeric": (
        "CREATE TABLE ids("
        "role TEXT NOT NULL, identifier NUMERIC NOT NULL, PRIMARY KEY(role, identifier))"
    ),
    "literal": _TEXT_DDL,
}
_LITERAL_SQL = {
    "007": "INSERT INTO ids(role, identifier) VALUES (?, 007)",
    "7": "INSERT INTO ids(role, identifier) VALUES (?, 7)",
    "1e5": "INSERT INTO ids(role, identifier) VALUES (?, 1e5)",
    "1E5": "INSERT INTO ids(role, identifier) VALUES (?, 1E5)",
    "100000": "INSERT INTO ids(role, identifier) VALUES (?, 100000)",
    "100000.0": "INSERT INTO ids(role, identifier) VALUES (?, 100000.0)",
    "0x10": "INSERT INTO ids(role, identifier) VALUES (?, 0x10)",
    "0X10": "INSERT INTO ids(role, identifier) VALUES (?, 0X10)",
    "16": "INSERT INTO ids(role, identifier) VALUES (?, 16)",
    "16.0": "INSERT INTO ids(role, identifier) VALUES (?, 16.0)",
}
assert set(EXAMPLES) <= set(DEFAULT_IDS) <= set(_LITERAL_SQL)
assert len(DEFAULT_IDS) == len(set(DEFAULT_IDS)) <= MAX_IDS


def _identifier(raw: str) -> str:
    if not raw or "\x00" in raw or len(raw.encode("utf-8")) > MAX_ID_BYTES:
        raise argparse.ArgumentTypeError(f"must be 1..{MAX_ID_BYTES} UTF-8 bytes without NUL")
    return raw


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.store_id_affinity",
        description=(
            "Round-trip run and task identifiers such as 007, 1e5 and 0x10 through a "
            "disposable store and require byte-identical text and distinct rows where "
            "column affinity would coerce them to numbers."
        ),
        epilog="Exit codes: 0 report written, 1 findings with --strict, 2 usage or probe error.",
    )
    parser.add_argument("--id", dest="identifiers", action="append", type=_identifier)
    parser.add_argument("--affinity", choices=AFFINITIES, default="text")
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--out", type=Path)
    return parser


def _selected(raw: Sequence[str] | None) -> tuple[str, ...]:
    chosen = DEFAULT_IDS if not raw else tuple(raw)
    if not 1 <= len(chosen) <= MAX_IDS:
        raise ValueError(f"need 1..{MAX_IDS} identifiers")
    if len(set(chosen)) != len(chosen):
        raise ValueError("duplicate identifier")
    for item in chosen:
        assert isinstance(item, str) and item and "\x00" not in item
        assert len(item.encode("utf-8")) <= MAX_ID_BYTES
    return chosen


def _id_hex(identifier: str) -> str:
    assert isinstance(identifier, str)
    return identifier.encode("utf-8").hex().upper()


def _literal_sql(identifier: str) -> str:
    sql = _LITERAL_SQL.get(identifier)
    if sql is None:
        raise ValueError(f"identifier is not a numeric literal: {identifier}")
    return sql


def _plant_one(
    conn: sqlite3.Connection, affinity: str, role: str, identifier: str
) -> dict[str, Any]:
    assert affinity in AFFINITIES and role in ROLES and type(identifier) is str
    try:
        if affinity == "literal":
            conn.execute(_literal_sql(identifier), (role,))
        else:
            conn.execute("INSERT INTO ids(role, identifier) VALUES (?, ?)", (role, identifier))
    except sqlite3.IntegrityError:
        return {"role": role, "identifier": identifier, "inserted": False}
    return {"role": role, "identifier": identifier, "inserted": True}


def _plant(
    conn: sqlite3.Connection, affinity: str, identifiers: tuple[str, ...]
) -> list[dict[str, Any]]:
    planted: list[dict[str, Any]] = []
    for role in ROLES:
        for identifier in identifiers:
            planted.append(_plant_one(conn, affinity, role, identifier))
    assert len(planted) == len(ROLES) * len(identifiers) <= _ROW_CAP
    return planted


def _read_ids(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    cursor = conn.execute(
        "SELECT role, identifier, typeof(identifier), hex(identifier), quote(identifier) "
        "FROM ids ORDER BY rowid LIMIT ?",
        (_ROW_CAP + 1,),
    )
    fetched = cursor.fetchall()
    assert len(fetched) <= _ROW_CAP
    stored: list[dict[str, Any]] = []
    for role, value, kind, hex_text, quoted in fetched:
        assert type(role) is str and type(kind) is str
        assert type(hex_text) is str and type(quoted) is str
        stored.append({
            "role": role, "value": value, "typeof": kind, "hex": hex_text, "quote": quoted,
        })
    return stored


def _same_text(got: Mapping[str, Any], identifier: str) -> bool:
    return (
        type(got["value"]) is str
        and got["value"] == identifier
        and got["typeof"] == "text"
        and got["hex"] == _id_hex(identifier)
    )


def _blank_row(item: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "role": item["role"],
        "identifier": item["identifier"],
        "inserted": bool(item["inserted"]),
        "typeof": None,
        "hex": None,
        "quote": None,
        "byte_identical": False,
    }


def _score_identity(
    planted: Sequence[Mapping[str, Any]], stored: Sequence[Mapping[str, Any]], expected: int
) -> dict[str, Any]:
    inserted = [item for item in planted if item["inserted"]]
    assert len(stored) == len(inserted) <= _ROW_CAP
    rows: list[dict[str, Any]] = []
    cursor = 0
    for item in planted:
        row = _blank_row(item)
        if item["inserted"]:
            got = stored[cursor]
            cursor += 1
            assert got["role"] == item["role"]
            row["typeof"] = got["typeof"]
            row["hex"] = got["hex"]
            row["quote"] = got["quote"]
            row["byte_identical"] = _same_text(got, item["identifier"])
        rows.append(row)
    assert cursor == len(stored) and len(rows) == expected
    collapsed = [[row["role"], row["identifier"]] for row in rows if not row["inserted"]]
    distinct = not collapsed
    byte_identical = distinct and all(row["byte_identical"] for row in rows)
    return {
        "row_count": len(stored),
        "byte_identical": byte_identical,
        "distinct": distinct,
        "collapsed": collapsed,
        "rows": rows,
        "ok": byte_identical and distinct,
    }


def _identity(path: Path, identifiers: tuple[str, ...], affinity: str) -> dict[str, Any]:
    assert affinity in _SCHEMAS and not path.exists()
    conn = sqlite3.connect(path)
    try:
        conn.execute(_SCHEMAS[affinity])
        planted = _plant(conn, affinity, identifiers)
        conn.commit()
    finally:
        conn.close()
    size = path.stat().st_size
    assert size > 0
    with closing(store._readonly(path)) as readonly:
        stored = _read_ids(readonly)
    assert path.stat().st_size == size
    return _score_identity(planted, stored, len(identifiers) * len(ROLES))


def _write_run(parent: Path, index: int, identifier: str) -> None:
    assert 0 <= index < MAX_IDS and type(identifier) is str
    run = parent / f"run-{index:02d}"
    run.mkdir()
    started = make_row(
        GENESIS, 1, 1.0, "world_started", None,
        {"task": identifier, "mode": "solo", "seats": ["solo"]},
    )
    closed = make_row(started["entry_hash"], 2, 2.0, "world_closed", None, {})
    (run / "events.jsonl").write_text(canon(started) + "\n" + canon(closed) + "\n", encoding="utf-8")
    summary = {
        "label": f"id-{index:02d}", "run_id": identifier, "task": identifier, "mode": "solo", "reward": 1,
    }
    (run / "summary.json").write_text(canon(summary) + "\n", encoding="utf-8")


def _warehouse_query(db: Path, limit: int) -> list[list[Any]]:
    assert 0 < limit <= MAX_IDS
    result = store.query_sql(
        db,
        "SELECT label, run_id, typeof(run_id) AS run_typeof, hex(run_id) AS run_hex, "
        "task, typeof(task) AS task_typeof, hex(task) AS task_hex FROM runs ORDER BY label",
        limit=limit,
    )
    assert result["columns"] == [
        "label", "run_id", "run_typeof", "run_hex", "task", "task_typeof", "task_hex",
    ]
    assert not result["truncated"]
    return result["rows"]


def _field_same(value: object, kind: object, hex_text: object, identifier: str) -> bool:
    return (
        type(value) is str
        and type(kind) is str
        and type(hex_text) is str
        and value == identifier
        and kind == "text"
        and hex_text == _id_hex(identifier)
    )


def _warehouse_score(rows: Sequence[Sequence[Any]], identifiers: tuple[str, ...]) -> dict[str, Any]:
    by_label = {row[0]: row for row in rows}
    assert len(by_label) == len(rows)
    scored: list[dict[str, Any]] = []
    for index, identifier in enumerate(identifiers):
        label = f"id-{index:02d}"
        found = by_label.get(label)
        present = found is not None and len(found) == 7
        run_ok = bool(present and _field_same(found[1], found[2], found[3], identifier))
        task_ok = bool(present and _field_same(found[4], found[5], found[6], identifier))
        scored.append({
            "label": label,
            "run_id": found[1] if present else None,
            "run_typeof": found[2] if present else None,
            "run_hex": found[3] if present else None,
            "task": found[4] if present else None,
            "task_typeof": found[5] if present else None,
            "task_hex": found[6] if present else None,
            "byte_identical": run_ok and task_ok,
        })
    run_ids = [row["run_id"] for row in scored if row["byte_identical"]]
    tasks = [row["task"] for row in scored if row["byte_identical"]]
    distinct = len(rows) == len(identifiers) and len(set(run_ids)) == len(set(tasks)) == len(identifiers)
    byte_identical = distinct and all(row["byte_identical"] for row in scored)
    return {
        "ok": byte_identical and distinct,
        "row_count": len(rows),
        "byte_identical": byte_identical,
        "distinct": distinct,
        "rows": scored,
    }


def _warehouse(runs: Path, db: Path, identifiers: tuple[str, ...]) -> dict[str, Any]:
    assert not runs.exists() and not db.exists()
    runs.mkdir(parents=True)
    for index, identifier in enumerate(identifiers):
        _write_run(runs, index, identifier)
    ingested = store.ingest_path(db, runs)
    count = int(ingested["runs_ingested"])
    rows = _warehouse_query(db, len(identifiers)) if count else []
    scored = _warehouse_score(rows, identifiers)
    scored["runs_ingested"] = count
    scored["ok"] = bool(scored["ok"] and count == len(identifiers))
    return scored


def round_trip(
    root: Path, identifiers: Sequence[str] | None = None, affinity: str = "text"
) -> dict[str, Any]:
    assert isinstance(root, Path) and affinity in AFFINITIES
    root.mkdir(parents=True, exist_ok=True)
    chosen = _selected(identifiers)
    identity = _identity(root / "identity.sqlite", chosen, affinity)
    warehouse = _warehouse(root / "runs", root / "store.db", chosen)
    report = {
        "schema": SCHEMA,
        "affinity": affinity,
        "ok": bool(identity["ok"] and warehouse["ok"]),
        "identifiers": list(chosen),
        "expected_rows": len(chosen) * len(ROLES),
        "row_count": identity["row_count"],
        "byte_identical": identity["byte_identical"],
        "distinct": identity["distinct"],
        "collapsed": identity["collapsed"],
        "rows": identity["rows"],
        "warehouse": warehouse,
    }
    assert report["row_count"] == sum(1 for row in report["rows"] if row["inserted"])
    assert report["ok"] is bool(report["byte_identical"] and report["distinct"] and warehouse["ok"])
    return report


def format_text(report: Mapping[str, Any]) -> str:
    lines = [
        f"Store id affinity: {'PASS' if report['ok'] else 'FAIL'}",
        f"affinity: {report['affinity']}",
        f"rows: {report['row_count']}/{report['expected_rows']}",
        f"byte_identical: {report['byte_identical']}",
        f"distinct: {report['distinct']}",
        f"warehouse: {'PASS' if report['warehouse']['ok'] else 'FAIL'}",
    ]
    shown = 0
    for row in report["rows"]:
        interesting = row["identifier"] in EXAMPLES or not row["byte_identical"]
        if not interesting or shown >= 12:
            continue
        shown += 1
        mark = "ok" if row["byte_identical"] else "coerced"
        quote = "missing" if row["quote"] is None else row["quote"]
        lines.append(f"{row['role']} {row['identifier']} {mark} {quote}")
    return "\n".join(lines)


def _emit(args: argparse.Namespace, report: Mapping[str, Any]) -> int:
    rendered = canon(report) if args.json else format_text(report)
    if args.out is None:
        print(rendered)
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    return int(args.strict and not report["ok"])


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        with tempfile.TemporaryDirectory(prefix="repo-suites-id-affinity-") as temporary:
            report = round_trip(Path(temporary), args.identifiers, args.affinity)
            return _emit(args, report)
    except (OSError, sqlite3.Error, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _by_key(report: Mapping[str, Any]) -> dict[tuple[str, str], Mapping[str, Any]]:
    rows = {(row["role"], row["identifier"]): row for row in report["rows"]}
    assert len(rows) == len(report["rows"])
    return rows


def _dst_text(root: Path) -> None:
    first = round_trip(root / "text-a", DEFAULT_IDS, "text")
    second = round_trip(root / "text-b", DEFAULT_IDS, "text")
    assert canon(first) == canon(second)
    assert first["ok"] and first["byte_identical"] and first["distinct"]
    assert first["row_count"] == first["expected_rows"] == len(DEFAULT_IDS) * len(ROLES)
    assert not first["collapsed"] and first["warehouse"]["ok"]
    assert first["warehouse"]["row_count"] == len(DEFAULT_IDS)
    rows = _by_key(first)
    for role in ROLES:
        for identifier in DEFAULT_IDS:
            row = rows[(role, identifier)]
            assert row["inserted"] and row["byte_identical"] and row["typeof"] == "text"
            assert row["hex"] == _id_hex(identifier) and row["quote"] == f"'{identifier}'"
    examples = round_trip(root / "examples", EXAMPLES, "text")
    assert examples["ok"] and examples["warehouse"]["runs_ingested"] == len(EXAMPLES)


def _dst_numeric(root: Path) -> None:
    report = round_trip(root / "numeric", DEFAULT_IDS, "numeric")
    assert not report["ok"] and not report["byte_identical"] and not report["distinct"]
    assert report["warehouse"]["ok"]
    collapsed = {tuple(item) for item in report["collapsed"]}
    assert collapsed == {
        ("run", "7"), ("run", "1E5"), ("run", "100000"),
        ("task", "7"), ("task", "1E5"), ("task", "100000"),
    }
    rows = _by_key(report)
    for role in ROLES:
        assert rows[(role, "007")]["typeof"] == "integer" and rows[(role, "007")]["quote"] == "7"
        assert rows[(role, "1e5")]["typeof"] == "integer" and rows[(role, "1e5")]["quote"] == "100000"
        assert rows[(role, "0x10")]["byte_identical"] and rows[(role, "0X10")]["byte_identical"]
        assert rows[(role, "16")]["typeof"] == "integer" and rows[(role, "16")]["quote"] == "16"
    alone = round_trip(root / "numeric-examples", EXAMPLES, "numeric")
    assert not alone["ok"] and alone["distinct"] and not alone["byte_identical"]
    assert alone["warehouse"]["ok"] and not alone["collapsed"]
    alone_rows = _by_key(alone)
    assert alone_rows[("run", "007")]["quote"] == "7" and alone_rows[("task", "1e5")]["quote"] == "100000"
    assert alone_rows[("run", "0x10")]["byte_identical"]


def _dst_literal(root: Path) -> None:
    report = round_trip(root / "literal", DEFAULT_IDS, "literal")
    assert not report["ok"] and not report["distinct"] and report["warehouse"]["ok"]
    collapsed = {tuple(item) for item in report["collapsed"]}
    assert collapsed == {
        ("run", "7"), ("run", "1E5"), ("run", "0X10"), ("run", "16"),
        ("task", "7"), ("task", "1E5"), ("task", "0X10"), ("task", "16"),
    }
    rows = _by_key(report)
    for role in ROLES:
        assert rows[(role, "007")]["quote"] == "'7'" and not rows[(role, "007")]["byte_identical"]
        assert rows[(role, "1e5")]["quote"] == "'100000.0'"
        assert rows[(role, "100000")]["byte_identical"]
        assert rows[(role, "0x10")]["quote"] == "'16'" and not rows[(role, "0x10")]["byte_identical"]
    alone = round_trip(root / "literal-examples", EXAMPLES, "literal")
    assert not alone["ok"] and alone["distinct"] and not alone["byte_identical"]
    alone_rows = _by_key(alone)
    assert alone_rows[("run", "007")]["quote"] == "'7'"
    assert alone_rows[("run", "1e5")]["quote"] == "'100000.0'"
    assert alone_rows[("run", "0x10")]["quote"] == "'16'"
    assert alone["warehouse"]["ok"]


def _dst_usage() -> None:
    for argv in (
        ("--affinity", "blob"),
        ("--id", ""),
        ("--id", "a" * (MAX_ID_BYTES + 1)),
        ("--id", "a\x00b"),
        ("--id", "007", "--id", "007"),
        ("--affinity", "literal", "--id", "not-a-number"),
        ("--nope",),
    ):
        code, output, errors = _capture(argv)
        assert code == 2 and output == "" and "error:" in errors


def _dst_cli(root: Path) -> None:
    code, output, errors = _capture(("--help",))
    assert code == 0 and errors == ""
    assert all(flag in output for flag in ("--json", "--strict", "--out", "--affinity", "--id"))
    code, output, errors = _capture(())
    assert code == 0 and errors == "" and output.startswith("Store id affinity: PASS\n")
    assert all(example in output for example in EXAMPLES)
    code, output, errors = _capture(("--json", "--strict"))
    assert code == 0 and errors == "" and output == canon(json.loads(output)) + "\n"
    target = root / "nested" / "report.json"
    code, output, errors = _capture(("--json", "--out", str(target)))
    assert code == 0 and output == "" and errors == ""
    assert target.read_text(encoding="utf-8") == canon(json.loads(target.read_text(encoding="utf-8"))) + "\n"
    text_target = root / "text-report.txt"
    code, output, errors = _capture(("--out", str(text_target)))
    assert code == 0 and output == "" and "PASS" in text_target.read_text(encoding="utf-8")
    code, output, errors = _capture(("--affinity", "numeric", "--json", "--strict"))
    report = json.loads(output)
    assert code == 1 and errors == "" and not report["ok"] and report["affinity"] == "numeric"
    code, output, errors = _capture(("--affinity", "numeric", "--json"))
    assert code == 0 and not json.loads(output)["ok"]
    code, output, errors = _capture(("--affinity", "literal", "--strict"))
    assert code == 1 and errors == "" and "FAIL" in output and "0x10" in output
    code, output, errors = _capture(("--id", "007", "--id", "1e5", "--id", "0x10", "--json", "--strict"))
    assert code == 0 and json.loads(output)["identifiers"] == ["007", "1e5", "0x10"]
    _dst_usage()


def _dst_fault() -> None:
    original = store.ingest_path

    def corrupt(db_path: Path, target: Path, audits_path: Path | None = None) -> dict[str, Any]:
        result = original(db_path, target, audits_path)
        with closing(sqlite3.connect(db_path)) as conn, conn:
            conn.execute("UPDATE runs SET run_id = CAST(run_id AS NUMERIC), task = CAST(task AS NUMERIC)")
        return result

    with patch.object(store, "ingest_path", corrupt):
        code, output, errors = _capture(("--json", "--strict"))
    report = json.loads(output)
    assert code == 1 and errors == "" and not report["ok"]
    assert report["byte_identical"] and report["distinct"] and not report["warehouse"]["ok"]
    assert not report["warehouse"]["byte_identical"] and not report["warehouse"]["distinct"]
    stored = {row["label"]: row for row in report["warehouse"]["rows"]}
    assert stored["id-00"]["run_id"] == "7" and stored["id-02"]["run_id"] == "100000"
    assert stored["id-05"]["task"] == "0"


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_text(root)
    _dst_numeric(root)
    _dst_literal(root)
    _dst_cli(root)
    _dst_fault()
    args = build_parser().parse_args(())
    assert args.affinity == "text" and args.out is None and args.identifiers is None
    assert not args.strict and not args.json


if __name__ == "__main__":
    raise SystemExit(main())
