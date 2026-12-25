from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

HELP = "check independent repairs and their combination against four CI snapshots"
DESCRIPTION = """Compare base, left, right and both for one shared test goal.
Record one row per test run with --record CASE STAGE STATUS --inputs LEFT RIGHT CONTEXT.
The inputs are the exact two tested files and a file identifying everything held constant.
Use one case ID per experiment. Audit the resulting JSON Lines with repairs FILE.
With --strict, exit 2 on incomplete or conflicting evidence, 1 on a known combined failure,
0 on complete passing combinations. Invalid input exits 3. No source code runs."""
LIMIT = ("Fingerprints link the supplied files. The caller attests test execution, status and coverage of the "
         "context file. Passing one snapshot does not establish that it includes both requested changes.")
STAGES = ("base", "left", "right", "both")
STATUSES = ("pass", "fail", "unknown")
MAX_INPUT = 16 << 20
MAX_ROWS = 16384
MAX_CASES = 2048
Data = dict[str, Any]


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("path", nargs="?", type=Path, help="one JSON object per line")
    parser.add_argument("--demo", action="store_true", help="show four synthetic cases")
    parser.add_argument("--record", nargs=3, metavar=("CASE", "STAGE", "STATUS"))
    parser.add_argument("--inputs", nargs=3, type=Path, metavar=("LEFT", "RIGHT", "CONTEXT"))
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--json", action="store_true")


def _need(ok: object) -> None:
    if not ok:
        raise ValueError("invalid repair evidence")


def _unique(pairs: list[tuple[str, Any]]) -> Data:
    obj = dict(pairs)
    _need(len(obj) == len(pairs) == 6)
    return obj


def _bytes(path: Path) -> bytes:
    before = path.lstat()
    _need(stat.S_ISREG(before.st_mode) and before.st_size <= MAX_INPUT)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        current = os.fstat(stream.fileno())
        _need(os.path.samestat(before, current) and before.st_ctime_ns == current.st_ctime_ns)
        data = stream.read(MAX_INPUT + 1)
        _need(len(data) == before.st_size and os.fstat(stream.fileno()).st_ctime_ns == current.st_ctime_ns)
    return data


def _row(obj: Any) -> Data:
    _need(isinstance(obj, dict) and obj.keys() == {"case", "stage", "status", "left", "right", "context"})
    _need(all(isinstance(v, str) for v in obj.values()))
    _need(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,95}", obj["case"]))
    _need(obj["stage"] in STAGES and obj["status"] in STATUSES)
    for key in ("left", "right", "context"):
        _need(re.fullmatch("[0-9a-f]{64}", obj[key]))
    return obj


def _record(fields: list[str], paths: list[Path]) -> Data:
    case, stage, status = fields
    before = [p.lstat() for p in paths]
    _need(len({(info.st_dev, info.st_ino) for info in before}) == 3)
    left, right, context = (_bytes(p) for p in paths)
    for p, info in zip(paths, before, strict=True):
        after = p.lstat()
        _need(os.path.samestat(info, after) and info.st_ctime_ns == after.st_ctime_ns)
    _need(bool(context))
    pins = {k: hashlib.sha256(b).hexdigest() for k, b in (("left", left), ("right", right), ("context", context))}
    return _row(dict(case=case, stage=stage, status=status, **pins))


def _read(path: Path) -> list[Data]:
    raw = _bytes(path)
    _need(0 < len(raw) <= MAX_INPUT and raw.count(b"\n") <= MAX_ROWS)
    lines = raw.removesuffix(b"\n").split(b"\n")
    _need(1 <= len(lines) <= MAX_ROWS)
    rows = []
    for line in lines:
        _need(0 < len(line) <= 4096)
        rows.append(_row(json.loads(line.decode(), object_pairs_hook=_unique)))
    return rows


def _result(status: dict[str, str]) -> str:
    base, left, right, both = (status[k] == "pass" for k in STAGES)
    if both:
        if base:
            return "merged_pass"
        if not left and not right:
            return "joint_only"
        return "repaired"
    if left and right:
        return "merge_regression" if base else "reciprocal_failure"
    if base:
        return "branch_regression"
    return "one_fix_lost" if left or right else "unfixed"


def _audit(case: str, runs: list[Data]) -> Data:
    snapshots: dict[str, set[tuple[str, str]]] = defaultdict(set)
    seen: dict[tuple[str, str], set[str]] = defaultdict(set)
    outcomes: dict[str, set[str]] = defaultdict(set)
    for row in runs:
        pair = (row["left"], row["right"])
        snapshots[row["stage"]].add(pair)
        seen[pair].add(row["status"])
        outcomes[row["stage"]].add(row["status"])
    statuses = {k: next(iter(outcomes[k])) if len(outcomes[k]) == 1 else
                "conflict" if outcomes[k] else "missing" for k in STAGES}
    issues = []
    if len({r["context"] for r in runs}) != 1:
        issues.append("context_changed")
    if any(len(v) > 1 for v in snapshots.values()):
        issues.append("stage_changed")
    if any({"pass", "fail"} <= values for values in seen.values()):
        issues.append("conflicting_repeat")
    if "missing" in statuses.values():
        issues.append("missing_stage")
    if any(r["status"] == "unknown" for r in runs):
        issues.append("unmeasured")
    if not issues:
        base, left, right, both = (next(iter(snapshots[k])) for k in STAGES)
        if left[1] != base[1] or right[0] != base[0]:
            issues.append("unisolated_edit")
        if both != (left[0], right[1]):
            issues.append("wrong_combination")
    verdict = "unverified" if issues else _result(statuses)
    return dict(case=case, outcome=verdict, issues=issues, reports=len(runs), observed=statuses)


def _demo() -> list[Data]:
    result = []
    for case, pattern in (("swapped", "FPPF"), ("coordinated", "FFFP"), ("regression", "PPPF"), ("stale", "FPPP")):
        for stage, state in zip(STAGES, pattern, strict=True):
            first = "b" if stage in ("left", "both") else "a"
            second = "d" if stage in ("right", "both") else "c"
            if case == "stale" and stage == "both":
                second = "c"
            result.append(_row(dict(case=case, stage=stage, status="pass" if state == "P" else "fail",
                                    left=first * 64, right=second * 64, context="e" * 64)))
    return result


def run(args: argparse.Namespace) -> int:
    if sum((args.demo, bool(args.record), args.path is not None)) != 1 or bool(args.record) != bool(args.inputs):
        raise ValueError("repairs requires FILE, --demo, or --record with --inputs")
    try:
        if args.record:
            _need(not args.strict)
            print(json.dumps(_record(args.record, args.inputs), sort_keys=True))
            return 0
        rows = _demo() if args.demo else _read(args.path)
    except (OSError, ValueError, RecursionError, OverflowError, TypeError):
        raise ValueError("invalid repair evidence, files or record arguments") from None
    grouped: dict[str, list[Data]] = defaultdict(list)
    for row in rows:
        grouped[row["case"]].append(row)
        _need(len(grouped) <= MAX_CASES)
    cases = [_audit(case, grouped[case]) for case in sorted(grouped)]
    counts = dict(Counter(r["outcome"] for r in cases))
    unverified = counts.get("unverified", 0)
    failed = sum(r["observed"]["both"] == "fail" and not r["issues"] for r in cases)
    status = 2 if unverified else int(failed > 0)
    if args.json:
        print(json.dumps(dict(schema="tidegauge.repairs.v1", demo=args.demo, cases=cases, counts=counts,
                              runs=len(rows), failed=failed, unverified=unverified, limit=LIMIT), sort_keys=True))
    else:
        print(f"{len(cases)} cases · {failed} combined failures · {unverified} unverified")
        print("Case   Base   Left   Right   Both   Outcome")
        for r in cases:
            line = "  ".join(r["observed"][k] for k in STAGES)
            print("  ".join([r["case"], line, r["outcome"], *r["issues"]]).strip())
        print(LIMIT)
    return status if args.strict else 0
