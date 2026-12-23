from __future__ import annotations

import hashlib
import json
import random
from pathlib import Path
from unittest.mock import patch

from . import rescue_swap as swap
from .spec import TaskContent

SEEDS = (23, 409, 20261223)


def _verify(matrix: list[list[swap.Score]]) -> None:
    report = swap.summarize(matrix)
    size = len(matrix)
    assert sum(report["matched"].values()) == size
    assert sum(report["swapped"].values()) == size * (size - 1)
    assert report["complete"] == all(None not in row for row in matrix)
    for j, column in enumerate(zip(*matrix, strict=True)):
        record = report["receivers"][j]
        assert record["receiver"] == j and record["matched"] is column[j]
        alternatives = column[:j] + column[j + 1:]
        assert record["swapped"]["pass"] == alternatives.count(True)
        assert record["swapped"]["unknown"] == alternatives.count(None)
        failing = [i for i, value in enumerate(column) if i != j and value is False]
        assert record["failed_with"] == failing
        if column[j] is not True or (not failing and None in alternatives):
            assert record["lost_pass"] is None
        else:
            assert record["lost_pass"] is bool(failing)


def _run(seed: int, task: TaskContent, rng: random.Random) -> None:
    a, b = swap.grader.paths(task)
    originals = swap.references(task)
    original_json = json.dumps(originals, sort_keys=True)
    expected: list[list[swap.Score]] = [[True, False], [None, True]]
    calls = []

    def grade(c: TaskContent, files: swap.Files) -> swap.grader.Result:
        assert c == task and set(files) == {a, b}
        i = [row[a] for row in originals].index(files[a])
        j = [row[b] for row in originals].index(files[b])
        calls.append((i, j))
        token = hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()
        return dict(passed=expected[i][j], patch=token)

    if rng.randrange(2):
        expected[0][1], expected[1][0] = expected[1][0], expected[0][1]
    with patch.object(swap.grader, "grade", side_effect=grade):
        result = swap.evaluate(task, originals)
        repeated_author = [originals[0], {a: originals[0][a], b: originals[1][b]}]
        for bad in (originals[:1], originals * 2, originals * 5, [*originals, {a: "x"}], repeated_author):
            try:
                swap.evaluate(task, bad)
            except ValueError:
                continue
            raise AssertionError((seed, task.name))
    assert json.dumps(originals, sort_keys=True) == original_json
    assert calls == [(0, 0), (0, 1), (1, 0), (1, 1)]
    assert result["unique_receivers"] == 2
    assert result["matrix"] == expected and result["summary"]["lost_pass"] == 1
    assert not result["summary"]["complete"] and result["summary"]["assessable"] == 1
    assert len(result["evidence"]) == 4 and all(set(item) == {"author", "receiver", "passed", "patch"}
                                               for item in result["evidence"])
    _verify(result["matrix"])
    with patch.object(swap.grader, "grade", side_effect=grade):
        repeated = [originals[0], {a: originals[1][a], b: originals[0][b]}]
        assert swap.evaluate(task, repeated)["unique_receivers"] == 1


def simulate(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    for seed in SEEDS:
        rng = random.Random(seed)
        for size in range(2, swap.LIMIT + 1):
            for _ in range(12):
                matrix = [[rng.choice((True, False, None)) for _ in range(size)] for _ in range(size)]
                _verify(matrix)
        for task in swap.grader.TASKS.values():
            _run(seed, task, rng)
