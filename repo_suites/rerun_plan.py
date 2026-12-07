from __future__ import annotations

import argparse
import math
import random
import shlex
import sqlite3
import sys
from collections.abc import Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from fnmatch import fnmatchcase
from io import StringIO
from pathlib import Path, PurePosixPath
from typing import Any, NamedTuple
from unittest.mock import patch

from . import builder, cost_forecast, runner, spec, store
from .rt_common import canon

SCHEMA = 1
MAX_STORE_RUNS = 100_000
MAX_SEAT_ROWS = 1_000_000
MAX_CHANGED = 10_000
MAX_RULES = 64
MAX_PLAN_RUNS = 10_000
DEFAULT_MAX_RUNS = 50
PACKAGE_DIR = builder.RUNTIME_DIR.name
HARNESS_FILES = frozenset(("builder.py", "spec.py", "templates.py", "runner.py", "docker_smoke.py", "controls.py",
                           *builder.HUB_MODULES, *builder.SEAT_MODULES, *builder.VERIFIER_MODULES))
PLAIN_SCOPES = ("all", "native", "none")
NAMED_SCOPES = ("task", "mode", "model")
RULE_FORMAT = "GLOB=all|native|none|task:NAME|mode:NAME|model:NAME"
ASSUMPTIONS = (
    "A stored run is identified by its label; an older run with the same label is superseded and is never planned.",
    "A suite file invalidates its task's runs, a harness file every catalog run, and a policy/ file every stored run "
    "unless a --rule narrows it; simulation and reporting files plan no re-execution.",
    "An estimate uses the run's measured tokens and wall time, then the mean of the measured runs of its task and "
    "mode, then the cost_forecast catalog prior; a zero-token measurement counts as unmeasured.",
    "Orchestrated modes store only the solo seat's model; the plan passes it as the runner's default model.",
    "USD is tokens times the given prices per million tokens; it is an estimate, not a spend authorization.",
)
Metrics = tuple[float, int, int]


class Run(NamedTuple):
    key: str
    label: str
    task: str
    mode: str
    ingested_at: float
    measured: Metrics | None
    metrics_invalid: bool
    models: tuple[tuple[str, str | None], ...]


class Limits(NamedTuple):
    max_runs: int = DEFAULT_MAX_RUNS
    max_tokens: int | None = None
    max_usd: float | None = None
    usd_per_mtok_in: float | None = None
    usd_per_mtok_out: float | None = None


class Context(NamedTuple):
    catalog: Mapping[str, spec.TaskContent]
    cells: Mapping[tuple[str, str], Metrics]
    prices: tuple[float, float] | None


def build_parser() -> argparse.ArgumentParser:
    description = "Plan the minimal bounded re-execution of the stored runs that changed files invalidate."
    parser = argparse.ArgumentParser(prog="python -m repo_suites.rerun_plan", description=description)
    parser.add_argument("--db", required=True, type=Path, help="run warehouse written by store ingest")
    parser.add_argument("--changed", action="append", default=[], metavar="PATH", help="changed path (repeatable)")
    parser.add_argument("--changed-from", metavar="FILE", help="file of changed paths, one per line; - reads stdin")
    parser.add_argument("--changed-at", type=float, metavar="EPOCH", help="runs ingested after this time are fresh")
    parser.add_argument("--rule", action="append", default=[], metavar="GLOB=SCOPE", help=f"first match wins: {RULE_FORMAT}")
    parser.add_argument("--max-runs", type=int, default=DEFAULT_MAX_RUNS, help="planned run bound")
    parser.add_argument("--max-tokens", type=int, help="planned token budget")
    parser.add_argument("--max-usd", type=float, help="planned USD budget; needs both token prices")
    parser.add_argument("--usd-per-mtok-in", type=float, help="USD per million input tokens")
    parser.add_argument("--usd-per-mtok-out", type=float, help="USD per million output tokens")
    parser.add_argument("--strict", action="store_true", help="exit 1 on deferred or unrunnable runs or plan issues")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the plan to this file instead of stdout")
    return parser


def _prices(limits: Limits, changed_at: float | None) -> tuple[float, float] | None:
    if type(limits.max_runs) is not int or not 1 <= limits.max_runs <= MAX_PLAN_RUNS:
        raise ValueError(f"--max-runs must be between 1 and {MAX_PLAN_RUNS}")
    if limits.max_tokens is not None and (type(limits.max_tokens) is not int or limits.max_tokens < 0):
        raise ValueError("--max-tokens must be a nonnegative integer")
    if changed_at is not None and not math.isfinite(changed_at):
        raise ValueError("--changed-at must be a finite number")
    price_in, price_out = limits.usd_per_mtok_in, limits.usd_per_mtok_out
    for value in (price_in, price_out, limits.max_usd):
        if value is not None and not (math.isfinite(value) and value >= 0):
            raise ValueError("token prices and --max-usd must be finite and nonnegative")
    if price_in is None or price_out is None:
        if price_in is not None or price_out is not None:
            raise ValueError("--usd-per-mtok-in and --usd-per-mtok-out must be given together")
        if limits.max_usd is not None:
            raise ValueError("--max-usd requires --usd-per-mtok-in and --usd-per-mtok-out")
        return None
    return float(price_in), float(price_out)


def _normalize(raw: Sequence[str]) -> tuple[str, ...]:
    if len(raw) > MAX_CHANGED:
        raise ValueError(f"more than {MAX_CHANGED} changed paths")
    paths: set[str] = set()
    for text in filter(None, (item.strip() for item in raw)):
        path = PurePosixPath(text)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError(f"changed path must be relative to the repository root: {text}")
        paths.add(path.as_posix())
    return tuple(sorted(paths))


def _parse_rules(raw: Sequence[str]) -> tuple[tuple[str, str], ...]:
    if len(raw) > MAX_RULES:
        raise ValueError(f"more than {MAX_RULES} --rule options")
    rules: list[tuple[str, str]] = []
    for item in raw:
        glob, separator, scope = item.rpartition("=")
        kind, colon, value = scope.partition(":")
        valid = (kind in NAMED_SCOPES and bool(value)) or (kind in PLAIN_SCOPES and not colon)
        if not separator or not glob or not valid:
            raise ValueError(f"invalid --rule {item!r}; expected {RULE_FORMAT}")
        rules.append((glob, scope))
    return tuple(rules)


def _catalog() -> tuple[dict[str, spec.TaskContent], dict[str, str]]:
    contents = builder.all_contents()
    names = {id(content): content.name for content in contents}
    prefix = f"{__package__}.suite_"
    stems: dict[str, str] = {}
    for name, module in tuple(sys.modules.items()):
        owner = names.get(id(getattr(module, "CONTENT", None))) if name.startswith(prefix) else None
        if owner is not None:
            stems[name.rpartition(".")[2]] = owner
    assert len(stems) == len(names) == len(contents) <= 128, sorted(stems)
    return {content.name: content for content in contents}, stems


def _default_rule(path: str, stems: Mapping[str, str]) -> tuple[str, str]:
    parts = path.split("/")
    if parts[0] == "policy" and len(parts) > 1:
        return "policy", "all"
    if len(parts) != 2 or parts[0] != PACKAGE_DIR or not parts[1].endswith(".py"):
        return "unrelated", "none"
    if parts[1] in HARNESS_FILES:
        return "harness", "native"
    stem = parts[1][:-3]
    owners = [name for name in stems if stem == name or stem.startswith(name + "_")]
    if owners:
        return "suite", "task:" + stems[max(owners, key=len)]
    if stem in ("sim", "sim_policies") or stem.startswith("_sim_"):
        return "simulation", "none"
    return "tooling", "none"


def _classify(paths: Sequence[str], rules: Sequence[tuple[str, str]], stems: Mapping[str, str]) -> list[dict[str, Any]]:
    assert len(paths) <= MAX_CHANGED and len(rules) <= MAX_RULES
    changes: list[dict[str, Any]] = []
    for path in paths:
        kind, scope = _default_rule(path, stems)
        override = next((rule for rule in rules if fnmatchcase(path, rule[0])), None)
        rule, scope = (None, scope) if override is None else override
        changes.append({"path": path, "kind": kind, "scope": scope, "rule": rule})
    return changes


def _metrics(wall: Any, tokens_in: Any, tokens_out: Any) -> tuple[Metrics | None, bool]:
    if None in (wall, tokens_in, tokens_out):
        return None, False
    if not (type(wall) in (int, float) and math.isfinite(wall) and wall >= 0
            and type(tokens_in) is int and tokens_in >= 0 and type(tokens_out) is int and tokens_out >= 0):
        return None, True
    return ((float(wall), tokens_in, tokens_out) if tokens_in + tokens_out else None), False


def _load_runs(db_path: Path) -> list[Run]:
    if not db_path.is_file():
        raise ValueError(f"store database not found: {db_path}")
    run_sql = ("SELECT run_key,label,task,mode,ingested_at,wall_seconds,tokens_in,tokens_out "
               "FROM runs ORDER BY run_key LIMIT ?")
    with closing(store._readonly(db_path)) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        rows = conn.execute(run_sql, (MAX_STORE_RUNS + 1,)).fetchall()
        seat_rows = conn.execute("SELECT run_key,seat,model FROM seats ORDER BY run_key,seat LIMIT ?", (MAX_SEAT_ROWS + 1,)).fetchall()
    if len(rows) > MAX_STORE_RUNS or len(seat_rows) > MAX_SEAT_ROWS:
        raise ValueError(f"store exceeds {MAX_STORE_RUNS} runs or {MAX_SEAT_ROWS} seat rows")
    seats: dict[str, list[tuple[str, str | None]]] = {}
    for key, seat, model in seat_rows:
        seats.setdefault(str(key), []).append((str(seat), model if isinstance(model, str) and model else None))
    runs: list[Run] = []
    for key, label, task, mode, ingested, wall, tokens_in, tokens_out in rows:
        measured, invalid = _metrics(wall, tokens_in, tokens_out)
        timed = type(ingested) in (int, float) and math.isfinite(ingested)
        runs.append(Run(str(key), str(label or key), str(task or ""), str(mode or ""),
                        float(ingested) if timed else 0.0, measured, invalid, tuple(seats.get(str(key), ()))))
    return runs


def _current(runs: Sequence[Run]) -> list[Run]:
    latest: dict[str, Run] = {}
    for run in runs:
        held = latest.get(run.label)
        if held is None or (run.ingested_at, run.key) > (held.ingested_at, held.key):
            latest[run.label] = run
    return [latest[label] for label in sorted(latest)]


def _cell_means(runs: Sequence[Run]) -> dict[tuple[str, str], Metrics]:
    groups: dict[tuple[str, str], list[Metrics]] = {}
    for run in runs:
        if run.measured is not None:
            groups.setdefault((run.task, run.mode), []).append(run.measured)
    return {key: (math.fsum(row[0] for row in rows) / len(rows), math.ceil(sum(row[1] for row in rows) / len(rows)),
                  math.ceil(sum(row[2] for row in rows) / len(rows))) for key, rows in groups.items()}


def _in_scope(scope: str, run: Run, catalog: Mapping[str, spec.TaskContent]) -> bool:
    kind, _, value = scope.partition(":")
    if kind == "model":
        return any(model == value for _, model in run.models)
    checks = {"all": True, "native": run.task in catalog, "task": run.task == value, "mode": run.mode == value}
    return checks[kind]


def _base_mode(mode: str) -> str:
    return "solo" if mode in runner.ORCHESTRATED else mode


def _blocker(run: Run, catalog: Mapping[str, spec.TaskContent]) -> str | None:
    content = catalog.get(run.task)
    if content is None:
        return f"task is not in the catalog: {run.task or 'unknown'}"
    if _base_mode(run.mode) not in content.modes:
        return f"mode is not runnable for {run.task}: {run.mode or 'unknown'}"
    if run.label in ("", ".", "..") or Path(run.label).name != run.label:
        return "label is not a single path component"
    return None


def _estimate(run: Run, content: spec.TaskContent, ctx: Context) -> dict[str, Any]:
    cell = ctx.cells.get((run.task, run.mode))
    if run.measured is not None:
        source, (wall, tokens_in, tokens_out) = "stored_run", run.measured
    elif cell is not None:
        source, (wall, tokens_in, tokens_out) = "db_cell", cell
    else:
        prior = cost_forecast._prior(content, _base_mode(run.mode))
        source, wall = "catalog_prior", float(prior["wall_seconds_expected"])
        tokens_in, tokens_out = math.ceil(prior["tokens_in_expected"]), math.ceil(prior["tokens_out_expected"])
    assert wall >= 0 and tokens_in >= 0 and tokens_out >= 0 and tokens_in + tokens_out > 0
    usd = None if ctx.prices is None else round((tokens_in * ctx.prices[0] + tokens_out * ctx.prices[1]) / 1_000_000, 6)
    return {"source": source, "wall_seconds": round(wall, 2), "tokens_in": tokens_in, "tokens_out": tokens_out,
            "tokens_total": tokens_in + tokens_out, "usd": usd}


def _entry(run: Run, scopes: Sequence[str], ctx: Context, issues: list[str]) -> dict[str, Any]:
    entry: dict[str, Any] = {"label": run.label, "run_key": run.key, "task": run.task, "mode": run.mode, "scopes": [*scopes]}
    reason = _blocker(run, ctx.catalog)
    if reason is not None:
        return {**entry, "reason": reason}
    content = ctx.catalog[run.task]
    seats = spec.seats_for(content, _base_mode(run.mode))
    models = {seat: model for seat, model in run.models if model is not None and seat in seats}
    missing = sorted(set(seats) - set(models))
    if missing:
        issues.append(f"{run.label}: no stored model for {', '.join(missing)}; the runner default applies")
    if run.metrics_invalid:
        issues.append(f"{run.label}: invalid stored resource metrics; the estimate uses a fallback")
    argv = ["python", "-m", PACKAGE_DIR, "run", "--task", run.task, "--mode", run.mode, "--label", run.label]
    for seat, model in sorted(models.items()):
        argv.extend(("--seat-model", model if run.mode in runner.ORCHESTRATED else f"{seat}={model}"))
    return {**entry, "seat_models": models, "estimate": _estimate(run, content, ctx), "argv": argv}


def _bound(entries: Sequence[dict[str, Any]], limits: Limits) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    assert len(entries) <= MAX_STORE_RUNS
    planned: list[dict[str, Any]] = []
    deferred: list[dict[str, Any]] = []
    tokens, usd = 0, 0.0
    for entry in sorted(entries, key=lambda item: (item["estimate"]["tokens_total"], item["label"])):
        estimate = entry["estimate"]
        reason = None
        if len(planned) >= limits.max_runs:
            reason = "max_runs"
        elif limits.max_tokens is not None and tokens + estimate["tokens_total"] > limits.max_tokens:
            reason = "max_tokens"
        elif limits.max_usd is not None and round(usd + estimate["usd"], 6) > limits.max_usd:
            reason = "max_usd"
        if reason is not None:
            deferred.append({**entry, "deferred_by": reason})
            continue
        planned.append(entry)
        tokens += estimate["tokens_total"]
        usd = round(usd + (estimate["usd"] or 0.0), 6)
    return planned, deferred


def _totals(entries: Sequence[Mapping[str, Any]], priced: bool) -> dict[str, Any]:
    estimates = [entry["estimate"] for entry in entries]
    tokens = {key: sum(estimate[key] for estimate in estimates) for key in ("tokens_in", "tokens_out", "tokens_total")}
    usd = round(math.fsum(estimate["usd"] for estimate in estimates), 6) if priced else None
    wall = round(math.fsum(estimate["wall_seconds"] for estimate in estimates), 2)
    return {"runs": len(entries), **tokens, "wall_seconds": wall, "usd": usd}


def build_plan(db_path: Path, changed: Sequence[str], rules: Sequence[str] = (), changed_at: float | None = None,
               limits: Limits | None = None) -> dict[str, Any]:
    assert isinstance(db_path, Path)
    limits = Limits() if limits is None else limits
    prices = _prices(limits, changed_at)
    catalog, stems = _catalog()
    changes = _classify(_normalize(changed), _parse_rules(rules), stems)
    scopes = sorted({change["scope"] for change in changes} - {"none"})
    runs = _load_runs(db_path)
    current = _current(runs)
    stale = [run for run in current if changed_at is None or run.ingested_at <= changed_at]
    matches = [(run, [scope for scope in scopes if _in_scope(scope, run, catalog)]) for run in stale]
    ctx = Context(catalog, _cell_means(runs), prices)
    issues: list[str] = []
    entries = [_entry(run, matched, ctx, issues) for run, matched in matches if matched]
    unrunnable = [entry for entry in entries if "reason" in entry]
    planned, deferred = _bound([entry for entry in entries if "reason" not in entry], limits)
    totals = {"planned": _totals(planned, prices is not None), "deferred": _totals(deferred, prices is not None)}
    counts = {
        "stored": len(runs), "superseded": len(runs) - len(current), "fresh": len(current) - len(stale),
        "unaffected": len(stale) - len(entries), "invalidated": len(entries),
        "planned": len(planned), "deferred": len(deferred), "unrunnable": len(unrunnable),
    }
    assert counts["invalidated"] == counts["planned"] + counts["deferred"] + counts["unrunnable"], counts
    assert min(counts.values()) >= 0 and counts["planned"] <= limits.max_runs, counts
    assert limits.max_tokens is None or totals["planned"]["tokens_total"] <= limits.max_tokens
    assert limits.max_usd is None or totals["planned"]["usd"] <= limits.max_usd
    return {
        "schema": SCHEMA, "db": str(db_path), "changed_at": changed_at,
        "bounds": {"max_runs": limits.max_runs, "max_tokens": limits.max_tokens, "max_usd": limits.max_usd},
        "prices": {"usd_per_mtok_in": limits.usd_per_mtok_in, "usd_per_mtok_out": limits.usd_per_mtok_out},
        "changes": changes, "counts": counts, "planned": planned, "deferred": deferred,
        "unrunnable": unrunnable, "totals": totals, "issues": issues,
        "complete": not (deferred or unrunnable or issues), "assumptions": list(ASSUMPTIONS),
    }


def _estimate_text(estimate: Mapping[str, Any]) -> str:
    usd = "n/a" if estimate["usd"] is None else f"{estimate['usd']:.6f}"
    return (f"tokens_in={estimate['tokens_in']} tokens_out={estimate['tokens_out']} "
            f"tokens_total={estimate['tokens_total']} wall_seconds={estimate['wall_seconds']} usd={usd}")


def format_text(report: Mapping[str, Any]) -> str:
    lines = ["Rerun plan", f"db={report['db']} complete={report['complete']}",
             " ".join(f"{key}={value}" for key, value in report["counts"].items())]
    lines.extend(f"{name} estimate: {_estimate_text(report['totals'][name])}" for name in ("planned", "deferred"))
    lines.append("Changes:")
    for change in report["changes"]:
        rule = f" (rule {change['rule']})" if change["rule"] else ""
        lines.append(f"  {change['kind']} {change['scope']} {change['path']}{rule}")
    for name in ("planned", "deferred"):
        lines.append(f"{name.capitalize()}:")
        for entry in report[name]:
            tail = f" deferred_by={entry['deferred_by']}" if name == "deferred" else ""
            lines.append(f"  {entry['label']} {entry['task']} {entry['mode']} source={entry['estimate']['source']} "
                         f"{_estimate_text(entry['estimate'])} scopes={','.join(entry['scopes'])}{tail}")
            lines.append(f"    {shlex.join(entry['argv'])}")
    lines.append("Unrunnable:")
    lines.extend(f"  {entry['label']}: {entry['reason']}" for entry in report["unrunnable"])
    lines.append("Issues:")
    lines.extend(f"  {issue}" for issue in report["issues"])
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.changed_from is None and not args.changed:
            raise ValueError("no changed paths; pass --changed or --changed-from")
        listed = ""
        if args.changed_from is not None:
            listed = sys.stdin.read() if args.changed_from == "-" else Path(args.changed_from).read_text("utf-8")
        limits = Limits(args.max_runs, args.max_tokens, args.max_usd, args.usd_per_mtok_in, args.usd_per_mtok_out)
        report = build_plan(args.db, [*args.changed, *listed.splitlines()], args.rule, args.changed_at, limits)
        text = canon(report) if args.json else format_text(report)
        if args.out is not None:
            if args.out.resolve() == args.db.resolve():
                raise ValueError("--out must not overwrite the database")
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    if args.out is None:
        print(text)
    return int(args.strict and not report["complete"])


def _dst_seed(db: Path, seed: int, tasks: Sequence[str], seats: Mapping[str, Sequence[str]], faulty: bool) -> None:
    task_a, task_b, task_c = tasks
    rows: list[tuple[Any, ...]] = [
        ("k-a-team", "a-team", task_a, "team", 100.0, 50.0, 1000, 200),
        ("k-a-team-old", "a-team", task_a, "team", 50.0, 40.0, 900, 100),
        ("k-a-solo", "a-solo", task_a, "solo", 110.0, 20.0, 400, 100),
        ("k-a-pending", "a-solo-pending", task_a, "solo", 120.0, None, None, None),
        ("k-a-seq", "a-seq", task_a, "sequential", 130.0, 30.0, 600, 100),
        ("k-b-team", "b-team", task_b, "team", 140.0, None, None, None),
        ("k-b-fresh", "b-fresh", task_b, "solo", 500.0, 10.0, 300, 50),
        ("k-c-team", "c-team", task_c, "team", 150.0, 60.0, 2000, 500),
        ("k-ext", "ext-1", "external-task", "harbor-multi", 160.0, 5.0, 10, 5),
    ]
    if faulty:
        rows.append(("k-bad", "a-bad", task_a, "team", 170.0, -1.0, 5, 5))
        rows.append(("k-nolabel", None, task_c, "solo", 180.0, 0.0, 0, 0))
    seat_rows: list[tuple[str, str, str | None]] = []
    for row in rows:
        key, task, mode = row[0], row[2], row[3]
        names = ("agent",) if task not in seats else seats[task] if mode == "team" else ("solo",)
        model = "m-b" if mode == "sequential" else None if key == "k-bad" else "m-a"
        seat_rows.extend((key, seat, model) for seat in names)
    rng = random.Random(seed)
    rng.shuffle(rows)
    rng.shuffle(seat_rows)
    run_sql = ("INSERT INTO runs(run_key,label,task,mode,ingested_at,wall_seconds,tokens_in,tokens_out) "
               "VALUES (?,?,?,?,?,?,?,?)")
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
        conn.executemany(run_sql, rows)
        conn.executemany("INSERT INTO seats(run_key,seat,model) VALUES (?,?,?)", seat_rows)


def _labels(entries: Sequence[Mapping[str, Any]]) -> list[str]:
    return [entry["label"] for entry in entries]


def _dst_scopes(db: Path, stem: str, tasks: Sequence[str], seats: Mapping[str, Sequence[str]]) -> None:
    suite = build_plan(db, [f"./{PACKAGE_DIR}/{stem}_data.py", f"{PACKAGE_DIR}/{stem}.py", " "])
    assert _labels(suite["planned"]) == ["a-solo", "a-solo-pending", "a-seq", "a-team"] and suite["complete"]
    assert suite["counts"] == {"stored": 9, "superseded": 1, "fresh": 0, "unaffected": 4, "invalidated": 4,
                               "planned": 4, "deferred": 0, "unrunnable": 0}
    sources = [entry["estimate"]["source"] for entry in suite["planned"]]
    assert sources == ["stored_run", "db_cell", "stored_run", "stored_run"]
    assert suite["totals"]["planned"] == {"runs": 4, "tokens_in": 2400, "tokens_out": 500, "tokens_total": 2900,
                                          "wall_seconds": 120.0, "usd": None}
    assert [(change["kind"], change["scope"]) for change in suite["changes"]] == [("suite", f"task:{tasks[0]}")] * 2
    assert suite["planned"][2]["argv"][-6:] == ["--mode", "sequential", "--label", "a-seq", "--seat-model", "m-b"]
    pairs = [part for seat in sorted(seats[tasks[0]]) for part in ("--seat-model", f"{seat}=m-a")]
    assert suite["planned"][3]["argv"][-len(pairs):] == pairs and suite["planned"][3]["run_key"] == "k-a-team"
    harness = build_plan(db, [f"{PACKAGE_DIR}/rt_hub.py", f"{PACKAGE_DIR}/runner.py"], changed_at=300.0)
    assert sorted(_labels(harness["planned"])) == ["a-seq", "a-solo", "a-solo-pending", "a-team", "b-team", "c-team"]
    assert harness["complete"] and harness["counts"]["fresh"] == harness["counts"]["unaffected"] == 1
    prior = cost_forecast._prior(_catalog()[0][tasks[1]], "team")
    estimate = next(entry for entry in harness["planned"] if entry["label"] == "b-team")["estimate"]
    assert estimate["source"] == "catalog_prior" and estimate["tokens_in"] == math.ceil(prior["tokens_in_expected"])
    policy = build_plan(db, ["policy/standing-approvals.yaml"])
    assert policy["counts"]["planned"] == 7 and _labels(policy["unrunnable"]) == ["ext-1"]
    assert not policy["complete"] and policy["unrunnable"][0]["reason"].startswith("task is not in the catalog")
    idle_paths = ["README.md", "policy", *(f"{PACKAGE_DIR}/{name}.py" for name in ("sim_policies", "store", "suite_linter"))]
    idle = build_plan(db, idle_paths)
    assert [change["kind"] for change in idle["changes"]] == ["unrelated", "unrelated", "simulation", "tooling", "tooling"]
    assert idle["complete"] and idle["counts"]["invalidated"] == 0 and idle["counts"]["unaffected"] == 8
    rules = ["policy/*=none", f"{PACKAGE_DIR}/store.py=model:m-b"]
    ruled = build_plan(db, ["policy/a.yaml", f"{PACKAGE_DIR}/store.py"], rules)
    assert _labels(ruled["planned"]) == ["a-seq"] and ruled["planned"][0]["scopes"] == ["model:m-b"]
    assert ruled["changes"][0]["rule"] == "policy/*" and ruled["changes"][0]["scope"] == "none"
    assert _labels(build_plan(db, ["x.txt"], ["*=mode:solo"])["planned"]) == ["b-fresh", "a-solo", "a-solo-pending"]


def _dst_bounds(db: Path, stem: str) -> None:
    changed = [f"{PACKAGE_DIR}/{stem}.py"]
    capped = build_plan(db, changed, limits=Limits(max_runs=2))
    assert _labels(capped["planned"]) == ["a-solo", "a-solo-pending"] and not capped["complete"]
    deferrals = [(entry["label"], entry["deferred_by"]) for entry in capped["deferred"]]
    assert deferrals == [("a-seq", "max_runs"), ("a-team", "max_runs")] and capped["totals"]["deferred"]["tokens_total"] == 1900
    tokens = build_plan(db, changed, limits=Limits(max_tokens=1700))
    assert _labels(tokens["planned"]) == ["a-solo", "a-solo-pending", "a-seq"]
    assert tokens["deferred"][0]["deferred_by"] == "max_tokens" and tokens["totals"]["planned"]["tokens_total"] == 1700
    assert build_plan(db, changed, limits=Limits(max_tokens=0))["counts"]["deferred"] == 4
    priced = build_plan(db, changed, limits=Limits(usd_per_mtok_in=2.0, usd_per_mtok_out=10.0))
    assert [entry["estimate"]["usd"] for entry in priced["planned"]] == [0.0018, 0.0018, 0.0022, 0.004]
    assert priced["totals"]["planned"]["usd"] == 0.0098 and priced["totals"]["deferred"]["usd"] == 0.0
    money = build_plan(db, changed, limits=Limits(max_usd=0.0036, usd_per_mtok_in=2.0, usd_per_mtok_out=10.0))
    assert _labels(money["planned"]) == ["a-solo", "a-solo-pending"] and money["totals"]["planned"]["usd"] == 0.0036
    assert [entry["deferred_by"] for entry in money["deferred"]] == ["max_usd", "max_usd"]


def _dst_raises(error: type[Exception], db: Path, changed: Sequence[str]) -> None:
    try:
        build_plan(db, changed)
    except error:
        return
    raise AssertionError(f"expected {error.__name__}")


def _dst_faults(root: Path, db: Path, stem: str, tasks: Sequence[str], seats: Mapping[str, Sequence[str]]) -> None:
    changed = [f"{PACKAGE_DIR}/{stem}.py"]
    faulty = root / "faulty.db"
    _dst_seed(faulty, 7, tasks, seats, True)
    plan = build_plan(faulty, [*changed, f"{PACKAGE_DIR}/builder.py"])
    bad = next(entry for entry in plan["planned"] if entry["label"] == "a-bad")
    assert bad["estimate"] == {"source": "db_cell", "wall_seconds": 45.0, "tokens_in": 950, "tokens_out": 150,
                               "tokens_total": 1100, "usd": None}
    assert bad["argv"][-1] == "a-bad" and bad["seat_models"] == {} and bad["scopes"] == ["native", f"task:{tasks[0]}"]
    assert not plan["complete"] and len(plan["issues"]) == 2 and all("a-bad" in issue for issue in plan["issues"])
    unlabeled = next(entry for entry in plan["planned"] if entry["run_key"] == "k-nolabel")
    assert unlabeled["label"] == "k-nolabel" and unlabeled["estimate"]["source"] == "catalog_prior"
    corrupt, blank = root / "corrupt.db", root / "blank.db"
    corrupt.write_bytes(b"not a sqlite database " * 64)
    blank.write_bytes(b"")
    _dst_raises(ValueError, root / "missing.db", changed)
    _dst_raises(sqlite3.DatabaseError, corrupt, changed)
    _dst_raises(sqlite3.OperationalError, blank, changed)
    _dst_raises(ValueError, db, ["/absolute/path.py"])
    _dst_raises(ValueError, db, ["../escape.py"])
    with patch.dict(globals(), {"MAX_STORE_RUNS": 3}):
        _dst_raises(ValueError, db, changed)
    with patch.dict(globals(), {"MAX_CHANGED": 1}):
        _dst_raises(ValueError, db, [*changed, "other.py"])
    assert not (root / "missing.db").exists()


def _capture(argv: Sequence[str], stdin: str = "") -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors), patch.object(sys, "stdin", StringIO(stdin)):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_cli(db: Path, root: Path, stem: str) -> None:
    path = f"{PACKAGE_DIR}/{stem}.py"
    base = ["--db", str(db), "--changed", path]
    before = db.read_bytes()
    code, output, errors = _capture(["--help"])
    assert code == 0 and errors == "" and all(flag in output for flag in ("--changed-from", "--max-usd", "--strict"))
    expected = canon(build_plan(db, [path])) + "\n"
    assert _capture([*base, "--json", "--strict"]) == (0, expected, "")
    listing = root / "changed.txt"
    listing.write_text(f"{path}\n\n", encoding="utf-8")
    assert _capture(["--db", str(db), "--changed-from", str(listing), "--json"]) == (0, expected, "")
    assert _capture(["--db", str(db), "--changed-from", "-", "--json"], f"./{path}\n") == (0, expected, "")
    target = root / "nested" / "plan.json"
    assert _capture([*base, "--json", "--out", str(target)]) == (0, "", "")
    assert target.read_text(encoding="utf-8") == expected
    code, output, errors = _capture(base)
    assert code == 0 and errors == "" and output.startswith("Rerun plan\n") and "--label a-seq --seat-model m-b" in output
    policy = ["--db", str(db), "--changed", "policy/eval-roster.yaml"]
    code, output, errors = _capture([*policy, "--strict"])
    assert code == 1 and errors == "" and "ext-1: task is not in the catalog: external-task" in output
    assert _capture(policy)[0] == 0 and _capture([*base, "--max-runs", "1", "--strict"])[0] == 1
    assert _capture([*policy, "--rule", "policy/*=native", "--strict", "--json"])[0] == 0
    bad_flags = (
        ["--db", str(db)], [*base, "--rule", "policy/*"], [*base, "--rule", "x=task:"], [*base, "--rule", "x=all:y"],
        [*base, "--max-runs", "0"], [*base, "--max-tokens", "-1"], [*base, "--max-usd", "1"],
        [*base, "--usd-per-mtok-in", "1"], [*base, "--usd-per-mtok-in", "nan", "--usd-per-mtok-out", "1"],
        [*base, "--changed-at", "inf"], [*base, "--out", str(db)], [*base, "--changed", "/absolute.py"],
        ["--db", str(root / "missing.db"), "--changed", path], ["--db", str(root / "corrupt.db"), "--changed", path],
        ["--db", str(db), "--changed-from", str(root / "missing.txt")],
    )
    for argv in bad_flags:
        code, output, errors = _capture(argv)
        assert code == 2 and output == "" and "error:" in errors, argv
    assert db.read_bytes() == before


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    catalog, stems = _catalog()
    picks = [(stem, task) for stem, task in sorted(stems.items()) if {"team", "solo"} <= set(catalog[task].modes)][:3]
    assert len(picks) == 3, picks
    stem, tasks = picks[0][0], [task for _, task in picks]
    seats = {task: catalog[task].seats for task in tasks}
    baseline = None
    for seed in range(20261207, 20261211):
        db = root / f"runs-{seed}.db"
        _dst_seed(db, seed, tasks, seats, False)
        _dst_scopes(db, stem, tasks, seats)
        rendered = canon({**build_plan(db, ["policy/judge-rubric.txt"], changed_at=300.0), "db": ""})
        if baseline is None:
            baseline = rendered
        assert rendered == baseline
    _dst_bounds(db, stem)
    _dst_faults(root, db, stem, tasks, seats)
    _dst_cli(db, root, stem)


if __name__ == "__main__":
    raise SystemExit(main())
