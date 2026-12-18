from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from . import (
    _regrade_html,
    _trace_html,
    regrade,
    replay,
    replay_prepare,
    review_impact,
    review_trace,
)
from .rt_common import canon, sha256_text

Row = dict[str, Any]
SCHEMA = "repo_suites.trace-report.v1"
SOURCE_SCHEMA = "repo_suites.review-trace.v1"
MAX_BYTES, MAX_LINE, MAX_LINES = 16 << 20, 1 << 20, 4096
MAX_LINE_OBJECTS, MAX_OBJECTS = 8192, 400_000
MAX_CHECKS, MAX_FAILURES, MAX_TEXT_GROUPS = 32, 24, 20
GRADED = frozenset(regrade.guest.FILES)
ORIGINAL = frozenset(replay_prepare.LIMITS)
OUTCOMES = tuple(review_impact.TRANSITIONS.values())
DIGEST = re.compile(r"[0-9a-f]{64}")
TOKEN = re.compile(r"[a-z][a-z0-9_]{0,79}")
LABEL = re.compile(r"[a-z][a-z0-9-]{0,47}")
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}")
RUNTIME = re.compile(r"[a-zA-Z0-9 ._+-]{1,128}")
IMAGE = re.compile(r"sha256:[0-9a-f]{64}")
POINT_KEYS = frozenset(("event", "kind", "seat", "entry_hash", "source", "grade", "checks", "refs_changed",
                        "changed_checks", "failure_count", "failures_added", "failures_cleared", "grade_changed",
                        "graded_files_sha256"))
WINDOW_KEYS = frozenset(("task", "mode", "orchestration_mode", "boundary", "from_event", "through_event",
                         "required_events", "max_events"))
TRACED_KEYS = WINDOW_KEYS | {"schema", "status", "reason", "events", "limitation", "before", "final", "transition",
                             "original_reward", "first_grade_change", "grade_changes", "reversals", "image", "runtime",
                             "grader_source_sha256", "verifier_sha256", "task_sha256", "config_sha256",
                             "original_files_sha256", "original_event_head", "review_header_sha256"}
UNMEASURED_REQUIRED = frozenset(("schema", "status", "reason", "events"))
UNMEASURED_KEYS = UNMEASURED_REQUIRED | WINDOW_KEYS | {"limitation", "failed_event"}
OPTIONAL = frozenset(("synthetic_demo",))
SIGNATURE = ("window", "workflow", "grades", "checks", "build", "refs")
NOTE = "Counts describe the supplied receipts only. Repeated evidence can affect the totals."


def _need(condition: bool, reason: str) -> None:
    if not condition:
        raise ValueError(reason)


def _match(pattern: re.Pattern[str], value: Any) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _int(value: Any, low: int, high: int) -> bool:
    return type(value) is int and low <= value <= high


def _grade(value: Any) -> int:
    score = replay._reward_value(value)
    _need(score is not None, "invalid grade")
    assert score is not None
    return int(score)


def _decode(line: bytes, budget: list[int]) -> Row:
    count = 0

    def hook(pairs: list[tuple[str, Any]]) -> Row:
        nonlocal count
        count += 1
        budget[0] -= 1
        if count > MAX_LINE_OBJECTS or budget[0] < 0:
            raise ValueError("object limit")
        return replay_prepare.unique_fields(pairs)

    def constant(_: str) -> None:
        raise ValueError("constant")

    value = json.loads(line.decode("utf-8"), object_pairs_hook=hook, parse_constant=constant)
    if not isinstance(value, dict):
        raise ValueError("not an object")
    return value


def _read(source: Path, torn: list[bool] | None = None, *, label: str = "review-trace") -> list[tuple[int, Row]]:
    _need(not source.is_symlink() and source.is_file(), f"expected a regular {label} JSONL file")
    _need(source.stat().st_size <= MAX_BYTES, f"input exceeds {MAX_BYTES} bytes")
    rows: list[tuple[int, Row]] = []
    total, budget = 0, [MAX_OBJECTS]
    with source.open("rb") as handle:
        for number in range(1, MAX_LINES + 2):
            line = handle.readline(MAX_LINE + 1)
            if not line:
                break
            total += len(line)
            _need(number <= MAX_LINES and len(line) <= MAX_LINE and total <= MAX_BYTES,
                  f"line {number}: input limit exceeded")
            if torn is not None and not line.endswith(b"\n"):
                torn.append(True)
                break
            try:
                rows.append((number, _decode(line, budget)))
            except (ValueError, RecursionError):
                raise ValueError(f"line {number}: invalid, duplicate-key or oversized JSON object") from None
    _need(bool(rows) or torn is not None, f"expected at least one {label} receipt")
    assert len(rows) <= MAX_LINES and total <= MAX_BYTES
    return rows


def _checks(value: Any) -> dict[str, bool]:
    _need(isinstance(value, dict) and len(value) <= MAX_CHECKS
          and all(_match(NAME, k) and type(v) is bool for k, v in value.items()), "invalid checks")
    return value


def _files(value: Any, keys: frozenset[str]) -> dict[str, str]:
    _need(isinstance(value, dict) and set(value) == keys and all(_match(DIGEST, v) for v in value.values()),
          "invalid file fingerprints")
    return value


def _step(point: Row, previous: Row | None, grade: int, checks: dict[str, bool]) -> None:
    count, added, cleared = point["failure_count"], point["failures_added"], point["failures_cleared"]
    if previous is None:
        _need(point["refs_changed"] is None and point["changed_checks"] == {} and added == cleared == 0
              and point["grade_changed"] is False, "invalid first event")
        return
    old = previous["checks"]
    changed = {name: {"before": old.get(name), "after": checks.get(name)}
               for name in sorted(set(old) | set(checks)) if old.get(name) != checks.get(name)}
    _need(isinstance(point["changed_checks"], dict) and canon(point["changed_checks"]) == canon(changed),
          "changed_checks contradicts checks")
    _need(type(point["refs_changed"]) is bool, "invalid refs_changed")
    _need(point["grade_changed"] is (grade != _grade(previous["grade"])), "grade_changed contradicts grades")
    _need(added <= count and cleared <= previous["failure_count"]
          and count == previous["failure_count"] + added - cleared, "failure counts are inconsistent")


def _point(point: Any, seq: int, previous: Row | None, last: bool) -> None:
    _need(isinstance(point, dict) and set(point) == POINT_KEYS, "invalid event fields")
    _need(type(point["event"]) is int and point["event"] == seq, "non-sequential event numbers")
    kind, seat = point["kind"], point["seat"]
    _need(isinstance(kind, str) and kind in review_trace.KINDS and (kind == "world_closed") == last, "invalid event kind or close position")
    _need(seat is None or _match(NAME, seat), "invalid seat")
    _need(_match(DIGEST, point["entry_hash"]), "invalid event hash")
    _need(point["source"] == ("recorded_close" if last else "counterfactual_close"), "invalid grade source")
    grade, checks = _grade(point["grade"]), _checks(point["checks"])
    counts = (point["failure_count"], point["failures_added"], point["failures_cleared"])
    _need(all(_int(v, 0, MAX_FAILURES) for v in counts), "invalid failure counts")
    _need(bool(grade) == (counts[0] == 0 and all(checks.values())) and (bool(checks) or not grade),
          "grade contradicts checks or failures")
    _step(point, previous, grade, checks)


def _window(row: Row) -> None:
    _need(_match(LABEL, row["task"]) and _match(LABEL, row["mode"]), "invalid task or mode")
    _need(row["orchestration_mode"] is None or _match(LABEL, row["orchestration_mode"]), "invalid orchestration mode")
    _need(_match(TOKEN, row["boundary"]), "invalid boundary")
    first, through = row["from_event"], row["through_event"]
    _need(_int(first, 2, replay.MAX_EVENTS) and _int(through, first + 1, replay.MAX_EVENTS), "invalid event window")
    _need(_int(row["max_events"], 2, replay.MAX_GRADES) and type(row["required_events"]) is int
          and row["required_events"] == through - first + 1, "invalid event limit")


def _provenance(row: Row) -> None:
    _need(_match(IMAGE, row["image"]), "invalid image")
    runtime = row["runtime"]
    _need(isinstance(runtime, list) and len(runtime) == 2 and all(_match(RUNTIME, v) for v in runtime), "invalid runtime")
    keys = ("grader_source_sha256", "verifier_sha256", "task_sha256", "config_sha256", "original_event_head")
    _need(all(_match(DIGEST, row[k]) for k in keys), "invalid fingerprint")
    _need(row["review_header_sha256"] is None or _match(DIGEST, row["review_header_sha256"]), "invalid review header")
    _files(row["original_files_sha256"], ORIGINAL)
    _grade(row["original_reward"])


def _graded(points: list[Row], row: Row) -> None:
    files = [_files(p["graded_files_sha256"], GRADED) for p in points]
    original = row["original_files_sha256"]
    _need(all(f["task.json"] == row["task_sha256"] and f["reward.json"] == original["reward.json"] for f in files),
          "graded task or recorded reward fingerprint changed")
    _need(files[-1]["events.jsonl"] == original["events.jsonl"] and files[-1]["repo.bundle"] == original["repo.bundle"],
          "final grade is not on the recorded evidence")
    _need(len({f["events.jsonl"] for f in files}) == len(files), "repeated prefix event fingerprint")


def _outcome(row: Row, points: list[Row]) -> None:
    before, final = _grade(row["before"]), _grade(row["final"])
    _need(before == _grade(points[0]["grade"]) and final == _grade(points[-1]["grade"])
          and row["transition"] == review_impact.TRANSITIONS[before, final], "before, final or transition contradicts events")
    changes = [p["event"] for p in points if p["grade_changed"]]
    _need(canon(row["grade_changes"]) == canon(changes) and canon(row["reversals"]) == canon(changes[1:])
          and canon(row["first_grade_change"]) == canon(changes[0] if changes else None),
          "change markers contradict events")


def _traced(row: Row) -> None:
    _need(set(row) - OPTIONAL == TRACED_KEYS, "unexpected or missing fields")
    _need(row["reason"] == "complete" and row["limitation"] == review_trace.LIMITATION, "invalid traced status")
    _window(row)
    _need(row["required_events"] <= row["max_events"], "window exceeds its event limit")
    _provenance(row)
    points = row["events"]
    _need(isinstance(points, list) and len(points) == row["required_events"], "event count differs from window")
    previous = None
    for offset, point in enumerate(points):
        _point(point, row["from_event"] + offset, previous, offset == len(points) - 1)
        previous = point
    hashes = [p["entry_hash"] for p in points]
    _need(len(set(hashes)) == len(hashes) and hashes[-1] == row["original_event_head"], "invalid event hashes")
    _graded(points, row)
    _outcome(row, points)


def _unmeasured(row: Row) -> str:
    keys = set(row) - OPTIONAL
    _need(UNMEASURED_REQUIRED <= keys <= UNMEASURED_KEYS, "unexpected or missing fields")
    _need(row["events"] == [] and _match(TOKEN, row["reason"]) and row["reason"] != "complete", "invalid unmeasured status")
    _need(row.get("limitation", review_trace.LIMITATION) == review_trace.LIMITATION, "invalid limitation")
    window = keys & WINDOW_KEYS
    _need(not window or window == WINDOW_KEYS, "partial event window")
    if window:
        _window(row)
        _need((row["reason"] == "event_limit_exceeded") == (row["required_events"] > row["max_events"]),
              "event limit contradicts reason")
    if "failed_event" in row:
        _need(bool(window) and _int(row["failed_event"], row["from_event"], row["through_event"]), "invalid failed event")
    return row["reason"]


def _batch(row: Row, number: int, previous: Row | None, *, measured: str = "traced") -> Row | None:
    if "batch" not in row:
        _need(previous is None, "mixed single and batch receipts")
        return None
    meta = row.pop("batch")
    keys = ("id", "names_sha256", "options_sha256", "size")
    fields = set(keys) | {"index", "selection_sha256", "receipt_sha256"}
    _need(isinstance(meta, dict) and set(meta) == fields and "synthetic_demo" not in row, "invalid batch receipt")
    _need(all(_match(DIGEST, meta[key]) for key in keys[:-1]), "invalid batch identity")
    _need(_int(meta["size"], number, MAX_LINES) and _int(meta["index"], number, number), "invalid batch position")
    _need((number == 1) if previous is None else all(meta[k] == previous[k] for k in keys), "mixed receipt batches")
    selected = meta["selection_sha256"]
    _need(_match(DIGEST, selected) if row.get("status") == measured else selected is None, "invalid selection")
    receipt = meta["receipt_sha256"]
    body = {k: v for k, v in meta.items() if k != "receipt_sha256"}
    _need(receipt == sha256_text(canon([body, row])), "batch receipt digest differs")
    return meta


def _receipt(row: Row) -> str | None:
    _need(row.get("schema") == SOURCE_SCHEMA, "expected a review-trace receipt")
    _need(row.get("synthetic_demo", True) is True, "invalid synthetic marker")
    if row.get("status") == "traced":
        _traced(row)
        return None
    _need(row.get("status") == "unmeasured", "invalid status")
    return _unmeasured(row)


def _case(line: int, row: Row, builds: dict[str, int]) -> Row:
    points = row["events"]
    kinds = {p["event"]: p["kind"] for p in points}
    changes = list(row["grade_changes"])
    later = points[1:]
    moved = [p for p in later if p["changed_checks"] or p["failures_added"] or p["failures_cleared"]]
    build = canon([row["grader_source_sha256"], row["image"], row["runtime"]])
    events = [{**{k: v for k, v in p.items() if k != "graded_files_sha256"}, "grade": _grade(p["grade"])} for p in points]
    files = row["original_files_sha256"]
    return {"line": line, "task": row["task"], "mode": row["mode"], "orchestration_mode": row["orchestration_mode"],
            "boundary": row["boundary"], "from_event": row["from_event"], "through_event": row["through_event"],
            "before": _grade(row["before"]), "final": _grade(row["final"]), "transition": row["transition"],
            "original_reward": _grade(row["original_reward"]), "grade_changes": changes,
            "first_change_kind": kinds[changes[0]] if changes else None, "change_kinds": [kinds[e] for e in changes],
            "check_change_without_grade_change": not changes and any(p["changed_checks"] for p in later),
            "failure_change_without_grade_change": not changes and any(p["failures_added"] or p["failures_cleared"] for p in later),
            "events_evidence_change_without_grade_change": sum(not p["grade_changed"] for p in moved),
            "build": builds.setdefault(build, len(builds) + 1), "verifier": row["verifier_sha256"],
            "evidence": [files["events.jsonl"], files["repo.bundle"]], "event_head": row["original_event_head"],
            "config": row["config_sha256"], "copies": 1, "events": events}


def _tally(cases: Sequence[Row]) -> Row:
    transitions = Counter(c["transition"] for c in cases)
    first = Counter(c["first_change_kind"] for c in cases if c["first_change_kind"] is not None)
    kinds = Counter(k for c in cases for k in c["change_kinds"])
    changed = [c for c in cases if c["grade_changes"]]
    checks = sum(c["check_change_without_grade_change"] for c in cases)
    failures = sum(c["failure_change_without_grade_change"] for c in cases)
    either = sum(c["check_change_without_grade_change"] or c["failure_change_without_grade_change"] for c in cases)
    assert transitions.total() == len(cases) and first.total() == len(changed)
    assert kinds.total() == sum(len(c["grade_changes"]) for c in cases)
    return {"traced": len(cases), "grade_changed": len(changed),
            "multiple_changes_or_reversals": sum(len(c["grade_changes"]) > 1 for c in cases),
            "returned_to_start": sum(c["before"] == c["final"] for c in changed),
            "recorded_close_differs": sum(c["original_reward"] != c["final"] for c in cases),
            "no_grade_change": {"check_changes": checks, "failure_changes": failures, "either": either,
                                "events": sum(c["events_evidence_change_without_grade_change"] for c in cases)},
            "transitions": {k: transitions[k] for k in OUTCOMES},
            "first_change_kind": dict(sorted(first.items())), "change_kind": dict(sorted(kinds.items()))}


def _conflicts(members: list[Row]) -> list[str]:
    markers: dict[tuple[str, int], str] = {}
    conflicts: set[str] = set()

    def compare(field: str, event: int, value: Any) -> None:
        encoded = canon(value)
        if markers.setdefault((field, event), encoded) != encoded:
            conflicts.add(field)

    for case in members:
        compare("window", 0, [case["from_event"], case["through_event"], case["boundary"]])
        compare("workflow", 0, case["orchestration_mode"])
        compare("grades", 0, case["original_reward"])
        compare("build", 0, [case["build"], case["verifier"]])
        for point in case["events"]:
            event = point["event"]
            compare("grades", event, point["grade"])
            compare("checks", event, [point["checks"], point["failure_count"]])
            if event != case["from_event"]:
                compare("checks", -event, [point["failures_added"], point["failures_cleared"]])
                compare("refs", event, point["refs_changed"])
    assert conflicts <= set(SIGNATURE)
    return [name for name in SIGNATURE if name in conflicts]


def _consistent(members: list[Row]) -> None:
    first = members[0]
    identity = ("event_head", "config", "task", "mode", "through_event")
    seen: dict[int, list[Any]] = {}
    for case in members:
        _need(all(case[k] == first[k] for k in identity),
              f"line {case['line']}: contradicts line {first['line']} for the same original files")
        for point in case["events"]:
            entry = [point["entry_hash"], point["kind"], point["seat"]]
            _need(seen.setdefault(point["event"], entry) == entry,
                  f"line {case['line']}: event {point['event']} contradicts line {first['line']}")


def _duplicates(cases: list[Row]) -> tuple[Row, list[Row]]:
    groups: dict[str, list[Row]] = {}
    for case in cases:
        groups.setdefault(canon(case["evidence"]), []).append(case)
    repeated: list[Row] = []
    unique: list[Row] = []
    conflicting = 0
    for members in groups.values():
        _consistent(members)
        conflicts = _conflicts(members) if len(members) > 1 else []
        conflicting += bool(conflicts)
        if not conflicts:
            unique.append(members[0])
        for case in members:
            case["copies"] = len(members)
        if len(members) > 1:
            repeated.append({"lines": [c["line"] for c in members], "conflicts": conflicts})
    repeated.sort(key=lambda group: group["lines"])
    assert len(unique) + conflicting == len(groups)
    return {"identity": "events.jsonl+repo.bundle sha256", "repeated": repeated,
            "extra_copies": sum(len(g["lines"]) - 1 for g in repeated), "conflicting": conflicting,
            "unique_evidence": len(groups)}, unique


def _groups(cases: list[Row], builds: dict[str, int]) -> tuple[list[Row], list[Row]]:
    by_build: dict[int, list[Row]] = {}
    for case in cases:
        by_build.setdefault(case["build"], []).append(case)
    table = []
    for key, number in sorted(builds.items(), key=lambda item: item[1]):
        source, image, runtime = json.loads(key)
        table.append({"id": number, "grader_source_sha256": source, "image": image, "runtime": runtime,
                      "counts": _tally(by_build[number])})
    verifiers: dict[str, set[str]] = {}
    for case in cases:
        verifiers.setdefault(canon([case["task"], case["mode"], case["orchestration_mode"]]), set()).add(case["verifier"])
    mixed = []
    for key, found in sorted(verifiers.items()):
        task, mode, orchestration = json.loads(key)
        if len(found) > 1:
            mixed.append({"task": task, "mode": mode, "orchestration_mode": orchestration, "verifiers": len(found)})
    return table, mixed


def _workflows(cases: Sequence[Row]) -> list[Row]:
    workflows: dict[str, list[Row]] = {}
    for case in cases:
        key = canon([case["mode"], case["orchestration_mode"]])
        workflows.setdefault(key, []).append(case)
    groups = []
    for key, subset in sorted(workflows.items()):
        mode, name = json.loads(key)
        groups.append({"mode": mode, "orchestration_mode": name, "counts": _tally(subset)})
    assert sum(group["counts"]["traced"] for group in groups) == len(cases)
    return groups


def summarize(source: Path) -> tuple[Row, list[Row]]:
    rows = _read(source)
    cases: list[Row] = []
    reasons: Counter[str] = Counter()
    builds: dict[str, int] = {}
    synthetic = 0
    latest = None
    for line, row in rows:
        try:
            latest = _batch(row, line, latest)
            reason = _receipt(row)
        except (KeyError, TypeError):
            raise ValueError(f"line {line}: invalid receipt shape") from None
        except ValueError as exc:
            raise ValueError(f"line {line}: {exc}") from None
        if "synthetic_demo" in row:
            synthetic += 1
        elif reason is not None:
            reasons[reason] += 1
        else:
            cases.append(_case(line, row, builds))
    _need(latest is None or latest["size"] == len(rows), "incomplete trace batch, use --resume-from")
    duplicates, unique = _duplicates(cases)
    table, mixed = _groups(cases, builds)
    report: Row = {"schema": SCHEMA, "lines": len(rows), "traced": len(cases), "unmeasured": reasons.total(),
                   "synthetic_excluded": synthetic, "reasons": dict(sorted(reasons.items())),
                   "boundaries": dict(sorted(Counter(c["boundary"] for c in cases).items())),
                   "counts": _tally(cases), "unique_counts": _tally(unique), "duplicates": duplicates,
                   "builds": table, "workflows": _workflows(cases), "mixed_verifiers": mixed, "note": NOTE, "limitation": review_trace.LIMITATION}
    if latest is not None:
        report["batch"] = {k: latest[k] for k in ("id", "size", "names_sha256", "options_sha256")}
    assert len(cases) + reasons.total() + synthetic == len(rows)
    assert sum(b["counts"]["traced"] for b in table) == len(cases)
    return report, cases


def _counts(name: str, counts: Row) -> str:
    return name + " " + (" ".join(f"{k}={v}" for k, v in counts.items()) or "none")


def _tally_text(prefix: str, c: Row) -> list[str]:
    quiet = c["no_grade_change"]
    return [f"{prefix}traced={c['traced']} grade_changed={c['grade_changed']} "
            f"multiple_changes_or_reversals={c['multiple_changes_or_reversals']} returned_to_start={c['returned_to_start']} "
            f"recorded_close_differs={c['recorded_close_differs']}",
            f"{prefix}no_grade_change check_changes={quiet['check_changes']} failure_changes={quiet['failure_changes']} "
            f"either={quiet['either']} events_with_evidence_change_only={quiet['events']}",
            _counts(prefix + "transitions", c["transitions"]),
            _counts(prefix + "first_grade_change_by_kind", c["first_change_kind"]),
            _counts(prefix + "grade_changes_by_kind", c["change_kind"])]


def _text(report: Row) -> str:
    lines = [f"receipts={report['lines']} traced={report['traced']} unmeasured={report['unmeasured']} "
             f"synthetic_excluded={report['synthetic_excluded']}", *_tally_text("", report["counts"]),
             _counts("unmeasured_reasons", report["reasons"]), _counts("boundaries", report["boundaries"])]
    for workflow in report["workflows"][:MAX_TEXT_GROUPS]:
        counts = workflow["counts"]
        lines.append(f"workflow={workflow['orchestration_mode'] or 'unspecified'} mode={workflow['mode']} "
                     f"traced={counts['traced']} grade_changed={counts['grade_changed']} "
                     f"flat_grade_evidence_changed={counts['no_grade_change']['either']}")
    dup = report["duplicates"]
    if dup["repeated"]:
        shown = dup["repeated"][:MAX_TEXT_GROUPS]
        parts = [",".join(map(str, g["lines"])) + "(" + ("+".join(g["conflicts"]) or "same") + ")" for g in shown]
        more = len(dup["repeated"]) - len(shown)
        lines.append(f"duplicate_original_files extra_copies={dup['extra_copies']} conflicting={dup['conflicting']} "
                     f"lines={' '.join(parts)}" + (f" more_groups={more}" if more else ""))
        lines.extend(_tally_text("unique_", report["unique_counts"]))
    if len(report["builds"]) > 1:
        lines.append(f"builds={len(report['builds'])} counts pool different grader sources, images or runtimes. "
                     "Use --json for per-build counts")
    for group in report["mixed_verifiers"][:MAX_TEXT_GROUPS]:
        lines.append(f"mixed_verifiers {group['task']} {group['mode']} "
                     f"{group['orchestration_mode'] or 'unknown'} verifiers={group['verifiers']}")
    lines.extend((report["note"], report["limitation"]))
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m repo_suites trace-report",
                                     description="Summarize review-trace --json receipts offline, without Docker.")
    parser.add_argument("source", type=Path, metavar="SOURCE", help="file with one review-trace JSON receipt per line")
    parser.add_argument("--json", action="store_true", help="print the summary as JSON")
    parser.add_argument("--html", type=Path, help="new standalone HTML file with filterable event timelines")
    args = parser.parse_args(argv)
    try:
        report, cases = summarize(args.source)
        if args.html is not None:
            _regrade_html.write_new(args.html, _trace_html.render(report, cases))
    except FileExistsError:
        print("trace-report: output exists. Select a new file.", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f"trace-report: {exc}", file=sys.stderr)
        return 2
    except OSError:
        print("trace-report: cannot read the input or write the report", file=sys.stderr)
        return 2
    print(canon(report) if args.json else _text(report))
    return 0


def run_dst(root: Path) -> None:
    from . import _sim_trace_report

    _sim_trace_report.run_dst(root)


if __name__ == "__main__":
    raise SystemExit(main())
