from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import stat
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from tidegauge import _cooper_impact, render

HELP = "show which patches CooperBench tested and compare saved runs"
DESCRIPTION = (
    "Read a run folder or its coop directory offline. Each case uses coop/REPO_task/ID/fA_fB/eval.json.\n"
    "Pair runs by repository, task and ordered feature IDs. Only pairs with two usable verdicts enter pass/fail counts.\n"
    "JSON transitions use the tested patch for a pass and the recorded outcome otherwise."
)
LIMIT = (
    "Lead only means both suites passed on the lead patch. It can include a teammate's work. "
    "Failed fallback attempts have no separate marker. Only case folders present are counted. "
    "Paths identify cases. Embedded IDs are checked when available."
)
MAX_CASES, MAX_ENTRIES, MAX_FILE, MAX_BYTES = 4096, 32_768, 2 << 20, 192 << 20
REPO = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,94}_task")
TASK = re.compile(r"0|[1-9][0-9]{0,11}")
PAIR = re.compile(r"f([1-9][0-9]{0,8})_f([1-9][0-9]{0,8})")
OUTCOMES = ("pass", "fail", "unmeasured", "error", "inconsistent")
METHODS = ("lead_only", "identical", "two_applied", "unknown")
MERGES = ("clean", "conflicts", "missing_input", "identical", "error", "unknown")
FLAGS = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
Row = dict[str, Any]


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("path", metavar="PATH", nargs="?", type=Path, help="one CooperBench run folder or its coop directory")
    parser.add_argument("other", metavar="OTHER", nargs="?", type=Path, help="optional second saved run")
    parser.add_argument("--demo", action="store_true", help="compare two reduced public receipts offline")
    parser.add_argument("--changes", action="store_true", help="compare verdicts by group, flag disk errors and show changes in patch method")
    parser.add_argument("--base-repos", type=Path, metavar="DIR",
                        help="rebuild clean merges offline from agent patches and Git objects in DIR/REPO_task")
    parser.add_argument("--handoffs", action="store_true",
                        help="check saved passing traces for shared reads of the exact member patch")
    parser.add_argument("--checks", action="store_true",
                        help="compare reported counts and logged passing tests, including pytest ID overlap")
    parser.add_argument("--strict", action="store_true",
                        help="exit 2 on unknown or empty evidence, 1 on measured test count differences")
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--html", action="store_true", help="render --changes or --demo as an offline HTML report on standard output")
    output.add_argument("--json", action="store_true", help="include case IDs, SHA-256 fingerprints and transitions")


class Invalid(ValueError):
    pass


def _need(ok: object, message: str) -> None:
    if not ok:
        raise Invalid(message)


@contextmanager
def _directory(name: Path | str, parent: int | None = None) -> Iterator[int]:
    fd = os.open(name, FLAGS | os.O_DIRECTORY, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _root(path: Path) -> Iterator[int]:
    with _directory(path) as base:
        if path.absolute().name == "coop":
            yield base
        else:
            with _directory("coop", base) as coop:
                yield coop


def _folders(fd: int, pattern: re.Pattern[str], budget: list[int]) -> list[str]:
    folders = []
    with os.scandir(fd) as entries:
        for entry in entries:
            budget[0] -= 1
            _need(budget[0] >= 0, "too many directory entries")
            _need(not entry.is_symlink(), "linked entry in run hierarchy")
            if entry.is_dir(follow_symlinks=False):
                _need(pattern.fullmatch(entry.name), "expected coop/REPO_task/ID/fA_fB directories")
                folders.append(entry.name)
            else:
                _need(entry.name != "eval.json", "evaluation outside a feature pair")
    return sorted(folders)


def _unique(pairs: list[tuple[str, Any]]) -> Row:
    row = dict(pairs)
    _need(len(row) == len(pairs), "duplicate JSON field")
    return row


def _finite(token: str) -> float:
    value = float(token)
    _need(math.isfinite(value), "nonfinite number")
    return value


def _read(fd: int, budget: list[int]) -> tuple[Row, str] | None:
    try:
        handle = os.open("eval.json", FLAGS, dir_fd=fd)
    except FileNotFoundError:
        return None
    with os.fdopen(handle, "rb") as stream:
        info = os.fstat(handle)
        _need(stat.S_ISREG(info.st_mode) and 0 < info.st_size <= MAX_FILE, "expected a regular evaluation up to 2 MiB")
        budget[1] -= info.st_size
        _need(budget[1] >= 0, "run exceeds 192 MiB")
        raw = stream.read(info.st_size + 1)
        _need(len(raw) == info.st_size and os.fstat(handle).st_mtime_ns == info.st_mtime_ns, "evaluation changed during read")
    row = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_finite, parse_float=_finite)
    _need(isinstance(row, dict) and any(key in row for key in ("both_passed", "feature1", "feature2", "error")),
          "expected a CooperBench evaluation")
    return row, hashlib.sha256(raw).hexdigest()


def _identity(row: Row, repo: str, task: str, pair: str) -> str:
    features = [int(part[1:]) for part in pair.split("_")]
    _need(len(features) == 2 and features[0] != features[1], "expected two distinct features")
    _need(row.get("setting", "coop") in ("coop", "team"), "expected a cooperative run")
    _need(row.get("repo", repo) == repo, "repository differs from directory")
    tid = row.get("task_id", int(task))
    _need(type(tid) is int and tid == int(task), "task differs from directory")
    ids = row.get("features", features)
    _need(isinstance(ids, list) and ids == features and all(type(v) is int for v in ids), "features differ from directory")
    checked = len({"repo", "task_id", "features"} & row.keys())
    coverage = "full" if checked == 3 else "partial" if checked else "path_only"
    for i, feature in enumerate(features, 1):
        value = row.get(f"feature{i}")
        _need(value is None or isinstance(value, dict), "expected feature results")
        if value is not None and "feature_id" in value:
            identity = value["feature_id"]
            if identity is None and row.get("error") is not None:
                continue
            _need(type(identity) is int and identity == feature, "feature ID differs from directory")
            if coverage == "path_only":
                coverage = "partial"
    return coverage


def _artifact(row: Row) -> Row:
    merge, applied = row.get("merge"), row.get("apply_status")
    _need(merge is None or isinstance(merge, dict), "invalid merge fields")
    _need(applied is None or isinstance(applied, dict), "invalid patch fields")
    state, strategy = (merge or {}).get("status"), (merge or {}).get("strategy")
    _need(all(x is None or isinstance(x, str) for x in (state, strategy)), "invalid merge values")
    values = [(applied or {}).get(name) for name in ("agent1", "agent2")]
    _need(all(v in (None, "applied", "skipped", "failed", "unknown") for v in values), "invalid patch application")
    patches = [v or "unknown" for v in values]
    method = "unknown"
    contradiction = state in ("clean", "conflicts") and "failed" in patches
    contradiction |= state == "missing_input" and patches == ["applied", "applied"]
    if strategy == "solo-agent1":
        contradiction |= state in ("clean", "identical") or patches[0] in ("skipped", "failed")
        if state in ("conflicts", "missing_input"):
            method = "lead_only"
    elif strategy == "skip-merge-identical":
        contradiction |= state in ("clean", "conflicts", "missing_input")
        if state == "identical":
            method = "identical"
    elif strategy == "naive" and state == "clean" and patches == ["applied", "applied"]:
        method = "two_applied"
    elif strategy == "naive" and state in ("conflicts", "missing_input") and row.get("both_passed") is True:
        contradiction = True
    return {"method": method, "merge_status": state if state in MERGES else "unknown", "patches": patches,
            "strategy": strategy if strategy in ("naive", "solo-agent1", "skip-merge-identical") else "unknown",
            "contradiction": contradiction}


def _feature_consistent(value: Row) -> bool:
    passed = value["passed"]
    _need(type(passed) is bool, "invalid feature verdict")
    code = value.get("exit_code")
    _need(code is None or type(code) is int, "invalid feature exit code")
    for field in ("tests_passed", "tests_failed"):
        _need(field not in value or type(value[field]) is int and value[field] >= 0, "invalid test count")
    if passed:
        return value.get("exit_code", 0) == 0 and value.get("tests_passed", 1) > 0 and not value.get("tests_failed")
    return not (code == 0 and value.get("tests_passed", 0) > 0 and not value.get("tests_failed"))


def _outcome(row: Row, artifact: Row) -> tuple[str, str]:
    saved = row.get("both_passed")
    _need(saved is None or type(saved) is bool, "invalid saved verdict")
    if saved is not None:
        if any(row.get(key, saved) is not saved for key in ("correct", "verified")):
            return "inconsistent", "export_flags_disagree"
        if "eval" in row and row["eval"] != ("pass" if saved else "fail"):
            return "inconsistent", "export_label_disagrees"
        if "score" in row and (type(row["score"]) not in (int, float) or row["score"] != int(saved)):
            return "inconsistent", "export_score_disagrees"
    if row.get("error") is not None or artifact["merge_status"] == "error":
        return ("inconsistent", "pass_with_error") if saved else ("error", "evaluation_error")
    if artifact["contradiction"] or (artifact["method"] == "lead_only" and saved is False):
        return "inconsistent", "merge_fields_disagree"
    features: list[Row] = [row[k] for k in ("feature1", "feature2") if row.get(k) is not None]
    if len(features) != 2 or any(f.get("passed") is None for f in features):
        return ("inconsistent" if saved else "unmeasured"), "missing_feature_verdicts"
    if not all(_feature_consistent(f) for f in features):
        return "inconsistent", "feature_tests_disagree"
    if saved is None:
        return "unmeasured", "missing_saved_verdict"
    if saved != all(f["passed"] for f in features):
        return "inconsistent", "feature_verdicts_disagree"
    return ("pass" if saved else "fail"), ""


def _case(fd: int, repo: str, task: str, pair: str, budget: list[int]) -> Row:
    _need(budget[2] > 0, "run exceeds 4096 feature pairs")
    budget[2] -= 1
    with _directory(pair, fd) as opened:
        record = _read(opened, budget)
    row, fingerprint = record if record else ({}, None)
    identity = _identity(row, repo, task, pair)
    artifact = _artifact(row)
    outcome, reason = _outcome(row, artifact) if record else ("unmeasured", "missing_receipt")
    return {"case_id": f"{repo}/{task}/{pair}", "sha256": fingerprint, "identity": identity,
            "both_passed": row.get("both_passed"), "disk_full_slots": _cooper_impact.blocked(row, outcome),
            "outcome": outcome, "reason": reason or None,
            "method": artifact["method"] if outcome in OUTCOMES[:2] else "unknown",
            "merge_status": artifact["merge_status"], "strategy": artifact["strategy"], "patches": artifact["patches"]}


def _scan(path: Path) -> list[Row]:
    budget = [MAX_ENTRIES, MAX_BYTES, MAX_CASES]
    records = []
    try:
        with _root(path) as top:
            for repo in _folders(top, REPO, budget):
                with _directory(repo, top) as project:
                    for task in _folders(project, TASK, budget):
                        with _directory(task, project) as item:
                            for pair in _folders(item, PAIR, budget):
                                records.append(_case(item, repo, task, pair, budget))
    except Invalid:
        raise
    except (OSError, ValueError, TypeError, AttributeError, KeyError, OverflowError, RecursionError):
        raise Invalid("unreadable run or malformed eval.json in coop/REPO_task/ID/fA_fB") from None
    _need(records, "no feature pairs in coop/REPO_task/ID/fA_fB")
    assert len(records) <= MAX_CASES
    return records


def _summary(records: list[Row]) -> Row:
    assert 0 < len(records) <= MAX_CASES
    digest = hashlib.sha256()
    for r in records:
        digest.update(f"{r['case_id']}\0{r['sha256'] or '-'}\n".encode())
    outcomes = Counter(r["outcome"] for r in records)
    passes = [r for r in records if r["outcome"] == "pass"]
    methods = Counter(r["method"] for r in passes)
    failed = Counter(r["method"] for r in records if r["outcome"] == "fail")
    checked = Counter(r["identity"] for r in records)
    lead = Counter(r["merge_status"] for r in passes if r["method"] == "lead_only")
    statuses = Counter(r["merge_status"] for r in records)
    gaps = Counter(r["reason"] for r in records if r["reason"])
    assert methods.total() == outcomes["pass"] and failed.total() == outcomes["fail"]
    assert lead.total() == methods["lead_only"]
    assert outcomes.total() == len(records) == statuses.total()
    return {"cases": len(records), "receipts": len(records) - gaps["missing_receipt"], "sha256": digest.hexdigest(),
            "saved_passes": sum(r["both_passed"] is True for r in records),
            "saved_failures": sum(r["both_passed"] is False for r in records),
            "outcomes": {k: outcomes[k] for k in OUTCOMES}, "passed_by_method": {k: methods[k] for k in METHODS},
            "failed_by_method": {k: failed[k] for k in METHODS}, "identity_checks": dict(sorted(checked.items())),
            "lead_only_by_status": dict(sorted(lead.items())), "merge_status": {k: statuses[k] for k in MERGES},
            "skipped_patch": sum("skipped" in r["patches"] for r in records),
            "reasons": dict(sorted(gaps.items())), "records": records}


def _transition(record: Row) -> str:
    return record["method"] if record["outcome"] == "pass" else record["outcome"]


def _comparison(first: Row, second: Row) -> Row:
    left, right = ({r["case_id"]: r for r in run["records"]} for run in (first, second))
    assert len(left) == first["cases"] and len(right) == second["cases"]
    shared = sorted(left.keys() & right.keys())
    moves = Counter((_transition(left[k]), _transition(right[k])) for k in shared)
    verdicts = Counter((left[k]["outcome"], right[k]["outcome"]) for k in shared)
    measured = {f"{a}_to_{b}": verdicts[a, b] for a in OUTCOMES[:2] for b in OUTCOMES[:2]}
    paired = sum(measured.values())
    assert paired <= len(shared) == moves.total()
    low = sum(n * (int(b == "pass") - int(a != "fail")) for (a, b), n in verdicts.items())
    high = sum(n * (int(b != "fail") - int(a == "pass")) for (a, b), n in verdicts.items())
    assert len(shared) - paired <= high - low <= 2 * (len(shared) - paired)
    return {"all_shared_net_bounds": [low, high] if shared else None, "matched": len(shared), "first_only": len(left) - len(shared), "second_only": len(right) - len(shared),
            "paired": paired, "excluded": len(shared) - paired, **measured,
            "transitions": [{"first": a, "second": b, "count": n} for (a, b), n in sorted(moves.items())]}


def build(path: Path, other: Path | None = None) -> Row:
    runs = [_summary(_scan(path))]
    if other is not None:
        runs.append(_summary(_scan(other)))
    return {"schema": "tidegauge.cooperbench.v1", "runs": runs,
            "comparison": _comparison(runs[0], runs[1]) if len(runs) == 2 else None, "note": LIMIT}


def _both_pass(pair: Row) -> str:
    grid = {(m["first"], m["second"]): m["count"] for m in pair["transitions"]}
    labels = [k.replace("_", " ").capitalize() for k in METHODS]
    rows = [[label, *(grid.get((left, right), 0) for right in METHODS)] for label, left in zip(labels, METHODS, strict=True)]
    assert sum(grid.get((a, b), 0) for a in METHODS for b in METHODS) == pair["pass_to_pass"]
    return render.table(["Run 1 to run 2", *labels], rows, right=(1, 2, 3, 4))


def text(report: Row) -> str:
    rows, details = [], []
    for i, record in enumerate(report["runs"], 1):
        outcomes, methods, merge = record["outcomes"], record["passed_by_method"], record["merge_status"]
        rows.append([i, record["cases"], record["saved_passes"], outcomes["pass"], *(methods[k] for k in METHODS),
                     *(outcomes[k] for k in OUTCOMES[1:])])
        details.append(f"Run {i}   {merge['conflicts']} conflicts   {merge['missing_input']} missing inputs   "
                       f"{record['skipped_patch']} with a skipped patch")
        if lead := record["lead_only_by_status"]:
            details.append(f"  Lead-only passes after conflicts {lead.get('conflicts', 0)}   "
                           f"after missing input {lead.get('missing_input', 0)}")
        if record["reasons"]:
            details.append("  " + "  ".join(f"{k.replace('_', ' ')} {n}" for k, n in record["reasons"].items()))
    header = ["Run", "Cases", "Saved passes", "Pass", "Lead only", "Identical", "Two applied", "Unknown",
              "Fail", "Unmeasured", "Error", "Inconsistent"]
    lines = ["Saved passes use both_passed. Pass requires consistent feature verdicts. The next four columns split those passes.",
             render.table(header, rows, right=tuple(range(len(header)))), "", *details]
    if pair := report["comparison"]:
        lines += ["", f"{pair['matched']} shared cases, {pair['first_only']} only in run 1, {pair['second_only']} only in run 2.",
                  f"{pair['paired']} with two usable verdicts, {pair['excluded']} excluded from pass/fail comparisons.",
                  f"Pass to pass {pair['pass_to_pass']}   pass to fail {pair['pass_to_fail']}   "
                  f"fail to pass {pair['fail_to_pass']}   fail to fail {pair['fail_to_fail']}"]
        if pair["pass_to_pass"]:
            lines += ["", "Tested patches on cases that passed in both runs", _both_pass(pair)]
    return "\n".join([*lines, "", LIMIT])


def changes(report: Row) -> None:
    first, second = report["runs"]
    left = {r["case_id"]: r for r in first["records"] if r["outcome"] == "pass"}
    right = {r["case_id"]: r for r in second["records"] if r["outcome"] == "pass"}
    shared = sorted(left.keys() & right.keys())
    assert len(shared) == report["comparison"]["pass_to_pass"] <= MAX_CASES
    rows = []
    unresolved = 0
    for case in shared:
        a, b = left[case], right[case]
        if "unknown" in (a["method"], b["method"]):
            unresolved += 1
        elif a["method"] != b["method"]:
            rows.append({"case_id": case, "first": a, "second": b})
    assert len(rows) + unresolved <= len(shared)
    report.update(changes=rows, unresolved=unresolved, impact=_cooper_impact.build(report))


def _explain(report: Row) -> str:
    example = report["example"]
    first, second = example["sources"]
    assert first["tests_passed"] == second["tests_passed"]
    a, b = first["tests_passed"]
    change, = report["changes"]
    lines = [
        "Both runs passed. Which patches did the evaluator test?",
        change["case_id"], "",
        f"Each run reports {a} and {b} passing tests for the two features.",
        "Both patches applied individually in each run.",
    ]
    for index, key in enumerate(("first", "second"), 1):
        case = change[key]
        tested = {"lead_only": "lead patch only", "two_applied": "both patches"}[case["method"]]
        lines.append(f"Run {index}   {case['merge_status']}   {case['strategy']}   tested {tested}")
    lines += ["", "The lead patch could include work from both agents. The receipts cannot assign individual credit.",
              "", example["note"]]
    for source in example["sources"]:
        lines.append(source["url"])
    return "\n".join(lines)


def _differences(report: Row) -> str:
    from tidegauge.commands.overlap import paired_summary

    rows = report["changes"]
    total = report["comparison"]["pass_to_pass"]
    lines = [paired_summary(report["comparison"]), *_cooper_impact.brief(report["impact"]),
             f"{total} cases passed in both runs. The tested patch method changed in {len(rows)}.",
             f"In {report['unresolved']} cases at least one method is unknown."]
    for row in rows[:20]:
        a, b = row["first"], row["second"]
        lines.append(f"{row['case_id']}   {a['method']} ({a['merge_status']}) -> {b['method']} ({b['merge_status']})")
    if len(rows) > 20:
        lines.append(f"Showing 20 of {len(rows)} changes. Use --json for all matched records.")
    return "\n".join(lines)


def run(args: argparse.Namespace) -> int:
    _need(not args.html or args.changes or args.demo, "--html needs --changes or --demo")
    checks = args.handoffs or args.checks or args.base_repos is not None
    _need(not args.strict or checks, "--strict needs --base-repos, --handoffs or --checks")
    _need(not args.demo or not checks, "use --demo alone or with --json or --html")
    if args.demo:
        _need(not args.changes and args.path is None and args.other is None, "use --demo alone or with --json or --html")
        from tidegauge.cooper_example import example

        report = example()
    else:
        _need(args.path is not None, "provide a run directory or use --demo")
        _need(not args.changes or args.other is not None, "--changes needs two run directories")
        report = build(args.path, args.other)
    if args.demo or args.changes:
        changes(report)
    tree_summary = handoff_summary = check_summary = ""
    counts_differ = False
    incomplete = False
    paths = [args.path] if args.other is None else [args.path, args.other]
    if args.checks:
        from tidegauge import _cooper_checks

        for path, run_data in zip(paths, report["runs"], strict=True):
            evidence = _cooper_checks.audit(path, run_data)
            run_data["checks"] = evidence
            incomplete |= not evidence["eligible"] or bool(evidence["unknown"])
            counts_differ |= bool(evidence["count_mismatches"])
        report["checks_limit"] = _cooper_checks.LIMIT
        check_summary = _cooper_checks.describe(report["runs"])
    if args.handoffs:
        from tidegauge import _cooper_handoffs

        for path, run_data in zip(paths, report["runs"], strict=True):
            audit = _cooper_handoffs.audit(path, run_data)
            run_data["handoffs"] = audit
            incomplete |= not audit["eligible"] or bool(audit["counts"]["unknown"])
        report["handoff_limit"] = _cooper_handoffs.LIMIT
        handoff_summary = _cooper_handoffs.describe(report["runs"])
    if args.base_repos is not None:
        from tidegauge import _cooper_trees

        for path, run_data in zip(paths, report["runs"], strict=True):
            result = _cooper_trees.compare(path, args.base_repos, run_data)
            run_data["trees"] = result
            incomplete |= not result["eligible"] or bool(result["counts"]["unknown"])
        report["tree_limit"] = _cooper_trees.LIMIT
        tree_summary = _cooper_trees.describe(report["runs"])
        if args.changes:
            first, second = report["runs"]
            diff = _cooper_trees.label_changes(first["trees"], second["trees"])
            report["tree_changes"] = diff
            incomplete |= not diff["comparable"] or bool(diff["different_bases"] or diff["unknown"])
            tree_summary += "\n\n" + _cooper_trees.describe_changes(diff)
    status = 2 if args.strict and incomplete else int(args.strict and counts_differ)
    _output(args, report, status, tree_summary, handoff_summary, check_summary)
    return status


def _output(args: argparse.Namespace, report: Row, status: int, tree_summary: str,
            handoff_summary: str, check_summary: str) -> None:
    if args.html:
        from tidegauge.commands import _cooper_html

        print(_cooper_html.render(report, status, handoff_summary, check_summary))
    elif args.json:
        print(render.to_json(report))
    elif args.demo:
        print(_explain(report))
    else:
        sections = [text(report)]
        if args.changes:
            sections.append(_differences(report))
        if tree_summary:
            sections.append(tree_summary)
        if handoff_summary:
            sections.append(handoff_summary)
        if check_summary:
            sections.append(check_summary)
        print("\n\n".join(sections))
