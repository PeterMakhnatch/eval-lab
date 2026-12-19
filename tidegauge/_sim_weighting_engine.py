from __future__ import annotations

import math
from itertools import product
from random import Random

from tidegauge.weighting import MAX_SLOTS, TIE, sensitivity, summary

SEEDS = (2026121920, 2026121921, 2026121922)
Samples = dict[str, list[float | None]]


def _scores(arm: Samples, tasks: list[str], fill: list[int]) -> tuple[float, float]:
    missing = iter(fill)
    rows = [[x if x is not None else next(missing) for x in arm[k]] for k in tasks]
    assert rows and next(missing, None) is None
    return sum(sum(v) / len(v) for v in rows) / len(rows), sum(map(sum, rows)) / sum(map(len, rows))


def _extremes(a: Samples, b: Samples, tasks: list[str]) -> None:
    counts = [sum(arm[t].count(None) for t in tasks) for arm in (a, b)]
    n = sum(counts)
    assert n <= 6
    task, pooled = [], []
    for bits in product((0, 1), repeat=n):
        x, y = _scores(a, tasks, list(bits[:counts[0]]))
        u, v = _scores(b, tasks, list(bits[counts[0]:]))
        task.append(u - x)
        pooled.append(v - y)
    report = sensitivity(a, b)
    assert report["matched"] == len(tasks)
    for name, values in (("task", task), ("run", pooled)):
        lo, hi = report[name + "_bounds"]
        assert abs(lo - min(values)) < TIE and abs(hi - max(values)) < TIE
        assert lo - TIE <= report[name + "_delta"] <= hi + TIE
    assert report["baseline"]["missing"] == counts[0] and report["candidate"]["missing"] == counts[1]


def _walk(seed: int) -> None:
    rng = Random(seed)
    tasks = ["a", "b", "c"]
    a: Samples = {t: [rng.random()] for t in tasks}
    b: Samples = {t: [rng.random()] for t in tasks}
    a.update(extra=[1.0], missing=[None])
    b.update(other=[0.0], missing=[0.5])
    remaining = 6
    for tick in range(16):
        arm = rng.choice((a, b))
        missed = remaining > 0 and tick % 3 == 0
        arm[rng.choice(tasks)].append(None if missed else rng.choice((0.0, 0.25, 1.0)))
        remaining -= int(missed)
        _extremes(a, b, tasks)
        result = sensitivity(a, b)
        reverse = sensitivity(b, a)
        assert result["baseline_only"] == ["extra"] and result["candidate_only"] == ["other"]
        assert result["no_shared_score"] == ["missing"] and reverse["reversal"] == result["reversal"]
        for key in ("task_delta", "run_delta", "common_delta"):
            assert abs(result[key] + reverse[key]) < TIE
        for name in tasks:
            omit = result["omissions"][name]
            direct = sensitivity({k: a[k] for k in tasks if k != name}, b)
            assert omit["reversal"] == direct["reversal"]
            for key in ("task_delta", "run_delta"):
                assert abs(omit[key] - direct[key]) < TIE


def exercise() -> None:
    for seed in SEEDS:
        _walk(seed)
    absent = sensitivity({"a": [None]}, {"a": [1]})
    assert absent["task_delta"] is absent["run_delta"] is absent["reversal"] is None
    assert absent["task_bounds"] is None and "unavailable" in summary(absent)[0]
    for cell in ([], [-1.0], [1.01], [math.nan], [math.inf], [0.0] * (MAX_SLOTS + 1)):
        try:
            sensitivity({"a": cell}, {"a": [1]})
        except ValueError:
            continue
        raise AssertionError("invalid score set accepted")
    tie = sensitivity({"a": [0.1, 0.2]}, {"a": [0.15]})
    assert not tie["omissions"] and not tie["reversal"] and abs(tie["task_delta"]) < TIE
    a: Samples = {"a": [1, 1, 1, 0], "b": [0]}
    b: Samples = {"a": [1], "b": [0, 0, 0, 0]}
    result = sensitivity(a, b)
    assert result["task_delta"] == result["common_delta"] == 0.125 and result["run_delta"] < 0
    assert result["reversal"] and all(not v["reversal"] for v in result["omissions"].values())
    assert "sign reverses" in " ".join(summary(result))
