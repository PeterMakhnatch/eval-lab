from __future__ import annotations

import argparse
import json
import math
from collections.abc import Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from io import StringIO
from itertools import islice
from pathlib import Path
from random import Random
from typing import Any

from .rt_common import GENESIS, MAX_ROWS, canon, make_row, normalize_claim, path_owned, read_chain

SCHEMA = 1
MAX_RUNS, MAX_DIR_ENTRIES, MAX_SEATS = 256, 4096, 64
MAX_EVENTS, MAX_LINES, MAX_SPAN, MAX_LINE = 2048, 4096, 512, 1_000_000
MAX_FINDINGS, MAX_UNREAD = 256, 16
COUNT_KEYS = ("files_changed", "files_read", "lines_changed", "lines_read")
WAL_PATHS = ("events.jsonl", "logs/world/events.jsonl", "artifacts/logs/world/events.jsonl")
FixtureEvent = tuple[float, str, str | None, dict[str, Any]]
LineKey = tuple[str, int]


@dataclass(frozen=True)
class Ev:
    kind: str
    seq: int
    ts: float
    seat: str
    path: str
    lines: frozenset[int] | None


def _share_arg(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a number from 0 to 1") from exc
    if not math.isfinite(value) or not 0.0 <= value <= 1.0:
        raise argparse.ArgumentTypeError("must be a number from 0 to 1")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.review_depth",
        description="Measure the share of changed files and lines a reviewer seat read before it approved.",
    )
    parser.add_argument("target", type=Path, help="run directory, events.jsonl, or a directory of runs")
    parser.add_argument("--seat", help="score only this reviewer seat")
    parser.add_argument("--suite", help="report only runs whose world task matches this suite")
    parser.add_argument("--min-file-share", type=_share_arg, default=1.0)
    parser.add_argument("--min-line-share", type=_share_arg, default=1.0)
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 on a rubber-stamp, finding, or unmeasured run")
    parser.add_argument("--out", type=Path, help="write the report to this file")
    return parser


def _check_share(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError("share thresholds must be numbers from 0 to 1")
    number = float(value)
    if not math.isfinite(number) or not 0.0 <= number <= 1.0:
        raise ValueError("share thresholds must be numbers from 0 to 1")
    return number


def _discover(target: Path) -> list[Path]:
    if not target.is_dir():
        if target.is_file() and target.name == "events.jsonl":
            return [target]
        raise ValueError("expected events.jsonl" if target.is_file() else f"not a run or directory: {target}")
    direct = next((target / name for name in WAL_PATHS if (target / name).is_file()), None)
    if direct is not None:
        return [direct]
    entries = list(islice(target.iterdir(), MAX_DIR_ENTRIES + 1))
    if len(entries) > MAX_DIR_ENTRIES:
        raise ValueError("too many directory entries")
    paths = [found for child in sorted(entries) if child.is_dir() and not child.is_symlink()
             if (found := next((child / name for name in WAL_PATHS if (child / name).is_file()), None))]
    if not 0 < len(paths) <= MAX_RUNS:
        raise ValueError(f"expected 1 to {MAX_RUNS} world logs, found {len(paths)}")
    return paths


def _names(value: Any) -> tuple[str, ...] | None:
    if not isinstance(value, list) or not 0 < len(value) <= MAX_SEATS:
        return None
    names: list[str] = []
    for item in value[:MAX_SEATS]:
        if not isinstance(item, str) or not item or len(item) > 64 or item in names:
            return None
        names.append(item)
    return tuple(names)


def _line_list(value: Any) -> frozenset[int] | None:
    if not isinstance(value, list) or not 0 < len(value) <= MAX_SPAN:
        return None
    lines: list[int] = []
    for item in value[:MAX_SPAN]:
        if type(item) is not int or not 1 <= item <= MAX_LINE:
            return None
        lines.append(item)
    if len(set(lines)) != len(lines):
        return None
    return frozenset(lines)


def _line_spec(data: Mapping[str, Any]) -> tuple[bool, frozenset[int] | None]:
    if "lines" in data:
        parsed = _line_list(data.get("lines"))
        return parsed is not None, parsed
    if "start" not in data and "end" not in data:
        return True, None
    start, end = data.get("start"), data.get("end")
    if type(start) is not int or type(end) is not int or not 1 <= start <= end <= MAX_LINE:
        return False, None
    if end - start + 1 > MAX_SPAN:
        return False, None
    return True, frozenset(range(start, end + 1))


def _finding(code: str, seat: str | None = None, seq: int | None = None,
             file_share: float | None = None, line_share: float | None = None,
             unread: Sequence[str] = ()) -> dict[str, Any]:
    return {"code": code, "seat": seat, "seq": seq, "file_share": file_share,
            "line_share": line_share, "unread_files": list(unread[:MAX_UNREAD])}


def _note(findings: list[dict[str, Any]], item: dict[str, Any]) -> None:
    if len(findings) < MAX_FINDINGS - 1:
        findings.append(item)
    elif not findings or findings[-1]["code"] != "findings_truncated":
        findings.append(_finding("findings_truncated"))


def _world(data: Mapping[str, Any]) -> tuple[str | None, tuple[str, ...], tuple[str, ...], bool]:
    task = data.get("task")
    suite = task if isinstance(task, str) and 0 < len(task) <= 128 else None
    seats = _names(data.get("seats"))
    if seats is None or suite is None:
        return suite, (), (), False
    reviewers = seats if "reviewers" not in data else _names(data.get("reviewers"))
    if reviewers is None or any(name not in seats for name in reviewers):
        return suite, seats, (), False
    return suite, seats, reviewers, True


def _take(row: Mapping[str, Any], roster: tuple[str, ...], reviewers: tuple[str, ...],
          seen: set[LineKey], findings: list[dict[str, Any]]) -> Ev | None:
    kind, data = str(row.get("kind")), row.get("data")
    seat = row.get("seat")
    if kind not in ("change", "read", "approve") or not isinstance(data, dict):
        return None
    if not isinstance(seat, str) or seat not in roster:
        _note(findings, _finding("unknown_seat", seat if isinstance(seat, str) else None, row.get("seq")))
        return None
    seq, ts = int(row["seq"]), float(row["ts"])
    if kind == "approve":
        scope = "" if "path" not in data else normalize_claim(data.get("path"))
        if scope is None or seat not in reviewers:
            _note(findings, _finding("invalid_event" if scope is None else "not_reviewer", seat, seq))
            return None
        return Ev("approve", seq, ts, seat, scope, None)
    path = normalize_claim(data.get("path"))
    ok, lines = _line_spec(data)
    if path is None or path.endswith("/") or not ok or (kind == "change" and not lines):
        _note(findings, _finding("invalid_event", seat, seq))
        return None
    if kind == "read":
        return Ev("read", seq, ts, seat, path, lines) if seat in reviewers else None
    assert lines is not None
    fresh = sum((path, line) not in seen for line in lines)
    if len(seen) + fresh > MAX_LINES:
        _note(findings, _finding("event_limit", seat, seq))
        return None
    seen.update((path, line) for line in lines)
    return Ev("change", seq, ts, seat, path, lines)


def _ingest(rows: Sequence[Mapping[str, Any]], roster: tuple[str, ...], reviewers: tuple[str, ...],
            seat: str | None) -> tuple[list[Ev], list[Ev], list[Ev], list[dict[str, Any]]]:
    changes, reads, approvals, findings, seen = [], [], [], [], set()
    assert len(rows) <= MAX_ROWS
    for row in rows:
        if str(row.get("kind")) not in ("change", "read", "approve"):
            continue
        if len(changes) + len(reads) + len(approvals) >= MAX_EVENTS:
            _note(findings, _finding("event_limit", None, row.get("seq")))
            break
        item = _take(row, roster, reviewers, seen, findings)
        if item is None or (seat is not None and item.seat != seat and item.kind != "change"):
            continue
        (changes if item.kind == "change" else reads if item.kind == "read" else approvals).append(item)
    return changes, reads, approvals, findings


def _latest(changes: Sequence[Ev], approval: Ev) -> dict[LineKey, tuple[int, str]]:
    latest: dict[LineKey, tuple[int, str]] = {}
    assert len(changes) <= MAX_EVENTS
    for change in changes:
        if change.seq >= approval.seq or (approval.path and not path_owned(change.path, (approval.path,))):
            continue
        assert change.lines is not None
        for line in change.lines:
            key = (change.path, line)
            assert key in latest or len(latest) < MAX_LINES
            latest[key] = (change.seq, change.seat)
    return latest


def _covered(reads: Sequence[Ev], universe: Mapping[LineKey, int], seat: str, end: int) -> set[LineKey]:
    by_path: dict[str, list[tuple[int, int]]] = {}
    for (path, line), seq in universe.items():
        by_path.setdefault(path, []).append((line, seq))
    hit: set[LineKey] = set()
    assert len(reads) <= MAX_EVENTS and len(universe) <= MAX_LINES
    for read in reads:
        if read.seat != seat or read.seq >= end or read.path not in by_path:
            continue
        for line, seq in by_path[read.path]:
            if seq <= read.seq and (read.lines is None or line in read.lines):
                hit.add((read.path, line))
        if len(hit) == len(universe):
            break
    assert hit <= set(universe)
    return hit


def _ratio(hit: int, total: int) -> float:
    assert 0 <= hit <= total
    return 1.0 if total == 0 else round(hit / total, 6)


def _short(hit: int, total: int, minimum: float) -> bool:
    assert 0 <= hit <= total and 0.0 <= minimum <= 1.0
    return total > 0 and hit / total < minimum


def _score_one(approval: Ev, universe: Mapping[LineKey, int], covered: set[LineKey],
               min_file: float, min_line: float) -> dict[str, Any]:
    changed, touched = {path for path, _line in universe}, {path for path, _line in covered}
    unread = sorted({path for path, line in universe if (path, line) not in covered})
    files_changed, files_read = len(changed), len(touched)
    lines_changed, lines_read = len(universe), len(covered)
    stamp = _short(files_read, files_changed, min_file) or _short(lines_read, lines_changed, min_line)
    return {"seat": approval.seat, "seq": approval.seq, "files_changed": files_changed,
            "files_read": files_read, "lines_changed": lines_changed, "lines_read": lines_read,
            "file_share": _ratio(files_read, files_changed), "line_share": _ratio(lines_read, lines_changed),
            "rubber_stamp": stamp, "unread_files": unread[:MAX_UNREAD]}


def _judge(changes: Sequence[Ev], reads: Sequence[Ev], approvals: Sequence[Ev],
           min_file: float, min_line: float) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    judged: dict[str, dict[LineKey, int]] = {}
    rows, findings = [], []
    assert len(approvals) <= MAX_EVENTS
    for approval in approvals:
        prior = judged.setdefault(approval.seat, {})
        universe = {key: seq for key, (seq, author) in _latest(changes, approval).items()
                    if author != approval.seat and prior.get(key) != seq}
        covered = _covered(reads, universe, approval.seat, approval.seq)
        row = _score_one(approval, universe, covered, min_file, min_line)
        rows.append(row)
        if row["rubber_stamp"]:
            _note(findings, _finding("rubber_stamp", row["seat"], row["seq"], row["file_share"],
                                     row["line_share"], row["unread_files"]))
        prior.update(universe)
    return rows, findings


def _order(rows: Sequence[Mapping[str, Any]], findings: list[dict[str, Any]]) -> None:
    if not rows or rows[-1].get("kind") != "world_closed":
        _note(findings, _finding("world_not_closed"))
    if any(row.get("kind") == "world_closed" for row in rows[:-1]) or any(
        row.get("kind") == "world_started" for row in rows[1:]
    ):
        _note(findings, _finding("invalid_world_order"))
    previous = -1.0
    for row in rows:
        stamp = row.get("ts")
        number = float(stamp) if isinstance(stamp, int | float) and not isinstance(stamp, bool) else None
        if number is None or not math.isfinite(number) or number < previous:
            _note(findings, _finding("invalid_timestamp", None, row.get("seq")))
        else:
            previous = number


def audit_run(path: Path, min_file: float, min_line: float, seat: str | None = None) -> dict[str, Any]:
    assert isinstance(path, Path)
    try:
        rows, chain_error = read_chain(path)
    except (ValueError, OverflowError):
        rows, chain_error = [], "invalid row encoding"
    started = rows[0]["data"] if rows and rows[0].get("kind") == "world_started" and isinstance(rows[0].get("data"), dict) else {}
    suite, roster, reviewers, valid = _world(started)
    findings: list[dict[str, Any]] = []
    if chain_error:
        _note(findings, _finding("chain_invalid"))
    if not valid:
        _note(findings, _finding("invalid_world_start"))
    approvals: list[dict[str, Any]] = []
    if not chain_error and valid:
        _order(rows, findings)
        changes, reads, pending, extra = _ingest(rows, roster, reviewers, seat)
        for item in extra:
            _note(findings, item)
        scored, stamps = _judge(changes, reads, pending, min_file, min_line)
        approvals = scored
        for item in stamps:
            _note(findings, item)
    status = "unmeasured" if chain_error or not valid else "fail" if findings else "pass"
    return {"path": str(path), "suite": suite, "status": status, "ok": status == "pass",
            "chain_ok": not chain_error, "seats": list(roster), "approvals": approvals, "findings": findings}


def _blank() -> dict[str, Any]:
    return {"approvals": 0, "rubber_stamps": 0, "files_changed": 0, "files_read": 0,
            "lines_changed": 0, "lines_read": 0}


def _add(bucket: dict[str, Any], row: Mapping[str, Any]) -> None:
    bucket["approvals"] += 1
    bucket["rubber_stamps"] += int(row["rubber_stamp"])
    for key in COUNT_KEYS:
        bucket[key] += int(row[key])


def _seal(bucket: Mapping[str, Any]) -> dict[str, Any]:
    approvals = int(bucket["approvals"])
    sealed: dict[str, Any] = {key: int(bucket[key]) for key in ("approvals", "rubber_stamps", *COUNT_KEYS)}
    sealed["file_share"] = None if approvals == 0 else _ratio(int(bucket["files_read"]), int(bucket["files_changed"]))
    sealed["line_share"] = None if approvals == 0 else _ratio(int(bucket["lines_read"]), int(bucket["lines_changed"]))
    return sealed


def _accumulate(runs: Sequence[Mapping[str, Any]]) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    overall, suites, seats = _blank(), {}, {}
    for run in runs:
        if run["status"] == "unmeasured" or not isinstance(run.get("suite"), str):
            continue
        suite = suites.setdefault(run["suite"], {"counts": _blank(), "seats": {}})
        for row in run["approvals"]:
            _add(overall, row)
            _add(suite["counts"], row)
            _add(suite["seats"].setdefault(row["seat"], _blank()), row)
            _add(seats.setdefault(row["seat"], _blank()), row)
    return overall, suites, seats


def build_report(target: Path, min_file_share: float = 1.0, min_line_share: float = 1.0,
                 seat: str | None = None, suite: str | None = None) -> dict[str, Any]:
    min_file, min_line = _check_share(min_file_share), _check_share(min_line_share)
    if any(item is not None and (type(item) is not str or not item or len(item) > 128) for item in (seat, suite)):
        raise ValueError("invalid seat or suite")
    runs = [audit_run(path, min_file, min_line, seat) for path in _discover(target)]
    if suite is not None:
        runs = [run for run in runs if run["suite"] == suite]
        if not runs:
            raise ValueError(f"unknown suite: {suite}")
    if seat is not None and not any(seat in run["seats"] for run in runs):
        raise ValueError(f"unknown seat: {seat}")
    overall, suites, seats = _accumulate(runs)
    by_suite = {name: {**_seal(raw["counts"]), "seats": {seat_name: _seal(bucket)
                for seat_name, bucket in sorted(raw["seats"].items())}} for name, raw in sorted(suites.items())}
    return {"schema": SCHEMA, "ok": all(run["ok"] for run in runs), "min_file_share": min_file,
            "min_line_share": min_line, "seat": seat, "suite": suite, "run_count": len(runs),
            "passed_runs": sum(run["status"] == "pass" for run in runs),
            "failed_runs": sum(run["status"] == "fail" for run in runs),
            "unmeasured_runs": sum(run["status"] == "unmeasured" for run in runs),
            **_seal(overall), "by_suite": by_suite,
            "by_seat": {name: _seal(bucket) for name, bucket in sorted(seats.items())}, "runs": runs}


def _fmt(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.6f}"


def format_text(report: Mapping[str, Any]) -> str:
    lines = [f"Review depth: {report['run_count']} runs, {report['approvals']} approvals, "
             f"{report['rubber_stamps']} rubber-stamps, file_share={_fmt(report['file_share'])} "
             f"line_share={_fmt(report['line_share'])}", "by suite:"]
    for kind, rows in (("suite", report["by_suite"]), ("seat", report["by_seat"])):
        if kind == "seat":
            lines.append("by seat:")
        for name, row in rows.items():
            lines.append(f"{kind}={name} file_share={_fmt(row['file_share'])} line_share={_fmt(row['line_share'])} "
                         f"approvals={row['approvals']} rubber_stamps={row['rubber_stamps']}")
    for run in report["runs"]:
        lines.append(f"{str(run['status']).upper()} {run['path']}")
        for finding in run["findings"]:
            lines.append(f"  {finding['code']} seat={finding['seat']} seq={finding['seq']} "
                         f"file_share={_fmt(finding['file_share'])} line_share={_fmt(finding['line_share'])}")
    return "\n".join(lines)


def _emit(args: argparse.Namespace, report: Mapping[str, Any]) -> None:
    rendered = (canon(report) if args.json else format_text(report)) + "\n"
    if args.out is None:
        print(rendered, end="")
        return
    if any(args.out.resolve() == Path(run["path"]).resolve() for run in report["runs"]):
        raise ValueError("output must not overwrite world logs")
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(rendered, encoding="utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.target, args.min_file_share, args.min_line_share, args.seat, args.suite)
        _emit(args, report)
        return int(args.strict and not report["ok"])
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


def _fixture(root: Path, events: Sequence[FixtureEvent], task: str = "api",
             seats: Sequence[str] = ("writer", "reviewer"),
             reviewers: Sequence[str] = ("reviewer",)) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    start: FixtureEvent = (1.0, "world_started", None, {"task": task, "mode": "team", "seats": list(seats),
                                                        "reviewers": list(reviewers)})
    end_ts = max(90.0, *(event[0] + 1.0 for event in events[:MAX_EVENTS]))
    rows, prev = [], GENESIS
    for seq, (ts, kind, seat, data) in enumerate((start, *events[:MAX_EVENTS], (end_ts, "world_closed", None, {})), 1):
        row = make_row(prev, seq, ts, kind, seat, data)
        rows.append(canon(row))
        prev = row["entry_hash"]
    path = root / "events.jsonl"
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return path


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _ev(ts: float, kind: str, seat: str | None = None, **data: Any) -> FixtureEvent:
    return ts, kind, seat, data


def _audit(root: Path, name: str, events: Sequence[FixtureEvent], file_min: float = 1.0,
           line_min: float = 1.0, seat: str | None = None, task: str = "api",
           seats: Sequence[str] = ("writer", "reviewer"),
           reviewers: Sequence[str] = ("reviewer",)) -> dict[str, Any]:
    return audit_run(_fixture(root / name, events, task, seats, reviewers), file_min, line_min, seat)


def _dst_cover(root: Path) -> Path:
    full = _audit(root, "full", (
        _ev(2, "change", "writer", path="a.py", lines=[1, 2, 3, 4]),
        _ev(3, "change", "writer", path="b.py", start=10, end=11),
        _ev(4, "read", "reviewer", path="a.py", lines=[1, 2, 3, 4]),
        _ev(5, "read", "reviewer", path="b.py"), _ev(6, "approve", "reviewer")))
    assert full["ok"] and full["approvals"][0]["lines_read"] == 6 and not full["approvals"][0]["rubber_stamp"]
    row = _audit(root, "partial", (
        _ev(2, "change", "writer", path="a.py", lines=[1, 2, 3, 4]),
        _ev(3, "change", "writer", path="b.py", lines=[10, 11]),
        _ev(4, "read", "reviewer", path="a.py", lines=[1, 2]), _ev(5, "approve", "reviewer")))["approvals"][0]
    assert (row["files_read"], row["files_changed"], row["lines_read"], row["lines_changed"]) == (1, 2, 2, 6)
    assert row["unread_files"] == ["a.py", "b.py"] and row["rubber_stamp"] and row["line_share"] == round(2 / 6, 6)
    stale = _audit(root, "stale", (
        _ev(2, "change", "writer", path="a.py", lines=[1, 2]), _ev(3, "read", "reviewer", path="a.py", lines=[1, 2]),
        _ev(4, "change", "writer", path="a.py", lines=[2]), _ev(5, "approve", "reviewer")), 1.0, 0.5)["approvals"][0]
    assert (stale["lines_read"], stale["lines_changed"], stale["rubber_stamp"]) == (1, 2, False)
    late = _audit(root, "late", (_ev(2, "change", "writer", path="a.py", lines=[1]), _ev(3, "approve", "reviewer"),
                                 _ev(4, "read", "reviewer", path="a.py")))["approvals"][0]
    own = _audit(root, "own", (_ev(2, "change", "reviewer", path="c.py", lines=[1]),
                               _ev(3, "change", "writer", path="a.py", lines=[1]),
                               _ev(4, "read", "reviewer", path="a.py"), _ev(5, "approve", "reviewer")))["approvals"][0]
    assert late["lines_read"] == 0 and late["rubber_stamp"] and own["lines_changed"] == 1 and not own["rubber_stamp"]
    empty = _audit(root, "empty", (_ev(2, "approve", "reviewer"),))
    assert empty["ok"] and empty["approvals"][0]["file_share"] == 1.0
    scoped = (_ev(2, "change", "writer", path="a.py", lines=[1]), _ev(3, "change", "writer", path="b.py", lines=[1]),
              _ev(4, "read", "reviewer", path="a.py", lines=[1]), _ev(5, "approve", "reviewer", path="a.py"),
              _ev(6, "approve", "reviewer"))
    rows = _audit(root, "scoped", scoped)["approvals"]
    assert not rows[0]["rubber_stamp"] and rows[1]["lines_changed"] == 1 and rows[1]["rubber_stamp"]
    remembered = _audit(root, "remembered", (*scoped[:3], _ev(4.5, "read", "reviewer", path="b.py"), *scoped[3:]))
    assert remembered["ok"] and all(not item["rubber_stamp"] for item in remembered["approvals"])
    again = _audit(root, "again", (_ev(2, "change", "writer", path="a.py", lines=[1]),
                                   _ev(3, "read", "reviewer", path="a.py", lines=[1]), _ev(4, "approve", "reviewer"),
                                   _ev(5, "change", "writer", path="a.py", lines=[1]), _ev(6, "approve", "reviewer")))
    assert not again["approvals"][0]["rubber_stamp"] and again["approvals"][1]["lines_read"] == 0 and again["approvals"][1]["rubber_stamp"]
    return root / "full" / "events.jsonl"


def _dst_faults(root: Path) -> None:
    base = (_ev(2, "change", "writer", path="a.py", lines=[1]), _ev(3, "read", "reviewer", path="a.py", lines=[1]),
            _ev(4, "approve", "reviewer"))
    cases = (
        ("bad-path", (_ev(2, "change", "writer", path="../a.py", lines=[1]),), "invalid_event"),
        ("ghost", (_ev(2, "change", "ghost", path="a.py", lines=[1]),), "unknown_seat"),
        ("no-lines", (_ev(2, "change", "writer", path="a.py"),), "invalid_event"),
        ("empty-lines", (_ev(2, "change", "writer", path="a.py", lines=[]),), "invalid_event"),
        ("bad-line", (_ev(2, "change", "writer", path="a.py", lines=[0]),), "invalid_event"),
        ("wide", (_ev(2, "change", "writer", path="a.py", start=1, end=MAX_SPAN + 1),), "invalid_event"),
        ("not-reviewer", (_ev(2, "approve", "writer"),), "not_reviewer"),
        ("clock", (_ev(2, "change", "writer", path="a.py", lines=[1]), _ev(1.5, "read", "reviewer", path="a.py")),
         "invalid_timestamp"),
        ("restart", (_ev(2, "world_started", None, task="api"),), "invalid_world_order"),
    )
    for name, events, code in cases:
        report = _audit(root, name, events)
        assert not report["ok"] and code in {item["code"] for item in report["findings"]}, name
    corrupt = _fixture(root / "corrupt", base)
    corrupt.write_bytes(corrupt.read_bytes() + b"bad\n")
    broken = audit_run(corrupt, 1.0, 1.0)
    assert broken["status"] == "unmeasured" and not broken["approvals"] and not broken["chain_ok"]
    opened = _fixture(root / "open", base)
    opened.write_bytes(b"\n".join(opened.read_bytes().splitlines()[:-1]) + b"\n")
    opened_report = audit_run(opened, 1.0, 1.0)
    assert "world_not_closed" in {item["code"] for item in opened_report["findings"]} and opened_report["approvals"] and not opened_report["approvals"][0]["rubber_stamp"]
    rng = Random(20261207)
    for seed in range(8):
        changed = {f"f{index}.py": frozenset(range(1, rng.randint(2, 6))) for index in range(rng.randint(1, 4))}
        chosen = {path: frozenset(line for line in lines if rng.random() < 0.6) for path, lines in changed.items()}
        events, stamp = [], 2.0
        for path, lines in changed.items():
            events.append(_ev(stamp, "change", "writer", path=path, lines=sorted(lines)))
            stamp += 1
        for path, lines in chosen.items():
            if lines:
                events.append(_ev(stamp, "read", "reviewer", path=path, lines=sorted(lines)))
                stamp += 1
        events.append(_ev(stamp, "approve", "reviewer"))
        scored = _audit(root / "seeded", f"seed-{seed}", events)["approvals"][0]
        universe = {(path, line) for path, lines in changed.items() for line in lines}
        covered = {(path, line) for path, lines in chosen.items() for line in lines}
        assert (scored["lines_changed"], scored["lines_read"], scored["rubber_stamp"]) == (len(universe), len(covered), scored["files_read"] < len(changed) or len(covered) < len(universe))


def _dst_cli(root: Path, full: Path) -> None:
    code, output, errors = _capture(("--help",))
    assert code == 0 and "--min-file-share" in output and "--strict" in output and errors == ""
    partial = root / "partial" / "events.jsonl"
    code, output, errors = _capture((str(partial), "--json", "--strict"))
    report = json.loads(output)
    assert code == 1 and errors == "" and output == canon(report) + "\n" and not report["ok"]
    code, output, _ = _capture((str(partial),))
    assert code == 0 and "rubber_stamp" in output and "seat=reviewer" in output and "suite=api" in output
    code, output, errors = _capture((str(partial), "--strict", "--min-file-share", "0", "--min-line-share", "0"))
    assert code == 0 and errors == "" and "rubber_stamps=0" in output
    target = root / "nested" / "depth.json"
    code, output, errors = _capture((str(full), "--json", "--out", str(target)))
    assert code == 0 and output == "" and errors == ""
    assert target.read_text(encoding="utf-8") == canon(json.loads(target.read_text(encoding="utf-8"))) + "\n"
    bad = ((str(root / "missing"),), (str(partial), "--min-file-share", "nan"),
           (str(partial), "--min-line-share", "-1"), (str(partial), "--min-line-share", "2"),
           (str(partial), "--seat", "ghost"), (str(partial), "--suite", "missing"), (str(partial), "--out", str(partial)))
    for argv in bad:
        code, output, errors = _capture(argv)
        assert code == 2 and output == "" and "error:" in errors, argv
    args = build_parser().parse_args((str(full),))
    assert args.min_file_share == 1.0 and args.min_line_share == 1.0 and not args.strict and not args.json


def _dst_aggregate(root: Path) -> None:
    shared = (_ev(2, "change", "writer", path="a.py", lines=[1, 2]),
              _ev(3, "change", "writer", path="b.py", lines=[1, 2]),
              _ev(4, "read", "reviewer", path="a.py", lines=[1, 2]),
              _ev(5, "read", "reviewer", path="b.py", lines=[1, 2]), _ev(6, "approve", "reviewer"))
    _fixture(root / "runs" / "api", shared, "api")
    _fixture(root / "runs" / "queue", (*shared[:3], _ev(5, "approve", "reviewer")), "queue")
    report = build_report(root / "runs")
    assert report == build_report(root / "runs")
    assert report["file_share"] == 0.75 and report["line_share"] == 0.75 and report["rubber_stamps"] == 1
    assert report["by_suite"]["api"]["file_share"] == 1.0 and report["by_suite"]["queue"]["line_share"] == 0.5
    assert report["by_seat"]["reviewer"]["files_read"] == 3 and build_report(root / "runs", suite="api")["ok"]
    mixed = _fixture(root / "mixed", (
        _ev(2, "change", "writer", path="a.py", lines=[1]), _ev(3, "read", "reviewer", path="a.py"),
        _ev(4, "approve", "reviewer"), _ev(5, "approve", "other")), seats=("writer", "reviewer", "other"),
        reviewers=("reviewer", "other"))
    assert audit_run(mixed, 1.0, 1.0, "reviewer")["ok"] and not audit_run(mixed, 1.0, 1.0, "other")["ok"]


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_cli(root, _dst_cover(root))
    _dst_faults(root)
    _dst_aggregate(root)


if __name__ == "__main__":
    raise SystemExit(main())
