from __future__ import annotations

import argparse
import json
import math
import random
import sqlite3
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from fractions import Fraction
from functools import lru_cache
from io import StringIO
from pathlib import Path
from statistics import NormalDist
from typing import Any
from unittest.mock import patch

from . import store
from .rt_common import canon

SCHEMA = 1
DEFAULT_CONFIDENCE = 0.95
MAX_RUNS = 100_000
MAX_TASKS = 1024
MAX_ARMS = 16
BISECTION_STEPS = 64
WINS = ("a_wins", "b_wins")
DST_SEEDS = (2026, 7, 811, 40961)
METHOD = {
    "estimate": "difference of pooled trial pass rates, b minus a",
    "independent": "Wald normal interval that treats every trial as independent",
    "clustered": "task-clustered linearization variance with G/(G-1) correction and Student t on G-1 degrees of freedom",
    "design_effect": "clustered variance divided by independent-trial variance",
    "effective_trials": "trials divided by design effect",
}
Cells = dict[str, list[int]]


def _confidence(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a number between 0 and 1 (exclusive)") from exc
    if not 0 < value < 1:
        raise argparse.ArgumentTypeError("must be a number between 0 and 1 (exclusive)")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.clustered_interval",
        description="Compare mode pass rates with intervals clustered by task for runs that repeat trials on a task.",
        epilog="Rewards of NULL are unmeasured and excluded. A pass is a reward of exactly 1.",
    )
    parser.add_argument("--db", type=Path, required=True, help="run warehouse written by the store command")
    parser.add_argument("--baseline", help="compare every other mode with this mode (default: all pairs)")
    parser.add_argument("--confidence", type=_confidence, default=DEFAULT_CONFIDENCE)
    parser.add_argument("--strict", action="store_true",
                        help="exit 1 when an independent-trial win does not hold under clustering or nothing is compared")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _load(db: Path) -> tuple[dict[str, Cells], dict[str, int]]:
    arms: dict[str, Cells] = {}
    unmeasured: dict[str, int] = {}
    with closing(store._readonly(db)) as conn:
        rows = conn.execute("SELECT task,mode,reward FROM runs LIMIT ?", (MAX_RUNS + 1,))
        for index, (task, mode, reward) in enumerate(rows):
            if index >= MAX_RUNS:
                raise ValueError(f"clustered interval exceeds {MAX_RUNS} runs")
            if not isinstance(task, str) or not task.strip() or not isinstance(mode, str) or not mode.strip():
                raise ValueError("invalid task or mode in run record")
            if reward is None:
                unmeasured[mode] = unmeasured.get(mode, 0) + 1
            elif type(reward) in (int, float) and math.isfinite(reward):
                cell = arms.setdefault(mode, {}).setdefault(task, [0, 0])
                cell[0] += 1
                cell[1] += int(reward == 1)
                if len(arms[mode]) > MAX_TASKS:
                    raise ValueError(f"clustered interval exceeds {MAX_TASKS} tasks per mode")
            else:
                raise ValueError("invalid run reward: expected a finite number or NULL")
            if len(arms) > MAX_ARMS or len(unmeasured) > MAX_ARMS:
                raise ValueError(f"clustered interval exceeds {MAX_ARMS} modes")
    return arms, unmeasured


def _t_mass(theta: float, df: int) -> float:
    assert 0 <= theta <= math.pi / 2 and 1 <= df <= 2 * MAX_TASKS
    sine, cosine = math.sin(theta), math.cos(theta)
    parity = df % 2
    term = total = 1.0
    for index in range(1, (df - parity) // 2):
        term *= (2 * index - 1 + parity) / (2 * index + parity) * cosine * cosine
        total += term
    if parity == 0:
        return sine * total
    tail = sine * cosine * total if df > 1 else 0.0
    return 2 / math.pi * (theta + tail)


@lru_cache(maxsize=256)
def _t_critical(confidence: float, df: int) -> float:
    assert 0 < confidence < 1 and 1 <= df <= 2 * MAX_TASKS
    low, high = 0.0, math.pi / 2
    for _ in range(BISECTION_STEPS):
        middle = (low + high) / 2
        if _t_mass(middle, df) < confidence:
            low = middle
        else:
            high = middle
    critical = math.sqrt(df) * math.tan((low + high) / 2)
    assert math.isfinite(critical) and critical > 0
    return critical


def _weights(cells: Cells) -> tuple[dict[str, int], int, int]:
    assert 0 < len(cells) <= MAX_TASKS
    trials = sum(cell[0] for cell in cells.values())
    passed = sum(cell[1] for cell in cells.values())
    assert 0 <= passed <= trials and 0 < trials <= MAX_RUNS
    assert all(0 <= cell[1] <= cell[0] and cell[0] > 0 for cell in cells.values())
    return {task: cell[1] * trials - passed * cell[0] for task, cell in cells.items()}, trials, passed


def _clustered_variance(numerators: Sequence[int], denominator: int) -> Fraction | None:
    assert denominator > 0 and len(numerators) <= 2 * MAX_TASKS and sum(numerators) == 0
    count = len(numerators)
    if count < 2:
        return None
    squares = sum(value * value for value in numerators)
    return Fraction(count * squares, (count - 1) * denominator * denominator)


def _naive_variance(trials: int, passed: int) -> Fraction:
    assert 0 <= passed <= trials and trials > 0
    return Fraction(passed * (trials - passed), trials**3)


def _design(clustered: Fraction | None, naive: Fraction, trials: int) -> dict[str, float | None]:
    assert trials > 0 and naive >= 0 and (clustered is None or clustered >= 0)
    effect = None if clustered is None or naive == 0 else clustered / naive
    return {
        "design_effect": None if effect is None else float(effect),
        "effective_trials": float(trials / effect) if effect else None,
    }


def _interval(delta: Fraction, variance: Fraction, critical: float) -> dict[str, Any]:
    assert -1 <= delta <= 1 and variance >= 0 and critical > 0
    error = math.sqrt(float(variance))
    low = max(-1.0, float(delta) - critical * error)
    high = min(1.0, float(delta) + critical * error)
    assert low <= float(delta) <= high
    verdict = "b_wins" if low > 0 else "a_wins" if high < 0 else "inconclusive"
    return {"critical": critical, "std_error": error, "interval": [low, high], "verdict": verdict}


def _arm_report(cells: Cells, unmeasured: int) -> dict[str, Any]:
    weights, trials, passed = _weights(cells)
    clustered = _clustered_variance(tuple(weights.values()), trials * trials)
    return {
        "trials": trials, "passed": passed, "tasks": len(cells), "unmeasured": unmeasured,
        "pass_rate": passed / trials,
        "max_trials_per_task": max(cell[0] for cell in cells.values()),
        **_design(clustered, _naive_variance(trials, passed), trials),
    }


def _compare(a: str, b: str, arms: Mapping[str, Cells], confidence: float) -> dict[str, Any]:
    assert a != b and 0 < confidence < 1
    weights_a, trials_a, passed_a = _weights(arms[a])
    weights_b, trials_b, passed_b = _weights(arms[b])
    tasks = sorted(weights_a.keys() | weights_b.keys())
    numerators = [
        weights_b.get(task, 0) * trials_a**2 - weights_a.get(task, 0) * trials_b**2 for task in tasks
    ]
    delta = Fraction(passed_b, trials_b) - Fraction(passed_a, trials_a)
    naive = _naive_variance(trials_a, passed_a) + _naive_variance(trials_b, passed_b)
    clustered = _clustered_variance(numerators, (trials_a * trials_b) ** 2)
    independent = _interval(delta, naive, NormalDist().inv_cdf((1 + confidence) / 2))
    freedom = len(tasks) - 1
    if clustered is None:
        robust = {"critical": None, "std_error": None, "interval": None, "verdict": "unmeasured"}
    else:
        robust = _interval(delta, clustered, _t_critical(confidence, freedom))
    changed = independent["verdict"] != robust["verdict"]
    return {
        "a": a, "b": b, "delta": float(delta), "trials": trials_a + trials_b, "tasks": len(tasks),
        "matched_tasks": len(weights_a.keys() & weights_b.keys()),
        "independent": independent,
        "clustered": {**robust, "degrees_of_freedom": freedom},
        **_design(clustered, naive, trials_a + trials_b),
        "verdict_changed": changed,
        "win_lost": changed and independent["verdict"] in WINS,
        "win_gained": independent["verdict"] == "inconclusive" and robust["verdict"] in WINS,
    }


def _findings(arms: Mapping[str, Mapping[str, Any]], rows: Sequence[Mapping[str, Any]],
              unmeasured: Mapping[str, int]) -> list[str]:
    findings = []
    if not rows:
        findings.append("fewer than two modes with measured trials")
    if arms and all(arm["max_trials_per_task"] < 2 for arm in arms.values()):
        findings.append("no task repeats trials")
    if any(row["clustered"]["verdict"] == "unmeasured" for row in rows):
        findings.append("comparisons with fewer than two tasks have no clustered interval")
    if any(row["matched_tasks"] < row["tasks"] for row in rows):
        findings.append("comparisons include tasks measured in only one mode")
    if any(row["design_effect"] is None and row["clustered"]["interval"] is not None for row in rows):
        findings.append("comparisons without outcome variation have no design effect")
    if any(unmeasured.values()):
        findings.append("unmeasured runs excluded")
    return findings


def summarize(
    arms: Mapping[str, Cells], unmeasured: Mapping[str, int], baseline: str | None = None,
    confidence: float = DEFAULT_CONFIDENCE,
) -> dict[str, Any]:
    assert len(arms) <= MAX_ARMS and len(unmeasured) <= MAX_ARMS
    if not (isinstance(confidence, float) and 0 < confidence < 1):
        raise ValueError("confidence must be between 0 and 1 (exclusive)")
    names = sorted(arms)
    if baseline is not None and baseline not in arms:
        raise ValueError(f"unknown baseline mode: {baseline}; measured modes: {', '.join(names) or 'none'}")
    if baseline is None:
        pairs = [(a, b) for index, a in enumerate(names) for b in names[index + 1:]]
    else:
        pairs = [(baseline, name) for name in names if name != baseline]
    assert len(pairs) <= MAX_ARMS * (MAX_ARMS - 1) // 2
    rows = [_compare(a, b, arms, confidence) for a, b in pairs]
    reports = {name: _arm_report(arms[name], unmeasured.get(name, 0)) for name in names}
    changed = [
        {"a": row["a"], "b": row["b"], "delta": row["delta"], "independent": row["independent"]["verdict"],
         "clustered": row["clustered"]["verdict"], "win_lost": row["win_lost"]}
        for row in rows if row["verdict_changed"]
    ]
    lost = sum(row["win_lost"] for row in rows)
    return {
        "schema": SCHEMA, "arm_field": "mode", "cluster_field": "task", "confidence": confidence,
        "baseline": baseline, "method": METHOD, "arms": reports, "comparisons": rows,
        "changed": changed, "lost_wins": lost, "gained_wins": sum(row["win_gained"] for row in rows),
        "unmeasured_runs": dict(unmeasured), "findings": _findings(reports, rows, unmeasured),
        "ok": bool(rows) and lost == 0,
    }


def build_report(
    db: Path, baseline: str | None = None, confidence: float = DEFAULT_CONFIDENCE,
) -> dict[str, Any]:
    assert isinstance(db, Path)
    if baseline is not None and not baseline.strip():
        raise ValueError("baseline must be non-empty")
    arms, unmeasured = _load(db)
    return summarize(arms, unmeasured, baseline, confidence)


def _number(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.6g}"


def _span(interval: Sequence[float] | None) -> str:
    return "unmeasured" if interval is None else f"[{_number(interval[0])}, {_number(interval[1])}]"


def _outcome(row: Mapping[str, Any], verdict: str) -> str:
    return f"{row[verdict[0]]} wins" if verdict in WINS else verdict


def format_text(report: Mapping[str, Any]) -> str:
    lines = [
        f"Repo suites clustered interval: pass-rate differences by {report['arm_field']}, "
        f"clustered by {report['cluster_field']}, {report['confidence']:.1%} confidence"
    ]
    for name, arm in report["arms"].items():
        lines.append(
            f"mode={name} trials={arm['trials']} passed={arm['passed']} tasks={arm['tasks']} "
            f"pass_rate={_number(arm['pass_rate'])} design_effect={_number(arm['design_effect'])} "
            f"effective_trials={_number(arm['effective_trials'])} unmeasured={arm['unmeasured']}"
        )
    for row in report["comparisons"]:
        independent, clustered = row["independent"], row["clustered"]
        lines.append(
            f"{row['b']} minus {row['a']}: delta={_number(row['delta'])} "
            f"independent={_span(independent['interval'])} ({_outcome(row, independent['verdict'])}) "
            f"clustered={_span(clustered['interval'])} ({_outcome(row, clustered['verdict'])}) "
            f"design_effect={_number(row['design_effect'])} "
            f"effective_trials={_number(row['effective_trials'])} of {row['trials']} tasks={row['tasks']}"
        )
    for row in report["changed"]:
        note = " (reported win does not hold under clustering)" if row["win_lost"] else ""
        lines.append(
            f"CHANGED {row['b']} minus {row['a']}: {_outcome(row, row['independent'])} -> "
            f"{_outcome(row, row['clustered'])}{note}"
        )
    lines.extend(f"Finding: {finding}" for finding in report["findings"])
    lines.append(
        f"ok={report['ok']} comparisons={len(report['comparisons'])} changed={len(report['changed'])} "
        f"lost_wins={report['lost_wins']} gained_wins={report['gained_wins']}"
    )
    return "\n".join(lines)


def _emit(args: argparse.Namespace, report: Mapping[str, Any]) -> int:
    text = (canon(report) if args.json else format_text(report)) + "\n"
    if args.out is None:
        print(text, end="")
    else:
        if args.out.resolve() == args.db.resolve() or (args.out.exists() and args.out.samefile(args.db)):
            raise ValueError("output must not overwrite the input database")
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
    return int(args.strict and not report["ok"])


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _emit(args, build_report(args.db, args.baseline, args.confidence))
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _cells(passes: Sequence[int], trials: int) -> Cells:
    assert 0 < len(passes) <= MAX_TASKS and all(0 <= count <= trials for count in passes)
    return {f"task-{index}": [trials, count] for index, count in enumerate(passes)}


def _write_db(db: Path, arms: Mapping[str, Cells], seed: int) -> None:
    rows = [
        (f"{mode}/{task}/{rerun}", task, mode, int(rerun < cell[1]))
        for mode, cells in arms.items() for task, cell in cells.items() for rerun in range(cell[0])
    ]
    assert 0 < len(rows) <= 4096
    random.Random(seed).shuffle(rows)
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
        conn.executemany("INSERT INTO runs(run_key,task,mode,reward) VALUES (?,?,?,?)", rows)


def _lost_arms() -> dict[str, Cells]:
    return {"solo": _cells((10, 10, 0, 0, 0, 0), 10), "team": _cells((0, 0, 10, 10, 10, 10), 10)}


def _mixed_arms() -> dict[str, Cells]:
    base = (0, 2, 4, 6, 0, 2, 4, 6)
    lift = (1, 1, 2, 0, 1, 1, 0, 2)
    return {
        "solo": _cells(base, 8),
        "team": _cells(tuple(count + extra for count, extra in zip(base, lift, strict=True)), 8),
        "team-guard": _cells((8,) * 8, 8),
    }


def _dst_critical() -> None:
    table = ((0.95, 1, 12.706204736), (0.95, 2, 4.302652730), (0.95, 5, 2.570581836),
             (0.95, 10, 2.228138852), (0.95, 30, 2.042272456), (0.99, 4, 4.604094871),
             (0.90, 7, 1.894578605))
    for confidence, df, expected in table:
        assert math.isclose(_t_critical(confidence, df), expected, rel_tol=1e-8), (confidence, df)
    normal = NormalDist().inv_cdf(0.975)
    previous = math.inf
    for df in (1, 2, 3, 8, 64, 511, 2 * MAX_TASKS):
        critical = _t_critical(0.95, df)
        assert normal < critical < previous
        previous = critical
    assert previous - normal < 0.002


def _dst_lost(root: Path) -> None:
    db = root / "lost.db"
    _write_db(db, _lost_arms(), DST_SEEDS[0])
    original = db.read_bytes()
    report = build_report(db)
    row, = report["comparisons"]
    assert (row["a"], row["b"], row["delta"], row["tasks"], row["trials"]) == ("solo", "team", 1 / 3, 6, 120)
    assert row["design_effect"] == 24 and row["effective_trials"] == 5 and row["matched_tasks"] == 6
    assert row["independent"]["verdict"] == "b_wins" and row["independent"]["interval"][0] > 0.16
    assert row["clustered"]["verdict"] == "inconclusive" and row["clustered"]["degrees_of_freedom"] == 5
    assert math.isclose(row["clustered"]["std_error"], math.sqrt(8 / 45))
    low, high = row["clustered"]["interval"]
    assert high == 1.0 and math.isclose(low, 1 / 3 - row["clustered"]["critical"] * math.sqrt(8 / 45))
    assert row["verdict_changed"] and row["win_lost"] and not row["win_gained"]
    assert report["changed"] == [{"a": "solo", "b": "team", "delta": 1 / 3, "independent": "b_wins",
                                 "clustered": "inconclusive", "win_lost": True}]
    assert not report["ok"] and report["lost_wins"] == 1 and report["gained_wins"] == 0
    assert report["findings"] == [] and report["unmeasured_runs"] == {}
    for name, passed in (("solo", 20), ("team", 40)):
        arm = report["arms"][name]
        assert (arm["trials"], arm["passed"], arm["tasks"], arm["max_trials_per_task"]) == (60, passed, 6, 10)
        assert arm["design_effect"] == 12 and arm["effective_trials"] == 5
    reverse, = build_report(db, baseline="team")["comparisons"]
    assert (reverse["a"], reverse["b"], reverse["delta"]) == ("team", "solo", -1 / 3)
    assert reverse["independent"]["verdict"] == "a_wins" and reverse["win_lost"]
    assert reverse["design_effect"] == 24 and reverse["clustered"]["interval"][0] == -1.0
    assert db.read_bytes() == original
    code, output, errors = _capture(lambda: main(("--db", str(db), "--strict", "--json")))
    assert code == 1 and errors == "" and json.loads(output) == report
    code, text, errors = _capture(lambda: main(("--db", str(db))))
    assert code == 0 and errors == "" and "ok=False" in text and "lost_wins=1" in text
    assert "CHANGED team minus solo: team wins -> inconclusive (reported win does not hold" in text
    assert db.read_bytes() == original


def _dst_mixed(root: Path) -> None:
    db = root / "mixed.db"
    _write_db(db, _mixed_arms(), DST_SEEDS[1])
    report = build_report(db, baseline="solo")
    gained, held = report["comparisons"]
    assert (gained["b"], gained["delta"], held["b"], held["delta"]) == ("team", 0.125, "team-guard", 0.625)
    assert gained["independent"]["verdict"] == "inconclusive" and gained["clustered"]["verdict"] == "b_wins"
    assert gained["win_gained"] and gained["verdict_changed"] and not gained["win_lost"]
    assert gained["design_effect"] == 32 / 217 and gained["effective_trials"] == 868
    assert math.isclose(gained["clustered"]["std_error"], math.sqrt(1 / 896))
    assert 0 < gained["clustered"]["interval"][0] < gained["delta"] < gained["clustered"]["interval"][1]
    assert held["independent"]["verdict"] == held["clustered"]["verdict"] == "b_wins"
    assert not held["verdict_changed"] and not held["win_lost"] and not held["win_gained"]
    assert held["design_effect"] == 64 / 21 and held["effective_trials"] == 42
    assert report["arms"]["team-guard"]["design_effect"] is None
    assert report["arms"]["team-guard"]["effective_trials"] is None
    assert report["arms"]["solo"]["design_effect"] == 64 / 21 and report["arms"]["solo"]["effective_trials"] == 21
    assert report["ok"] and report["lost_wins"] == 0 and report["gained_wins"] == 1
    assert [row["b"] for row in report["changed"]] == ["team"] and report["findings"] == []
    assert len(build_report(db)["comparisons"]) == 3
    prefix = ("--db", str(db), "--baseline", "solo")
    code, output, errors = _capture(lambda: main((*prefix, "--strict", "--json")))
    assert code == 0 and errors == "" and output == canon(report) + "\n"
    target = root / "nested" / "report.json"
    assert _capture(lambda: main((*prefix, "--json", "--out", str(target)))) == (0, "", "")
    assert target.read_text(encoding="utf-8") == output
    code, text, errors = _capture(lambda: main(prefix))
    assert code == 0 and errors == "" and "CHANGED team minus solo: inconclusive -> team wins\n" in text
    assert "mode=team-guard trials=64 passed=64 tasks=8 pass_rate=1 design_effect=n/a" in text
    wide = build_report(db, baseline="solo", confidence=0.999)["comparisons"][0]
    assert wide["clustered"]["critical"] > gained["clustered"]["critical"]
    assert wide["independent"]["interval"][0] < gained["independent"]["interval"][0]


def _dst_properties(seed: int) -> None:
    rng = random.Random(seed)
    names = ("silent", "solo", "team")
    for _ in range(12):
        arms = {
            name: {f"task-{index}": [trials, rng.randint(0, trials)]
                   for index in rng.sample(range(10), rng.randint(2, 9))
                   for trials in (rng.randint(1, 6),)}
            for name in names
        }
        report = summarize(arms, {})
        shuffled = {name: dict(rng.sample(sorted(arms[name].items()), len(arms[name]))) for name in names[::-1]}
        assert canon(report) == canon(summarize(shuffled, {}))
        assert report["ok"] == (report["lost_wins"] == 0) and len(report["comparisons"]) == 3
        assert len(report["changed"]) == sum(row["verdict_changed"] for row in report["comparisons"])
        for row in report["comparisons"]:
            mirror, = (other for other in summarize(arms, {}, baseline=row["b"])["comparisons"]
                       if other["b"] == row["a"])
            assert mirror["delta"] == -row["delta"] and mirror["design_effect"] == row["design_effect"]
            assert mirror["verdict_changed"] == row["verdict_changed"] and mirror["win_lost"] == row["win_lost"]
            for kind in ("independent", "clustered"):
                low, high = row[kind]["interval"]
                assert -1 <= low <= row["delta"] <= high <= 1
                assert math.isclose(mirror[kind]["interval"][0], -high, abs_tol=1e-12)
                assert (row[kind]["verdict"] in WINS) == (low > 0 or high < 0)
            if row["effective_trials"] is not None:
                assert math.isclose(row["effective_trials"] * row["design_effect"], row["trials"])
    single = {"solo": _cells(tuple(rng.randint(0, 1) for _ in range(9)) + (0, 1), 1)}
    arm = summarize(single, {})["arms"]["solo"]
    assert arm["design_effect"] == 11 / 10 and arm["max_trials_per_task"] == 1


def _dst_faults(root: Path) -> None:
    db = root / "faults.db"
    arms = {"solo": {"task-0": [6, 0]}, "team": {"task-0": [6, 6]}}
    _write_db(db, arms, DST_SEEDS[2])
    report = build_report(db)
    row, = report["comparisons"]
    assert row["independent"]["verdict"] == "b_wins" and row["clustered"]["verdict"] == "unmeasured"
    assert row["clustered"]["interval"] is None and row["design_effect"] is None and row["win_lost"]
    assert not report["ok"] and "comparisons with fewer than two tasks have no clustered interval" in report["findings"]
    code, text, errors = _capture(lambda: main(("--db", str(db), "--strict")))
    assert code == 1 and errors == "" and "clustered=unmeasured (unmeasured)" in text
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.executemany("INSERT INTO runs(run_key,task,mode,reward) VALUES (?,?,?,?)", (
            ("miss", "task-0", "team", None), ("ghost", "task-9", "silent", None),
            ("extra", "task-1", "team", 1), ("half", "task-1", "team", 0.5)))
    report = build_report(db)
    row, = report["comparisons"]
    assert report["unmeasured_runs"] == {"silent": 1, "team": 1} and "silent" not in report["arms"]
    assert report["arms"]["team"]["unmeasured"] == 1 and report["arms"]["team"]["passed"] == 7
    assert (row["tasks"], row["matched_tasks"], row["trials"], row["delta"]) == (2, 1, 14, 7 / 8)
    assert report["findings"] == ["comparisons include tasks measured in only one mode", "unmeasured runs excluded"]
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("DELETE FROM runs WHERE mode='solo'")
    empty = build_report(db)
    assert not empty["ok"] and empty["comparisons"] == [] and empty["lost_wins"] == 0
    assert empty["findings"][0] == "fewer than two modes with measured trials"
    assert _capture(lambda: main(("--db", str(db), "--strict", "--json")))[0] == 1
    assert _capture(lambda: main(("--db", str(db), "--json")))[0] == 0
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE runs SET reward='invalid' WHERE run_key='miss'")
    code, output, errors = _capture(lambda: main(("--db", str(db))))
    assert code == 2 and output == "" and "invalid run reward" in errors
    crowded = {f"mode-{index}": _cells((1, 0), 1) for index in range(MAX_ARMS + 1)}
    _write_db(root / "crowded.db", crowded, DST_SEEDS[3])
    code, output, errors = _capture(lambda: main(("--db", str(root / "crowded.db"))))
    assert code == 2 and output == "" and f"exceeds {MAX_ARMS} modes" in errors


def _dst_cli(root: Path) -> None:
    db = root / "mixed.db"
    original = db.read_bytes()
    code, text, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and errors == ""
    assert all(flag in text for flag in ("--db", "--baseline", "--confidence", "--strict", "--json", "--out"))
    bad = root / "corrupt.db"
    bad.write_bytes(b"not a database")
    for extra in (("--confidence", "0"), ("--confidence", "1"), ("--confidence", "nan"),
                  ("--confidence", "wide"), ("--baseline", "absent"), ("--baseline", " "),
                  ("--out", str(db)), ("--out", str(root)), ("--db", str(bad)),
                  ("--db", str(root / "missing.db")), ("--unknown",)):
        code, text, errors = _capture(lambda extra=extra: main(("--db", str(db), *extra)))
        assert code == 2 and text == "" and "error:" in errors, extra
    assert not (root / "missing.db").exists() and db.read_bytes() == original
    assert _capture(lambda: main(()))[0] == 2
    with patch.object(store, "_readonly", side_effect=sqlite3.OperationalError("disk I/O error")):
        code, text, errors = _capture(lambda: main(("--db", str(db), "--strict")))
    assert code == 2 and text == "" and "disk I/O error" in errors
    args = build_parser().parse_args(("--db", str(db)))
    assert args.baseline is None and args.out is None and args.confidence == DEFAULT_CONFIDENCE
    assert not args.strict and not args.json


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_critical()
    with tempfile.TemporaryDirectory(prefix="clustered-interval-", dir=root) as directory:
        workspace = Path(directory)
        _dst_lost(workspace)
        _dst_mixed(workspace)
        _dst_cli(workspace)
        _dst_faults(workspace)
    for seed in DST_SEEDS:
        _dst_properties(seed)


if __name__ == "__main__":
    raise SystemExit(main())
