from __future__ import annotations

import hashlib
import json
import random
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from . import rescue_grade as grade
from . import rescue_swap as swap
from ._rescue_swap_record import read_report
from ._rescue_swap_repeats import inspect_repeats
from ._rescue_swap_view import render
from ._sim_swap_record import _example
from .spec import TaskContent


def _repeat(task: TaskContent, source: grade.Result, conflict: bool) -> tuple[grade.Result, grade.Result]:
    a, b = grade.paths(task)
    first, other = swap.references(task)
    candidates = [{a: first[a] + "\n" * i, b: other[b] if i == 1 else first[b]} for i in range(4)]
    outcomes = iter([0, 3, 1 if conflict else 0, 2,
                     1, 0, 1, 0 if conflict else 1,
                     2, 1, 0, 0,
                     3, 0, 2, 3])

    def fake(c: TaskContent, files: swap.Files) -> grade.Result:
        assert c == task
        cell = deepcopy(source["evidence"][next(outcomes)])
        del cell["author"], cell["receiver"]
        cell["patch"] = hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()
        return cell

    with patch.object(grade, "grade", side_effect=fake):
        report = swap.evaluate(task, candidates)
        report["references"] = False
    assert next(outcomes, None) is None and report["unique_receivers"] == 2
    tokens = [cell["patch"] for cell in report["evidence"] if cell["receiver"] == 0]
    groups = [
        dict(patch=tokens[0], passing=[[0, 0]] if conflict else [[0, 0], [0, 2]],
             failing=[[0, 2]] if conflict else [], unknown=[[0, 3]]),
        dict(patch=tokens[1], passing=[[1, 3]] if conflict else [],
             failing=[[1, 0], [1, 2]] if conflict else [[1, 0], [1, 2], [1, 3]], unknown=[]),
        dict(patch=tokens[2], passing=[[2, 2], [2, 3]], failing=[], unknown=[[2, 0]]),
        dict(patch=tokens[3], passing=[], failing=[], unknown=[[3, 0], [3, 2], [3, 3]]),
    ]
    expected = dict(replays=16, distinct_patches=8, repeated_patches=4,
                    opposite_verdicts=2 if conflict else 0, incomplete=3,
                    groups=sorted(groups, key=lambda item: item["patch"]))
    return report, expected


def _check(path: Path, report: grade.Result, expected: grade.Result, rng: random.Random) -> None:
    for shuffled in (False, True):
        if shuffled:
            rng.shuffle(report["evidence"])
        saved = json.dumps(report).encode()
        path.write_bytes(saved)
        loaded = read_report(path)
        assert loaded == report
        assert inspect_repeats(loaded) == expected
        assert json.dumps(loaded).encode() == saved
        with patch.object(grade, "_run", side_effect=AssertionError("offline only")):
            html = render(path)
            output = StringIO()
            with redirect_stdout(output):
                code = swap.main(["--audit-repeats", str(path)])
            assert code == int(expected["opposite_verdicts"] > 0)
            assert json.loads(output.getvalue()) == expected
        assert ("Same code, different verdicts" in html) == bool(expected["opposite_verdicts"])
        assert path.read_bytes() == saved


def run_dst(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    path = root / "repeats.json"
    distinct = dict(replays=4, distinct_patches=4, repeated_patches=0,
                    opposite_verdicts=0, incomplete=0, groups=[])
    for seed in (23, 409, 20261223):
        rng = random.Random(seed)
        for task in rng.sample(list(grade.TASKS.values()), len(grade.TASKS)):
            source = _example(task, rng)
            for conflict in (False, True):
                report, expected = _repeat(task, source, conflict)
                _check(path, report, expected, rng)
            _check(path, source, distinct, rng)

    path.write_bytes(b'{"evidence": []}')
    errors, output = StringIO(), StringIO()
    with redirect_stderr(errors), redirect_stdout(output):
        try:
            swap.main(["--audit-repeats", str(path)])
        except SystemExit as exc:
            assert exc.code == 2 and not output.getvalue()
            assert "invalid or inconsistent swap report" in errors.getvalue()
        else:
            raise AssertionError("accepted incomplete report")
