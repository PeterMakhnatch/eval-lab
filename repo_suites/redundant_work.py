from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import re
import sqlite3
from collections import defaultdict
from collections.abc import Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from itertools import combinations
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, NamedTuple

from . import store, trace_audit
from .rt_common import canon

SCHEMA = 1
CATEGORIES = ("read", "command", "test")
CHARS_PER_TOKEN = 4
DEFAULT_MAX_SHARE = 0.25
DEFAULT_TOP = 5
MAX_TOP = 50
MAX_RUNS = 10_000
MAX_ROWS = 200_000
MAX_SEATS = 64
CLIP_RE = re.compile(r"\n\[clipped (\d+) chars\]\n")
READ_RE = re.compile(r"^(?:cat|head|tail|nl|less|more|bat)\s+[^>|]*$|^sed\s+-n\b|^git\s+show\b")


class Call(NamedTuple):
    seat: str
    category: str
    key: str
    tokens: int


class RunCalls(NamedTuple):
    calls: list[Call]
    seat_calls: dict[str, int]
    seat_tokens: dict[str, int]
    unkeyed: int


RecordMap = dict[str, tuple[str, str, str]]


def _share(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a number between 0 and 1") from exc
    if not math.isfinite(value) or not 0 <= value <= 1:
        raise argparse.ArgumentTypeError("must be a number between 0 and 1")
    return value


def _top(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"must be an integer between 1 and {MAX_TOP}") from exc
    if not 1 <= value <= MAX_TOP:
        raise argparse.ArgumentTypeError(f"must be an integer between 1 and {MAX_TOP}")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.redundant_work",
        description="Report file reads, commands and test runs that several seats of one run repeat.",
    )
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--run", help="select a run key or label (all runs by default)")
    parser.add_argument("--category", action="append", choices=CATEGORIES,
                        help="limit to a duplicate category (repeatable; all by default)")
    parser.add_argument("--max-token-share", type=_share, default=DEFAULT_MAX_SHARE,
                        help="largest allowed wasted token share of a seat pair")
    parser.add_argument("--max-wall-share", type=_share, default=DEFAULT_MAX_SHARE,
                        help="largest allowed wasted wall-clock share of a seat pair")
    parser.add_argument("--top", type=_top, default=DEFAULT_TOP,
                        help=f"duplicated actions listed per seat pair (1 to {MAX_TOP})")
    parser.add_argument("--strict", action="store_true", help="exit 1 if a seat pair exceeds a share limit")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--out", type=Path)
    return parser


def _bounded_rows(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...],
                  cap: int) -> list[tuple[Any, ...]]:
    assert 0 < cap <= MAX_ROWS
    rows = conn.execute(sql + " LIMIT ?", (*params, cap + 1)).fetchall()
    if len(rows) > cap:
        raise ValueError(f"scan exceeds {cap} rows; select a narrower warehouse or run")
    return rows


def _position(at: str) -> tuple[int, int, int]:
    parts = at.split(".")
    if len(parts) != 3 or not all(part.isascii() and part.isdecimal() for part in parts):
        raise ValueError(f"invalid record position: {at!r}")
    return int(parts[0]), int(parts[1]), int(parts[2])


def _chars(text: str) -> int:
    match = CLIP_RE.search(text)
    if match is None:
        return len(text)
    return len(text) - len(match.group(0)) + int(match.group(1))


def _category(script: str) -> str | None:
    phase = trace_audit.classify_phase(script)
    if phase in ("coord", "edit"):
        return None
    if phase == "test":
        return "test"
    match = trace_audit.VERB_RE.match(script)
    body = script[match.start(1):] if match else script
    return "read" if READ_RE.match(body) else "command"


def _load_records(conn: sqlite3.Connection, where: str, params: tuple[Any, ...]) -> dict[str, RecordMap]:
    rows = _bounded_rows(conn, """
        SELECT r.run_key, r.at, r.kind, r.seat, r.prefix_digest, p.text, r.suffix_text
        FROM records r JOIN runs u ON r.run_key=u.run_key
        LEFT JOIN prefixes p ON r.prefix_digest=p.digest
        WHERE r.kind IN ('tool_input','tool_result')
        """ + where, params, MAX_ROWS)
    runs: dict[str, RecordMap] = defaultdict(dict)
    for key, at, kind, seat, prefix, text, suffix in rows:
        if not all(isinstance(value, str) and value for value in (key, at, seat)):
            raise ValueError("invalid stored trajectory identity")
        if prefix is not None and not isinstance(text, str):
            raise ValueError(f"missing trace prefix at {key}:{at}")
        if not isinstance(suffix, str):
            raise ValueError(f"invalid trace suffix at {key}:{at}")
        _position(at)
        runs[key][at] = (kind, seat, (text or "") + suffix)
    return runs


def _run_calls(records: RecordMap, categories: tuple[str, ...]) -> RunCalls:
    assert len(records) <= MAX_ROWS
    calls: list[Call] = []
    seat_calls: dict[str, int] = defaultdict(int)
    seat_tokens: dict[str, int] = defaultdict(int)
    unkeyed = 0
    for at, (kind, seat, text) in sorted(records.items(), key=lambda item: _position(item[0])):
        if kind != "tool_input":
            continue
        source, turn, item = _position(at)
        result = records.get(f"{source}.{turn}.{item + 1}")
        output = result[2] if result is not None and result[0] == "tool_result" and result[1] == seat else ""
        tokens = -(-(_chars(text) + _chars(output)) // CHARS_PER_TOKEN)
        seat_calls[seat] += 1
        seat_tokens[seat] += tokens
        script = " ".join(trace_audit._unwrap_command(text).split())
        if not script or CLIP_RE.search(text):
            unkeyed += 1
            continue
        category = _category(script)
        if category in categories:
            calls.append(Call(seat, category, script, tokens))
    if len(seat_calls) > MAX_SEATS:
        raise ValueError(f"run has more than {MAX_SEATS} seats")
    return RunCalls(calls, dict(seat_calls), dict(seat_tokens), unkeyed)


def _empty_pair(left: str, right: str) -> dict[str, Any]:
    return {"seats": [left, right], "duplicate_calls": 0, "wasted_tokens": 0, "wasted_seconds": 0.0,
            "by_category": {category: {"calls": 0, "tokens": 0} for category in CATEGORIES}, "actions": []}


def _overlap(pair: dict[str, Any], category: str, key: str, costs: tuple[list[int], list[int]],
             seconds: float) -> None:
    overlap = min(len(costs[0]), len(costs[1]))
    assert overlap > 0 and seconds >= 0
    tokens = min(sum(sorted(costs[0])[:overlap]), sum(sorted(costs[1])[:overlap]))
    pair["duplicate_calls"] += overlap
    pair["wasted_tokens"] += tokens
    pair["wasted_seconds"] += overlap * seconds
    pair["by_category"][category]["calls"] += overlap
    pair["by_category"][category]["tokens"] += tokens
    pair["actions"].append({
        "category": category, "calls": overlap, "tokens": tokens,
        "command": trace_audit.normalize_command(key),
        "digest": hashlib.sha256(key.encode("utf-8")).hexdigest()[:16],
    })


def _accumulate(run: RunCalls, wall: float) -> dict[tuple[str, str], dict[str, Any]]:
    groups: dict[tuple[str, str], dict[str, list[int]]] = defaultdict(lambda: defaultdict(list))
    for call in run.calls:
        groups[call.category, call.key][call.seat].append(call.tokens)
    pairs: dict[tuple[str, str], dict[str, Any]] = {}
    for (category, key), seats in sorted(groups.items()):
        assert len(seats) <= MAX_SEATS
        for left, right in combinations(sorted(seats), 2):
            pair = pairs.setdefault((left, right), _empty_pair(left, right))
            seconds = wall / max(run.seat_calls[left], run.seat_calls[right])
            _overlap(pair, category, key, (seats[left], seats[right]), seconds)
    return pairs


def _finish_pair(pair: dict[str, Any], run: RunCalls, wall: float, limits: tuple[float, float],
                 top: int) -> dict[str, Any]:
    left, right = pair["seats"]
    pool = run.seat_tokens[left] + run.seat_tokens[right]
    assert 0 <= pair["wasted_tokens"] <= pool
    token_share = round(pair["wasted_tokens"] / pool, 6) if pool else 0.0
    wall_share = round(pair["wasted_seconds"] / (2 * wall), 6) if wall > 0 else 0.0
    assert 0 <= token_share <= 1 and 0 <= wall_share <= 1
    actions = sorted(pair["actions"], key=lambda row: (-row["tokens"], row["category"], row["digest"]))
    breaches = [name for name, value, limit in (("token_share", token_share, limits[0]),
                                                ("wall_share", wall_share, limits[1])) if value > limit]
    return {**pair, "wasted_seconds": round(pair["wasted_seconds"], 6), "token_share": token_share,
            "wall_share": wall_share, "breaches": breaches, "action_count": len(actions),
            "actions": actions[:top]}


def _run_report(key: str, label: str, wall_raw: Any, records: RecordMap, options: dict[str, Any]) -> dict[str, Any]:
    if wall_raw is not None and (type(wall_raw) not in (int, float) or not math.isfinite(wall_raw) or wall_raw < 0):
        raise ValueError(f"invalid wall_seconds for run {key}")
    wall = float(wall_raw or 0.0)
    run = _run_calls(records, options["categories"])
    limits = (options["max_token_share"], options["max_wall_share"])
    pairs = [_finish_pair(pair, run, wall, limits, options["top"]) for pair in _accumulate(run, wall).values()]
    pairs.sort(key=lambda row: (-row["wasted_tokens"], -row["wasted_seconds"], row["seats"]))
    return {
        "run_key": key, "label": label, "wall_seconds": wall if wall_raw is not None else None,
        "seat_count": len(run.seat_calls), "tool_calls": sum(run.seat_calls.values()),
        "tool_tokens": sum(run.seat_tokens.values()), "unkeyed_calls": run.unkeyed,
        "pair_count": len(pairs), "pairs": pairs,
        "max_token_share": max((row["token_share"] for row in pairs), default=0.0),
        "max_wall_share": max((row["wall_share"] for row in pairs), default=0.0),
    }


def build_report(db: Path, run: str | None = None, categories: Sequence[str] | None = None,
                 max_token_share: float = DEFAULT_MAX_SHARE, max_wall_share: float = DEFAULT_MAX_SHARE,
                 top: int = DEFAULT_TOP) -> dict[str, Any]:
    assert isinstance(db, Path)
    if run == "":
        raise ValueError("run selector must not be empty")
    selected = tuple(sorted(set(categories or CATEGORIES), key=CATEGORIES.index))
    if not set(selected) <= set(CATEGORIES):
        raise ValueError(f"unknown category in {list(selected)}")
    for value in (max_token_share, max_wall_share):
        if not math.isfinite(value) or not 0 <= value <= 1:
            raise ValueError("share limits must be between 0 and 1")
    if type(top) is not int or not 1 <= top <= MAX_TOP:
        raise ValueError(f"top must be between 1 and {MAX_TOP}")
    where = " AND (u.run_key=? OR u.label=?)" if run is not None else ""
    params = (run, run) if run is not None else ()
    if not db.is_file():
        raise ValueError(f"warehouse not found: {db}")
    with closing(store._readonly(db)) as conn:
        conn.execute("BEGIN")
        runs = _bounded_rows(conn, "SELECT u.run_key,u.label,u.wall_seconds FROM runs u WHERE 1=1" + where
                             + " ORDER BY u.run_key", params, MAX_RUNS)
        if run is not None and not runs:
            raise ValueError(f"unknown run: {run}")
        records = _load_records(conn, where, params)
    options = {"categories": selected, "max_token_share": max_token_share,
               "max_wall_share": max_wall_share, "top": top}
    rows = [_run_report(key, label, wall, records.get(key, {}), options) for key, label, wall in runs]
    breaches = sum(len(pair["breaches"]) for row in rows for pair in row["pairs"])
    return {
        "schema": SCHEMA, "ok": not breaches, "run_count": len(rows), "categories": list(selected),
        "max_token_share": max_token_share, "max_wall_share": max_wall_share,
        "pair_count": sum(row["pair_count"] for row in rows), "breach_count": breaches, "runs": rows,
    }


def format_text(report: dict[str, Any]) -> str:
    lines = [f"runs={report['run_count']} pairs={report['pair_count']} breaches={report['breach_count']} "
             f"categories={','.join(report['categories'])}"]
    for row in report["runs"]:
        lines.append(f"run {row['run_key']} label={row['label']} seats={row['seat_count']} "
                     f"tool_calls={row['tool_calls']} tool_tokens={row['tool_tokens']} "
                     f"wall_seconds={row['wall_seconds']} unkeyed_calls={row['unkeyed_calls']}")
        for pair in row["pairs"]:
            left, right = pair["seats"]
            lines.append(f"  {left}<->{right} duplicate_calls={pair['duplicate_calls']} "
                         f"wasted_tokens={pair['wasted_tokens']} token_share={pair['token_share']} "
                         f"wasted_seconds={pair['wasted_seconds']} wall_share={pair['wall_share']} "
                         f"breaches={','.join(pair['breaches']) or 'none'}")
            for action in pair["actions"]:
                lines.append(f"    {action['category']} x{action['calls']} tokens={action['tokens']} "
                             f"{action['command']}")
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.db, args.run, args.category, args.max_token_share,
                              args.max_wall_share, args.top)
        text = canon(report) + "\n" if args.json else format_text(report)
        if args.out is None:
            print(text, end="")
        else:
            if args.out.resolve() == args.db.resolve() or (args.out.exists() and args.out.samefile(args.db)):
                raise ValueError("--out must not overwrite the warehouse")
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


DST_SEATS = {
    "alpha": (
        ("a", (("cat src/app.py", 396), ("pytest -q tests", 2000), ("ls src", 30), ("git status", 22))),
        ("b", (("cat src/app.py", 796), ("pytest -q tests", 2000), ("pytest -q tests", 2000),
               ("echo " + "z" * 900, 4))),
        ("c", (("rs claim app", 10), ("cat > notes.md", 4), ("ls src", 30), ("git status", 22))),
    ),
    "beta": (
        ("x", (("cat README.md", 100),)),
        ("y", (("make lint", 100),)),
    ),
}


def _dst_trace(seat: str, source_index: int, calls: Sequence[tuple[str, int]],
               rng: random.Random) -> dict[str, Any]:
    records: list[dict[str, Any]] = []
    source = f"{seat}.stdout.log"
    trace_audit._add_record(records, f"{source_index}.0.0", "prompt", source, seat, "Do the work", 800)
    for turn, (command, size) in enumerate(calls, start=1):
        trace_audit._add_record(records, f"{source_index}.{turn}.0", "tool_input", source, seat, command, 800)
        trace_audit._add_record(records, f"{source_index}.{turn}.1", "tool_result", source, seat, "x" * size, 800)
    prefixes = trace_audit._dedupe_prefixes(records)
    rng.shuffle(records)
    return {"records": records, "prefix_table": prefixes}


def _dst_seed(db: Path, seed: int) -> None:
    rng = random.Random(seed)
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
        for key, wall in (("alpha", 100.0), ("beta", None)):
            conn.execute("INSERT INTO runs(run_key,label,wall_seconds) VALUES (?,?,?)", (key, f"{key}-label", wall))
        traces = [(key, index, seat, calls) for key, seats in DST_SEATS.items()
                  for index, (seat, calls) in enumerate(seats)]
        rng.shuffle(traces)
        for key, index, seat, calls in traces:
            store._store_trace(conn, key, key, _dst_trace(seat, index, calls, rng))


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_expect(report: dict[str, Any]) -> None:
    assert report["run_count"] == 2 and report["pair_count"] == 2 and report["breach_count"] == 1
    alpha, beta = report["runs"]
    assert beta["pair_count"] == 0 and beta["wall_seconds"] is None and beta["tool_tokens"] == 57
    assert alpha["seat_count"] == 3 and alpha["tool_calls"] == 12 and alpha["unkeyed_calls"] == 1
    assert alpha["tool_tokens"] == 2091
    first, second = alpha["pairs"]
    assert first["seats"] == ["a", "b"] and first["duplicate_calls"] == 2
    assert first["wasted_tokens"] == 607 and first["wasted_seconds"] == 50.0
    assert first["by_category"] == {"read": {"calls": 1, "tokens": 103}, "command": {"calls": 0, "tokens": 0},
                                    "test": {"calls": 1, "tokens": 504}}
    assert first["token_share"] == round(607 / 2063, 6) and first["wall_share"] == 0.25
    assert first["breaches"] == ["token_share"]
    assert [action["category"] for action in first["actions"]] == ["test", "read"]
    assert second["seats"] == ["a", "c"] and second["duplicate_calls"] == 2
    assert second["wasted_tokens"] == 17 and second["wasted_seconds"] == 50.0
    assert second["by_category"]["command"] == {"calls": 2, "tokens": 17} and not second["breaches"]
    assert second["token_share"] == round(17 / 652, 6) and second["wall_share"] == 0.25


def _dst_cli(db: Path, root: Path, report: dict[str, Any]) -> None:
    base = ("--db", str(db), "--json")
    code, output, errors = _capture((*base, "--strict"))
    assert code == 1 and errors == "" and output == canon(report) + "\n"
    code, output, errors = _capture(base)
    assert code == 0 and errors == "" and json.loads(output) == report
    target = root / "nested" / "redundant.json"
    code, output, errors = _capture((*base, "--out", str(target)))
    assert code == 0 and not output and not errors
    assert target.read_text(encoding="utf-8") == canon(report) + "\n"
    code, output, errors = _capture(("--db", str(db), "--run", "alpha-label", "--top", "1"))
    assert code == 0 and not errors and "a<->b" in output and "beta" not in output
    assert "test x1 tokens=504 pytest -q tests" in output and "read x1" not in output
    code, output, errors = _capture((*base, "--max-token-share", "0.5", "--strict"))
    assert code == 0 and not errors and json.loads(output)["ok"]
    code, output, errors = _capture((*base, "--category", "read", "--category", "test", "--strict",
                                     "--max-wall-share", "0.1"))
    narrowed = json.loads(output)
    assert code == 1 and not errors and narrowed["categories"] == ["read", "test"]
    assert narrowed["pair_count"] == 1 and narrowed["breach_count"] == 2
    code, output, errors = _capture(("--help",))
    assert code == 0 and "--max-token-share" in output and "--strict" in output and not errors
    for extra in (("--max-token-share", "1.5"), ("--max-wall-share", "nan"), ("--top", "0"),
                  ("--top", str(MAX_TOP + 1)), ("--category", "edit"), ("--run", "missing"),
                  ("--run", ""), ("--out", str(db))):
        code, output, errors = _capture((*base, *extra))
        assert code == 2 and not output and "error:" in errors


def _dst_faults(db: Path, root: Path) -> None:
    assert _capture(("--db", str(root / "missing.db")))[0] == 2
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE runs SET wall_seconds=-1 WHERE run_key='alpha'")
    code, output, errors = _capture(("--db", str(db), "--json"))
    assert code == 2 and not output and "invalid wall_seconds" in errors
    assert _capture(("--db", str(db), "--run", "beta"))[0] == 0
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE runs SET wall_seconds=100.0 WHERE run_key='alpha'")
        assert conn.execute("SELECT COUNT(*) FROM prefixes").fetchone()[0] > 0
        conn.execute("DELETE FROM prefixes")
    code, output, errors = _capture(("--db", str(db), "--json"))
    assert code == 2 and not output and "missing trace prefix" in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    assert _chars("ab\n[clipped 7 chars]\ncd") == 11 and _chars("abcd") == 4
    assert [_category(command) for command in ("cat a.py", "cd /r && head -n 5 a.py", "pytest -q",
                                               "ls", "cat > a.py", "rs push")] == [
        "read", "read", "test", "command", None, None]
    with TemporaryDirectory(prefix="redundant-dst-", dir=root) as raw:
        local = Path(raw)
        baseline = None
        for seed in (7, 41, 977):
            db = local / f"seed-{seed}.db"
            _dst_seed(db, seed)
            report = build_report(db)
            _dst_expect(report)
            assert baseline is None or report == baseline
            baseline = report
        assert baseline is not None
        db = local / "seed-7.db"
        _dst_cli(db, local, baseline)
        _dst_faults(db, local)


if __name__ == "__main__":
    raise SystemExit(main())
