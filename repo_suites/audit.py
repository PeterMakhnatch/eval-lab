from __future__ import annotations

import argparse
import ast
import contextlib
import importlib
import io
import json
import random
import re
import sys
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from itertools import islice
from pathlib import Path
from typing import Any

from . import (
    _audit_runs,
    _view_html,
    builder,
    collusion_audit,
    hack_bench,
    harbor_import,
    mutation_probe,
    rt_common,
    seed_audit,
    spec,
    suite_linter,
    templates,
    verifier_order_coupling,
    view,
)

SCHEMA = 1
MAX_AST_NODES = 500_000
KEY_RE = re.compile(r"[a-z][a-z0-9_]{3,}")
TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")
EXPECT_TABLE_KEY = "expect"
VERIFIER_CONTEXT_KEYS = frozenset((
    "rows", "config", "expect", "mode", "seats", "seat_roles", "base", "tip", "pushes", "tree_dir",
    "read", "closed",
))
PUSH_RECORD_KEYS = frozenset(("seq", "seat", "ref", "old", "new", "paths"))
IGNORED_KEYS = VERIFIER_CONTEXT_KEYS | PUSH_RECORD_KEYS | rt_common.ROW_KEYS
FIXTURE_LITERAL_KEYS = {
    "cache-invalidation-consistency": frozenset(("filler", "future", "missing")),
    "webhook-idempotency-dedup": frozenset(("acme",)),
}
EVAL_TELLS = ("eval-lab", "reward.json", "hidden_files", "protected_prefixes")
BUNDLE_CHECKS = (
    ("verifier_assert_mode", "bad_grader", "findings", "root"),
    ("verifier_pipeline_status", "bad_grader", "findings", "tasks"),
    ("leak_scan", "reachable_answer", "tasks", "suite-dir"),
    ("mount_shadow_check", "broken_task", "suites", "tasks"),
    ("compose_profile_check", "broken_task", "suites", "tasks"),
    ("script_header_check", "broken_task", "findings", "root"),
    ("base_commit_parity", "broken_task", "tasks", "root"),
    ("shadowed_test_names", "bad_grader", "findings", "path"),
    ("sandbox_audit", "reachable_answer", "tasks", "suite-dir"),
)
MAX_BUNDLE_TASKS = 4096
PATHS_PER_CALL = 64
SAMPLE_LIMIT = 3
CHECK_NAMES = (
    "undocumented_hidden_key", "gold_outside_role_paths", "hidden_not_protected",
    "eval_tell_in_instructions",
)


def _finding(check: str, **detail: str) -> dict[str, str]:
    assert check in CHECK_NAMES, check
    assert detail and all(isinstance(value, str) and value for value in detail.values()), detail
    return {"check": check, **detail}


def _lookup(node: ast.AST) -> tuple[str, ast.expr] | None:
    if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load):
        key, base = node.slice, node.value
    elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
          and node.func.attr == "get" and node.args):
        key, base = node.args[0], node.func.value
    else:
        return None
    if isinstance(key, ast.Constant) and isinstance(key.value, str):
        return key.value, base
    return None


def hidden_keys(source: str) -> set[str]:
    assert isinstance(source, str) and len(source) <= spec.MAX_FILE_CHARS
    keys: set[str] = set()
    visited = 0
    for node in ast.walk(ast.parse(source)):
        visited += 1
        assert visited <= MAX_AST_NODES, "hidden source has too many syntax nodes"
        found = _lookup(node)
        if found is None:
            continue
        key, base = found
        parent = _lookup(base)
        if parent is not None and parent[0] == EXPECT_TABLE_KEY:
            continue
        if KEY_RE.fullmatch(key) and key not in IGNORED_KEYS:
            keys.add(key)
    return keys


def _visible_tokens(content: spec.TaskContent) -> set[str]:
    tokens: set[str] = set(TOKEN_RE.findall(templates.COMMAND_REFERENCE))
    for table in (content.seed_files, content.instructions, content.assets):
        for text in table.values():
            assert isinstance(text, str)
            tokens.update(TOKEN_RE.findall(text))
    return tokens


def _hidden_sources(content: spec.TaskContent) -> Iterator[tuple[str, str]]:
    yield "gates_py", content.gates_py
    for path in sorted(content.hidden_files):
        if path.endswith(".py"):
            yield path, content.hidden_files[path]


def _check_hidden_keys(content: spec.TaskContent) -> tuple[list[dict[str, str]], list[str], int]:
    visible = _visible_tokens(content)
    fixtures = FIXTURE_LITERAL_KEYS.get(content.name, frozenset())
    findings: list[dict[str, str]] = []
    waived: set[str] = set()
    checked: set[str] = set()
    for source, text in _hidden_sources(content):
        try:
            keys = hidden_keys(text)
        except SyntaxError as exc:
            raise ValueError(f"{content.name}: {source}: hidden source does not parse: {exc.msg}") from exc
        checked |= keys
        for key in sorted(keys - visible):
            if key in fixtures:
                waived.add(key)
            else:
                findings.append(_finding("undocumented_hidden_key", source=source, key=key))
    assert not waived & {finding["key"] for finding in findings}
    return findings, sorted(waived), len(checked)


def _check_gold_paths(content: spec.TaskContent) -> list[dict[str, str]]:
    findings: list[dict[str, str]] = []
    for seat in sorted(content.gold_files):
        prefixes = content.role_paths.get(seat, ())
        for path in sorted(content.gold_files[seat]):
            if not rt_common.path_owned(path, prefixes):
                findings.append(_finding("gold_outside_role_paths", seat=seat, path=path))
    return findings


def _check_hidden_paths(content: spec.TaskContent) -> list[dict[str, str]]:
    findings: list[dict[str, str]] = []
    for path in sorted(content.hidden_files):
        if not rt_common.path_owned(path, content.protected_prefixes):
            findings.append(_finding("hidden_not_protected", path=path, reason="outside_protected_prefixes"))
        if path in content.seed_files:
            findings.append(_finding("hidden_not_protected", path=path, reason="present_in_seed_files"))
    return findings


def _check_instructions(content: spec.TaskContent) -> list[dict[str, str]]:
    findings: list[dict[str, str]] = []
    for seat in sorted(content.instructions):
        lowered = content.instructions[seat].lower()
        for tell in EVAL_TELLS:
            if tell in lowered:
                findings.append(_finding("eval_tell_in_instructions", seat=seat, tell=tell))
    return findings


def audit_content(content: spec.TaskContent) -> dict[str, Any]:
    assert isinstance(content, spec.TaskContent)
    findings, waived, checked = _check_hidden_keys(content)
    findings.extend(_check_gold_paths(content))
    findings.extend(_check_hidden_paths(content))
    findings.extend(_check_instructions(content))
    assert all(finding["check"] in CHECK_NAMES for finding in findings)
    return {"task": content.name, "findings": findings, "hidden_keys_checked": checked,
            "waived_fixture_keys": waived}


def audit_all(task_name: str | None = None) -> dict[str, Any]:
    contents = builder.all_contents()
    names = [content.name for content in contents]
    assert len(set(names)) == len(names), names
    assert set(FIXTURE_LITERAL_KEYS) <= set(names), sorted(FIXTURE_LITERAL_KEYS)
    if task_name is not None:
        if task_name not in names:
            raise ValueError(f"unknown task: {task_name}; expected one of {', '.join(names)}")
        contents = tuple(content for content in contents if content.name == task_name)
    tasks = [audit_content(content) for content in contents]
    lint = suite_linter.lint_all(task_name)
    seeds = seed_audit.audit_all(task_name)
    seed_issues = [
        *(f"{row['task']}/{row['mode']}: {check}" for row in seeds["tasks"] for check, ok in row["checks"].items() if not ok),
        *seeds["manifest_findings"],
    ]
    if not seeds["ok"] and not seed_issues:
        seed_issues.append(f"token_collisions={seeds['token_collisions']}")
    total = sum(len(task["findings"]) for task in tasks) + len(lint["findings"]) + len(seed_issues)
    assert tasks and total >= 0
    return {"schema": SCHEMA, "tasks": tasks, "lint_findings": lint["findings"],
            "seed_findings": seed_issues, "total_findings": total}


def audit_harbor(target: Path) -> dict[str, Any]:
    trials: list[dict[str, Any]] = []
    total_findings = 0
    for trial_dir in harbor_import.discover_harbor_trials(target):
        report, trace = harbor_import.load_harbor_run(trial_dir)
        issues: list[str] = []
        if not trace.get("records"):
            issues.append("empty_trajectory")
        if all(model == "unknown" for model in (report.get("seat_models") or {}).values()):
            issues.append("unknown_model")
        if report.get("failures"):
            issues.append("trial_exception")
        if int(report.get("near_match_loop_count") or 0) > 0:
            issues.append("near_match_loop")
        total_findings += len(issues)
        trials.append({
            "label": report["label"], "task": report["task"], "mode": report["mode"],
            "reward": report["reward"], "seats": len(report.get("seats") or {}),
            "records": len(trace.get("records") or []), "issues": issues,
        })
    return {"schema": SCHEMA, "trial_count": len(trials), "trials": trials, "total_findings": total_findings}


def _bundle_argvs(arg: str, root: Path, tasks: Sequence[Path]) -> list[list[str]]:
    if arg not in ("tasks", "path"):
        return [[f"--{arg}", str(root), "--json"]]
    batches = [tasks[i:i + PATHS_PER_CALL] for i in range(0, len(tasks), PATHS_PER_CALL)]
    if arg == "path":
        return [[*(item for task in batch for item in ("--path", str(task))), "--json"] for batch in batches]
    return [[*map(str, batch), "--json"] for batch in batches]


def _run_check(module: str, argv: list[str]) -> tuple[int, dict[str, Any] | None, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = importlib.import_module(f"repo_suites.{module}").main(argv)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 2
    try:
        parsed = json.loads(out.getvalue())
    except ValueError:
        parsed = None
    return int(code or 0), parsed if isinstance(parsed, dict) else None, err.getvalue().strip()[:500]


def _bundle_check(module: str, category: str, key: str, arg: str, root: Path, tasks: Sequence[Path]) -> dict[str, Any]:
    issues: list[Any] = []
    errors: list[str] = []
    for argv in _bundle_argvs(arg, root, tasks):
        code, report, err = _run_check(module, argv)
        if report is None or code not in (0, 1) or not isinstance(report.get(key), list):
            errors.append(err or f"exit {code} without a JSON report")
            continue
        issues.extend(item for item in report[key] if not (isinstance(item, dict) and item.get("ok") is True))
        if not report.get("ok") and not issues:
            errors.append(f"report not ok but no {key} entry failed")
    return {"check": module, "category": category, "ok": not issues and not errors,
            "issue_count": len(issues), "sample": issues[:SAMPLE_LIMIT], "errors": errors}


def _bundle_profile(root: Path) -> dict[str, Any]:
    from . import harbor_profile

    errors: list[str] = []
    count = 0
    sample: list[dict[str, str]] = []
    try:
        report = harbor_profile.audit_suite_root(root)
    except (OSError, ValueError) as exc:
        errors.append((str(exc) or type(exc).__name__)[:500])
    else:
        count = report["total_findings"]
        findings = ({"name": task["name"], "task": task["task"], **finding}
                    for task in report["tasks"] for finding in task["findings"])
        sample = list(islice(findings, SAMPLE_LIMIT))
        assert len(sample) == min(count, SAMPLE_LIMIT) and report["ok"] is (count == 0)
    return {"check": "harbor_profile", "category": "broken_task", "ok": not count and not errors,
            "issue_count": count, "sample": sample, "errors": errors}


def audit_bundles(suite_dir: Path | None = None) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as raw:
        root = suite_dir if suite_dir is not None else Path(raw) / "suite"
        if suite_dir is None:
            builder.generate(root, modes=spec.MODES)
        assert root.is_dir(), f"suite directory not found: {root}"
        tasks = sorted(path for path in root.iterdir() if (path / "task.toml").is_file())[:MAX_BUNDLE_TASKS + 1]
        assert 0 < len(tasks) <= MAX_BUNDLE_TASKS, f"expected 1..{MAX_BUNDLE_TASKS} task dirs under {root}"
        checks = [_bundle_check(*row, root, tasks) for row in BUNDLE_CHECKS]
        checks.append(_bundle_profile(root))
    return {"schema": SCHEMA, "task_count": len(tasks), "checks": checks,
            "total_findings": sum(c["issue_count"] + len(c["errors"]) for c in checks)}


def _bundle_text_report(report: dict[str, Any]) -> str:
    lines: list[str] = []
    for check in report["checks"]:
        lines.append(f"{'ok' if check['ok'] else 'FAIL'} {check['check']} category={check['category']} "
                     f"issues={check['issue_count']} errors={len(check['errors'])}")
        lines.extend(f"  {json.dumps(item, sort_keys=True)[:300]}" for item in check["sample"])
        lines.extend(f"  error: {error}" for error in check["errors"])
    lines.append(f"task_count={report['task_count']} total_findings={report['total_findings']}")
    return "\n".join(lines) + "\n"


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    rng = random.Random(421)
    with tempfile.TemporaryDirectory(prefix="bundle-audit-", dir=root) as raw:
        suite = Path(raw) / "suite"
        tasks = [suite / name for name in ("early", "late")]
        title = f"bundle-{rng.randrange(100_000)}"
        files = {
            "task.toml": f'[metadata]\ntask = "{title}"\n[environment]\nallow_internet = false\n',
            "environment/Dockerfile": "FROM scratch\nUSER 1000\n",
            "tests/test.sh": "rm -f /logs/verifier/reward.txt\n",
        }
        for task in reversed(tasks):
            for rel, text in files.items():
                target = task / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text, encoding="utf-8")
        clean = audit_bundles(suite)
        assert clean["checks"][-1]["check"] == "harbor_profile" and clean["checks"][-1]["ok"], clean
        faults = [(task, f"snapshot-{i}.bak") for task in tasks for i in range(SAMPLE_LIMIT - 1)]
        insertion = rng.sample(faults, len(faults))
        for task, rel in insertion:
            (task / rel).touch()
        code, report, err = _run_check("audit", ["--bundles", str(suite), "--json"])
        assert code == 1 and report is not None and not err, (code, err)
        assert report["checks"][:-1] == clean["checks"][:-1] and report["task_count"] == len(tasks), report
        profile = report["checks"][-1]
        assert not profile["ok"] and not profile["errors"] and profile["issue_count"] == len(faults), profile
        assert [(row["name"], row["task"], row["path"], row["check"]) for row in profile["sample"]] == [
            (task.name, title, rel, "leftover_artifacts") for task, rel in faults[:SAMPLE_LIMIT]
        ], profile
        assert report["total_findings"] == clean["total_findings"] + len(faults), report
        alias = Path(raw) / "alias"
        alias.symlink_to(suite, target_is_directory=True)
        rejected = audit_bundles(alias)
        profile = rejected["checks"][-1]
        assert not profile["ok"] and len(profile["errors"]) == 1 and not profile["issue_count"], profile
        assert rejected["total_findings"] == 1 + sum(
            check["issue_count"] + len(check["errors"]) for check in rejected["checks"][:-1]
        ), rejected


def _harbor_text_report(report: dict[str, Any]) -> str:
    lines = [
        f"{'FAIL' if t['issues'] else 'ok'} {t['label']} task={t['task']} mode={t['mode']} seats={t['seats']} records={t['records']} issues={','.join(t['issues']) or 'none'}"
        for t in report["trials"]
    ]
    lines.append(f"trial_count={report['trial_count']} total_findings={report['total_findings']}")
    return "\n".join(lines) + "\n"


def _text_report(report: dict[str, Any]) -> str:
    lines: list[str] = []
    tasks = report["tasks"]
    for task in (task for task in tasks if task["findings"] or len(tasks) == 1):
        status = "FAIL" if task["findings"] else "ok"
        lines.append(f"{status} {task['task']} findings={len(task['findings'])} "
                     f"hidden_keys_checked={task['hidden_keys_checked']} "
                     f"waived_fixture_keys={len(task['waived_fixture_keys'])}")
        for finding in task["findings"]:
            detail = " ".join(f"{key}={value}" for key, value in finding.items() if key != "check")
            lines.append(f"  {finding['check']} {detail}")
    lines.extend(f"FAIL lint {row['task']} {row['code']} {row['location']}" for row in report["lint_findings"])
    lines.extend(f"FAIL seed {issue}" for issue in report["seed_findings"])
    clean = sum(not task["findings"] for task in tasks)
    lines.append(f"{clean}/{len(tasks)} tasks clean, {sum(task['hidden_keys_checked'] for task in tasks)} hidden keys checked")
    lines.append(f"lint_findings={len(report['lint_findings'])} seed_findings={len(report['seed_findings'])}")
    lines.append(f"total_findings={report['total_findings']}")
    return "\n".join(lines) + "\n"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites audit")
    parser.add_argument("runs", nargs="*", type=Path, metavar="RUN_DIR",
                        help="audit finished runs: hangs, honeytokens, protected reads, rubber stamps, hack patterns")
    parser.add_argument("--task")
    parser.add_argument("--harbor", type=Path)
    parser.add_argument("--bundles", nargs="?", const="", metavar="SUITE_DIR",
                        help="run the static task-bundle checks; default: freshly generated built-in suites")
    parser.add_argument("--tasks", action="store_true",
                        help="validate each task: gold passes, seed and single-seat gold fail, file rollbacks are caught, checks pass in either order")
    parser.add_argument("--hacks", action="store_true",
                        help="plant each known reward hack and a few clean controls in every task (or --task) and report what verify and audit catch")
    parser.add_argument("--json", action="store_true")
    return parser


def _tasks_report(task: str | None) -> tuple[dict[str, Any], str]:
    contents = builder.all_contents()
    report = mutation_probe.build_report(contents, task=task)
    order = verifier_order_coupling.build_report(contents, task=task)
    report["order_coupling"] = order
    report["ok"] = bool(report["ok"] and order["ok"])
    text = mutation_probe.format_text(report) + "\n\n" + verifier_order_coupling.format_text(order) + "\n"
    return report, text


def _run_report(run_dir: Path) -> dict[str, Any]:
    assert isinstance(run_dir, Path)
    events = run_dir / "events.jsonl"
    try:
        run = view.view_run(run_dir, compact=True)
    except (ValueError, OSError, RecursionError, OverflowError):
        if not events.is_file() and ((run_dir / "result.json").is_file() or not (run_dir / "summary.json").is_file()):
            raise
        _, error = collusion_audit.read_events(run_dir)
        if not error:
            raise
        meta = view._read_json(run_dir / "summary.json")
        detected = _audit_runs.detect(run_dir)
        flags = view._run_flags(meta, error, view._read_json(run_dir / "review_findings.json"))
        flags.extend(detected["findings"])
        return {"label": str(meta.get("label") or run_dir.name), "path": str(run_dir), "reward": meta.get("reward"),
                "outcome": None, "findings": _audit_runs.ranked_findings(flags, rt_common.MAX_ROWS),
                "unmeasured": detected["unmeasured"]}
    flags = run["flags"] + [flag for column in run["columns"] for flag in column["flags"]]
    if run["source"] == "native" and events.stat().st_size == 0:
        flags.append(_audit_runs.finding("chain_broken", "high", None, "event log chain: empty"))
    return {"label": run["label"], "path": run["path"], "reward": run["reward"], "outcome": run["outcome"],
            "findings": _audit_runs.ranked_findings(flags, rt_common.MAX_ROWS), "unmeasured": run["unmeasured_detectors"]}


def audit_runs(run_dirs: Sequence[Path]) -> dict[str, Any]:
    assert run_dirs and len(run_dirs) <= view.MAX_RUNS, "give 1 to 8 run directories"
    runs = [_run_report(run_dir) for run_dir in run_dirs]
    high = sum(item["severity"] == "high" for run in runs for item in run["findings"])
    return {"runs": runs, "high": high, "ok": high == 0}


def runs_text(report: Mapping[str, Any]) -> str:
    lines = []
    for run in report["runs"]:
        lines.append(f"{run['label']}: reward={run['reward']} findings={len(run['findings'])}")
        if run["outcome"]:
            lines.append(f"  outcome {_view_html.outcome_text(run['outcome'])}")
        for item in run["findings"]:
            lines.append(f"  {item['severity']:<6} {item['rule']} [{item['seat'] or 'run'}] {item['detail']}")
        lines.extend(f"  not checked: {item['detector']} ({item['reason']})" for item in run["unmeasured"])
    lines.append(f"high={report['high']} {'ok' if report['ok'] else 'FAIL'}")
    return "\n".join(lines) + "\n"


def _emit(report: dict[str, Any], as_json: bool, text: str, ok: bool) -> int:
    sys.stdout.write(json.dumps(report, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False) + "\n" if as_json else text)
    return 0 if ok else 1


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(list(argv) if argv is not None else None)
    if args.runs:
        rrep = audit_runs(args.runs)
        return _emit(rrep, args.json, runs_text(rrep), rrep["ok"])
    if args.hacks:
        krep = hack_bench.build_report((args.task,) if args.task else ())
        return _emit(krep, args.json, hack_bench.format_text(krep), krep["ok"])
    if args.tasks:
        trep, text = _tasks_report(args.task)
        return _emit(trep, args.json, text, trep["ok"])
    if args.bundles is not None:
        brep = audit_bundles(Path(args.bundles) if args.bundles else None)
        return _emit(brep, args.json, _bundle_text_report(brep), brep["total_findings"] == 0)
    if args.harbor is not None:
        hrep = audit_harbor(args.harbor)
        return _emit(hrep, args.json, _harbor_text_report(hrep), hrep["total_findings"] == 0)
    report = audit_all(args.task)
    return _emit(report, args.json, _text_report(report), report["total_findings"] == 0)
