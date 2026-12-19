from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tidegauge import render

HELP = "compare Handoff Debt takeover views at the same checkpoint and attempt"
DESCRIPTION = (
    "Read the public Handoff Debt runs table exported as JSON Lines. "
    "Compare each handoff view with repository only for the same initial run, checkpoint, successor and attempt. "
    "The main table requires a completed official report for all four views. JSON also shows available pairs."
)
LIMIT = "These are matched outcomes on shared tasks. The predecessor's eventual result is a retrospective grouping."
MAX_BYTES, MAX_LINE, MAX_ROWS = 192 << 20, 64 << 10, 50_000
VIEWS = ("repo_only", "raw_trace", "summary_notes", "structured_notes")
MODELS = ("devstral", "gemma", "qwen")
KINDS = ("first_meaningful_modification", "post_first_validation_result", "post_failed_repair_edit")
MEASURED = ("pass", "fail")
Row = dict[str, Any]
Key = tuple[str, str, str, str]
Groups = dict[Key, dict[str, str]]


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("runs", type=Path, help="local runs.jsonl with original runs and takeover records")
    parser.add_argument("--checkpoints", type=Path, help="local checkpoints.jsonl for starting pass and fail counts")
    parser.add_argument("--continuity", action="store_true",
                        help="compare net passing test counts after failed handoffs with a matching-diff reference (requires --checkpoints)")
    parser.add_argument("--json", action="store_true", help="include per-view gaps, all transitions and available pairs")


class Invalid(ValueError):
    pass


def _need(ok: object, message: str) -> None:
    if not ok:
        raise Invalid(message)


def _fields(pairs: list[tuple[str, Any]]) -> Row:
    row = dict(pairs)
    _need(len(row) == len(pairs), "duplicate field")
    return row


def _nonfinite(_: str) -> None:
    raise Invalid("nonfinite number")


def _object(raw: str) -> Row:
    _need(isinstance(raw, str), "expected JSON text")
    obj = json.loads(raw, object_pairs_hook=_fields, parse_constant=_nonfinite)
    _need(isinstance(obj, dict), "expected a JSON object")
    return obj


def _read(path: Path, label: str, accept: Callable[[Row], None]) -> str:
    digest, size, index = hashlib.sha256(), 0, 0
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as source:
            info = os.fstat(fd)
            _need(stat.S_ISREG(info.st_mode) and 0 < info.st_size <= MAX_BYTES, "expected a regular file up to 192 MiB")
            for index in range(1, MAX_ROWS + 2):
                line = source.readline(MAX_LINE + 1)
                if not line:
                    break
                size += len(line)
                _need(index <= MAX_ROWS and len(line) <= MAX_LINE and size <= MAX_BYTES, "input limit exceeded")
                digest.update(line)
                accept(_object(line.decode("utf-8")))
            _need(size == info.st_size, "file size changed")
    except Invalid as error:
        raise ValueError(f"{label} line {index}: {error}") from None
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):
        raise ValueError(f"invalid or unreadable {label} at line {index}") from None
    return digest.hexdigest()


def _identity(row: Row) -> str:
    task, model = row["instance_id"], row["predecessor"]
    _need(re.fullmatch(r"[a-zA-Z0-9_.-]{1,96}__[a-zA-Z0-9_.-]{1,96}-[0-9]{1,12}", task), "invalid task")
    initial = f"{task}/{model}/initial"
    _need(model in MODELS and row["initial_run_id"] == initial, "invalid predecessor")
    return initial


def _checkpoint(row: Row) -> str:
    kind, checkpoint = row["checkpoint_kind"], row["checkpoint_id"]
    _need(kind in KINDS and re.fullmatch(kind + r"_step_[0-9]{1,7}", checkpoint), "invalid checkpoint")
    return checkpoint


def _outcome(row: Row, summary: Row) -> str:
    passed, raw = row["validation_passed"], row["validation_json"]
    error = summary["run_error"]
    _need(row["has_validation"] is (raw is not None) and row["has_run_error"] is (error is not None)
          and summary["validation_passed"] is passed, "inconsistent run flags")
    if raw is None:
        _need(passed is None, "grade without validation")
        if error is None:
            return "missing_validation"
        return "timeout" if re.search("timed out|timeout", error["message"], re.I) else "run_error"
    result = _object(raw)
    _need(error is None and type(passed) is bool and result["passed"] is passed
          and result["backend"] == "swebench_official", "invalid validation")
    detail = result.get("report")
    if detail is None:
        return "no_report"
    task = row["instance_id"]
    for name in ("submitted", "completed", "resolved", "unresolved", "empty_patch", "error"):
        count = detail[name + "_instances"]
        _need(type(count) is int and count in (0, 1) and detail[name + "_ids"] == [task] * count, "wrong report identity")
    completed = detail["completed_instances"]
    _need(detail["submitted_instances"] == 1 and completed + detail["empty_patch_instances"] + detail["error_instances"] == 1
          and detail["resolved_instances"] == int(passed)
          and detail["resolved_instances"] + detail["unresolved_instances"] == completed, "inconsistent report")
    if not completed:
        return "empty_patch" if detail["empty_patch_instances"] else "verifier_error"
    return "pass" if passed else "fail"


DIRECTIONS = ("more", "same", "fewer")
CONTINUITY_NOTE = (
    "Targets are failed r01 takeovers at failed checkpoints with all four views measured. "
    "A reference is a completed r01 run by another successor at the same checkpoint, "
    "in any view, whose final diff matched the checkpoint. "
    "All references must agree and cover the same test totals. They are proxies for the checkpoint. "
    "Net counts cannot identify individual tests."
)


@dataclass(frozen=True, slots=True)
class Counts:
    same_diff: bool
    passed: bool
    ftp_success: int
    ftp_total: int
    ptp_success: int
    ptp_total: int


Evidence = dict[Key, dict[str, Counts]]


def _counter(summary: Row, name: str) -> int:
    value = summary.get(name)
    if type(value) is not int or value < 0:
        raise Invalid("missing or invalid continuity counter")
    return value


def _evidence(summary: Row, view: str, outcome: str) -> Counts:
    same = summary.get("final_diff_matches_checkpoint")
    passed = outcome == "pass"
    if type(same) is not bool:
        raise Invalid("missing or invalid final diff comparison")
    _need(summary.get("official_resolved") is passed
          and summary.get("role") == "takeover" and summary.get("handoff_view") == view, "invalid continuity summary")
    ftp_success, ftp_total = _counter(summary, "fail_to_pass_success"), _counter(summary, "fail_to_pass_total")
    ptp_success, ptp_total = _counter(summary, "pass_to_pass_success"), _counter(summary, "pass_to_pass_total")
    _need(ftp_success <= ftp_total and ptp_success <= ptp_total, "invalid continuity totals")
    _need(not passed or (ftp_success == ftp_total and ptp_success == ptp_total), "inconsistent passing counts")
    return Counts(same, passed, ftp_success, ftp_total, ptp_success, ptp_total)


def _reference_issue(target: Counts, others: list[Counts]) -> str | None:
    assert len(others) <= (len(MODELS) - 1) * len(VIEWS)
    if not others:
        return "no_reference"
    if any(r.passed for r in others):
        return "reference_disagrees_with_start"
    if any(not r.ftp_total or not r.ptp_total for r in others):
        return "unusable_reference"
    if any((r.ftp_total, r.ptp_total) != (target.ftp_total, target.ptp_total) for r in others):
        return "different_test_totals"
    if len(set(others)) != 1:
        return "conflicting_reference_counts"
    return None


def _direction(a: int, b: int) -> str:
    return "same" if a == b else "more" if a > b else "fewer"


@dataclass
class Comparisons:
    matrix: Counter[tuple[str, str]] = field(default_factory=Counter)
    unmeasured: Counter[str] = field(default_factory=Counter)
    multiple_references: int = 0

    def add(self, target: Counts, others: list[Counts]) -> None:
        issue = _reference_issue(target, others)
        if issue:
            self.unmeasured[issue] += 1
            return
        ref = others[0]
        cell = _direction(target.ftp_success, ref.ftp_success), _direction(target.ptp_success, ref.ptp_success)
        self.matrix[cell] += 1
        self.multiple_references += int(len(others) > 1)

    def report(self) -> Row:
        n = self.matrix.total()
        return {"eligible": n + self.unmeasured.total(), "compared": n,
                "unmeasured": dict(sorted(self.unmeasured.items())), "multiple_references": self.multiple_references,
                "counts_differ": n - self.matrix["same", "same"],
                "matrix": {i: {j: self.matrix[i, j] for j in DIRECTIONS} for i in DIRECTIONS}}


def _continuity(groups: Groups, starts: dict[tuple[str, str], str], evidence: Evidence) -> Row:
    excluded: Counter[str] = Counter()
    changed, matching = Comparisons(), Comparisons()
    for key, group in groups.items():
        initial, checkpoint, model, attempt = key
        if attempt != "r01":
            excluded["repeat"] += len(group)
            continue
        _need(key[:2] in starts, "missing starting checkpoint for r01")
        if starts[key[:2]] == "pass":
            excluded["passing_start"] += len(group)
            continue
        measured = evidence.get(key, {})
        others = [ref for peer in MODELS if peer != model
                  for ref in evidence.get((initial, checkpoint, peer, attempt), {}).values() if ref.same_diff]
        for view, outcome in group.items():
            if outcome not in MEASURED:
                excluded[outcome] += 1
            elif len(measured) != len(VIEWS):
                excluded["other_view_missing"] += 1
            elif outcome == "pass":
                excluded["solved"] += 1
            else:
                target = measured[view]
                if not target.ftp_total or not target.ptp_total:
                    excluded["no_test_family"] += 1
                    continue
                (matching if target.same_diff else changed).add(target, others)
    result: Row = {"schema": "tidegauge.handoff-debt.continuity.v1", "note": CONTINUITY_NOTE,
              "rows": "fail_to_pass_success", "columns": "pass_to_pass_success",
              "excluded": dict(sorted(excluded.items())), "changed_diff": changed.report(), "matching_diff": matching.report()}
    assert excluded.total() + sum(result[k]["eligible"] for k in ("changed_diff", "matching_diff")) == sum(map(len, groups.values()))
    return result


def _continuity_text(data: Row) -> list[str]:
    lines = ["", "Test counts after a handoff", data["note"],
             "Rows compare pass counts in FAIL_TO_PASS. Columns compare pass counts in PASS_TO_PASS (PTP)."]
    for key, label in (("changed_diff", "Changed diff"), ("matching_diff", "Matching diff control")):
        block = data[key]
        lines.append(f"{label} — compared {block['compared']} of {block['eligible']}, counts differ in {block['counts_differ']}.")
        if block["unmeasured"]:
            lines.append("Unmeasured  " + "  ".join(f"{k.replace('_', ' ')} {n}" for k, n in block["unmeasured"].items()))
        cells = [[i, *(block["matrix"][i][j] for j in DIRECTIONS)] for i in DIRECTIONS]
        lines.append(render.table(["FAIL_TO_PASS", *("PTP " + j for j in DIRECTIONS)], cells, right=(1, 2, 3)))
    return lines


def _add(row: Row, groups: Groups, originals: dict[str, str], evidence: Evidence | None) -> None:
    initial, role = _identity(row), row["role"]
    if role == "predecessor":
        _need(row["run_id"] == initial and row["attempt"] == "initial" and
              all(row[k] is None for k in ("successor", "checkpoint_id", "checkpoint_kind", "handoff_view")), "bad initial run")
        _need(initial not in originals, "duplicate predecessor")
        originals[initial] = _outcome(row, _object(row["summary_json"]))
        return
    view, model, attempt = row["handoff_view"], row["successor"], row["attempt"]
    _need(role == "takeover" and view in VIEWS and model in MODELS, "invalid takeover")
    _need(re.fullmatch(r"r[0-9]{2}", attempt) and attempt != "r00", "invalid attempt")
    checkpoint = _checkpoint(row)
    prefix = f"{row['instance_id']}/{row['predecessor']}_to_{model}"
    _need(row["run_id"] == f"{prefix}/{checkpoint}/{view}/{attempt}", "inconsistent takeover identity")
    key = initial, checkpoint, model, attempt
    group = groups.setdefault(key, {})
    _need(view not in group, "duplicate takeover view")
    summary = _object(row["summary_json"])
    group[view] = _outcome(row, summary)
    if evidence is not None and attempt == "r01" and group[view] in MEASURED:
        evidence.setdefault(key, {})[view] = _evidence(summary, view, group[view])


def _counts(outcomes: list[str]) -> Row:
    counts = Counter(outcomes)
    passed, failed = (counts.pop(k, 0) for k in MEASURED)
    return {"attempted": len(outcomes), "completed": passed + failed, "passed": passed, "failed": failed,
            "unknown": counts.total(), "reasons": dict(sorted(counts.items()))}


def _pairs(groups: list[dict[str, str]], view: str) -> Row:
    counts = Counter((g.get("repo_only"), g.get(view)) for g in groups)
    transitions = {f"{a}_to_{b}": counts[a, b] for a in MEASURED for b in MEASURED}
    return {"paired": sum(transitions.values()), **transitions}


def _complete(groups: Groups) -> Row:
    full = [g for g in groups.values() if all(g.get(v) in MEASURED for v in VIEWS)]
    available = list(groups.values())
    return {"groups": len(groups), "complete": len(full), "repo_passes": sum(g["repo_only"] == "pass" for g in full),
            "vs_repo": {v: _pairs(full, v) for v in VIEWS[1:]},
            "available_pairs": {v: _pairs(available, v) for v in VIEWS[1:]}}


def _attempt(groups: Groups, originals: dict[str, str], checkpoints: dict[tuple[str, str], str]) -> Row:
    strata: dict[str, Groups] = defaultdict(dict)
    for k, g in groups.items():
        original = originals.get(k[0])
        start = checkpoints.get(k[:2])
        strata["predecessor_" + (original if original in MEASURED else "unknown")][k] = g
        if checkpoints:
            strata["checkpoint_" + (start or "unknown")][k] = g
            if original == start == "fail":
                strata["both_failed"][k] = g
    views = {}
    for v in VIEWS:
        states = [g[v] for g in groups.values() if v in g]
        views[v] = {**_counts(states), "missing_view": len(groups) - len(states)}
    return {**_complete(groups), "views": views,
            "strata": {k: _complete(strata[k]) for k in sorted(strata)}}


def build(runs: Path, checkpoints: Path | None = None, *, continuity: bool = False) -> Row:
    _need(not continuity or checkpoints is not None, "--continuity requires --checkpoints")
    evidence: Evidence | None = {} if continuity else None
    groups: Groups = {}
    originals: dict[str, str] = {}
    starts: dict[tuple[str, str], str] = {}

    def checkpoint(row: Row) -> None:
        key = _identity(row), _checkpoint(row)
        passed, step = row["validation_passed"], row["step"]
        _need(type(passed) is bool and type(step) is int and key[1].endswith(f"_step_{step}"), "bad starting state")
        _need(key not in starts, "duplicate checkpoint")
        starts[key] = "pass" if passed else "fail"

    digest = _read(runs, "runs", lambda row: _add(row, groups, originals, evidence))
    _need(groups, "no takeover groups")
    check_digest = _read(checkpoints, "checkpoints", checkpoint) if checkpoints else None
    by_attempt: dict[str, Groups] = defaultdict(dict)
    for k, g in groups.items():
        by_attempt[k[3]][k] = g
    missing = sum(len(VIEWS) - len(g) for g in groups.values())
    report: Row = {"schema": "tidegauge.handoff-debt.v1", "missing_views": missing, "runs_sha256": digest, "checkpoints_sha256": check_digest,
            "predecessors": _counts(list(originals.values())), "takeovers": _counts([s for g in groups.values() for s in g.values()]),
            "attempts": {a: _attempt(by_attempt[a], originals, starts) for a in sorted(by_attempt)}, "note": LIMIT}
    if evidence is not None:
        report["continuity"] = _continuity(groups, starts, evidence)
    return report


def _balance(pair: Row) -> str:
    return _direction(pair["fail_to_pass"], pair["pass_to_fail"])


def _selection(attempt: str, label: str, data: Row) -> list[list[str]]:
    rows = []
    for view, shared in data["vs_repo"].items():
        paired = data["available_pairs"][view]
        assert data["complete"] == shared["paired"] <= paired["paired"] <= data["groups"]
        if shared["paired"] and _balance(shared) != _balance(paired):
            counts = [f"{c['fail_to_pass']}/{c['pass_to_fail']} of {c['paired']}" for c in (shared, paired)]
            rows.append([attempt, label, view.replace("_", " "), *counts])
    return rows


def text(report: Row) -> str:
    total = report["takeovers"]
    lines = [f"{total['attempted']} takeovers, {total['completed']} completed, {total['unknown']} unknown."]
    if report["missing_views"]:
        lines.append(f"{report['missing_views']} missing view records. Use --json for available pairs.")
    if total["reasons"]:
        lines.append("  ".join(f"{k.replace('_', ' ')} {v}" for k, v in total["reasons"].items()))
    rows, changes = [], []
    for attempt, block in report["attempts"].items():
        for name, data in [("all", block), *block["strata"].items()]:
            changes.extend(_selection(attempt, name.replace("_", " "), data))
            cells = data["vs_repo"].values()
            moves = [f"{c['fail_to_pass']}/{c['pass_to_fail']}" for c in cells]
            rows.append([attempt, name.replace("_", " "), data["groups"], data["complete"], data["repo_passes"], *moves])
    lines += ["", "The main table requires a completed official report for each of the four views.",
              "View columns show repo fail → view pass / repo pass → view fail. Groups can overlap.",
              render.table(["Try", "Group", "Seen", "Complete", "Repo pass", "Trace", "Summary", "Structured"], rows,
                           right=(2, 3, 4, 5, 6, 7)), LIMIT]
    if changes:
        lines += ["", "Including all measured pairs changes which view leads or whether the views tie.",
                  "Both columns show gains/losses and the number of measured groups.",
                  "The last column requires only the repository and the named view. Other reports can be missing.",
                  render.table(["Try", "Group", "View", "All four", "Available pairs"], changes, right=(3, 4))]
    if "continuity" in report:
        lines.extend(_continuity_text(report["continuity"]))
    return "\n".join(lines)


def run(args: argparse.Namespace) -> int:
    report = build(args.runs, args.checkpoints, continuity=args.continuity)
    print(render.to_json(report) if args.json else text(report))
    return 0
