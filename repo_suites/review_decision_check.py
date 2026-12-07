from __future__ import annotations

import argparse
import itertools
import json
import random
import re
import tempfile
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

from . import runner
from .rt_common import canon, sha256_text

SCHEMA = 1
REVIEW_LOOP = "review-loop"
SUMMARY = "summary.json"
HEARTBEAT = "heartbeat.json"
FINDINGS = "review_findings.json"
REVIEWER_LOG = "reviewer.stdout.log"
FIX_SEAT = "pass2"
FIX_LOG = "pass2.stdout.log"
RUN_MARKERS = (SUMMARY, HEARTBEAT, FINDINGS)
DECISION_KEYS = ("approve", "issues")
APPROVED = "explicit-approval"
FIXED = "fix-pass-ran"
FLAGGED = "flagged"
UNSAVED = "unsaved"
STATUSES = (APPROVED, FIXED, FLAGGED, UNSAVED)
COUNT_KEYS = {APPROVED: "explicit_approvals", FIXED: "fix_pass_ran", FLAGGED: "flagged", UNSAVED: "unsaved"}
MAX_RUNS = 4096
MAX_JSON_BYTES = 4 << 20
MAX_LOG_BYTES = 32 << 20
DST_CASES = 40
DST_SEEDS = (0, 7, 20261207)
_FENCED = re.compile(r"```(?:json)?\s*(\{.*\})\s*```", re.DOTALL)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.review_decision_check",
        description="Flag saved review-loop runs that skipped the fix pass although the final reviewer "
        'response does not hold an explicit boolean "approve": true and an empty "issues" list.',
        epilog="Exit: 0 advisory or pass, 1 flagged run with --strict, 2 usage, input or output error.",
    )
    parser.add_argument("path", type=Path, help="a run directory, or a directory of run directories")
    parser.add_argument("--label", action="append", default=[], help="check only this run directory name (repeatable)")
    parser.add_argument("--include-unsaved", action="store_true", help="also check review loops without a valid summary.json")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 if any review loop is flagged")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _read_object(path: Path) -> tuple[dict[str, Any] | None, str]:
    if not path.is_file():
        return None, "missing"
    try:
        if path.stat().st_size > MAX_JSON_BYTES:
            return None, "invalid"
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None, "invalid"
    return (value, "ok") if isinstance(value, dict) else (None, "invalid")


def _is_run(directory: Path) -> bool:
    return any((directory / name).is_file() for name in RUN_MARKERS)


def _discover(target: Path) -> list[Path]:
    if not target.is_dir():
        raise ValueError(f"not a directory: {target}")
    if _is_run(target):
        return [target]
    entries = list(itertools.islice(target.iterdir(), MAX_RUNS + 1))
    if len(entries) > MAX_RUNS:
        raise ValueError(f"more than {MAX_RUNS} entries under {target}")
    runs = [child for child in sorted(entries) if child.is_dir() and not child.is_symlink() and _is_run(child)]
    if not runs:
        raise ValueError(f"no saved runs under {target}")
    return runs


def _final_response(run_dir: Path) -> tuple[str, str]:
    path = run_dir / REVIEWER_LOG
    if not path.is_file():
        return "", "reviewer-log-missing"
    try:
        if path.stat().st_size > MAX_LOG_BYTES:
            return "", "reviewer-log-too-large"
        text = runner._extract_assistant_text(path)
    except OSError:
        return "", "reviewer-log-unreadable"
    return (text, "") if text.strip() else ("", "reviewer-response-empty")


def _candidate(text: str) -> str:
    cleaned = text.strip()
    fenced = _FENCED.search(cleaned)
    if fenced:
        return fenced.group(1)
    start, end = cleaned.find("{"), cleaned.rfind("}")
    return cleaned[start : end + 1] if start != -1 and end > start else cleaned


def _json_kind(obj: Mapping[str, Any], key: str) -> str:
    if key not in obj:
        return "missing"
    value = obj[key]
    if value is True or value is False:
        return "true" if value else "false"
    if value is None:
        return "null"
    if isinstance(value, str):
        return "string"
    if isinstance(value, (int, float)):
        return "number"
    return "array" if isinstance(value, list) else "object"


def _decision(text: str) -> tuple[list[str], str | None, int | None]:
    duplicates: list[str] = []

    def collect(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        keys = [key for key, _ in pairs]
        duplicates[:] = [key for key in DECISION_KEYS if keys.count(key) > 1]
        return dict(pairs)

    try:
        obj = json.loads(_candidate(text), object_pairs_hook=collect)
    except (ValueError, RecursionError):
        obj = None
    if not isinstance(obj, dict):
        return ["response-not-json-object"], None, None
    approve = _json_kind(obj, "approve")
    issues = obj.get("issues")
    reasons = [f"duplicate-{key}-key" for key in duplicates]
    if approve != "true":
        reasons.append(f"approve-{approve}" if approve in ("missing", "false") else "approve-not-boolean")
    if "issues" not in obj:
        reasons.append("issues-missing")
    elif not isinstance(issues, list):
        reasons.append("issues-not-list")
    elif issues:
        reasons.append("issues-nonempty")
    return sorted(reasons), approve, len(issues) if isinstance(issues, list) else None


def _inspect_run(run_dir: Path, include_unsaved: bool) -> dict[str, Any] | None:
    summary, summary_state = _read_object(run_dir / SUMMARY)
    source = summary if summary is not None else _read_object(run_dir / HEARTBEAT)[0]
    mode = source.get("orchestration_mode") if source is not None else None
    if mode != REVIEW_LOOP and not (mode is None and (run_dir / FINDINGS).is_file()):
        return None
    seats = summary.get("seats") if summary is not None else None
    fix_pass = (run_dir / FIX_LOG).is_file() or (isinstance(seats, dict) and FIX_SEAT in seats)
    row: dict[str, Any] = {
        "run": run_dir.name, "status": FIXED, "reasons": [], "summary": summary_state,
        "run_error": summary is not None and summary.get("error") is not None, "fix_pass": fix_pass,
        "approve": None, "issue_count": None, "response_sha256": None,
    }
    if summary is None and not include_unsaved:
        row["status"] = UNSAVED
    elif not fix_pass:
        text, fault = _final_response(run_dir)
        reasons, approve, issue_count = ([fault], None, None) if fault else _decision(text)
        row.update(status=FLAGGED if reasons else APPROVED, reasons=reasons, approve=approve,
                   issue_count=issue_count, response_sha256=None if fault else sha256_text(text))
    assert row["status"] in STATUSES and (row["status"] == FLAGGED) == bool(row["reasons"])
    return row


def build_report(target: Path, labels: Sequence[str] = (), include_unsaved: bool = False) -> dict[str, Any]:
    assert isinstance(target, Path)
    run_dirs = _discover(target.resolve())
    unknown = sorted(set(labels) - {run_dir.name for run_dir in run_dirs})
    if unknown:
        raise ValueError(f"unknown run label: {', '.join(unknown)}")
    selected = [run_dir for run_dir in run_dirs if not labels or run_dir.name in labels]
    assert 0 < len(selected) <= MAX_RUNS
    rows = [row for run_dir in selected if (row := _inspect_run(run_dir, include_unsaved)) is not None]
    statuses = Counter(row["status"] for row in rows)
    reasons = Counter(reason for row in rows for reason in row["reasons"])
    assert sum(statuses.values()) == len(rows) <= len(selected)
    return {
        "schema": SCHEMA, "ok": statuses[FLAGGED] == 0, "runs_seen": len(selected), "review_loops": len(rows),
        **{COUNT_KEYS[status]: statuses[status] for status in STATUSES},
        "reason_counts": dict(sorted(reasons.items())), "runs": rows,
    }


def format_text(report: Mapping[str, Any]) -> str:
    keys = ("schema", "ok", "runs_seen", "review_loops", *COUNT_KEYS.values())
    marks = {FLAGGED: "FLAG", UNSAVED: "SKIP"}
    lines = [" ".join(f"{key}={report[key]}" for key in keys)]
    for row in report["runs"]:
        lines.append(
            f"{marks.get(row['status'], 'PASS')} run={row['run']} status={row['status']} "
            f"fix_pass={row['fix_pass']} approve={row['approve']} issue_count={row['issue_count']} "
            f"summary={row['summary']} run_error={row['run_error']} reasons={','.join(row['reasons']) or 'none'}"
        )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.path, args.label, args.include_unsaved)
        text = canon(report) if args.json else format_text(report)
        if args.out is None:
            print(text)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


_DST_MISSING = "<missing>"
_DST_ISSUE = {"file": "a.py", "severity": "high", "problem": "wrong exception type", "fix": "raise ValueError"}
_DST_OK = canon({"approve": True, "issues": []})
_DST_REJECT = canon({"approve": False, "issues": [_DST_ISSUE]})
_DST_APPROVE: tuple[Any, ...] = (True, True, False, "true", 1, None, _DST_MISSING)
_DST_ISSUES: tuple[Any, ...] = ([], [], [_DST_ISSUE], "none", _DST_MISSING)
_DST_WRAPS = ("@", "```json\n@\n```", "Verdict follows.\n@\nEnd of review.")


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_log(*messages: str) -> str:
    rows = [
        {"type": "message_end", "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}
        for text in messages
    ]
    return "\n".join(canon(row) for row in rows) + "\n"


def _dst_run(
    root: Path, name: str, response: str | None, *, mode: str = REVIEW_LOOP, pass2: bool = False,
    summary: bool = True, error: str | None = None, plain: bool = False,
) -> Path:
    run_dir = root / name
    run_dir.mkdir(parents=True)
    seats = dict.fromkeys(("writer", "reviewer", FIX_SEAT) if pass2 else ("writer", "reviewer"), {"exit_code": 0})
    (run_dir / HEARTBEAT).write_text(canon({"orchestration_mode": mode}), encoding="utf-8")
    if summary:
        saved = {"label": name, "orchestration_mode": mode, "seats": seats, "error": error}
        (run_dir / SUMMARY).write_text(canon(saved), encoding="utf-8")
    if response is not None:
        log = response if plain else _dst_log(_DST_OK, response)
        (run_dir / REVIEWER_LOG).write_text(log, encoding="utf-8")
        if mode == REVIEW_LOOP:
            (run_dir / FINDINGS).write_text(canon(runner._parse_review_json(response)), encoding="utf-8")
    if pass2:
        (run_dir / FIX_LOG).write_text("", encoding="utf-8")
    return run_dir


def _dst_expected(approve: Any, issues: Any) -> list[str]:
    reasons = []
    if approve is not True:
        reasons.append("approve-missing" if approve is _DST_MISSING else "approve-false" if approve is False else "approve-not-boolean")
    if not isinstance(issues, list):
        reasons.append("issues-missing" if issues is _DST_MISSING else "issues-not-list")
    elif issues:
        reasons.append("issues-nonempty")
    return sorted(reasons)


def _dst_property(root: Path, seed: int) -> dict[str, Any]:
    rng = random.Random(seed)
    expected: dict[str, tuple[str, list[str]]] = {}
    coerced = 0
    for index in range(DST_CASES):
        approve, issues = rng.choice(_DST_APPROVE), rng.choice(_DST_ISSUES)
        payload = {key: value for key, value in zip(DECISION_KEYS, (approve, issues), strict=True) if value is not _DST_MISSING}
        response = rng.choice(_DST_WRAPS).replace("@", canon(payload))
        reasons = _dst_expected(approve, issues)
        lenient = runner._parse_review_json(response)
        skipped = bool(lenient["approve"] and not lenient["issues"])
        assert skipped or reasons, response
        fix_pass = not skipped and rng.random() < 0.7
        name = f"case-{index:02d}"
        _dst_run(root, name, response, pass2=fix_pass, plain=rng.random() < 0.5,
                 error=None if skipped or fix_pass else "pass2: RuntimeError: orchestrator stopped")
        expected[name] = (FIXED, []) if fix_pass else (FLAGGED, reasons) if reasons else (APPROVED, [])
        coerced += skipped and bool(reasons)
    report = build_report(root)
    assert {row["run"]: (row["status"], row["reasons"]) for row in report["runs"]} == expected
    assert report["runs_seen"] == report["review_loops"] == DST_CASES and report["unsaved"] == 0
    assert report["flagged"] == sum(status == FLAGGED for status, _ in expected.values())
    assert report["ok"] == (report["flagged"] == 0) and sum(report["reason_counts"].values()) >= report["flagged"]
    assert coerced > 0 and report["explicit_approvals"] > 0 and report["fix_pass_ran"] > 0
    return report


def _dst_fixed(root: Path) -> None:
    _dst_run(root, "approved", _DST_OK)
    _dst_run(root, "fixed", _DST_REJECT, pass2=True)
    _dst_run(root, "final-reject", _DST_REJECT, error="pass2: RuntimeError: orchestrator stopped")
    _dst_run(root, "duplicate", '{"approve": false, "approve": true, "issues": []}')
    _dst_run(root, "nested-duplicate", '{"approve": true, "issues": [], "meta": {"approve": 0, "approve": 1}}')
    _dst_run(root, "crashed", None, error="writer: TimeoutError: writer exceeded 5s")
    _dst_run(root, "blank", " \n", plain=True)
    _dst_run(root, "team-reviewer-seat", _DST_REJECT, mode="team")
    _dst_run(root, "sequential", None, mode="sequential", pass2=True)
    _dst_run(root, "unsaved", _DST_REJECT, summary=False)
    (_dst_run(root, "legacy", _DST_OK, summary=False) / HEARTBEAT).unlink()
    (_dst_run(root, "torn-summary", '{"approve": 1, "issues": []}') / SUMMARY).write_text("{", encoding="utf-8")
    (root / "stray.txt").write_text("not a run", encoding="utf-8")
    (root / "empty-dir").mkdir()
    report = build_report(root)
    rows = {row["run"]: row for row in report["runs"]}
    assert {name: (row["status"], row["reasons"]) for name, row in rows.items()} == {
        "approved": (APPROVED, []), "fixed": (FIXED, []), "nested-duplicate": (APPROVED, []),
        "final-reject": (FLAGGED, ["approve-false", "issues-nonempty"]),
        "duplicate": (FLAGGED, ["duplicate-approve-key"]), "crashed": (FLAGGED, ["reviewer-log-missing"]),
        "blank": (FLAGGED, ["reviewer-response-empty"]),
        "unsaved": (UNSAVED, []), "legacy": (UNSAVED, []), "torn-summary": (UNSAVED, []),
    }
    assert (report["runs_seen"], report["review_loops"], report["flagged"], report["unsaved"]) == (12, 10, 4, 3)
    assert not report["ok"] and report["explicit_approvals"] == 2 and report["fix_pass_ran"] == 1
    assert rows["crashed"]["run_error"] and rows["final-reject"]["run_error"] and not rows["approved"]["run_error"]
    assert rows["duplicate"]["approve"] == "true" and rows["final-reject"]["issue_count"] == 1
    assert rows["approved"]["response_sha256"] == sha256_text(_DST_OK) and rows["fixed"]["response_sha256"] is None
    assert [rows[name]["summary"] for name in ("unsaved", "legacy", "torn-summary")] == ["missing", "missing", "invalid"]
    widened = build_report(root, include_unsaved=True)
    late = {row["run"]: (row["status"], row["reasons"]) for row in widened["runs"] if row["summary"] != "ok"}
    assert late == {
        "unsaved": (FLAGGED, ["approve-false", "issues-nonempty"]), "legacy": (APPROVED, []),
        "torn-summary": (FLAGGED, ["approve-not-boolean"]),
    }
    assert widened["unsaved"] == 0 and widened["flagged"] == 6 and widened["review_loops"] == 10
    single = build_report(root / "approved")
    assert single["ok"] and single["runs_seen"] == 1 and single["runs"] == [rows["approved"]]


def _dst_faults(root: Path) -> None:
    def outcome() -> tuple[str, list[str]]:
        row, = build_report(root)["runs"]
        return row["status"], row["reasons"]

    log = _dst_run(root, "faulted", _DST_OK) / REVIEWER_LOG
    intact = log.read_text(encoding="utf-8")
    assert outcome() == (APPROVED, [])
    torn = _dst_log(_DST_OK)
    log.write_text(torn[: torn.index("}") + 1], encoding="utf-8")
    assert outcome() == (FLAGGED, ["response-not-json-object"])
    log.write_text(intact, encoding="utf-8")
    with patch(f"{__name__}.MAX_LOG_BYTES", 8):
        assert outcome() == (FLAGGED, ["reviewer-log-too-large"])
    with patch.object(runner, "_extract_assistant_text", side_effect=OSError("injected read fault")):
        assert outcome() == (FLAGGED, ["reviewer-log-unreadable"])
    log.unlink()
    log.mkdir()
    assert outcome() == (FLAGGED, ["reviewer-log-missing"])
    log.rmdir()
    log.write_text(intact, encoding="utf-8")
    assert outcome() == (APPROVED, [])
    with patch(f"{__name__}.MAX_RUNS", 0):
        code, output, errors = _capture(lambda: main((str(root),)))
    assert (code, output) == (2, "") and "more than 0 entries" in errors


def _dst_cli(root: Path, scratch: Path) -> None:
    code, output, errors = _capture(lambda: main(("--help",)))
    assert (code, errors) == (0, "")
    assert all(flag in output for flag in ("--json", "--strict", "--out", "--label", "--include-unsaved"))
    report = build_report(root)
    code, output, errors = _capture(lambda: main((str(root), "--json")))
    assert (code, errors) == (0, "") and output == canon(report) + "\n" and not json.loads(output)["ok"]
    target = scratch / "nested" / "report.json"
    assert _capture(lambda: main((str(root), "--json", "--strict", "--out", str(target)))) == (1, "", "")
    assert target.read_text(encoding="utf-8") == output
    code, output, errors = _capture(lambda: main((str(root), "--strict")))
    assert (code, errors) == (1, "") and output == format_text(report) + "\n"
    assert "FLAG run=final-reject status=flagged" in output and "SKIP run=unsaved" in output
    assert "PASS run=approved status=explicit-approval" in output and "reasons=approve-false,issues-nonempty" in output
    clean = (str(root), "--strict", "--json", "--label", "approved", "--label", "fixed")
    code, output, errors = _capture(lambda: main(clean))
    assert (code, errors) == (0, "") and json.loads(output)["ok"] and json.loads(output)["runs_seen"] == 2
    code, output, errors = _capture(lambda: main((str(root), "--json", "--include-unsaved")))
    assert (code, errors) == (0, "") and json.loads(output)["flagged"] == 6
    empty = scratch / "empty"
    empty.mkdir()
    blocked = scratch / "blocked"
    blocked.write_text("file", encoding="utf-8")
    for argv in (
        (), (str(scratch / "absent"),), (str(empty),), (str(root), "--label", "absent"),
        (str(root), "--out", str(blocked / "report.json")), (str(root), "--out"),
    ):
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert (code, output) == (2, "") and "error:" in errors, argv


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    assert REVIEW_LOOP in runner.ORCHESTRATED and len(set(COUNT_KEYS.values())) == len(STATUSES)
    with tempfile.TemporaryDirectory(prefix="review-decision-check-", dir=root) as raw:
        scratch = Path(raw)
        for seed in DST_SEEDS:
            first = _dst_property(scratch / f"seed-{seed}-a", seed)
            assert canon(first) == canon(_dst_property(scratch / f"seed-{seed}-b", seed))
        _dst_fixed(scratch / "fixed")
        _dst_faults(scratch / "faults")
        _dst_cli(scratch / "fixed", scratch / "cli")
    args = build_parser().parse_args(("runs",))
    assert args.path == Path("runs") and args.label == [] and args.out is None
    assert not (args.json or args.strict or args.include_unsaved)


if __name__ == "__main__":
    raise SystemExit(main())
