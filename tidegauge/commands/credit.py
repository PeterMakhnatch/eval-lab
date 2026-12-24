from __future__ import annotations

import argparse
import json
import os
import stat
from collections import Counter
from pathlib import Path
from typing import Any

from tidegauge import render

HELP = "check who performed the operation behind each claimed receipt"
DESCRIPTION = """Compare explicit claims with independent, successful tool effects.
Supply UTF-8 JSON Lines with case, complete (boolean), claim (object or null) and effects (array).
With --grouped, replace claim with claims, an array of objects in claim order. Use [] for no claims.
Grouped limits are 1024 claims per run and 65536 claims per file. Case IDs must be unique.
Each claim or effect needs actor, operation and receipt strings. Match operation and receipt exactly
within one case. Duplicate effects from one actor count once. No receipts appear in the report.
Limits: 16 MiB, 4096 runs, 128 KiB per line, 1024 effects per run.
Case, actor and operation allow 256 UTF-8 bytes each. A receipt allows 4096 bytes.
"""
LIMIT = "The input declares completeness and supplies successful effects. This check cannot verify their source."
STATUSES = ("confirmed", "wrong_actor", "ambiguous", "unobserved", "incomplete", "no_claim")
MAX_BYTES, MAX_LINE, MAX_RUNS, MAX_EFFECTS = 16 << 20, 128 << 10, 4096, 1024
MAX_CLAIMS_PER_RUN, MAX_TOTAL_CLAIMS = 1024, 65536
GROUPED = "tidegauge.credit.grouped.v1"
Effects = dict[tuple[str, str], set[str]]
Row = dict[str, Any]


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("path", type=Path, nargs="?", metavar="FILE", help="local JSONL export")
    parser.add_argument("--demo", action="store_true", help="use six synthetic runs instead of a file")
    parser.add_argument("--grouped", action="store_true", help="read a claims array for each run in FILE")
    parser.add_argument("--json", action="store_true", help="print counts and results by case")
    parser.add_argument("--strict", action="store_true", help="exit 1 if any claim is unconfirmed or there are no claims")


def _need(ok: bool) -> None:
    if not ok:
        raise ValueError("invalid credit record")


def _unique(pairs: list[tuple[str, Any]]) -> Row:
    obj = dict(pairs)
    _need(len(pairs) == len(obj))
    return obj


def _field(value: Any, limit: int = 256) -> str:
    _need(isinstance(value, str) and 0 < len(value.encode("utf-8")) <= limit)
    return value


def _event(obj: Any) -> tuple[str, str, str]:
    _need(isinstance(obj, dict) and obj.keys() == {"actor", "operation", "receipt"})
    return _field(obj["actor"]), _field(obj["operation"]), _field(obj["receipt"], 4096)


def _index(effects: list[Any]) -> Effects:
    observed: Effects = {}
    for effect in effects:
        actor, operation, receipt = _event(effect)
        observed.setdefault((operation, receipt), set()).add(actor)
    return observed


def _status(claim: Any, complete: bool, observed: Effects) -> str:
    credited, operation, receipt = _event(claim)
    if not complete:
        return "incomplete"
    actors = observed.get((operation, receipt))
    if not actors:
        return "unobserved"
    if len(actors) > 1:
        return "ambiguous"
    return "confirmed" if credited in actors else "wrong_actor"


def _case(obj: Any, *, grouped: bool = False) -> Row:
    field = "claims" if grouped else "claim"
    _need(isinstance(obj, dict) and obj.keys() == {"case", "complete", field, "effects"})
    case = _field(obj["case"])
    complete, effects = obj["complete"], obj["effects"]
    _need(type(complete) is bool and isinstance(effects, list) and len(effects) <= MAX_EFFECTS)
    observed = _index(effects)
    if grouped:
        claims = obj["claims"]
        _need(isinstance(claims, list) and len(claims) <= MAX_CLAIMS_PER_RUN)
        return dict(case=case, complete=complete, statuses=[_status(c, complete, observed) for c in claims])
    status = "no_claim" if obj["claim"] is None else _status(obj["claim"], complete, observed)
    return dict(case=case, complete=complete, status=status)


def _read(path: Path, *, grouped: bool = False) -> list[Row]:
    index = size = total = 0
    seen: set[str] = set()
    cases: list[Row] = []
    try:
        before = path.lstat()
        _need(stat.S_ISREG(before.st_mode) and 0 < before.st_size <= MAX_BYTES)
        with open(path, "rb", opener=lambda p, flags: os.open(p, flags | os.O_NONBLOCK | os.O_NOFOLLOW)) as stream:
            info = os.fstat(stream.fileno())
            _need(os.path.samestat(before, info) and before.st_ctime_ns == info.st_ctime_ns)
            for index in range(1, MAX_RUNS + 2):
                line = stream.readline(MAX_LINE + 1)
                if not line:
                    break
                size += len(line)
                _need(index <= MAX_RUNS and len(line) <= MAX_LINE and size <= MAX_BYTES)
                row = _case(json.loads(line.decode("utf-8"), object_pairs_hook=_unique), grouped=grouped)
                if grouped:
                    total += len(row["statuses"])
                    _need(total <= MAX_TOTAL_CLAIMS)
                _need(row["case"] not in seen)
                seen.add(row["case"])
                cases.append(row)
            _need(size == info.st_size and bool(cases) and os.fstat(stream.fileno()).st_ctime_ns == info.st_ctime_ns)
    except (OSError, ValueError, TypeError, OverflowError, RecursionError):
        where = f" at line {index}" if index else ""
        raise ValueError(f"invalid or unreadable credit input{where}") from None
    assert 1 <= len(cases) == len(seen) <= MAX_RUNS
    return cases


def _demo() -> list[Row]:
    claim = dict(actor="lead", operation="submit", receipt="order-8")
    other = dict(claim, actor="worker")
    examples = (
        ("repeated-record", True, claim, [claim, claim]),
        ("borrowed-receipt", True, claim, [other]),
        ("two-executors", True, claim, [other, claim]),
        ("different-operation", True, claim, [dict(claim, operation="preview")]),
        ("missing-log-tail", False, claim, [claim]),
        ("silent-run", True, None, [other]),
    )
    return [_case(dict(case=name, complete=done, claim=c, effects=e)) for name, done, c, e in examples]


def _text(report: Row) -> str:
    label = "Synthetic demo" if report["demo"] else "Tool credit"
    lines = [f"{label} · {report['runs']} runs · {report['claims']} claims · {report['declared_complete']} declared complete",
             "  ".join(f"{key} {n}" for key, n in report["counts"].items()), LIMIT, ""]
    for row in report["cases"]:
        name = json.dumps(row["case"])
        if report["schema"] != GROUPED:
            lines.append(f"{row['status']:12} {name}")
        elif not row["statuses"]:
            lines.append(f"{'no_claim':12} {name}")
        else:
            lines.extend(f"{status:12} {name} · claim {i}" for i, status in enumerate(row["statuses"], 1))
    return "\n".join(lines)


def run(args: argparse.Namespace) -> int:
    if args.demo == (args.path is not None):
        raise ValueError("credit requires either FILE or --demo")
    if args.grouped and args.demo:
        raise ValueError("credit --grouped requires FILE and cannot use --demo")
    cases = _demo() if args.demo else _read(args.path, grouped=args.grouped)
    statuses: Counter[str] = Counter()
    claims = 0
    for row in cases:
        if args.grouped:
            statuses.update(row["statuses"] or ["no_claim"])
            claims += len(row["statuses"])
        else:
            statuses[row["status"]] += 1
            claims += int(row["status"] != "no_claim")
    counts = {key: statuses[key] for key in STATUSES}
    assert sum(counts.values()) == claims + counts["no_claim"] and 0 <= counts["confirmed"] <= claims
    schema = GROUPED if args.grouped else "tidegauge.credit.v1"
    report = dict(command="credit", schema=schema, demo=args.demo, runs=len(cases),
                  claims=claims, declared_complete=sum(c["complete"] for c in cases),
                  counts=counts, cases=cases, note=LIMIT)
    print(render.to_json(report) if args.json else _text(report))
    return int(args.strict and (claims == 0 or counts["confirmed"] != claims))
