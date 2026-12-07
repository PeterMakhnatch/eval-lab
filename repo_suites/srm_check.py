from __future__ import annotations

import argparse
import contextlib
import io
import json
import math
import random
import sys
import tempfile
from collections import Counter
from collections.abc import Mapping, Sequence
from fractions import Fraction
from pathlib import Path
from typing import Any

from .rt_common import canon

MAX_BYTES = 8 << 20
MAX_EXPERIMENTS = 256
MAX_ARMS = 32
MAX_RUNS = 65_536
MAX_NAME = 128

type Cell = tuple[str, int | str]
type TaskCounts = dict[str, Counter[str]]


def _chi_square_upper_tail(statistic: float, degrees: int) -> float:
    assert 1 <= degrees < MAX_ARMS and math.isfinite(statistic) and statistic >= 0
    x = statistic * 0.5
    if x == 0.0:
        return 1.0
    if degrees % 2:
        upper = math.erfc(math.sqrt(x))
        shape = 0.5
    else:
        upper = math.exp(-x)
        shape = 1.0
    log_x = math.log(x)
    for _ in range((degrees - 1) // 2):
        upper += math.exp(shape * log_x - x - math.lgamma(shape + 1.0))
        shape += 1.0
    return min(1.0, upper)


def _pearson(
    observed: dict[str, int], allocation: dict[str, float]
) -> tuple[dict[str, float], float | None, float | None]:
    assert 2 <= len(allocation) <= MAX_ARMS and observed.keys() == allocation.keys()
    total = sum(observed.values())
    if total == 0:
        return {arm: 0.0 for arm in allocation}, None, None
    weights = {arm: Fraction(weight) for arm, weight in allocation.items()}
    weight_total = sum(weights.values())
    expected = {arm: total * weight / weight_total for arm, weight in weights.items()}
    rounded = {arm: float(n) for arm, n in expected.items()}
    if min(rounded.values()) == 0.0:
        raise ValueError("expected count is too small to represent")
    try:
        statistic = float(sum((observed[arm] - n) ** 2 / n for arm, n in expected.items()))
    except OverflowError as exc:
        raise ValueError("chi-square statistic is too large to represent") from exc
    return rounded, statistic, _chi_square_upper_tail(statistic, len(allocation) - 1)


def _name(value: object, field: str) -> str:
    if not isinstance(value, str) or not 0 < len(value) <= MAX_NAME:
        raise ValueError(f"{field} must be a name of 1 to {MAX_NAME} characters")
    if not value.isprintable() or not value.strip():
        raise ValueError(f"{field} must be a printable, nonblank name")
    return value


def _allocation(raw: object) -> dict[str, float]:
    if not isinstance(raw, dict) or not 2 <= len(raw) <= MAX_ARMS:
        raise ValueError(f"allocation must declare 2 to {MAX_ARMS} arms")
    result = {}
    for arm, weight in sorted(raw.items()):
        _name(arm, "arm")
        if type(weight) not in (float, int) or not 0 < weight <= sys.float_info.max:
            raise ValueError(f"allocation for {arm!r} must be a finite positive number")
        result[arm] = float(weight)
    return result


def _counts(runs: list[Any], allocation: dict[str, float]) -> tuple[TaskCounts, dict[Cell, set[str]]]:
    assert len(runs) <= MAX_RUNS and 2 <= len(allocation) <= MAX_ARMS
    tasks: TaskCounts = {arm: Counter() for arm in allocation}
    cells: dict[Cell, set[str]] = {}
    for index, row in enumerate(runs):
        if not isinstance(row, dict):
            raise ValueError(f"run {index} must be an object")
        arm = _name(row.get("arm"), "run.arm")
        if arm not in allocation:
            raise ValueError(f"run {index}: unplanned arm {arm!r}")
        task = _name(row.get("task"), "run.task")
        seed = row.get("seed")
        if type(seed) is not int:
            seed = _name(seed, "run.seed (integer or string)")
        tasks[arm][task] += 1
        cell = (task, seed)
        if cell not in cells:
            cells[cell] = set()
        cells[cell].add(arm)
    return tasks, cells


def _task_differences(tasks: TaskCounts) -> dict[str, dict[str, int]]:
    reference = next(iter(tasks.values()))
    if all(counts == reference for counts in tasks.values()):
        return {}
    differences = {}
    for task in sorted(set().union(*tasks.values())):
        counts = {arm: counter[task] for arm, counter in tasks.items()}
        if len(set(counts.values())) > 1:
            differences[task] = counts
    assert differences
    return differences


def _missing_cells(cells: dict[Cell, set[str]], arms: set[str]) -> list[dict[str, Any]]:
    assert 2 <= len(arms) <= MAX_ARMS and len(cells) <= MAX_RUNS
    incomplete = (cell for cell, present in cells.items() if len(present) < len(arms))
    result = []
    for task, seed in sorted(incomplete, key=lambda c: (c[0], isinstance(c[1], str), c[1])):
        present = cells[(task, seed)]
        result.append({"task": task, "seed": seed, "present": sorted(present),
                       "missing": sorted(arms - present)})
    return result


def _experiment(raw: object, alpha: float) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("experiment must be an object")
    name = _name(raw.get("name"), "experiment.name")
    try:
        allocation = _allocation(raw.get("allocation"))
        runs = raw.get("runs")
        if not isinstance(runs, list) or len(runs) > MAX_RUNS:
            raise ValueError(f"runs must be an array of at most {MAX_RUNS} runs")
        tasks, cells = _counts(runs, allocation)
        observed = {arm: counter.total() for arm, counter in tasks.items()}
        assert sum(observed.values()) == len(runs)
        expected, statistic, p_value = _pearson(observed, allocation)
    except ValueError as exc:
        raise ValueError(f"experiment {name!r}: {exc}") from exc
    task_differences = _task_differences(tasks)
    reason = "no_runs" if not runs else "task_multiset_mismatch" if task_differences else None
    return {
        "name": name,
        "arms": {arm: {"weight": allocation[arm], "observed": n, "expected": expected[arm]}
                 for arm, n in observed.items()},
        "df": len(allocation) - 1,
        "chi_square": statistic,
        "p_value": p_value,
        "srm": p_value < alpha if p_value is not None else None,
        "small_expected_counts": bool(runs) and min(expected.values()) < 5,
        "comparison": "refused" if reason else "allowed",
        "reason": reason,
        "task_differences": task_differences,
        "missing_cells": _missing_cells(cells, set(allocation)),
    }


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate JSON field")
    return fields


def build_report(path: Path, alpha: float = 0.05) -> dict[str, Any]:
    if not 0 < alpha < 1:
        raise ValueError("alpha must be strictly between 0 and 1")
    with path.open("rb") as source:
        data = source.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError(f"input exceeds {MAX_BYTES} bytes")
    try:
        document = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_fields)
    except RecursionError as exc:
        raise ValueError("input JSON is too deeply nested") from exc
    experiments = document.get("experiments") if isinstance(document, dict) else None
    if not isinstance(experiments, list) or not 1 <= len(experiments) <= MAX_EXPERIMENTS:
        raise ValueError(f"experiments must be an array of 1 to {MAX_EXPERIMENTS} experiments")
    rows = sorted((_experiment(raw, alpha) for raw in experiments), key=lambda row: row["name"])
    if len({row["name"] for row in rows}) != len(rows):
        raise ValueError("duplicate experiment name")
    refused = any(row["comparison"] == "refused" for row in rows)
    ok = not refused and not any(row["srm"] or row["missing_cells"] for row in rows)
    return {"schema": 1, "alpha": alpha, "ok": ok, "refused": refused, "experiments": rows}


def _render(report: dict[str, Any]) -> str:
    lines = [f"Sample-ratio mismatch check (Pearson chi-square, alpha={report['alpha']:g})"]
    for row in report["experiments"]:
        lines.append(f"{row['name']}: comparison={row['comparison']} reason={row['reason'] or '-'}")
        for arm, counts in row["arms"].items():
            lines.append(f"  {arm}: observed={counts['observed']} expected={counts['expected']:.8g} "
                         f"weight={counts['weight']:g}")
        if row["p_value"] is not None:
            lines.append(f"  chi_square={row['chi_square']:.8g} df={row['df']} "
                         f"p_value={row['p_value']:.8g} srm={row['srm']}")
        else:
            lines.append("  chi-square test unavailable: no observed runs")
        if row["small_expected_counts"]:
            lines.append("  At least one expected count is below 5; the p-value is approximate.")
        for task, counts in row["task_differences"].items():
            lines.append(f"  task={canon(task)} counts={canon(counts)}")
        for cell in row["missing_cells"]:
            lines.append(f"  task={canon(cell['task'])} seed={canon(cell['seed'])} "
                         f"present={canon(cell['present'])} missing={canon(cell['missing'])}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.srm_check",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="Test each experiment's arm counts against its planned allocation.\n"
        "Refuse comparisons when task multiplicities differ or no runs exist (exit 1).",
        epilog='Input example:\n'
        '{"experiments": [{"name": "trial", "allocation": {"a": 1, "b": 1},\n'
        '  "runs": [{"arm": "a", "task": "api", "seed": 0},\n'
        '           {"arm": "b", "task": "api", "seed": 0}]}]}\n\n'
        "Allocation values are positive relative weights. Each row counts as one run.\n"
        'Seeds are integers or strings; 1 and "1" are distinct.',
    )
    parser.add_argument("--input", type=Path, required=True, help="experiment manifest (UTF-8 JSON)")
    parser.add_argument("--alpha", type=float, default=0.05, help="flag p-values below alpha (default: 0.05)")
    parser.add_argument("--strict", action="store_true", help="also exit 1 for SRM or missing task/seed cells")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON instead of text")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.input, args.alpha)
        text = canon(report) if args.json else _render(report)
        if args.out is None:
            print(text)
        else:
            if args.out.exists() and args.out.samefile(args.input):
                raise ValueError("--out must not overwrite the input manifest")
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    return int(report["refused"] or (args.strict and not report["ok"]))


def _dst_call(args: Sequence[str]) -> tuple[int, str, str, SystemExit | None]:
    stdout, stderr = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            status = main(list(args))
    except SystemExit as exc:
        assert isinstance(exc.code, int)
        return exc.code, stdout.getvalue(), stderr.getvalue(), exc
    assert isinstance(status, int)
    return status, stdout.getvalue(), stderr.getvalue(), None


def _dst_runs(arms: Sequence[str], cells: Sequence[tuple[str, int | str]]) -> list[dict[str, object]]:
    return [{"arm": arm, "task": task, "seed": seed} for task, seed in cells for arm in arms]


def _dst_input(root: Path, name: str, experiments: Sequence[Mapping[str, object]]) -> Path:
    path = root / name
    path.write_text(json.dumps({"experiments": list(experiments)}), encoding="utf-8")
    return path


def _dst_report(
    root: Path, name: str, experiments: Sequence[Mapping[str, object]], *flags: str, status: int = 0
) -> dict[str, Any]:
    path = _dst_input(root, name, experiments)
    code, out, err, exc = _dst_call(["--input", str(path), "--json", *flags])
    assert code == status and exc is None and err == ""
    report = json.loads(out)
    assert out == canon(report) + "\n"
    return report


def _dst_happy(root: Path) -> None:
    two: dict[str, Any] = {
        "name": "two", "allocation": {"a": 1, "b": 1},
        "runs": _dst_runs(("a", "b"), (("api", 0), ("api", 0), ("db", 1))),
    }
    three: dict[str, Any] = {
        "name": "three", "allocation": {"a": 1, "b": 1, "c": 1},
        "runs": _dst_runs(("a", "b", "c"), (("api", 0), ("api", "0"))),
    }
    experiments = [two, three]
    report = _dst_report(root, "happy.json", experiments)
    assert report["ok"] is True and report["alpha"] == 0.05
    by_name = {row["name"]: row for row in report["experiments"]}
    pair, trio = by_name["two"], by_name["three"]
    assert pair["arms"]["a"]["observed"] == 3 and pair["arms"]["a"]["expected"] == 3.0
    assert pair["chi_square"] == 0.0 and pair["df"] == 1 and pair["p_value"] == 1.0
    assert trio["df"] == 2 and trio["p_value"] == 1.0
    for item in report["experiments"]:
        assert item["srm"] is False and item["comparison"] == "allowed"
        assert item["reason"] is None and item["missing_cells"] == []
    reverse = [{"name": item["name"], "allocation": dict(reversed(list(item["allocation"].items()))),
                "runs": list(reversed(item["runs"]))} for item in reversed(experiments)]
    other = _dst_report(root, "reverse.json", reverse)
    assert report == other
    path = _dst_input(root, "text.json", experiments)
    code, out, err, exc = _dst_call(["--input", str(path)])
    assert code == 0 and exc is None and err == "" and out.endswith("\n")
    assert "two" in out and "three" in out and "allowed" in out
    assert "observed=" in out and "expected=" in out
    code, out, err, exc = _dst_call(["--input", str(path), "--json", "--strict"])
    assert code == 0 and out != "" and err == "" and exc is None
    target = root / "report.json"
    code, out, err, exc = _dst_call(["--input", str(path), "--json", "--out", str(target)])
    assert code == 0 and out == err == "" and exc is None
    assert target.read_text(encoding="utf-8") == canon(report) + "\n"


def _dst_statistics(root: Path) -> None:
    significant = {"name": "significant", "allocation": {"a": 1, "b": 3},
                   "runs": _dst_runs(("a", "b"), [("api", seed) for seed in range(20)])}
    report = _dst_report(root, "significant.json", [significant])
    item = report["experiments"][0]
    assert report["ok"] is False and item["srm"] is True and item["comparison"] == "allowed"
    assert math.isclose(item["chi_square"], 40 / 3) and item["df"] == 1
    assert 0.0 < item["p_value"] < 0.05 and item["missing_cells"] == []
    assert item["arms"]["a"]["expected"] == 10.0 and item["arms"]["b"]["expected"] == 30.0
    strict = _dst_report(root, "strict.json", [significant], "--strict", status=1)
    assert strict == report
    known = {"name": "known", "allocation": {"a": 1, "b": 2, "c": 1},
             "runs": _dst_runs(("a", "b", "c"), [("api", seed) for seed in range(10)])}
    item = _dst_report(root, "known.json", [known])["experiments"][0]
    assert [item["arms"][arm]["expected"] for arm in ("a", "b", "c")] == [7.5, 15.0, 7.5]
    assert math.isclose(item["chi_square"], 10 / 3) and item["df"] == 2
    assert math.isclose(item["p_value"], math.exp(-5 / 3)) and item["srm"] is False
    _dst_report(root, "known-strict.json", [known], "--strict")
    changed = _dst_report(root, "alpha.json", [known], "--alpha", "0.2", "--strict", status=1)
    assert changed["alpha"] == 0.2 and changed["experiments"][0]["srm"] is True
    for df, critical in ((3, 7.814727903251179), (4, 9.487729036781154)):
        assert math.isclose(_chi_square_upper_tail(critical, df), 0.05, rel_tol=1e-10)


def _dst_mismatches(root: Path) -> None:
    absent = {"name": "absent", "allocation": {"a": 1, "b": 1},
              "runs": [{"arm": "a", "task": "api", "seed": 0}]}
    item = _dst_report(root, "absent.json", [absent], status=1)["experiments"][0]
    assert item["comparison"] == "refused" and item["reason"] == "task_multiset_mismatch"
    assert item["task_differences"] == {"api": {"a": 1, "b": 0}}
    assert item["chi_square"] == 1.0 and math.isclose(item["p_value"], 0.3173105078629141)
    assert item["arms"]["b"]["observed"] == 0 and item["arms"]["b"]["expected"] == 0.5
    assert item["missing_cells"] == [{"task": "api", "seed": 0, "present": ["a"], "missing": ["b"]}]
    path = _dst_input(root, "absent-text.json", [absent])
    code, out, err, exc = _dst_call(["--input", str(path)])
    assert code == 1 and exc is None and err == "" and "missing=" in out
    runs = [{"arm": "a", "task": "api", "seed": 0}, {"arm": "a", "task": "api", "seed": 1},
            {"arm": "a", "task": "db", "seed": 2}, {"arm": "b", "task": "api", "seed": 0},
            {"arm": "b", "task": "db", "seed": 1}, {"arm": "b", "task": "db", "seed": 2}]
    multiplicity = {"name": "multiplicity", "allocation": {"a": 1, "b": 1}, "runs": runs}
    item = _dst_report(root, "multiplicity.json", [multiplicity], status=1)["experiments"][0]
    assert item["arms"]["a"]["observed"] == item["arms"]["b"]["observed"] == 3
    assert item["task_differences"] == {"api": {"a": 2, "b": 1}, "db": {"a": 1, "b": 2}}
    assert item["missing_cells"] == [
        {"task": "api", "seed": 1, "present": ["a"], "missing": ["b"]},
        {"task": "db", "seed": 1, "present": ["b"], "missing": ["a"]}]
    seed_runs = [{"arm": "a", "task": "api", "seed": 1}, {"arm": "b", "task": "api", "seed": "1"}]
    seeds = {"name": "seeds", "allocation": {"a": 1, "b": 1}, "runs": seed_runs}
    item = _dst_report(root, "seeds.json", [seeds])["experiments"][0]
    assert item["comparison"] == "allowed" and item["task_differences"] == {}
    assert item["missing_cells"] == [
        {"task": "api", "seed": 1, "present": ["a"], "missing": ["b"]},
        {"task": "api", "seed": "1", "present": ["b"], "missing": ["a"]},
    ]
    _dst_report(root, "seeds-strict.json", [seeds], "--strict", status=1)
    empty = {"name": "empty", "allocation": {"a": 1, "b": 1}, "runs": []}
    report = _dst_report(root, "empty.json", [empty], status=1)
    item = report["experiments"][0]
    assert report["ok"] is False and item["comparison"] == "refused" and item["reason"] == "no_runs"
    assert item["missing_cells"] == [] and item["chi_square"] is item["p_value"] is item["srm"] is None


def _dst_faults(root: Path) -> None:
    code, out, err, exc = _dst_call(["--help"])
    assert code == 0 and exc is not None and "usage:" in out and err == ""
    assert '"experiments"' in out and '"allocation"' in out and '"runs"' in out
    path = root / "syntax.json"
    path.write_text("{", encoding="utf-8")
    first = _dst_call(["--input", str(path), "--json"])
    second = _dst_call(["--input", str(path), "--json"])
    assert first[:3] == second[:3] and first[0] == 2 and first[1] == ""
    assert isinstance(first[3], SystemExit) and isinstance(second[3], SystemExit) and "usage:" in first[2]
    bad = [{}, {"experiments": {}},
           {"experiments": [{"name": "x", "allocation": {"a": 0, "b": 1}, "runs": []}]},
           {"experiments": [{"name": "x", "allocation": {"a": float("nan"), "b": 1}, "runs": []}]},
           {"experiments": [{"name": "x", "allocation": {"a": 1, "b": 1},
                             "runs": [{"arm": "c", "task": "api", "seed": 0}]}]},
           {"experiments": [{"name": "x", "allocation": {f"a{i}": 1 for i in range(33)}, "runs": []}]}]
    for value in bad:
        path.write_text(json.dumps(value), encoding="utf-8")
        code, out, err, exc = _dst_call(["--input", str(path)])
        assert code == 2 and out == "" and "usage:" in err and isinstance(exc, SystemExit)
    valid = _dst_input(root, "valid.json", [{"name": "x", "allocation": {"a": 1, "b": 1}, "runs": []}])
    for args in ([], ["--bogus"], ["--input", str(valid), "--alpha", "0"],
                 ["--input", str(valid), "--alpha", "1"], ["--input", str(valid), "--alpha", "nan"],
                 ["--input", str(root / "missing.json")]):
        code, out, err, exc = _dst_call(args)
        assert code == 2 and out == "" and "usage:" in err and isinstance(exc, SystemExit)


def _dst_dropped_run(root: Path) -> None:
    arms = ("a", "b", "c")
    runs = _dst_runs(arms, [("api", seed) for seed in range(12)])
    allocation = dict.fromkeys(arms, 1)
    rng = random.Random(271828)
    rng.shuffle(runs)
    dropped = runs.pop()
    experiment = {"name": "dropped", "allocation": allocation, "runs": runs}
    item = _dst_report(root, "dropped.json", [experiment], status=1)["experiments"][0]
    arm = dropped["arm"]
    assert item["comparison"] == "refused" and item["reason"] == "task_multiset_mismatch"
    assert item["task_differences"] == {"api": {name: 12 - int(name == arm) for name in arms}}
    assert item["missing_cells"] == [{
        "task": "api", "seed": dropped["seed"], "present": [a for a in arms if a != arm], "missing": [arm],
    }]
    runs.append(dropped)
    assert _dst_report(root, "restored.json", [experiment], "--strict")["ok"]


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as directory:
        base = Path(directory)
        _dst_happy(base)
        _dst_statistics(base)
        _dst_mismatches(base)
        _dst_dropped_run(base)
        _dst_faults(base)


if __name__ == "__main__":
    raise SystemExit(main())
