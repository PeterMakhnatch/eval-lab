from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

MAX_SLOTS = 100_000
TIE = 1e-12
Samples = Mapping[str, Sequence[float | None]]
Report = dict[str, Any]


@dataclass(frozen=True, slots=True)
class _Cell:
    score: float
    scored: int
    missing: int

    def mean(self) -> float:
        assert self.scored > 0
        return self.score / self.scored

    def limit(self, high: bool) -> float:
        assert self.scored + self.missing > 0
        return (self.score + (self.missing if high else 0)) / (self.scored + self.missing)


def _cells(samples: Samples) -> dict[str, _Cell]:
    if len(samples) > MAX_SLOTS or sum(len(v) for v in samples.values()) > MAX_SLOTS:
        raise ValueError(f"sensitivity requires at most {MAX_SLOTS} trials per arm")
    result = {}
    for task, scores in samples.items():
        if not task or not scores:
            raise ValueError("sensitivity requires nonempty task keys and at least one trial per task")
        valid = [v for v in scores if v is not None]
        if any(type(v) not in (int, float) or not 0 <= v <= 1 for v in valid):
            raise ValueError("sensitivity requires rewards between 0 and 1")
        result[task] = _Cell(math.fsum(valid), len(valid), len(scores) - len(valid))
    return result


def _pool(cells: Sequence[_Cell]) -> _Cell:
    assert len(cells) <= MAX_SLOTS
    return _Cell(math.fsum(c.score for c in cells), sum(c.scored for c in cells), sum(c.missing for c in cells))


def _residual(pool: _Cell, cell: _Cell) -> float:
    n = pool.scored - cell.scored
    assert n > 0
    return min(1.0, max(0.0, (pool.score - cell.score) / n))


def _reversal(task: float, run: float) -> bool:
    return min(task, run) < -TIE and max(task, run) > TIE


def _omit(names: list[str], left: list[_Cell], right: list[_Cell], a: _Cell, b: _Cell, total: float) -> Report:
    assert len(left) == len(right) == len(names)
    result: Report = {}
    if len(names) > 1:
        for name, x, y in zip(names, left, right, strict=True):
            task = (total - (y.mean() - x.mean())) / (len(names) - 1)
            run = _residual(b, y) - _residual(a, x)
            result[name] = dict(task_delta=task, run_delta=run, reversal=_reversal(task, run))
    return result


def _bounds(left: list[_Cell], right: list[_Cell]) -> list[float]:
    assert len(left) == len(right) > 0
    return [math.fsum(y.limit(high) - x.limit(not high) for x, y in zip(left, right, strict=True)) / len(left)
            for high in (False, True)]


def sensitivity(baseline: Samples, candidate: Samples) -> Report:
    a, b = _cells(baseline), _cells(candidate)
    shared = a.keys() & b.keys()
    names = sorted(t for t in shared if a[t].scored and b[t].scored)
    left, right = [a[t] for t in names], [b[t] for t in names]
    x, y = _pool(left), _pool(right)
    report: Report = dict(
        matched=len(names), baseline=dict(scored=x.scored, missing=x.missing), candidate=dict(scored=y.scored, missing=y.missing),
        baseline_only=sorted(a.keys() - b.keys()), candidate_only=sorted(b.keys() - a.keys()),
        no_shared_score=sorted(shared.difference(names)), tie_tolerance=TIE, omissions={},
        task_delta=None, run_delta=None, common_delta=None, task_bounds=None, run_bounds=None, reversal=None,
    )
    if not names:
        return report
    pairs = list(zip(left, right, strict=True))
    total = math.fsum(q.mean() - p.mean() for p, q in pairs)
    task = total / len(names)
    run = y.mean() - x.mean()
    common = math.fsum((p.scored / x.scored + q.scored / y.scored) * (q.mean() - p.mean()) / 2 for p, q in pairs)
    tasks, runs = _bounds(left, right), _bounds([x], [y])
    assert tasks[0] - TIE <= task <= tasks[1] + TIE and runs[0] - TIE <= run <= runs[1] + TIE
    report.update(task_delta=task, run_delta=run, common_delta=common, task_bounds=tasks, run_bounds=runs,
                  reversal=_reversal(task, run), omissions=_omit(names, left, right, x, y, total))
    return report


def _points(value: float) -> str:
    if abs(value) <= TIE:
        return "0.00"
    return f"{value * 100:+.2f}" if abs(value) >= 0.00005 else f"{value * 100:+.2g}"


def _drivers(data: Report) -> list[str]:
    removed = [(task, row) for task, row in data["omissions"].items() if not row["reversal"]]
    lines = [f'The sign reverses. Leaving out one task removes the reversal in {len(removed)} of {data["matched"]} cases.']
    for task, row in removed[:3]:
        if task.isascii() and len(task) <= 80 and all(c.isalnum() or c in "-_." for c in task):
            lines.append(f'Without {task}, equal task weights give {_points(row["task_delta"])} '
                         f'and pooled trials give {_points(row["run_delta"])}.')
    if len(removed) + 1 > len(lines):
        lines.append("See omissions in the JSON report for the full list.")
    return lines


def summary(data: Report) -> list[str]:
    count = data["matched"]
    if not count:
        return ["Sensitivity is unavailable. No task has a score on both sides."]
    a, b = data["baseline"], data["candidate"]
    task, run, common = (_points(data[key]) for key in ("task_delta", "run_delta", "common_delta"))
    low, high = map(_points, data["task_bounds"])
    lo, hi = map(_points, data["run_bounds"])
    lines = [
        f"Second minus first across {count} shared scored tasks, in percentage points.",
        f"Equal task weights {task}. Pooled trials {run}. Same trial mix on both sides {common}.",
        f"Missing scores on those tasks, first {a['missing']} of {a['scored'] + a['missing']}, "
        f"second {b['missing']} of {b['scored'] + b['missing']}.",
        f"Allowing each missing score to range from 0 to 1 gives {low} to {high} with equal task weights "
        f"and {lo} to {hi} with pooled trials.",
        "These ranges describe missing scores. They do not measure sampling uncertainty.",
    ]
    if data["reversal"]:
        lines[2:2] = _drivers(data)
    return lines
