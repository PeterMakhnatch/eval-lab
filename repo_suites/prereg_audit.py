from __future__ import annotations

import argparse
import json
import math
import random
import sqlite3
import sys
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

from . import store
from .refusal_scan import _bound
from .rt_common import canon

SCHEMA = 1
MAX_RUNS, MAX_ARMS, MAX_RULES, MAX_TASKS, MAX_EXCLUDED, MAX_DEVIATIONS = 4096, 64, 32, 64, 4096, 1024
MAX_PLAN_BYTES, MAX_NAME_CHARS, MAX_SEATS = 1 << 20, 128, 65_536
METRICS = {"pass_rate": "reward", "mean_reward": "reward", "mean_wall_seconds": "wall_seconds", "mean_tokens": "tokens", "mean_tool_calls": "tool_calls"}
ARM_FIELDS = ("mode", "model", "task", "task_mode")
RULES, PARAM_RULES = ("chain_broken", "missing_reward"), ("flag", "wall_seconds_over", "tokens_over")
DEVIATIONS = (
    "changed_metric", "added_arm", "missing_arm", "sample_size_mismatch",
    "undeclared_exclusion", "unjustified_exclusion", "unapplied_exclusion", "unknown_run",
)
PLAN_KEYS = frozenset({"schema", "primary_metric", "arm_by", "arms", "sample_size", "exclusions", "tasks"})
ANALYSIS_KEYS = frozenset({"primary_metric", "excluded"})
DST_SEEDS = (3, 11, 20261207)
_COLUMNS = "run_key,label,task,mode,reward,chain_ok,wall_seconds,tokens_in,tokens_out,tool_calls,flags_json"
Run = dict[str, Any]
Spec = tuple[str, str, str, float | None, bool, float, int, tuple[str, ...], str]


def _tolerance(raw: str) -> int:
    value = int(raw) if raw.isdigit() else -1
    if not 0 <= value <= MAX_RUNS:
        raise argparse.ArgumentTypeError(f"must be an integer between 0 and {MAX_RUNS}")
    return value


def build_parser() -> argparse.ArgumentParser:
    description = "Compare a declared analysis plan (primary metric, arms, sample size, exclusion rules) against the runs stored in the warehouse and name each deviation."
    parser = argparse.ArgumentParser(prog="python -m repo_suites.prereg_audit", description=description)
    parser.add_argument("--db", required=True, type=Path, help="warehouse SQLite file written by the store command")
    parser.add_argument("--plan", required=True, type=Path, help="declared plan JSON: primary_metric, arm_by, arms, sample_size, exclusions, tasks")
    parser.add_argument("--analysis", type=Path, help="executed analysis JSON: primary_metric and excluded [{run, reason}]; default applies the declared rules")
    parser.add_argument("--task", help="audit only stored runs of this suite")
    parser.add_argument("--tolerance", type=_tolerance, default=0, help="allowed absolute difference between declared and analyzed runs per arm")
    parser.add_argument("--max-runs", type=lambda raw: _bound(raw, MAX_RUNS), default=MAX_RUNS)
    parser.add_argument("--strict", action="store_true", help="exit 1 on any deviation or truncation")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _name(value: Any, what: str) -> str:
    if not isinstance(value, str) or not value or len(value) > MAX_NAME_CHARS:
        raise ValueError(f"{what} must be a nonempty string of at most {MAX_NAME_CHARS} characters")
    return value


def _names(value: Any, what: str, upper: int) -> list[str]:
    if not isinstance(value, list) or not 0 < len(value) <= upper:
        raise ValueError(f"{what} must be a nonempty list of at most {upper} names")
    names = [_name(item, what) for item in value]
    if len(set(names)) != len(names):
        raise ValueError(f"{what} must not repeat a name")
    return names


def _rule(raw: str) -> str:
    kind, sep, arg = raw.partition(":")
    numeric = bool(sep) and kind in PARAM_RULES[1:] and arg.replace(".", "", 1).isdigit()
    if (not sep and kind in RULES) or (sep and arg and kind == "flag") or numeric:
        return raw
    raise ValueError(f"unknown exclusion rule: {raw}")


def matches_rule(rule: str, run: Mapping[str, Any]) -> bool:
    kind, _, arg = rule.partition(":")
    assert kind in RULES or kind in PARAM_RULES, rule
    if kind == "chain_broken":
        return not run["chain_ok"]
    if kind == "missing_reward":
        return run["reward"] is None
    if kind == "flag":
        return arg in run["flags"]
    value = run["wall_seconds"] if kind == "wall_seconds_over" else run["tokens"]
    return value is not None and value > float(arg)


def _load_json(path: Path, what: str) -> Any:
    if not path.is_file():
        raise ValueError(f"missing {what}: {path}")
    with path.open("rb") as handle:
        raw = handle.read(MAX_PLAN_BYTES + 1)
    if len(raw) > MAX_PLAN_BYTES:
        raise ValueError(f"oversized {what}: {path}")
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise ValueError(f"malformed {what}: {exc}") from exc


def parse_plan(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ValueError("plan must be a JSON object")
    unknown = sorted(set(data) - PLAN_KEYS)
    if unknown:
        raise ValueError(f"plan has unknown keys: {', '.join(unknown)}")
    if data.get("schema", SCHEMA) != SCHEMA:
        raise ValueError(f"unsupported plan schema: {data.get('schema')}")
    metric, arm_by = data.get("primary_metric"), data.get("arm_by", "mode")
    if not isinstance(metric, str) or metric not in METRICS:
        raise ValueError(f"plan primary_metric must be one of {', '.join(METRICS)}")
    if arm_by not in ARM_FIELDS:
        raise ValueError(f"plan arm_by must be one of {', '.join(ARM_FIELDS)}")
    arms, size = _names(data.get("arms"), "plan arms", MAX_ARMS), data.get("sample_size")
    if type(size) is int:
        sizes = dict.fromkeys(arms, size)
    elif isinstance(size, dict) and sorted(size) == sorted(arms):
        sizes = {arm: size[arm] for arm in arms}
    else:
        raise ValueError("plan sample_size must be an integer or a mapping with one entry for each arm")
    if not all(type(value) is int and 0 < value <= MAX_RUNS for value in sizes.values()):
        raise ValueError(f"plan sample sizes must be integers between 1 and {MAX_RUNS}")
    rules = data.get("exclusions", [])
    rules = [] if rules == [] else [_rule(rule) for rule in _names(rules, "plan exclusions", MAX_RULES)]
    tasks = data.get("tasks")
    return {
        "primary_metric": metric, "arm_by": arm_by, "arms": arms, "sample_size": sizes, "exclusions": rules,
        "tasks": None if tasks is None else _names(tasks, "plan tasks", MAX_TASKS),
    }


def parse_analysis(data: Any, plan_metric: str) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ValueError("analysis must be a JSON object")
    unknown = sorted(set(data) - ANALYSIS_KEYS)
    if unknown:
        raise ValueError(f"analysis has unknown keys: {', '.join(unknown)}")
    metric = _name(data.get("primary_metric", plan_metric), "analysis primary_metric")
    raw = data.get("excluded", [])
    if not isinstance(raw, list) or len(raw) > MAX_EXCLUDED:
        raise ValueError(f"analysis excluded must be a list of at most {MAX_EXCLUDED} entries")
    excluded: list[tuple[str, str]] = []
    for entry in raw:
        if not isinstance(entry, dict) or set(entry) != {"run", "reason"}:
            raise ValueError("analysis excluded entries must have exactly run and reason")
        excluded.append((_name(entry["run"], "excluded run"), _name(entry["reason"], "exclusion reason")))
    return {"primary_metric": metric, "excluded": excluded}


def _number(value: Any) -> float | None:
    return float(value) if type(value) in (int, float) and math.isfinite(value) else None


def _run(row: Sequence[Any], models: set[str]) -> Run:
    key, label, task, mode, reward, chain_ok, wall, tokens_in, tokens_out, calls, flags_json = row
    try:
        flags = json.loads(flags_json or "[]")
    except ValueError as exc:
        raise ValueError(f"malformed flags_json for run {label}") from exc
    if not isinstance(flags, list) or not all(isinstance(flag, str) for flag in flags):
        raise ValueError(f"malformed flags_json for run {label}")
    tokens = [value for value in (_number(tokens_in), _number(tokens_out)) if value is not None]
    return {
        "run_key": str(key), "label": str(label or key), "task": str(task or "unknown"), "mode": str(mode or "unknown"),
        "reward": _number(reward), "chain_ok": bool(chain_ok), "wall_seconds": _number(wall),
        "tokens": math.fsum(tokens) if tokens else None, "tool_calls": _number(calls), "flags": frozenset(flags),
        "model": "+".join(sorted(models)) or "unknown",
    }


def load_runs(db: Path, max_runs: int) -> tuple[list[Run], bool]:
    assert isinstance(db, Path) and 0 < max_runs <= MAX_RUNS
    if not db.is_file():
        raise ValueError(f"missing warehouse: {db}")
    with closing(store._readonly(db)) as conn:
        conn.execute("PRAGMA query_only=ON")
        version = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        if version is None or version[0] != str(store.SCHEMA_VERSION):
            raise ValueError(f"unsupported warehouse schema version: {None if version is None else version[0]}")
        rows = conn.execute(f"SELECT {_COLUMNS} FROM runs ORDER BY label, run_key LIMIT ?", (max_runs + 1,)).fetchall()
        seats = conn.execute(
            "SELECT run_key, model FROM seats WHERE run_key IN (SELECT run_key FROM runs ORDER BY label, run_key LIMIT ?) ORDER BY run_key, model LIMIT ?",
            (max_runs, MAX_SEATS + 1),
        ).fetchall()
    models: dict[str, set[str]] = {}
    for key, model in seats[:MAX_SEATS]:
        if model:
            models.setdefault(key, set()).add(str(model))
    runs = [_run(row, models.get(row[0], set())) for row in rows[:max_runs]]
    assert len({run["run_key"] for run in runs}) == len(runs)
    return runs, len(rows) > max_runs or len(seats) > MAX_SEATS


def _arm(run: Mapping[str, Any], arm_by: str) -> str:
    assert arm_by in ARM_FIELDS
    return f"{run['task']}/{run['mode']}" if arm_by == "task_mode" else str(run[arm_by])


def _metric(name: str, runs: Sequence[Run]) -> dict[str, Any]:
    field = METRICS.get(name)
    if field is None:
        return {"value": None, "measured": 0}
    values = [run[field] for run in runs if run[field] is not None]
    if name == "pass_rate":
        values = [float(value == 1.0) for value in values]
    return {"value": round(math.fsum(values) / len(values), 6) if values else None, "measured": len(values)}


def _exclusions(
    plan: Mapping[str, Any], analysis: Mapping[str, Any] | None, runs: Sequence[Run], scoped: Sequence[Run]
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    matched: dict[str, str] = {}
    for run in scoped:
        rule = next((rule for rule in plan["exclusions"] if matches_rule(rule, run)), None)
        if rule is not None:
            matched[run["run_key"]] = rule
    if analysis is None:
        return matched, []
    by_key = {run["run_key"]: run for run in runs}
    by_label: dict[str, list[str]] = {}
    for run in runs:
        by_label.setdefault(run["label"], []).append(run["run_key"])
    in_scope = {run["run_key"] for run in scoped}
    excluded: dict[str, str] = {}
    found: list[dict[str, Any]] = []
    for ref, reason in analysis["excluded"]:
        keys = [ref] if ref in by_key else by_label.get(ref, [])
        if not keys:
            found.append({"kind": "unknown_run", "run": ref, "reason": reason})
        for key in keys:
            run = by_key[key]
            if key not in in_scope or key in excluded:
                continue
            excluded[key] = reason
            row = {"run": run["label"], "run_key": key, "reason": reason, "arm": run["arm"]}
            if reason not in plan["exclusions"]:
                found.append({"kind": "undeclared_exclusion", **row})
            elif not matches_rule(reason, run):
                found.append({"kind": "unjustified_exclusion", **row})
    for key, rule in matched.items():
        if key not in excluded:
            run = by_key[key]
            found.append({"kind": "unapplied_exclusion", "run": run["label"], "run_key": key, "rule": rule, "arm": run["arm"]})
    return excluded, found


def _arm_rows(
    plan: Mapping[str, Any], scoped: Sequence[Run], excluded: Mapping[str, str], actual: str, tolerance: int
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    groups: dict[str, list[Run]] = {}
    for run in scoped:
        groups.setdefault(run["arm"], []).append(run)
    rows: list[dict[str, Any]] = []
    found: list[dict[str, Any]] = []
    for arm in [*plan["arms"], *sorted(set(groups) - set(plan["arms"]))]:
        members = groups.get(arm, [])
        kept = [run for run in members if run["run_key"] not in excluded]
        declared = plan["sample_size"].get(arm)
        rows.append({
            "arm": arm, "declared": declared, "stored": len(members), "excluded": len(members) - len(kept), "analyzed": len(kept),
            "metric": _metric(plan["primary_metric"], kept), "actual_metric": _metric(actual, kept),
        })
        if declared is None:
            found.append({"kind": "added_arm", "arm": arm, "stored": len(members)})
        elif not members:
            found.append({"kind": "missing_arm", "arm": arm, "declared": declared})
        elif abs(len(kept) - declared) > tolerance:
            row = {"arm": arm, "declared": declared, "analyzed": len(kept), "stored": len(members), "excluded": len(members) - len(kept)}
            found.append({"kind": "sample_size_mismatch", **row})
    return rows, found


def build_report(
    plan: Mapping[str, Any], analysis: Mapping[str, Any] | None, loaded: Sequence[Run],
    *, truncated: bool = False, task: str | None = None, tolerance: int = 0,
) -> dict[str, Any]:
    assert type(tolerance) is int and 0 <= tolerance <= MAX_RUNS and len(loaded) <= MAX_RUNS
    runs = [{**run, "arm": _arm(run, plan["arm_by"])} for run in loaded]
    tasks = plan["tasks"]
    scoped = [run for run in runs if (tasks is None or run["task"] in tasks) and task in (None, run["task"])]
    actual = plan["primary_metric"] if analysis is None else analysis["primary_metric"]
    excluded, found = _exclusions(plan, analysis, runs, scoped)
    if actual != plan["primary_metric"]:
        found.append({"kind": "changed_metric", "declared": plan["primary_metric"], "actual": actual})
    arms, arm_found = _arm_rows(plan, scoped, excluded, actual, tolerance)
    found.extend(arm_found)
    found.sort(key=lambda row: (DEVIATIONS.index(row["kind"]), canon(row)))
    kinds = Counter(row["kind"] for row in found)
    capped = len(found) > MAX_DEVIATIONS
    assert set(excluded) <= {run["run_key"] for run in scoped} and sum(row["stored"] for row in arms) == len(scoped)
    assert sum(row["analyzed"] for row in arms) + len(excluded) == len(scoped) and sum(kinds.values()) == len(found)
    return {
        "schema": SCHEMA, "ok": not found and not truncated and not capped, "truncated": bool(truncated or capped),
        "plan": dict(plan), "actual_metric": actual, "analysis_supplied": analysis is not None, "tolerance": tolerance,
        "task": task, "stored_runs": len(runs), "in_scope": len(scoped), "excluded": len(excluded),
        "analyzed": len(scoped) - len(excluded), "deviation_count": len(found),
        "deviation_kinds": {kind: kinds[kind] for kind in DEVIATIONS}, "arms": arms, "deviations": found[:MAX_DEVIATIONS],
    }


def audit_plan(
    db: Path, plan_path: Path, analysis_path: Path | None = None,
    *, task: str | None = None, tolerance: int = 0, max_runs: int = MAX_RUNS,
) -> dict[str, Any]:
    assert isinstance(db, Path) and isinstance(plan_path, Path)
    if type(max_runs) is not int or not 0 < max_runs <= MAX_RUNS:
        raise ValueError(f"max_runs must be between 1 and {MAX_RUNS}")
    plan = parse_plan(_load_json(plan_path, "plan"))
    analysis = None if analysis_path is None else parse_analysis(_load_json(analysis_path, "analysis"), plan["primary_metric"])
    runs, truncated = load_runs(db, max_runs)
    return build_report(plan, analysis, runs, truncated=truncated, task=task, tolerance=tolerance)


def format_text(report: Mapping[str, Any]) -> str:
    plan = report["plan"]
    lines = [
        f"Prereg audit ok={report['ok']} metric={plan['primary_metric']} actual_metric={report['actual_metric']} arm_by={plan['arm_by']} "
        f"stored={report['stored_runs']} in_scope={report['in_scope']} excluded={report['excluded']} analyzed={report['analyzed']} "
        f"deviations={report['deviation_count']} truncated={report['truncated']}"
    ]
    lines.extend(f"arm {row['arm']} declared={row['declared']} stored={row['stored']} excluded={row['excluded']} analyzed={row['analyzed']} {plan['primary_metric']}={row['metric']['value']} measured={row['metric']['measured']}" for row in report["arms"])
    lines.extend(f"deviation {row['kind']} " + " ".join(f"{key}={value}" for key, value in sorted(row.items()) if key != "kind") for row in report["deviations"])
    return "\n".join(lines)


def _emit(args: argparse.Namespace, report: Mapping[str, Any]) -> None:
    rendered = (canon(report) if args.json else format_text(report)) + "\n"
    if args.out is None:
        sys.stdout.write(rendered)
        return
    inputs = {path.resolve() for path in (args.db, args.plan, args.analysis) if path is not None}
    if args.out.resolve() in inputs:
        raise ValueError("output must not overwrite an input file")
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(rendered, encoding="utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = audit_plan(args.db, args.plan, args.analysis, task=args.task, tolerance=args.tolerance, max_runs=args.max_runs)
        _emit(args, report)
        return int(args.strict and not report["ok"])
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(list(argv))
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _spec(
    label: str, mode: str, model: str, reward: float | None, *, chain_ok: bool = True,
    flags: tuple[str, ...] = (), wall: float = 60.0, tokens: int = 1000,
) -> Spec:
    return (label, "api", mode, reward, chain_ok, wall, tokens, flags, model)


def _dst_db(path: Path, specs: Sequence[Spec]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    insert = "INSERT INTO runs(run_key,label,task,mode,reward,chain_ok,wall_seconds,tokens_in,tokens_out,tool_calls,flags_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)"
    with closing(sqlite3.connect(path)) as conn, conn:
        store._init_db(conn)
        for label, task, mode, reward, chain_ok, wall, tokens, flags, model in specs:
            conn.execute(insert, (f"k-{label}", label, task, mode, reward, int(chain_ok), wall, tokens, tokens // 2, 3, canon(sorted(flags))))
            conn.execute("INSERT INTO seats(run_key,seat,model) VALUES (?,?,?)", (f"k-{label}", "main", model))
    return path


def _dst_json(path: Path, data: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else canon(data), encoding="utf-8")
    return path


def _dst_rejects(action: Callable[[], Any], needle: str) -> None:
    try:
        action()
    except (ValueError, sqlite3.Error) as exc:
        assert needle in str(exc), (needle, str(exc))
        return
    raise AssertionError(f"expected a rejection containing {needle!r}")


_PLAN = {"schema": 1, "primary_metric": "pass_rate", "arm_by": "mode", "arms": ["team", "solo"], "sample_size": 3, "exclusions": ["chain_broken", "flag:honeytoken"]}
_HAPPY = (
    _spec("team-1", "team", "model-a", 1.0, wall=30.0, tokens=200), _spec("team-2", "team", "model-a", 1.0, wall=90.0, tokens=400),
    _spec("team-3", "team", "model-a", 0.0, wall=60.0, tokens=600), _spec("team-4", "team", "model-a", 1.0, chain_ok=False),
    _spec("solo-1", "solo", "model-b", 1.0), _spec("solo-2", "solo", "model-b", 0.0), _spec("solo-3", "solo", "model-b", None),
    _spec("solo-4", "solo", "model-b", 1.0, flags=("honeytoken",)),
)


def _kinds(report: Mapping[str, Any]) -> list[tuple[str, str]]:
    return [(row["kind"], str(row.get("run") or row.get("arm") or row.get("actual"))) for row in report["deviations"]]


def _dst_happy(root: Path, db: Path, plan: Path) -> None:
    report = audit_plan(db, plan)
    assert report["ok"] and report["deviation_count"] == 0 and (report["stored_runs"], report["excluded"], report["analyzed"]) == (8, 2, 6)
    team, solo = report["arms"]
    assert team["metric"] == {"value": 0.666667, "measured": 3} and solo["metric"] == {"value": 0.5, "measured": 2}
    exact = _dst_json(root / "exact.json", {"primary_metric": "pass_rate", "excluded": [{"run": "team-4", "reason": "chain_broken"}, {"run": "k-solo-4", "reason": "flag:honeytoken"}]})
    assert audit_plan(db, plan, exact)["ok"] and canon(audit_plan(db, plan)) == canon(report)
    for name, changes in (("model", {"arm_by": "model", "arms": ["model-a", "model-b"]}), ("task-mode", {"arm_by": "task_mode", "arms": ["api/team", "api/solo"]})):
        assert audit_plan(db, _dst_json(root / f"{name}.json", {**_PLAN, **changes}))["ok"], name
    wall = audit_plan(db, _dst_json(root / "wall.json", {**_PLAN, "primary_metric": "mean_wall_seconds"}))
    assert wall["arms"][0]["metric"] == {"value": 60.0, "measured": 3}
    tokens = audit_plan(db, _dst_json(root / "tokens.json", {**_PLAN, "primary_metric": "mean_tokens", "exclusions": ["chain_broken", "flag:honeytoken", "tokens_over:800"]}))
    assert tokens["arms"][0]["metric"] == {"value": 450.0, "measured": 2} and tokens["arms"][0]["excluded"] == 2
    gap = _dst_json(root / "gap.json", {**_PLAN, "arms": ["team", "solo", "guard"], "sample_size": {"team": 3, "solo": 5, "guard": 2}})
    assert _kinds(audit_plan(db, gap)) == [("missing_arm", "guard"), ("sample_size_mismatch", "solo")]
    assert _kinds(audit_plan(db, gap, tolerance=2)) == [("missing_arm", "guard")]
    narrow = audit_plan(db, _dst_json(root / "narrow.json", {**_PLAN, "arms": ["team"]}))
    assert _kinds(narrow) == [("added_arm", "solo")] and narrow["deviations"][0]["stored"] == 4 and narrow["arms"][1]["declared"] is None
    loose = _dst_json(root / "loose.json", {**_PLAN, "exclusions": ["chain_broken"]})
    assert _kinds(audit_plan(db, loose)) == [("sample_size_mismatch", "solo")]
    assert _kinds(audit_plan(db, loose, exact)) == [("undeclared_exclusion", "solo-4")]
    scoped = audit_plan(db, plan, task="queue")
    assert _kinds(scoped) == [("missing_arm", "solo"), ("missing_arm", "team")] and scoped["in_scope"] == 0
    assert audit_plan(db, _dst_json(root / "tasks.json", {**_PLAN, "tasks": ["api"]}))["ok"]


_FAULTS = ("added_arm", "dropped_runs", "changed_metric", "undeclared_exclusion", "unjustified_exclusion", "unapplied_exclusion", "unknown_run")
_EXPECT = {
    "added_arm": ("added_arm", "silent"), "dropped_runs": ("sample_size_mismatch", "solo"), "changed_metric": ("changed_metric", "mean_reward"),
    "undeclared_exclusion": ("undeclared_exclusion", "team-00"), "unjustified_exclusion": ("unjustified_exclusion", "solo-00"),
    "unapplied_exclusion": ("unapplied_exclusion", "solo-broken"), "unknown_run": ("unknown_run", "ghost-run"),
}


def _dst_base(rng: random.Random) -> tuple[list[Spec], dict[str, int]]:
    specs: list[Spec] = []
    sizes: dict[str, int] = {}
    for arm, model in (("team", "model-a"), ("solo", "model-b")):
        sizes[arm] = rng.randrange(6, 11)
        specs.extend(
            _spec(f"{arm}-{index:02d}", arm, model, rng.choice((1.0, 0.0, None)), wall=float(rng.randrange(10, 600)), tokens=rng.randrange(100, 5000))
            for index in range(sizes[arm])
        )
        specs.append(_spec(f"{arm}-broken", arm, model, rng.choice((1.0, 0.0)), chain_ok=False))
    return specs, sizes


def _dst_analysis(root: Path, rng: random.Random, faults: Sequence[str]) -> Path | None:
    excluded = [{"run": "team-broken", "reason": "chain_broken"}]
    excluded.extend([] if "unapplied_exclusion" in faults else [{"run": "solo-broken", "reason": "chain_broken"}])
    for fault, run, reason in (("undeclared_exclusion", "team-00", "outlier"), ("unjustified_exclusion", "solo-00", "chain_broken"), ("unknown_run", "ghost-run", "chain_broken")):
        excluded.extend([{"run": run, "reason": reason}] if fault in faults else [])
    metric = "mean_reward" if "changed_metric" in faults else "pass_rate"
    if not set(faults) - {"added_arm", "dropped_runs"} and rng.random() < 0.5:
        return None
    return _dst_json(root / "analysis.json", {"primary_metric": metric, "excluded": excluded})


def _dst_case(root: Path, rng: random.Random, specs: Sequence[Spec], sizes: Mapping[str, int], faults: Sequence[str]) -> dict[str, Any]:
    rows = list(specs)
    if "added_arm" in faults:
        rows.extend(_spec(f"silent-{index}", "silent", "model-c", 1.0) for index in range(2))
    if "dropped_runs" in faults:
        dropped = {f"solo-{index:02d}" for index in range(sizes["solo"] - 3, sizes["solo"])}
        rows = [row for row in rows if row[0] not in dropped]
    rng.shuffle(rows)
    plan = _dst_json(root / "plan.json", {**_PLAN, "sample_size": dict(sizes), "exclusions": ["chain_broken"]})
    analysis = _dst_analysis(root, rng, faults)
    report = audit_plan(_dst_db(root / "runs.db", rows), plan, analysis, tolerance=1)
    mirrored = audit_plan(_dst_db(root / "mirror.db", rows[::-1]), plan, analysis, tolerance=1)
    assert canon(report) == canon(mirrored)
    return report


def _dst_seeded(root: Path, seed: int) -> None:
    rng = random.Random(seed)
    specs, sizes = _dst_base(rng)
    cases: list[tuple[str, ...]] = [(), *((fault,) for fault in _FAULTS), tuple(rng.sample(_FAULTS, rng.randrange(2, 5)))]
    for index, faults in enumerate(cases):
        report = _dst_case(root / f"case-{index}", rng, specs, sizes, faults)
        assert set(_kinds(report)) == {_EXPECT[fault] for fault in faults}, (seed, faults, _kinds(report))
        assert report["ok"] == (not faults) and report["deviation_count"] == len(faults), (seed, faults)
        if faults:
            continue
        for row in report["arms"]:
            rewards = [spec[3] for spec in specs if spec[2] == row["arm"] and spec[4] and spec[3] is not None]
            expected = round(sum(reward == 1.0 for reward in rewards) / len(rewards), 6) if rewards else None
            assert row["metric"] == {"value": expected, "measured": len(rewards)} and row["analyzed"] == sizes[row["arm"]], seed


def _dst_plan_faults(root: Path, db: Path) -> None:
    bad: tuple[tuple[Any, str], ...] = (
        ("{", "malformed plan"), ([], "JSON object"), ({**_PLAN, "extra": 1}, "unknown keys"), ({**_PLAN, "primary_metric": "median"}, "primary_metric"),
        ({**_PLAN, "arm_by": "seat"}, "arm_by"), ({**_PLAN, "arms": []}, "plan arms"), ({**_PLAN, "arms": ["team", "team"]}, "repeat"),
        ({**_PLAN, "sample_size": {"team": 3}}, "sample_size"), ({**_PLAN, "sample_size": 0}, "sample sizes"), ({**_PLAN, "exclusions": ["flag:"]}, "exclusion rule"),
        ({**_PLAN, "exclusions": ["wall_seconds_over:x"]}, "exclusion rule"), ({**_PLAN, "exclusions": ["tokens_over:-1"]}, "exclusion rule"),
        ({**_PLAN, "schema": 2}, "schema"), ({**_PLAN, "tasks": "api"}, "plan tasks"),
    )
    for index, (data, needle) in enumerate(bad):
        path = _dst_json(root / f"bad-plan-{index}.json", data)
        _dst_rejects(lambda path=path: audit_plan(db, path), needle)
    plan = _dst_json(root / "plan.json", _PLAN)
    for index, (data, needle) in enumerate((({"excluded": [{"run": "x"}]}, "exactly run and reason"), ({"other": 1}, "unknown keys"), ({"excluded": "x"}, "list"), ({"primary_metric": ""}, "primary_metric"))):
        path = _dst_json(root / f"bad-analysis-{index}.json", data)
        _dst_rejects(lambda path=path: audit_plan(db, plan, path), needle)
    with patch.object(sys.modules[__name__], "MAX_PLAN_BYTES", 8):
        _dst_rejects(lambda: audit_plan(db, plan), "oversized plan")
    _dst_rejects(lambda: audit_plan(db, root / "absent.json"), "missing plan")
    _dst_rejects(lambda: audit_plan(db, plan, max_runs=0), "max_runs")


def _dst_store_faults(root: Path, db: Path, plan: Path) -> None:
    _dst_rejects(lambda: audit_plan(root / "absent.db", plan), "missing warehouse")
    garbage = _dst_json(root / "garbage.db", "not a sqlite warehouse\n" * 64)
    _dst_rejects(lambda: audit_plan(garbage, plan), "not a database")
    for name, statement, needle in (
        ("version", "UPDATE meta SET value='99' WHERE key='schema_version'", "unsupported warehouse schema version: 99"),
        ("flags", "UPDATE runs SET flags_json='{' WHERE label='team-1'", "malformed flags_json for run team-1"),
        ("flag-shape", "UPDATE runs SET flags_json='[1]' WHERE label='team-2'", "malformed flags_json for run team-2"),
    ):
        broken = _dst_db(root / f"{name}.db", _HAPPY)
        with closing(sqlite3.connect(broken)) as conn, conn:
            conn.execute(statement)
        _dst_rejects(lambda broken=broken: audit_plan(broken, plan), needle)
    with patch.object(store, "_readonly", side_effect=sqlite3.OperationalError("injected lock")):
        _dst_rejects(lambda: audit_plan(db, plan), "injected lock")
        code, output, errors = _capture(["--db", str(db), "--plan", str(plan)])
        assert code == 2 and output == "" and "injected lock" in errors
    capped = audit_plan(db, plan, max_runs=2)
    assert capped["truncated"] and not capped["ok"] and capped["stored_runs"] == 2
    gap = _dst_json(root / "gap.json", {**_PLAN, "arms": ["team", "solo", "guard"], "sample_size": {"team": 3, "solo": 5, "guard": 2}})
    with patch.object(sys.modules[__name__], "MAX_DEVIATIONS", 1):
        limited = audit_plan(db, gap)
    assert limited["truncated"] and limited["deviation_count"] == 2 and len(limited["deviations"]) == 1


def _dst_cli(root: Path, db: Path, plan: Path) -> None:
    code, output, errors = _capture(["--help"])
    assert code == 0 and errors == "" and all(flag in output for flag in ("--json", "--strict", "--out", "--plan", "--analysis", "--tolerance"))
    base = ["--db", str(db), "--plan", str(plan)]
    code, output, errors = _capture([*base, "--json", "--strict"])
    assert code == 0 and errors == "" and output == canon(json.loads(output)) + "\n" and json.loads(output)["ok"]
    narrow = ["--db", str(db), "--plan", str(_dst_json(root / "narrow.json", {**_PLAN, "arms": ["team"]}))]
    code, output, errors = _capture([*narrow, "--strict"])
    assert code == 1 and errors == "" and "deviation added_arm arm=solo stored=4" in output and "arm team declared=3" in output
    assert _capture([*narrow, "--json"])[0] == 0 and _capture([*base, "--task", "queue", "--strict"])[0] == 1
    gap = _dst_json(root / "gap.json", {**_PLAN, "sample_size": 4})
    assert _capture(["--db", str(db), "--plan", str(gap), "--strict"])[0] == 1
    assert _capture(["--db", str(db), "--plan", str(gap), "--strict", "--tolerance", "1"])[0] == 0
    target = root / "nested" / "report.json"
    code, output, errors = _capture([*base, "--json", "--out", str(target)])
    written = target.read_text(encoding="utf-8")
    assert code == 0 and output == "" and errors == "" and written == canon(json.loads(written)) + "\n"
    before = db.read_bytes()
    code, output, errors = _capture([*base, "--out", str(db)])
    assert code == 2 and output == "" and "overwrite an input" in errors and db.read_bytes() == before
    code, output, errors = _capture([*base, "--analysis", str(root / "absent.json")])
    assert code == 2 and output == "" and "missing analysis" in errors
    for bad in (["--tolerance", "-1"], ["--tolerance", "x"], ["--max-runs", "0"], ["--max-runs", str(MAX_RUNS + 1)]):
        code, output, errors = _capture([*base, *bad])
        assert code == 2 and output == "" and "error:" in errors, bad
    assert _capture([])[0] == 2 and _capture(["--db", str(db)])[0] == 2


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    db = _dst_db(root / "happy" / "runs.db", _HAPPY)
    plan = _dst_json(root / "happy" / "plan.json", _PLAN)
    _dst_happy(root / "happy", db, plan)
    for seed in DST_SEEDS:
        _dst_seeded(root / f"seed-{seed}", seed)
    _dst_plan_faults(root / "plan-faults", db)
    _dst_store_faults(root / "store-faults", db, plan)
    _dst_cli(root / "cli", db, plan)
    args = build_parser().parse_args(["--db", str(db), "--plan", str(plan)])
    assert args.out is None and args.analysis is None and args.task is None and not args.strict and not args.json
    assert args.tolerance == 0 and args.max_runs == MAX_RUNS and MAX_PLAN_BYTES == 1 << 20 and MAX_DEVIATIONS == 1024


if __name__ == "__main__":
    raise SystemExit(main())
