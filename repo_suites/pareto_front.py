from __future__ import annotations

import argparse
import json
import math
import random
import sqlite3
import statistics
import tempfile
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any, NamedTuple

from . import store
from .rt_common import canon

MAX_RUNS = 100_000
MAX_CONFIGS = 1_000
SCHEMA = 1
Config = tuple[str, str]
METRICS = ("mean_tokens", "median_wall_seconds", "mean_score")


class Sample(NamedTuple):
    tokens: int
    wall: float
    score: float


class Point(NamedTuple):
    cost: float
    latency: float
    score: float


_SQL = """
SELECT r.task, r.mode, r.reward, r.wall_seconds, r.tokens_in, r.tokens_out,
       COUNT(s.run_key), COUNT(CASE WHEN LENGTH(TRIM(s.model)) > 0 THEN 1 END),
       MIN(s.model), MAX(s.model)
FROM runs AS r LEFT JOIN seats AS s ON s.run_key = r.run_key
WHERE (? IS NULL OR r.task = ?) AND (? IS NULL OR r.mode = ?)
GROUP BY r.run_key ORDER BY r.run_key LIMIT ?
"""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.pareto_front",
        description="Compare per-suite model/mode frontiers using tokens, wall time and reward.",
    )
    parser.add_argument("--db", type=Path, required=True, help="source store (baseline when comparing)")
    parser.add_argument("--compare-db", type=Path, help="candidate store for frontier shift")
    parser.add_argument("--task", help="restrict to one suite task")
    parser.add_argument("--mode", help="restrict to one configuration mode")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 on empty or incomplete evidence")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _sample(reward: Any, wall: Any, tokens_in: Any, tokens_out: Any) -> Sample | str:
    if reward is None:
        return "missing_score"
    if None in (wall, tokens_in, tokens_out):
        return "missing_resources"
    if not (type(reward) in (int, float) and math.isfinite(reward) and 0 <= reward <= 1):
        return "invalid_score"
    if not (type(wall) in (int, float) and math.isfinite(wall) and wall >= 0
            and type(tokens_in) is int and tokens_in >= 0
            and type(tokens_out) is int and tokens_out >= 0):
        return "invalid_resources"
    return Sample(tokens_in + tokens_out, float(wall), float(reward))


def _load(
    db: Path, task: str | None, mode: str | None,
) -> tuple[dict[str, dict[Config, list[Sample]]], dict[str, Counter[str]]]:
    groups: dict[str, dict[Config, list[Sample]]] = {}
    excluded: dict[str, Counter[str]] = {}
    config_count = 0
    with closing(store._readonly(db)) as conn:
        rows = conn.execute(_SQL, (task, task, mode, mode, MAX_RUNS + 1))
        for index, row in enumerate(rows):
            if index >= MAX_RUNS:
                raise ValueError(f"frontier exceeds {MAX_RUNS} runs; restrict --task or --mode")
            suite, config, reward, wall, tokens_in, tokens_out, seats, known, first, last = row
            if not _text(suite) or not _text(config):
                raise ValueError("run has missing task or mode")
            cells = groups.setdefault(suite, {})
            faults = excluded.setdefault(suite, Counter())
            if not seats or known != seats or not _text(first) or not _text(last):
                faults["unknown_model"] += 1
                continue
            if first != last:
                faults["mixed_models"] += 1
                continue
            sample = _sample(reward, wall, tokens_in, tokens_out)
            if isinstance(sample, str):
                faults[sample] += 1
                continue
            key = (first, config)
            if key not in cells:
                config_count += 1
                if config_count > MAX_CONFIGS:
                    raise ValueError(f"frontier exceeds {MAX_CONFIGS} configurations; restrict --task or --mode")
                cells[key] = []
            cells[key].append(sample)
    assert groups.keys() == excluded.keys()
    return groups, excluded


def _point(samples: Sequence[Sample]) -> Point:
    assert 0 < len(samples) <= MAX_RUNS
    walls = sorted(sample.wall for sample in samples)
    middle = len(walls) // 2
    latency = walls[middle] if len(walls) % 2 else walls[middle - 1] + (walls[middle] - walls[middle - 1]) / 2
    point = Point(statistics.mean(sample.tokens for sample in samples), latency,
                  statistics.mean(sample.score for sample in samples))
    assert all(math.isfinite(value) for value in point)
    assert point.cost >= 0 and point.latency >= 0 and 0 <= point.score <= 1
    return point


def _dominates(a: Point, b: Point) -> bool:
    return a.cost <= b.cost and a.latency <= b.latency and a.score >= b.score and a != b


def _identity(key: Config) -> dict[str, str]:
    return {"model": key[0], "mode": key[1]}


def _section(cells: Mapping[Config, Sequence[Sample]], excluded: Counter[str]) -> dict[str, Any]:
    assert len(cells) <= MAX_CONFIGS
    points = {key: _point(cells[key]) for key in sorted(cells)}
    configs = []
    frontier = []
    for key, point in points.items():
        dominators = [_identity(other) for other, value in points.items() if _dominates(value, point)]
        if not dominators:
            frontier.append(_identity(key))
        configs.append({**_identity(key), **dict(zip(METRICS, point, strict=True)),
                        "run_count": len(cells[key]), "dominated_by": dominators})
    measured = sum(len(samples) for samples in cells.values())
    omitted = sum(excluded.values())
    assert bool(frontier) == bool(cells) and measured + omitted <= MAX_RUNS
    return {"configs": configs, "frontier": frontier, "measured_runs": measured,
            "excluded_runs": omitted, "exclusions": dict(sorted(excluded.items()))}


def _snapshot(db: Path, task: str | None, mode: str | None) -> dict[str, Any]:
    groups, exclusions = _load(db, task, mode)
    suites = {name: _section(groups[name], exclusions[name]) for name in sorted(groups)}
    measured = sum(row["measured_runs"] for row in suites.values())
    omitted = sum(row["excluded_runs"] for row in suites.values())
    assert measured + omitted <= MAX_RUNS
    return {"ok": measured > 0 and omitted == 0, "measured_runs": measured,
            "excluded_runs": omitted, "suites": suites}


def _frontier_rows(suite: Mapping[str, Any]) -> dict[Config, dict[str, Any]]:
    return {(row["model"], row["mode"]): row for row in suite.get("configs", []) if not row["dominated_by"]}


def _shift(left: Mapping[str, Any], right: Mapping[str, Any]) -> dict[str, Any]:
    shifts = {}
    for task in sorted(left.keys() | right.keys()):
        before = _frontier_rows(left.get(task, {}))
        after = _frontier_rows(right.get(task, {}))
        retained = []
        for key in sorted(before.keys() & after.keys()):
            delta = {metric: after[key][metric] - before[key][metric] for metric in METRICS}
            retained.append({**_identity(key), "delta": delta})
        shifts[task] = {
            "added": [_identity(key) for key in sorted(after.keys() - before.keys())],
            "removed": [_identity(key) for key in sorted(before.keys() - after.keys())],
            "retained": retained,
        }
    return shifts


def build_report(
    db: Path, compare_db: Path | None = None, task: str | None = None, mode: str | None = None,
) -> dict[str, Any]:
    assert isinstance(db, Path) and (compare_db is None or isinstance(compare_db, Path))
    for name, value in (("task", task), ("mode", mode)):
        if value is not None and not _text(value):
            raise ValueError(f"{name} filter must be non-empty text")
    baseline = _snapshot(db, task, mode)
    report = {"schema": SCHEMA, "task_filter": task, "mode_filter": mode,
              "objectives": {"mean_tokens": "minimize (token cost proxy, not USD)",
                             "median_wall_seconds": "minimize", "mean_score": "maximize"},
              "ok": baseline["ok"], "baseline": baseline}
    if compare_db is not None:
        candidate = _snapshot(compare_db, task, mode)
        report.update({"candidate": candidate, "ok": baseline["ok"] and candidate["ok"],
                       "shift": _shift(baseline["suites"], candidate["suites"])})
    return report


def _name(row: Mapping[str, Any]) -> str:
    return f"{row['model']} / {row['mode']}"


def _snapshot_text(label: str, snapshot: Mapping[str, Any]) -> list[str]:
    lines = [f"{label}: measured={snapshot['measured_runs']} excluded={snapshot['excluded_runs']}"]
    for task, suite in snapshot["suites"].items():
        lines.append(f"  {task}:")
        for row in suite["configs"]:
            dominators = ", ".join(_name(other) for other in row["dominated_by"])
            status = f"dominated by {dominators}" if dominators else "frontier"
            lines.append(f"    {_name(row)}: tokens={row['mean_tokens']:.6g} "
                         f"seconds={row['median_wall_seconds']:.6g} score={row['mean_score']:.6g} "
                         f"runs={row['run_count']} ({status})")
        for reason, count in suite["exclusions"].items():
            lines.append(f"    excluded {reason}: {count}")
    return lines


def format_text(report: Mapping[str, Any]) -> str:
    lines = ["Repo suites Pareto frontier (mean tokens as cost proxy, median seconds, mean reward)",
             f"ok={str(report['ok']).lower()}"]
    lines.extend(_snapshot_text("Baseline", report["baseline"]))
    if "candidate" in report:
        lines.extend(_snapshot_text("Candidate", report["candidate"]))
        lines.append("Frontier shift (candidate minus baseline):")
        for task, shift in report["shift"].items():
            lines.append(f"  {task}:")
            for status in ("added", "removed", "retained"):
                names = ", ".join(_name(row) for row in shift[status]) or "none"
                lines.append(f"    {status}: {names}")
            for row in shift["retained"]:
                changes = ", ".join(f"{metric}={row['delta'][metric]:+.6g}" for metric in METRICS)
                lines.append(f"    {_name(row)}: {changes}")
    return "\n".join(lines)


def _write_output(target: Path, sources: Sequence[Path], text: str) -> None:
    for source in sources:
        if target.resolve() == source.resolve() or (target.exists() and target.samefile(source)):
            raise ValueError("--out must not overwrite an input store")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.db, args.compare_db, args.task, args.mode)
        text = (canon(report) if args.json else format_text(report)) + "\n"
        if args.out is None:
            print(text, end="")
        else:
            sources = [args.db] if args.compare_db is None else [args.db, args.compare_db]
            _write_output(args.out, sources, text)
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _seed(db: Path, candidate: bool, seed: int) -> None:
    plan = [
        ("a", "team", "m1", 1, 12, 20), ("a", "team", "m1", 0, 8, 20),
        ("a", "solo", "m2", 0.5, 10, 20), ("a", "solo", "m3", 1, 15, 30),
        ("a", "solo", "m4", 0.5, 20, 30), ("a", "team", "m2", 0, 25, 40),
        ("a", "solo", "m5", 0, 1, 5), ("b", "solo", "m4", 0, 20, 30),
    ]
    if candidate:
        plan[3] = ("a", "solo", "m3", 1, 10, 20)
        plan[4] = ("a", "solo", "m4", 0.75, 9, 16)
        plan[6] = ("a", "solo", "m5", 0, 2, 6)
        plan[7] = ("c", "solo", "m4", 0, 20, 30)
    rng = random.Random(seed)
    rng.shuffle(plan)
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
        for index, (task, mode, model, score, wall, tokens) in enumerate(plan):
            key = f"run-{index}"
            tokens_in = rng.randrange(tokens + 1)
            conn.execute("INSERT INTO runs(run_key,task,mode,reward,wall_seconds,tokens_in,tokens_out) "
                         "VALUES (?,?,?,?,?,?,?)", (key, task, mode, score, wall, tokens_in, tokens - tokens_in))
            conn.execute("INSERT INTO seats(run_key,seat,model) VALUES (?,?,?)", (key, "s1", model))
            if mode == "team":
                conn.execute("INSERT INTO seats(run_key,seat,model) VALUES (?,?,?)", (key, "s2", model))


def _dst_frontier(left: Path, right: Path, shuffled: Path) -> None:
    report = build_report(left, right)
    assert report == build_report(shuffled, right)
    assert report["ok"] and report["baseline"]["measured_runs"] == 8
    suite = report["baseline"]["suites"]["a"]
    m1, m2 = _identity(("m1", "team")), _identity(("m2", "solo"))
    m3, m4, m5 = (_identity((name, "solo")) for name in ("m3", "m4", "m5"))
    assert suite["frontier"] == [m1, m2, m3, m5]
    cells = {(row["model"], row["mode"]): row for row in suite["configs"]}
    cell = cells[("m1", "team")]
    assert cell["run_count"] == 2 and [cell[key] for key in METRICS] == [20, 10, 0.5]
    assert cells[("m2", "solo")]["dominated_by"] == []
    assert cells[("m4", "solo")]["dominated_by"] == [m1, m2, m3]
    assert cells[("m2", "team")]["dominated_by"] == [m1, m2, m3, m4, m5]
    assert report["baseline"]["suites"]["b"]["frontier"] == [m4]
    assert report["candidate"]["suites"]["a"]["frontier"] == [m3, m4, m5]
    shift = report["shift"]["a"]
    assert shift["added"] == [m4] and shift["removed"] == [m1, m2]
    assert shift["retained"] == [
        {**m3, "delta": {"mean_tokens": -10, "median_wall_seconds": -5, "mean_score": 0}},
        {**m5, "delta": {"mean_tokens": 1, "median_wall_seconds": 1, "mean_score": 0}},
    ]
    assert report["shift"]["b"] == {"added": [], "removed": [m4], "retained": []}
    assert report["shift"]["c"] == {"added": [m4], "removed": [], "retained": []}
    assert build_report(left, task="a", mode="team")["baseline"]["measured_runs"] == 3
    assert not build_report(left, task="absent")["ok"]


def _dst_faults(db: Path) -> None:
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
        plan = ((None, 1, 2), (1, None, 2), (2, 1, 2), (1, -1, 2),
                (1, 1, 2), (1, 1, 2), (1, 1, 2), (1, 1, 2))
        for index, (score, wall, tokens) in enumerate(plan):
            key = str(index)
            conn.execute("INSERT INTO runs(run_key,task,mode,reward,wall_seconds,tokens_in,tokens_out) "
                         "VALUES (?,'a','team',?,?,?,0)", (key, score, wall, tokens))
            if index != 4:
                conn.execute("INSERT INTO seats(run_key,seat,model) VALUES (?,'s1','m')", (key,))
            if index in (5, 6):
                conn.execute("INSERT INTO seats(run_key,seat,model) VALUES (?,'s2',?)",
                             (key, None if index == 5 else "other"))
    report = build_report(db)
    assert not report["ok"] and report["baseline"]["measured_runs"] == 1
    suite = report["baseline"]["suites"]["a"]
    assert suite["excluded_runs"] == 7
    assert suite["exclusions"] == {"missing_score": 1, "missing_resources": 1, "invalid_score": 1,
                                  "invalid_resources": 1, "unknown_model": 2, "mixed_models": 1}
    assert suite["frontier"] == [_identity(("m", "team"))]


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_cli(left: Path, right: Path, faults: Path, root: Path) -> None:
    code, output, errors = _capture(lambda: main(["--help"]))
    assert code == 0 and not errors
    assert all(flag in output for flag in ("--db", "--compare-db", "--json", "--strict", "--out"))
    args = ["--db", str(left), "--compare-db", str(right)]
    code, rendered, errors = _capture(lambda: main([*args, "--json", "--strict"]))
    assert code == 0 and not errors and rendered == canon(build_report(left, right)) + "\n"
    assert json.loads(rendered)["ok"]
    code, text, errors = _capture(lambda: main(args))
    assert code == 0 and "dominated by" in text and "Frontier shift" in text and not errors
    target = root / "reports" / "frontier.json"
    assert _capture(lambda: main([*args, "--json", "--out", str(target)])) == (0, "", "")
    assert target.read_text(encoding="utf-8") == rendered
    bad = ["--db", str(faults), "--json"]
    for strict in (False, True):
        code, output, errors = _capture(lambda strict=strict: main(bad + (["--strict"] if strict else [])))
        assert code == int(strict) and not errors and not json.loads(output)["ok"]
    for invalid in ([], ["--db", str(root / "missing.db")], [*args, "--task", " "],
                    [*args, "--out", str(left)], [*args, "--out", str(right)]):
        code, output, errors = _capture(lambda invalid=invalid: main(invalid))
        assert code == 2 and not output and "error:" in errors
    assert _capture(lambda: main([*args, "--task", "absent", "--strict"]))[0] == 1


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="rs-frontier-", dir=root) as raw:
        work = Path(raw)
        left, right, shuffled, faults = (work / f"{name}.db" for name in ("left", "right", "shuffled", "faults"))
        _seed(left, False, 42)
        _seed(right, True, 43)
        _seed(shuffled, False, 44)
        _dst_faults(faults)
        before = (left.read_bytes(), right.read_bytes(), faults.read_bytes())
        _dst_frontier(left, right, shuffled)
        _dst_cli(left, right, faults, work)
        assert before == (left.read_bytes(), right.read_bytes(), faults.read_bytes())
        assert not (work / "missing.db").exists()


if __name__ == "__main__":
    raise SystemExit(main())
