from __future__ import annotations

import argparse
import json
import math
import random
import sqlite3
from collections import Counter
from collections.abc import Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import Any

from . import store
from .rt_common import canon

SCHEMA = 1
MAX_RUNS = 10_000
MAX_SEATS = 64
MAX_CHECKPOINTS = 32
MAX_CHECKPOINT = 1_000_000
MAX_FAILURE_BYTES = 65_536
DEFAULT_CHECKPOINTS = (10, 25, 50, 100, 200)
TIMEOUT_REASONS = frozenset({"timeout", "agenttimeout", "agenttimeouterror", "agenttimedout"})
BUDGET_REASONS = frozenset({
    "budget", "budgetstop", "budgetexhausted", "budgetexceeded", "budgetexceedederror",
    "trialbudgetexhausted", "trialbudgetexhaustederror", "tokenbudgetexhausted",
    "tokenbudgetexceeded", "stepbudgetexhausted", "costbudgetexhausted",
})


@dataclass(frozen=True)
class Observation:
    steps: int
    seconds: float
    outcome: str

    @property
    def solved(self) -> bool:
        return self.outcome == "solved"


Group = tuple[str, str, tuple[str, ...]]
Effort = int | float


def _checkpoint(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected an integer step checkpoint") from exc
    if not 0 <= value <= MAX_CHECKPOINT:
        raise argparse.ArgumentTypeError(f"step checkpoint must be in 0..{MAX_CHECKPOINT}")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.survival_curve",
        description="Fit Kaplan-Meier curves to stored run tool-call steps and wall seconds.",
    )
    parser.add_argument("--db", required=True, type=Path, help="read-only repo_suites store")
    parser.add_argument("--task", "--suite", dest="task", help="only this suite task")
    parser.add_argument("--mode", help="only this execution mode")
    parser.add_argument("--model", help="only rosters containing this model")
    parser.add_argument("--checkpoints", nargs="+", type=_checkpoint, default=DEFAULT_CHECKPOINTS,
                        metavar="STEP", help="step checkpoints (default: 10 25 50 100 200)")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 on excluded rows or no measured runs")
    parser.add_argument("--out", type=Path, help="write the report instead of printing it")
    return parser


def _checkpoints(values: Sequence[int]) -> tuple[int, ...]:
    if not 1 <= len(values) <= MAX_CHECKPOINTS:
        raise ValueError(f"provide 1..{MAX_CHECKPOINTS} step checkpoints")
    if any(type(value) is not int or not 0 <= value <= MAX_CHECKPOINT for value in values):
        raise ValueError(f"step checkpoints must be integers in 0..{MAX_CHECKPOINT}")
    return tuple(sorted(set(values)))


def _fit(observations: Sequence[tuple[Effort, bool]]) -> dict[str, Any]:
    assert 0 < len(observations) <= MAX_RUNS
    totals: Counter[Effort] = Counter()
    events: Counter[Effort] = Counter()
    for effort, solved in observations:
        assert math.isfinite(effort) and effort >= 0 and type(solved) is bool
        totals[effort] += 1
        events[effort] += int(solved)
    risk = len(observations)
    survival = 1.0
    median = None
    points = []
    for effort, count in sorted(totals.items()):
        solved = events[effort]
        assert 0 <= solved <= count <= risk
        previous = survival
        survival *= (risk - solved) / risk
        assert 0 <= survival <= previous <= 1
        if median is None and (survival <= 0.5 or math.isclose(survival, 0.5, rel_tol=1e-14)):
            median = effort
        points.append({
            "effort": effort, "at_risk": risk, "solved": solved, "censored": count - solved,
            "survival": survival, "solve_probability": 1.0 - survival,
        })
        risk -= count
    assert risk == 0
    return {"median": median, "max_observed": points[-1]["effort"], "curve": points}


def _step_probabilities(fit: dict[str, Any], checkpoints: Sequence[int]) -> list[dict[str, Any]]:
    assert 0 < len(checkpoints) <= MAX_CHECKPOINTS
    points = fit["curve"]
    index = 0
    probability = 0.0
    output = []
    for checkpoint in checkpoints:
        for _ in range(index, len(points)):
            if points[index]["effort"] > checkpoint:
                break
            probability = points[index]["solve_probability"]
            index += 1
        supported = checkpoint <= fit["max_observed"] or probability == 1.0
        output.append({"steps": checkpoint, "solve_probability": probability if supported else None})
    return output


def _outcome(reward: Any, failures_json: Any) -> str:
    if not isinstance(failures_json, str) or len(failures_json) > MAX_FAILURE_BYTES:
        raise ValueError("invalid failures_json")
    failures = json.loads(failures_json)
    if not isinstance(failures, list) or any(not isinstance(item, str) for item in failures):
        raise ValueError("invalid failure list")
    stops = set()
    for failure in failures:
        exception, separator, kind = failure.lower().strip().partition(":")
        reason = kind if separator and exception == "exception" else failure.lower()
        normalized = "".join(char for char in reason if char.isalnum())
        if normalized in TIMEOUT_REASONS:
            stops.add("timeout")
        elif normalized in BUDGET_REASONS:
            stops.add("budget")
        elif separator and exception == "exception":
            raise ValueError("non-censoring exception")
    if reward is not None and (type(reward) not in (float, int) or not math.isfinite(reward) or not 0 <= reward <= 1):
        raise ValueError("invalid reward")
    if stops:
        if len(stops) != 1 or reward == 1:
            raise ValueError("conflicting stop evidence")
        return stops.pop()
    if reward is None:
        raise ValueError("missing reward without a measured stop")
    return "solved" if reward == 1 else "unsolved"


def _group(conn: sqlite3.Connection, row: sqlite3.Row) -> Group:
    task, mode = row["task"], row["mode"]
    if not isinstance(task, str) or not task or not isinstance(mode, str) or not mode:
        raise ValueError("missing task or mode")
    models = conn.execute(
        "SELECT model FROM seats WHERE run_key=? ORDER BY seat LIMIT ?", (row["run_key"], MAX_SEATS + 1),
    ).fetchall()
    if not 0 < len(models) <= MAX_SEATS:
        raise ValueError("missing or oversized seat roster")
    names = [model[0] for model in models]
    if any(not isinstance(name, str) or not name.strip() or name.lower() == "unknown" for name in names):
        raise ValueError("missing model identity")
    return task, mode, tuple(sorted(names))


def _observation(row: sqlite3.Row) -> Observation:
    if row["chain_ok"] != 1:
        raise ValueError("invalid run chain")
    steps, seconds = row["tool_calls"], row["wall_seconds"]
    if type(steps) is not int or steps < 0:
        raise ValueError("invalid tool-call count")
    if type(seconds) not in (float, int) or not math.isfinite(seconds) or seconds < 0:
        raise ValueError("invalid wall time")
    return Observation(steps, float(seconds), _outcome(row["reward"], row["failures_json"]))


def _load(
    db: Path, task: str | None, mode: str | None, model: str | None,
) -> tuple[dict[Group, list[Observation]], list[dict[str, str]]]:
    groups: dict[Group, list[Observation]] = {}
    excluded = []
    with closing(store._readonly(db)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT run_key, task, mode, reward, chain_ok, wall_seconds, tool_calls, failures_json "
            "FROM runs WHERE (? IS NULL OR task=?) AND (? IS NULL OR mode=?) "
            "AND (? IS NULL OR EXISTS (SELECT 1 FROM seats WHERE seats.run_key=runs.run_key AND model=?)) "
            "ORDER BY run_key LIMIT ?", (task, task, mode, mode, model, model, MAX_RUNS + 1),
        ).fetchall()
        if len(rows) > MAX_RUNS:
            raise ValueError(f"selection exceeds {MAX_RUNS} runs; filter by task, mode or model")
        for row in rows:
            try:
                group = _group(conn, row)
                observation = _observation(row)
            except ValueError as exc:
                excluded.append({"run_key": str(row["run_key"]), "reason": str(exc)})
                continue
            groups.setdefault(group, []).append(observation)
    assert sum(map(len, groups.values())) + len(excluded) == len(rows)
    return groups, excluded


def _group_report(group: Group, rows: Sequence[Observation], checkpoints: Sequence[int]) -> dict[str, Any]:
    assert rows and len(rows) <= MAX_RUNS
    task, mode, roster = group
    counts = Counter(row.outcome for row in rows)
    steps = _fit([(row.steps, row.solved) for row in rows])
    seconds = _fit([(row.seconds, row.solved) for row in rows])
    assert sum(counts.values()) == len(rows)
    return {
        "suite": task, "mode": mode, "model": roster[0] if len(set(roster)) == 1 else None,
        "roster": list(roster), "runs": len(rows), "solved": counts["solved"],
        "censored": len(rows) - counts["solved"],
        "censor_reasons": {reason: counts[reason] for reason in ("timeout", "budget", "unsolved")},
        "steps": steps, "seconds": seconds, "step_checkpoints": _step_probabilities(steps, checkpoints),
    }


def build_report(
    db: Path, *, checkpoints: Sequence[int] = DEFAULT_CHECKPOINTS,
    task: str | None = None, mode: str | None = None, model: str | None = None,
) -> dict[str, Any]:
    assert isinstance(db, Path)
    selected = _checkpoints(checkpoints)
    groups, excluded = _load(db, task, mode, model)
    reports = [_group_report(group, rows, selected) for group, rows in sorted(groups.items())]
    count = sum(row["runs"] for row in reports)
    return {
        "schema": SCHEMA, "ok": bool(count) and not excluded, "run_count": count,
        "excluded_count": len(excluded), "excluded": excluded, "groups": reports,
        "step_unit": "recorded tool calls across seats", "time_unit": "wall seconds",
        "event": "verified reward 1 at run end", "censoring": "timeout, budget or unsolved run end",
        "assumption": "non-informative right censoring; checkpoints beyond observed support are null unless survival is zero",
        "checkpoints": list(selected),
    }


def format_text(report: dict[str, Any]) -> str:
    lines = [
        f"Kaplan-Meier: runs={report['run_count']} excluded={report['excluded_count']}",
        f"Steps: {report['step_unit']}; time: {report['time_unit']}",
        f"Event: {report['event']}; censored: {report['censoring']}",
        f"Assumption: {report['assumption']}",
    ]
    for row in report["groups"]:
        roster = ",".join(row["roster"])
        lines.append(
            f"{row['suite']} / {row['mode']} / {roster}: runs={row['runs']} "
            f"solved={row['solved']} censored={row['censored']} "
            f"median_steps={row['steps']['median']} median_seconds={row['seconds']['median']}"
        )
        for checkpoint in row["step_checkpoints"]:
            probability = checkpoint["solve_probability"]
            label = "unmeasured" if probability is None else f"{probability:.3f}"
            lines.append(f"  P(solve by {checkpoint['steps']} steps)={label}")
        lines.append(f"  censor_reasons={canon(row['censor_reasons'])}")
    lines.extend(f"Excluded {row['run_key']}: {row['reason']}" for row in report["excluded"])
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.db, checkpoints=args.checkpoints, task=args.task, mode=args.mode, model=args.model)
        rendered = canon(report) if args.json else format_text(report)
        if args.out is None:
            print(rendered)
        else:
            if args.out.exists() and args.out.samefile(args.db):
                raise ValueError("output must not overwrite the input store")
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_fit() -> None:
    sample: list[tuple[Effort, bool]] = [(2, True), (2, False), (4, True), (8, False)]
    fit = _fit(sample)
    assert fit["median"] == 4
    points = fit["curve"]
    assert [point["at_risk"] for point in points] == [4, 2, 1]
    assert [point["survival"] for point in points] == [0.75, 0.375, 0.375]
    checkpoints = _step_probabilities(fit, (0, 2, 3, 4, 8, 9))
    assert [point["solve_probability"] for point in checkpoints] == [0, 0.25, 0.25, 0.625, 0.625, None]
    rng = random.Random(20261207)
    for _ in range(16):
        rng.shuffle(sample)
        assert _fit(sample) == fit
    censored = _fit([(0, False), (5, False)])
    assert censored["median"] is None and censored["curve"][-1]["survival"] == 1.0
    solved = _fit([(0, True), (3, True)])
    assert solved["median"] == 0 and solved["curve"][-1]["survival"] == 0
    assert _step_probabilities(solved, (3, 100))[-1]["solve_probability"] == 1.0
    assert _fit([(1, True), (2, False)])["median"] == 1


def _dst_insert(
    conn: sqlite3.Connection, key: str, steps: int, seconds: float, reward: float | None,
    failures: Sequence[str] = (), roster: Sequence[str] = ("model-a",),
    task: str = "api", mode: str = "solo", chain: int = 1,
) -> None:
    conn.execute(
        "INSERT INTO runs(run_key,task,mode,reward,chain_ok,wall_seconds,tool_calls,failures_json) "
        "VALUES (?,?,?,?,?,?,?,?)", (key, task, mode, reward, chain, seconds, steps, canon(list(failures))),
    )
    conn.executemany("INSERT INTO seats(run_key,seat,model) VALUES (?,?,?)",
                     [(key, str(index), model) for index, model in enumerate(roster)])


def _dst_database(db: Path) -> None:
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
        _dst_insert(conn, "a", 2, 12.0, 1)
        _dst_insert(conn, "b", 2, 3.0, None, ("exception:AgentTimeoutError",))
        _dst_insert(conn, "c", 4, 6.0, 1)
        _dst_insert(conn, "d", 8, 8.0, 0, ("exception:TrialBudgetExhaustedError",))
        _dst_insert(conn, "e", 6, 12.0, 0, ("check_failed",), task="queue")
        _dst_insert(conn, "f", 3, 2.0, 1, roster=("model-b",))
        _dst_insert(conn, "g", 1, 1.0, 1, roster=("model-a", "model-b"), mode="team")
    report = build_report(db, checkpoints=(9, 2, 4, 2))
    assert report["ok"] and report["run_count"] == 7 and report["checkpoints"] == [2, 4, 9]
    primary, other, mixed, queue = report["groups"]
    assert primary["runs"] == 4 and primary["solved"] == primary["censored"] == 2
    assert primary["censor_reasons"] == {"timeout": 1, "budget": 1, "unsolved": 0}
    assert primary["steps"]["median"] == 4 and primary["seconds"]["median"] == 12.0
    assert other["model"] == "model-b" and mixed["model"] is None
    assert mixed["roster"] == ["model-a", "model-b"] and mixed["runs"] == 1
    assert queue["steps"]["median"] is None and queue["censor_reasons"]["unsolved"] == 1
    assert build_report(db, task="api", mode="solo", model="model-a")["groups"][0]["runs"] == 4
    assert build_report(db, model="model-b")["run_count"] == 2


def _dst_faults(db: Path) -> None:
    with closing(sqlite3.connect(db)) as conn, conn:
        _dst_insert(conn, "bad-chain", 5, 3, 1, chain=0)
        _dst_insert(conn, "bad-effort", -1, 3, 1)
        _dst_insert(conn, "bad-time", 5, -1, 1)
        _dst_insert(conn, "bad-missing", 5, 3, None)
        _dst_insert(conn, "bad-exception", 5, 3, 0, ("exception:VerifierTimeoutError",))
        _dst_insert(conn, "bad-model", 5, 3, 1, roster=("unknown",))
        _dst_insert(conn, "bad-reward", 5, 3, 2)
        _dst_insert(conn, "bad-json", 5, 3, 0)
        _dst_insert(conn, "bad-conflict", 5, 3, 1, ("exception:AgentTimeoutError",))
        conn.execute("UPDATE runs SET failures_json='not-json' WHERE run_key='bad-json'")
    report = build_report(db)
    assert not report["ok"] and report["excluded_count"] == 9 and report["run_count"] == 7
    reasons = {row["run_key"]: row["reason"] for row in report["excluded"]}
    assert reasons["bad-exception"] == "non-censoring exception"
    assert reasons["bad-missing"] == "missing reward without a measured stop"
    assert reasons["bad-conflict"] == "conflicting stop evidence"


def _dst_cli(db: Path, root: Path) -> None:
    base = ("--db", str(db))
    code, output, errors = _capture(("--help",))
    assert code == 0 and "--checkpoints" in output and not errors
    code, output, errors = _capture((*base, "--task", "queue", "--json", "--strict"))
    assert code == 0 and not errors and json.loads(output)["run_count"] == 1
    assert output == canon(json.loads(output)) + "\n"
    code, output, errors = _capture((*base, "--json", "--strict"))
    assert code == 1 and not errors and json.loads(output)["excluded_count"] == 9
    code, output, errors = _capture((*base, "--suite", "missing", "--strict"))
    assert code == 1 and not errors and "runs=0" in output
    code, output, errors = _capture(base)
    assert code == 0 and not errors and "median_steps=4" in output
    target = root / "nested" / "report.json"
    code, output, errors = _capture((*base, "--json", "--out", str(target)))
    assert code == 0 and not output and not errors
    assert json.loads(target.read_text(encoding="utf-8")) == build_report(db)
    for argv in (
        (), (*base, "--checkpoints", "-1"), (*base, "--checkpoints", "nan"),
        (*base, "--checkpoints", str(MAX_CHECKPOINT + 1)),
        (*base, "--checkpoints", *(["1"] * (MAX_CHECKPOINTS + 1))),
        ("--db", str(root / "missing.db")), (*base, "--out", str(db)),
    ):
        code, output, errors = _capture(argv)
        assert code == 2 and not output and "error:" in errors
    assert build_report(db)["run_count"] == 7
    assert not (root / "missing.db").exists()


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_fit()
    db = root / "survival.db"
    _dst_database(db)
    _dst_faults(db)
    _dst_cli(db, root)


if __name__ == "__main__":
    raise SystemExit(main())
