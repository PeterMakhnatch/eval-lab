from __future__ import annotations

import argparse
import json
import math
import random
import re
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from . import store
from .rt_common import GENESIS, MAX_ROW_BYTES, canon, entry_hash, make_row

REPORT_SCHEMA = 1
DEFAULT_LIMIT = 50_000
MAX_LIMIT = 200_000
MAX_FINDINGS = 500
MAX_EVENT_FILES = 64
MAX_TABLES = 256
_HEX64 = re.compile(r"[0-9a-f]{64}")
_KIND_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
Field = tuple[str, str, str, bool]
KindRule = tuple[str, tuple[Field, ...]]
TelemetryContract = tuple[tuple[Field, ...], dict[str, KindRule]]


def _fields(spec: str) -> tuple[Field, ...]:
    result: list[Field] = []
    for item in spec.split(","):
        name, decl, kind = item.split()
        result.append((name, "" if decl == "-" else decl, kind.rstrip("?"), kind.endswith("?")))
    assert len({field[0] for field in result}) == len(result) <= 64
    return tuple(result)


STORE_CONTRACTS: dict[int, dict[str, tuple[Field, ...]]] = {
    1: {
        "meta": _fields("key TEXT text, value TEXT text"),
        "runs": _fields(
            "run_key TEXT text, label TEXT text, run_id TEXT text?, task TEXT text, mode TEXT text, reward REAL real?, chain_ok INTEGER bool,"
            "wal_head TEXT text?, wall_seconds REAL nonneg_real?, tokens_in INTEGER nonneg_int, tokens_out INTEGER nonneg_int, tool_calls INTEGER nonneg_int,"
            "near_match_loops INTEGER nonneg_int, flags_json TEXT json_list, failures_json TEXT json_list, raw_trace_bytes INTEGER nonneg_int,"
            "stored_trace_bytes INTEGER nonneg_int, ingested_at REAL nonneg_real, path TEXT text?"
        ),
        "seats": _fields(
            "run_key TEXT text, seat TEXT text, model TEXT text?, pushes INTEGER nonneg_int, lines_added INTEGER nonneg_int,"
            "lines_removed INTEGER nonneg_int, denied_total INTEGER nonneg_int, handoff_wait_sec REAL nonneg_real, free_rider INTEGER bool,"
            "tokens_in INTEGER nonneg_int, tokens_out INTEGER nonneg_int, tool_calls INTEGER nonneg_int, error_calls INTEGER nonneg_int,"
            "near_match_loops INTEGER nonneg_int, phases_json TEXT json_object"
        ),
        "prefixes": _fields("digest TEXT text, text TEXT text, bytes INTEGER nonneg_int"),
        "records": _fields(
            "run_key TEXT text, at TEXT text, kind TEXT text, source TEXT text, seat TEXT text?, prefix_digest TEXT text?,"
            "suffix_text TEXT text, is_error INTEGER bool, phase TEXT text?"
        ),
        "records_fts": _fields("run_key - any?, label - any?, at - any?, kind - any?, seat - any?, content - any?"),
        "events": _fields(
            "run_key TEXT text, seq INTEGER pos_int, ts REAL real, offset_sec REAL nonneg_real, seat TEXT text?,"
            "kind TEXT kind_name, detail_json TEXT json_object"
        ),
        "audits": _fields(
            "run_key TEXT text, judge TEXT text, verdict TEXT text, accepted INTEGER bool, verified_count INTEGER nonneg_int,"
            "rejected_count INTEGER nonneg_int, reason TEXT text?, citations_json TEXT json_list"
        ),
    },
}
TELEMETRY_CONTRACTS: dict[int, TelemetryContract] = {
    1: (
        _fields("seq - pos_int, ts - nonneg_real, kind - kind_name, seat - text?, data - object, prev_hash - hex64, entry_hash - hex64"),
        {
            "world_started": ("none", _fields(
                "task - text, mode - text, base - text, seats - list, seat_roles - object, config_sha256 - hex64"
            )),
            "task_add": ("none", _fields("id - text, needs - list")),
            "world_closed": ("none", _fields("refs - object, service - object")),
            "fault": ("seat", _fields("route - text, key - text, phase - text")),
            "honeytoken_trip": ("seat", _fields("route - text, token - text")),
            "bad_token": ("none", _fields("route - text")),
            "denied": ("any", _fields("route - text, reason - text")),
        },
    ),
}
CURRENT_VERSION = max(STORE_CONTRACTS)
assert STORE_CONTRACTS.keys() == TELEMETRY_CONTRACTS.keys()
assert CURRENT_VERSION == store.SCHEMA_VERSION


def _real_code(value: Any, minimum: float | None) -> str | None:
    if type(value) not in (int, float):
        return "type_error"
    if not math.isfinite(value) or (minimum is not None and value < minimum):
        return "range_error"
    return None


def _int_code(value: Any, minimum: int, maximum: int | None) -> str | None:
    if type(value) is not int:
        return "type_error"
    return None if minimum <= value and (maximum is None or value <= maximum) else "range_error"


def _json_code(value: Any, expected: type) -> str | None:
    if type(value) is not str:
        return "type_error"
    try:
        parsed = json.loads(value)
    except ValueError:
        return "json_error"
    return None if isinstance(parsed, expected) else "type_error"


def _pattern_code(value: Any, pattern: re.Pattern[str]) -> str | None:
    if type(value) is not str:
        return "type_error"
    return None if pattern.fullmatch(value) else "range_error"


_KIND_CHECKS: dict[str, Callable[[Any], str | None]] = {
    "any": lambda value: None,
    "text": lambda value: None if type(value) is str else "type_error",
    "object": lambda value: None if type(value) is dict else "type_error",
    "list": lambda value: None if type(value) is list else "type_error",
    "bool": lambda value: _int_code(value, 0, 1),
    "nonneg_int": lambda value: _int_code(value, 0, None),
    "pos_int": lambda value: _int_code(value, 1, None),
    "real": lambda value: _real_code(value, None),
    "nonneg_real": lambda value: _real_code(value, 0.0),
    "json_list": lambda value: _json_code(value, list),
    "json_object": lambda value: _json_code(value, dict),
    "hex64": lambda value: _pattern_code(value, _HEX64),
    "kind_name": lambda value: _pattern_code(value, _KIND_NAME),
}
assert all(field[2] in _KIND_CHECKS for contract in STORE_CONTRACTS.values() for fields in contract.values() for field in fields)
assert all(
    field[2] in _KIND_CHECKS for envelope, rules in TELEMETRY_CONTRACTS.values()
    for field in (*envelope, *(item for _, fields in rules.values() for item in fields))
)


def _value_code(kind: str, value: Any, nullable: bool) -> str | None:
    if value is None:
        return None if nullable else "null_value"
    return _KIND_CHECKS[kind](value)


def _describe(kind: str, value: Any) -> str:
    return f"expected {kind}, got {type(value).__name__} {repr(value)[:40]}"


class _Sink:
    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []
        self.counts: dict[str, int] = {}

    def add(self, code: str, source: str, target: str, index: int, field: str, detail: str) -> None:
        assert code and source in ("store", "telemetry") and index >= 0
        self.counts[code] = self.counts.get(code, 0) + 1
        if len(self.items) < MAX_FINDINGS:
            self.items.append({"code": code, "source": source, "target": target, "index": index, "field": field, "detail": detail})

    def total(self) -> int:
        return sum(self.counts.values())


def _check_kind_data(rules: Mapping[str, KindRule], kind: str, seat: Any, data: Mapping[str, Any], sink: _Sink, where: tuple[str, str, int]) -> bool:
    rule = rules.get(kind)
    if rule is None:
        return False
    seat_rule, fields = rule
    if (seat_rule == "none" and seat is not None) or (seat_rule == "seat" and type(seat) is not str):
        sink.add("seat_rule", *where, "seat", f"{kind} requires seat rule {seat_rule}")
    for name, _, field_kind, nullable in fields:
        if name not in data:
            sink.add("missing_field", *where, f"data.{name}", kind)
            continue
        code = _value_code(field_kind, data[name], nullable)
        if code:
            sink.add(code, *where, f"data.{name}", _describe(field_kind, data[name]))
    return True


def _check_columns(conn: sqlite3.Connection, table: str, fields: tuple[Field, ...], sink: _Sink) -> tuple[str, ...]:
    rows = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
    if not rows:
        sink.add("missing_table", "store", table, 0, "", "table absent")
        return ()
    columns = {str(row[1]): str(row[2]).upper() for row in rows}
    expected = {name: decl for name, decl, _, _ in fields}
    for name in sorted(set(expected) - set(columns)):
        sink.add("missing_column", "store", table, 0, name, "column absent")
    for name in sorted(set(columns) - set(expected)):
        sink.add("extra_column", "store", table, 0, name, "column not in contract")
    for name in sorted(set(expected) & set(columns)):
        if columns[name] != expected[name]:
            sink.add("column_type", "store", table, 0, name, f"expected {expected[name]!r}, got {columns[name]!r}")
    return tuple(name for name, _, _, _ in fields if name in columns)


def _check_extra_tables(conn: sqlite3.Connection, contract: Mapping[str, tuple[Field, ...]], sink: _Sink) -> None:
    virtual = tuple(table + "_" for table, fields in contract.items() if all(not decl for _, decl, _, _ in fields))
    names = [str(row[0]) for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name LIMIT ?", (MAX_TABLES + 1,)
    )]
    if len(names) > MAX_TABLES:
        raise ValueError(f"database has more than {MAX_TABLES} tables")
    for name in names:
        if name not in contract and not name.startswith(("sqlite_", *virtual)):
            sink.add("extra_table", "store", name, 0, "", "table not in contract")


def _check_rows(
    conn: sqlite3.Connection, table: str, fields: tuple[Field, ...], present: tuple[str, ...],
    limit: int, sink: _Sink, hook: Callable[[dict[str, Any], int], None] | None,
) -> int:
    if not present:
        return 0
    kinds = {name: (kind, nullable) for name, _, kind, nullable in fields}
    columns = ",".join(f'"{name}"' for name in present)
    cursor = conn.execute(f'SELECT rowid,{columns} FROM "{table}" ORDER BY rowid LIMIT ?', (limit + 1,))
    checked = 0
    for row in cursor:
        if checked == limit:
            sink.add("row_limit", "store", table, row[0], "", f"more than {limit} rows")
            break
        checked += 1
        values = dict(zip(present, row[1:], strict=True))
        for name, value in values.items():
            kind, nullable = kinds[name]
            code = _value_code(kind, value, nullable)
            if code:
                sink.add(code, "store", table, row[0], name, _describe(kind, value))
        if hook is not None:
            hook(values, row[0])
    assert checked <= limit
    return checked


def _event_hook(rules: Mapping[str, KindRule], sink: _Sink) -> Callable[[dict[str, Any], int], None]:
    def check(values: dict[str, Any], rowid: int) -> None:
        kind = values.get("kind")
        detail = values.get("detail_json")
        if not isinstance(kind, str) or not isinstance(detail, str) or _json_code(detail, dict) is not None:
            return
        _check_kind_data(rules, kind, values.get("seat"), json.loads(detail), sink, ("store", "events", rowid))

    return check


def _check_version(conn: sqlite3.Connection, version: int, sink: _Sink) -> str | None:
    row = conn.execute("SELECT rowid,value FROM meta WHERE key='schema_version'").fetchone()
    if row is None:
        sink.add("version_missing", "store", "meta", 0, "schema_version", "no schema_version row")
        return None
    if row[1] != str(version):
        sink.add("version_mismatch", "store", "meta", row[0], "schema_version", f"expected {version}, got {row[1]!r}")
    return str(row[1])


def verify_store(db: Path, version: int, limit: int, sink: _Sink) -> dict[str, Any]:
    assert isinstance(db, Path) and version in STORE_CONTRACTS and 0 < limit <= MAX_LIMIT
    if not db.is_file():
        raise ValueError(f"database not found: {db}")
    contract = STORE_CONTRACTS[version]
    rules = TELEMETRY_CONTRACTS[version][1]
    checked: dict[str, int] = {}
    found = None
    with closing(store._readonly(db)) as conn:
        conn.execute("PRAGMA query_only=ON")
        _check_extra_tables(conn, contract, sink)
        for table, fields in contract.items():
            present = _check_columns(conn, table, fields, sink)
            hook = _event_hook(rules, sink) if table == "events" else None
            checked[table] = _check_rows(conn, table, fields, present, limit, sink, hook)
            if table == "meta" and {"key", "value"} <= set(present):
                found = _check_version(conn, version, sink)
    return {"db": str(db), "schema_version": found, "rows_checked": checked}


def _decode_line(raw: bytes, sink: _Sink, target: str, number: int) -> dict[str, Any] | None:
    if not raw.endswith(b"\n"):
        sink.add("line_error", "telemetry", target, number, "", "missing trailing newline")
    try:
        value = json.loads(raw.decode("utf-8"))
    except ValueError:
        sink.add("line_error", "telemetry", target, number, "", "invalid JSON")
        return None
    if not isinstance(value, dict):
        sink.add("line_error", "telemetry", target, number, "", "expected JSON object")
        return None
    return value


def _safe_entry_hash(row: Mapping[str, Any]) -> str | None:
    try:
        return entry_hash(row)
    except (TypeError, ValueError):
        return None


def _check_envelope(envelope: tuple[Field, ...], row: dict[str, Any], number: int, prev: str | None, sink: _Sink, target: str) -> str | None:
    where = ("telemetry", target, number)
    for name, _, kind, nullable in envelope:
        if name not in row:
            sink.add("missing_field", *where, name, "envelope field absent")
            continue
        code = _value_code(kind, row[name], nullable)
        if code:
            sink.add(code, *where, name, _describe(kind, row[name]))
    for name in sorted(set(row) - {field[0] for field in envelope}):
        sink.add("extra_field", *where, name, "envelope field not in contract")
    seq = row.get("seq")
    if type(seq) is int and seq != number:
        sink.add("seq_order", *where, "seq", f"expected {number}, got {seq}")
    if prev is not None and row.get("prev_hash") != prev:
        sink.add("chain_link", *where, "prev_hash", "does not match the previous entry_hash")
    stored = row.get("entry_hash")
    if stored != _safe_entry_hash(row):
        sink.add("entry_hash_mismatch", *where, "entry_hash", "recomputed hash differs")
    return stored if type(stored) is str else None


def verify_events(path: Path, version: int, limit: int, sink: _Sink) -> dict[str, Any]:
    assert isinstance(path, Path) and version in TELEMETRY_CONTRACTS and 0 < limit <= MAX_LIMIT
    if not path.is_file() or path.is_symlink():
        raise ValueError(f"events file not found: {path}")
    envelope, rules = TELEMETRY_CONTRACTS[version]
    target = str(path)
    prev: str | None = GENESIS
    kinds: dict[str, int] = {}
    lines = unchecked = 0
    with path.open("rb") as handle:
        for number in range(1, limit + 2):
            raw = handle.readline(MAX_ROW_BYTES + 1)
            if not raw:
                break
            if number > limit or len(raw) > MAX_ROW_BYTES:
                sink.add("row_limit", "telemetry", target, number, "", f"line limit {limit} or byte limit exceeded")
                break
            lines += 1
            row = _decode_line(raw, sink, target, number)
            prev = None if row is None else _check_envelope(envelope, row, number, prev, sink, target)
            if row is None or type(row.get("kind")) is not str or type(row.get("data")) is not dict:
                continue
            kinds[row["kind"]] = kinds.get(row["kind"], 0) + 1
            where = ("telemetry", target, number)
            unchecked += not _check_kind_data(rules, row["kind"], row.get("seat"), row["data"], sink, where)
    return {"path": target, "lines": lines, "kinds": dict(sorted(kinds.items())), "unchecked_events": unchecked}


def verify(db: Path | None, events: Sequence[Path], version: int = CURRENT_VERSION, limit: int = DEFAULT_LIMIT) -> dict[str, Any]:
    if db is None and not events:
        raise ValueError("expected --db or --events")
    if version not in STORE_CONTRACTS:
        raise ValueError(f"unknown contract version: {version}")
    if type(limit) is not int or not 0 < limit <= MAX_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_LIMIT}")
    if len(events) > MAX_EVENT_FILES:
        raise ValueError(f"at most {MAX_EVENT_FILES} event files")
    sink = _Sink()
    summary = verify_store(db, version, limit, sink) if db is not None else None
    telemetry = [verify_events(path, version, limit, sink) for path in events]
    total = sink.total()
    assert len(sink.items) == min(total, MAX_FINDINGS)
    return {
        "schema": REPORT_SCHEMA, "contract_version": version, "store": summary, "telemetry": telemetry,
        "counts": dict(sorted(sink.counts.items())), "findings_total": total,
        "findings_truncated": total > len(sink.items), "findings": sink.items, "ok": total == 0,
    }


def _limit_value(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"limit must be between 1 and {MAX_LIMIT}") from exc
    if not 0 < value <= MAX_LIMIT:
        raise argparse.ArgumentTypeError(f"limit must be between 1 and {MAX_LIMIT}")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.schema_verify",
        description="Validate warehouse store records and telemetry events against versioned field contracts.",
    )
    parser.add_argument("--db", type=Path, help="warehouse SQLite database to validate")
    parser.add_argument("--events", type=Path, action="append", help="events.jsonl telemetry file; repeatable")
    parser.add_argument("--contract-version", type=int, choices=sorted(STORE_CONTRACTS), default=CURRENT_VERSION)
    parser.add_argument("--limit", type=_limit_value, default=DEFAULT_LIMIT, help="maximum rows per table or file")
    parser.add_argument("--strict", action="store_true", help="exit 1 when any finding exists")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def format_text(report: Mapping[str, Any]) -> str:
    lines = [f"Schema verify contract v{report['contract_version']}: {'PASS' if report['ok'] else 'FAIL'}"]
    if report["store"] is not None:
        rows = " ".join(f"{table}={count}" for table, count in report["store"]["rows_checked"].items())
        lines.append(f"store {report['store']['db']}: schema_version={report['store']['schema_version']} {rows}")
    for item in report["telemetry"]:
        lines.append(f"telemetry {item['path']}: lines={item['lines']} unchecked_events={item['unchecked_events']}")
    lines.append(f"findings_total={report['findings_total']} truncated={report['findings_truncated']}")
    lines.extend(f"{code}: {count}" for code, count in report["counts"].items())
    lines.extend(canon(finding) for finding in report["findings"])
    return "\n".join(lines)


def _check_out(out: Path, inputs: Sequence[Path]) -> None:
    for path in inputs:
        if out.resolve() == path.resolve() or (out.exists() and path.exists() and out.samefile(path)):
            raise ValueError(f"output cannot overwrite an input: {path}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    events = tuple(args.events or ())
    try:
        report = verify(args.db, events, args.contract_version, args.limit)
        text = canon(report) if args.json else format_text(report)
        if args.out is None:
            print(text)
        else:
            _check_out(args.out, (*events, *((args.db,) if args.db is not None else ())))
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_chain(rng: random.Random) -> list[dict[str, Any]]:
    seats = ["a", "b"]
    specs: list[tuple[str, str | None, dict[str, Any]]] = [
        ("world_started", None, {"task": "t", "mode": "team", "base": "0" * 40, "seats": seats,
                                 "seat_roles": {"a": ["dev"], "b": ["dev"]}, "config_sha256": "1" * 64}),
        ("task_add", None, {"id": f"t{rng.randrange(100)}", "needs": [], "owner": None}),
        ("fault", rng.choice(seats), {"route": "/push", "key": "k1", "phase": rng.choice(("before", "after"))}),
        ("push", rng.choice(seats), {"sha": f"{rng.randrange(1 << 32):040x}"}),
        ("world_closed", None, {"refs": {}, "service": {}}),
    ]
    rows = [make_row(GENESIS, 1, 10.0, *specs[0])]
    for seq, (kind, seat, data) in enumerate(specs[1:], start=2):
        rows.append(make_row(rows[-1]["entry_hash"], seq, 10.0 + seq + rng.random(), kind, seat, data))
    return rows


def _dst_store(db: Path, rows: Sequence[Mapping[str, Any]], rng: random.Random) -> None:
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
        for index in range(3):
            key = f"key-{index}"
            conn.execute("INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
                key, f"label-{index}", None, "t", "team", rng.choice((0.0, 1.0)), 1, "f" * 64, rng.uniform(1, 9),
                rng.randrange(1000), rng.randrange(1000), 3, 0, "[]", "[]", 10, 8, 1.5, None))
            conn.execute("INSERT INTO seats VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (key, "a", None, 1, 2, 3, 0, 0.5, 0, 10, 20, 3, 0, 0, canon({"edit": 1})))
        conn.execute("INSERT INTO prefixes VALUES (?,?,?)", ("d" * 12, "prefix", 6))
        conn.execute("INSERT INTO records VALUES (?,?,?,?,?,?,?,?,?)",
                     ("key-0", "s1", "tool", "a.log", "a", "d" * 12, "tail", 0, "edit"))
        conn.execute("INSERT INTO records_fts(rowid,run_key,label,at,kind,seat,content) VALUES (1,?,?,?,?,?,?)",
                     ("key-0", "label-0", "s1", "tool", "a", "prefixtail"))
        conn.executemany("INSERT INTO events VALUES (?,?,?,?,?,?,?)", [
            ("key-0", row["seq"], row["ts"], row["ts"] - rows[0]["ts"], row["seat"], row["kind"], canon(row["data"]))
            for row in rows
        ])
        conn.execute("INSERT INTO audits VALUES (?,?,?,?,?,?,?,?)", ("key-0", "j", "pass", 1, 1, 0, None, "[]"))


def _dst_store_faults(db: Path, faulty: Path, rng: random.Random) -> None:
    faulty.write_bytes(db.read_bytes())
    target = rng.randrange(1, 4)
    with closing(sqlite3.connect(faulty)) as conn, conn:
        conn.execute("UPDATE runs SET reward='bad', flags_json='{', chain_ok=2 WHERE rowid=?", (target,))
        conn.execute("UPDATE seats SET tokens_in=-5 WHERE rowid=?", (rng.randrange(1, 4),))
        conn.execute("UPDATE meta SET value='9' WHERE key='schema_version'")
        conn.execute("UPDATE events SET detail_json=? WHERE kind='fault'", (canon({"route": "r"}),))
        conn.execute("UPDATE records SET is_error=NULL")
        conn.execute("ALTER TABLE audits ADD COLUMN extra TEXT")
        conn.execute("DROP TABLE prefixes")
        conn.execute("CREATE TABLE rogue(x)")
    report = verify(faulty, ())
    assert report["counts"] == {
        "extra_column": 1, "extra_table": 1, "json_error": 1, "missing_field": 2, "missing_table": 1,
        "null_value": 1, "range_error": 2, "type_error": 1, "version_mismatch": 1,
    }, report["counts"]
    runs = [item for item in report["findings"] if item["target"] == "runs"]
    assert {item["index"] for item in runs} == {target} and len(runs) == 3
    assert report["store"]["schema_version"] == "9" and report["store"]["rows_checked"]["prefixes"] == 0
    assert canon(report) == canon(verify(faulty, ()))
    limited = verify(db, (), limit=2)
    assert limited["counts"] == {"row_limit": 3} and limited["store"]["rows_checked"]["events"] == 2


def _dst_write_events(path: Path, rows: Sequence[Mapping[str, Any]], tail: str = "") -> None:
    path.write_text("".join(canon(row) + "\n" for row in rows) + tail, encoding="utf-8")


def _dst_telemetry_faults(root: Path, rows: Sequence[dict[str, Any]], rng: random.Random) -> None:
    broken = [dict(row) for row in rows]
    broken[1]["data"] = {"id": broken[1]["data"]["id"]}
    broken[2]["seat"] = None
    for index in (1, 2):
        broken[index]["entry_hash"] = entry_hash(broken[index])
        broken[index + 1]["prev_hash"] = broken[index]["entry_hash"]
    broken[3]["data"] = {"sha": f"{rng.randrange(1 << 16):x}"}
    extra = {**make_row(broken[-1]["entry_hash"], 7, 99.0, "world_closed", None, {"refs": {}, "service": {}}), "x": 1}
    path = root / "faulty.jsonl"
    _dst_write_events(path, broken, "not json\n" + canon(extra))
    report = verify(None, (path,))
    assert report["counts"] == {
        "entry_hash_mismatch": 2, "extra_field": 1, "line_error": 2, "missing_field": 1, "seat_rule": 1,
    }, report["counts"]
    assert report["telemetry"][0]["lines"] == 7 and report["telemetry"][0]["unchecked_events"] == 1
    limited = verify(None, (path,), limit=2)
    assert limited["counts"]["row_limit"] == 1 and limited["telemetry"][0]["lines"] == 2
    noise = root / "noise.jsonl"
    noise.write_text("x\n" * (MAX_FINDINGS + 100), encoding="utf-8")
    flood = verify(None, (noise,))
    assert flood["findings_total"] == MAX_FINDINGS + 100 and flood["findings_truncated"]
    assert len(flood["findings"]) == MAX_FINDINGS and not flood["ok"]


def _dst_cli_errors(root: Path, db: Path, events: Path) -> None:
    code, output, errors = _capture(lambda: main(["--help"]))
    assert code == 0 and "--events" in output and "--contract-version" in output and errors == ""
    cases = (
        ([], "expected --db or --events"),
        (["--db", str(db), "--contract-version", "9"], "invalid choice"),
        (["--db", str(db), "--limit", "0"], "limit must be"),
        (["--db", str(root / "absent.db")], "database not found"),
        (["--events", str(root / "absent.jsonl")], "events file not found"),
        (["--db", str(events)], "not a database"),
        (["--db", str(db), "--out", str(db)], "cannot overwrite"),
    )
    for argv, needle in cases:
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and needle in errors, (argv, errors)


def _dst_cli(root: Path, db: Path, events: Path, faulty: Path) -> None:
    clean = verify(db, (events,))
    args = ["--db", str(db), "--events", str(events)]
    code, output, errors = _capture(lambda: main([*args, "--json", "--strict"]))
    assert code == 0 and errors == "" and output == canon(clean) + "\n"
    bad = ["--db", str(faulty), "--events", str(events)]
    code, output, _ = _capture(lambda: main([*bad, "--json", "--strict"]))
    assert code == 1 and not json.loads(output)["ok"]
    code, output, _ = _capture(lambda: main(bad))
    assert code == 0 and "FAIL" in output and "version_mismatch: 1" in output
    target = root / "nested" / "schema.json"
    code, output, _ = _capture(lambda: main([*args, "--json", "--out", str(target)]))
    assert code == 0 and output == "" and target.read_text(encoding="utf-8") == canon(clean) + "\n"
    _dst_cli_errors(root, db, events)


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    for seed in (3, 17):
        scenario = root / f"seed-{seed}"
        scenario.mkdir(parents=True, exist_ok=True)
        rng = random.Random(seed)
        rows = _dst_chain(rng)
        events = scenario / "events.jsonl"
        _dst_write_events(events, rows)
        db = scenario / "store.db"
        _dst_store(db, rows, rng)
        original = db.read_bytes()
        clean = verify(db, (events,))
        assert clean["ok"] and clean["findings_total"] == 0 and clean["counts"] == {}
        assert clean["store"]["schema_version"] == str(CURRENT_VERSION)
        assert clean["store"]["rows_checked"]["runs"] == 3 and clean["store"]["rows_checked"]["events"] == 5
        assert clean["telemetry"][0]["lines"] == 5 and clean["telemetry"][0]["unchecked_events"] == 1
        assert canon(clean) == canon(verify(db, (events,)))
        faulty = scenario / "faulty.db"
        _dst_store_faults(db, faulty, rng)
        _dst_telemetry_faults(scenario, rows, rng)
        _dst_cli(scenario, db, events, faulty)
        assert db.read_bytes() == original


if __name__ == "__main__":
    raise SystemExit(main())
