from __future__ import annotations

import argparse
import hashlib
import json
import re
from collections import Counter
from pathlib import Path
from typing import Any

from ._snapshot import read_snapshot

HELP = "check STALE consumer repairs against the old and changed helper"
DESCRIPTION = """Read STALE's realstale_batch_runs.jsonl without executing any code.
Pair blind and message conditions by spec, mechanism and trial. Validate both sides' metadata.
A standalone pass uses the original helper. A merged pass uses the changed helper.
Read the real-derived tier only. Missing counterparts remain visible and never enter paired rates."""
LIMIT = ("Counts describe the supplied records. A merged-only pass can be the intended migration. "
         "The records cannot establish production impact.")
KEYS = {"spec", "sym", "module", "anchor", "anchor_sym", "mech", "cond", "trial", "textual_conflict",
        "solo_pass", "merged_pass", "solo_err", "merge_err", "interference", "recovered"}
MECHANISMS = ("rename", "signature", "rettype")
TYPES = ("both_pass", "merged_only", "solo_only", "neither_pass", "textual_conflict")
MAX_ROWS = 32768
Row = dict[str, Any]


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("path", type=Path, help="realstale_batch_runs.jsonl")
    parser.add_argument("--json", action="store_true", help="include matched case IDs and file digest")
    parser.add_argument("--strict", action="store_true", help="exit 2 if a condition is missing")


def _need(ok: object) -> None:
    if not ok:
        raise ValueError("invalid STALE record")


def _unique(items: list[tuple[str, Any]]) -> Row:
    value = dict(items)
    _need(len(value) == len(items))
    return value


def _state(row: Row) -> str:
    if row["textual_conflict"]:
        return "textual_conflict"
    if row["merged_pass"]:
        return "both_pass" if row["solo_pass"] else "merged_only"
    return "solo_only" if row["solo_pass"] else "neither_pass"


def _validate(row: Any) -> None:
    _need(isinstance(row, dict) and row.keys() == KEYS)
    for name in ("spec", "sym", "anchor_sym"):
        _need(re.fullmatch("[a-zA-Z_][a-zA-Z_0-9]{0,119}", row[name]))
    _need(re.fullmatch(r"django/utils/[a-zA-Z_][a-zA-Z0-9_]{0,99}\.py", row["module"]))
    ids = row["anchor"]
    _need(isinstance(ids, list) and len(ids) == 2 and ids[0] != ids[1])
    _need(all(type(i) is int and 1 <= i <= 10**9 for i in ids))
    _need(row["mech"] in MECHANISMS and row["cond"] in ("blind", "comm"))
    _need(type(row["trial"]) is int and 0 <= row["trial"] < 10**6)
    for field in ("textual_conflict", "solo_pass", "merged_pass"):
        _need(type(row[field]) is bool)
    _need(not (row["textual_conflict"] and row["merged_pass"]))
    _need(all(isinstance(row[k], str) for k in ("solo_err", "merge_err")))
    _need(type(row["interference"]) is int and row["interference"] == int(_state(row) == "solo_only"))
    _need(type(row["recovered"]) is int and row["recovered"] == int(row["cond"] == "comm" and row["merged_pass"]))


def _pair(raw: bytes) -> list[Row]:
    _need(raw and raw.count(b"\n") <= MAX_ROWS)
    lines = raw.removesuffix(b"\n").split(b"\n")
    _need(0 < len(lines) <= MAX_ROWS)
    by_key: dict[tuple[str, str, int], Row] = {}
    anchors: dict[str, tuple[Any, ...]] = {}
    for line in lines:
        _need(0 < len(line) <= 65536)
        obj = json.loads(line.decode(), object_pairs_hook=_unique)
        _validate(obj)
        spec, mech, trial = obj["spec"], obj["mech"], obj["trial"]
        anchor = (obj["sym"], obj["module"], obj["anchor"], obj["anchor_sym"])
        _need(anchors.setdefault(spec, anchor) == anchor)
        item = by_key.setdefault((spec, mech, trial), dict(spec=spec, mechanism=mech, trial=trial, blind=None, comm=None))
        _need(item[obj["cond"]] is None)
        item[obj["cond"]] = _state(obj)
    return [by_key[k] for k in sorted(by_key)]


def _summary(rows: list[Row]) -> Row:
    blind = Counter(r["blind"] for r in rows)
    comm = Counter(r["comm"] for r in rows)
    pairs = [r for r in rows if r["blind"] and r["comm"]]
    recoveries = Counter(r["comm"] for r in pairs if r["blind"] == "solo_only")
    return dict(cases=len(rows), paired=len(pairs), unpaired=len(rows) - len(pairs),
                blind={k: blind[k] for k in TYPES}, comm={k: comm[k] for k in TYPES},
                merged_after_message=comm["both_pass"] + comm["merged_only"],
                paired_blind_interference=sum(recoveries.values()),
                paired_recovered=recoveries["both_pass"] + recoveries["merged_only"],
                paired_recovered_both=recoveries["both_pass"])


def _text(report: Row) -> str:
    x = report["summary"]
    comparison = f'{x["paired_recovered"]} / {x["paired_blind_interference"]}'
    if not x["paired_blind_interference"]:
        comparison = "no eligible pairs"
    lines = [
        f'STALE · {x["paired"]} paired trials · {x["unpaired"]} unpaired',
        "Consumer outcome     Blind    Message",
        *[f'{k:20} {x["blind"][k]:5} {x["comm"][k]:10}' for k in TYPES],
        f'Passed after message with the changed helper · {x["merged_after_message"]}',
        f'Of these, passed with both helper versions · {x["comm"]["both_pass"]}',
        f'Changed-helper passes after a clean blind merge broke · {comparison}',
        LIMIT,
    ]
    return "\n".join(lines)


def run(args: argparse.Namespace) -> int:
    try:
        raw = read_snapshot(args.path)
        rows = _pair(raw)
    except (OSError, TypeError, ValueError, OverflowError, RecursionError, IndexError, KeyError):
        raise ValueError("invalid STALE evidence, conflicting labels or duplicate trial condition") from None
    summary = _summary(rows)
    by_mechanism = {k: _summary([r for r in rows if r["mechanism"] == k]) for k in MECHANISMS}
    result = dict(schema="tidegauge.stale.v1", sha256=hashlib.sha256(raw).hexdigest(), summary=summary,
                  by_mechanism=by_mechanism, cases=rows, limit=LIMIT)
    print(json.dumps(result, sort_keys=True) if args.json else _text(result))
    return 2 if args.strict and summary["unpaired"] else 0
