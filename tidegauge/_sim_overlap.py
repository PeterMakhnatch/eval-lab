from __future__ import annotations

import json
from collections.abc import Callable
from itertools import product
from random import Random
from typing import Any

from tidegauge.commands import overlap


def _population(n: int) -> dict[tuple[int, int], set[tuple[int, int, int, int, int]]]:
    assert 1 <= n <= 6
    sample: dict[tuple[int, int], set[tuple[int, int, int, int, int]]] = {}
    for outcomes in product(range(4), repeat=n):
        neither, gains, losses, both = [outcomes.count(k) for k in range(4)]
        key = (losses + both, gains + both)
        sample.setdefault(key, set()).add((both, losses, gains, neither, losses + gains))
    return sample


def _exercise(n: int, rng: Random, require: Callable[..., None]) -> None:
    for (a, b), tables in _population(n).items():
        target = rng.randrange(n + 1)
        observed = rng.choice(sorted(tables))
        marginal = overlap.analyze(n, a, b, limit=target)
        bounds = marginal["totals_only"]
        few, many = bounds["fewest"], bounds["most"]
        require("overlap", "extremes attainable", tuple(few.values()) in tables and tuple(many.values()) in tables)
        possible = set(range(few["changes"], many["changes"] + 1, 2))
        require("overlap", "every step attained", possible == {r[4] for r in tables} and len(tables) == bounds["possible_tables"])
        decisions = {t[1] <= target for t in tables}
        outcome = "unresolved" if len(decisions) == 2 else "within_limit" if True in decisions else "over_limit"
        require("overlap", "exact threshold", marginal["decision"] == outcome)
        answer = overlap.analyze(n, a, b, both=observed[0], limit=target)
        require("overlap", "pairing recovered", tuple(answer["observed"].values()) == observed)
        require("overlap", "gate with overlap", answer["decision"] == ("within_limit" if observed[1] <= target else "over_limit"))
        swapped = overlap.analyze(n, b, a, both=observed[0])
        require("overlap", "swap reverses the roles", swapped["net"] == -answer["net"] and swapped["observed"]["regressions"] == observed[2])


def run_checks(seed: int, require: Callable[..., None], capture: Callable[[list[str]], Any]) -> None:
    rng = Random(seed)
    _exercise(1 + seed % 6, rng, require)
    n = rng.randint(100, overlap.MAX_PAIRS)
    a = rng.randint(1, n - 1)
    checks = ["overlap", str(n), str(a), str(a), "--max-regressions", "0"]
    for label, flags, code in (("lost links", [], 2), ("same passes", ["--both", str(a)], 0),
                               ("opposing changes", ["--both", str(a - 1)], 1)):
        result = capture([*checks, *flags, "--json"])
        require("overlap", label, result.status == code and not result.exception)
        record = json.loads(result.stdout)
        require("overlap", "equal marginal totals", record["net"] == 0 and (record["observed"] is None) == (code == 2))
    for bad in ([*checks, "--both", str(a + 1)], ["overlap", "4", "3", "3", "--both", "1"],
                ["overlap", "0", "0", "0"], ["overlap", "2", "3", "1"], ["overlap", "2", "-1", "1"],
                ["overlap", "1", "1", "1", "--max-regressions", "-1"]):
        error = capture(bad)
        require("overlap", "reject bad counts", error.status == 3 and not error.stdout and not error.exception)
    human = capture(checks)
    require("overlap", "request joint counts", human.status == 2 and "Supply --both" in human.stdout)
