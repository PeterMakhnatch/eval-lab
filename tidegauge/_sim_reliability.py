from __future__ import annotations

import math
from collections.abc import Callable
from fractions import Fraction
from itertools import pairwise
from pathlib import Path
from random import Random
from typing import Any

from tidegauge import _sim_weights, render
from tidegauge.model import Arm, Counting, Trial
from tidegauge.reliability import (
    MAX_K,
    STABILITY,
    TRANSITIONS,
    arm_reliability,
    compare_reliability,
    parse_pass_ks,
    roster_key,
    unbiased_pass_at_k,
    unbiased_pass_pow_k,
)
from tidegauge.sim_fixture import FAULTS, TrialSpec, draw, write_arm, write_trial

Report = Callable[..., dict[str, Any] | None]
Require = Callable[..., None]
Capture = Callable[[list[str]], Any]
Estimator = Callable[[int, int, int], float | None]
Matrix = dict[str, list[float]]
Pairs = list[tuple[int, int]]
Plan = list[tuple[str, int, float, tuple[str, ...]]]

_GRID_N = 8
_RANDOM_N = 60
_KS = (1, 2, 3)
_K_FLAG = "3,1,2"
_REWARDS = (0.0, 0.25, 0.5, 0.999, 1.0)
_WEIGHTS = ((1, 0, 0, 0, 0), (0, 0, 0, 0, 1), (2, 1, 1, 1, 3), (1, 1, 1, 1, 1))
_THRESHOLDS = (0.25, 0.5, 1.0)
_BAD_KS = ("", "0", "-1", "abc")
_GARBAGE = ("1,,2", "1.5", "2,x", " ", ",", "1;2", "+1", "\uff11", "1e2", "0x2", str(MAX_K + 1), "1," * 40 + "1")
_BAD_THRESHOLDS = (float("nan"), float("inf"), float("-inf"), True, False)
_ROSTERS = (("p1", "p2"), ("p1", "p2", "p3"), ("lead", "worker"), ("a",))
_DROPS = (("always_pass", "flaky"), ("always_pass", "always_fail"), ("flaky", "always_fail"))
_TOL = 1e-12
assert all(tuple(sorted(roster)) == roster for roster in _ROSTERS)


def _raises(action: Callable[[], object]) -> bool:
    try:
        action()
    except ValueError:
        return True
    return False


def _same(a: float | None, b: float | None) -> bool:
    return a is b if a is None or b is None else abs(a - b) <= _TOL


def _require_all(require: Require, step: str, checks: dict[str, bool]) -> None:
    for invariant, holds in checks.items():
        require(step, invariant, holds)


def _curve(estimator: Estimator, n: int, c: int) -> list[float]:
    return [value for k in range(1, n + 1) if (value := estimator(n, c, k)) is not None]


def _cell(n: int, c: int) -> dict[str, bool]:
    at, power = _curve(unbiased_pass_at_k, n, c), _curve(unbiased_pass_pow_k, n, c)
    if not len(at) == len(power) == n:
        return {"defined-for-every-k-up-to-n": False}
    exact = all(
        at[k - 1] == float(1 - Fraction(math.comb(n - c, k), math.comb(n, k)))
        and power[k - 1] == float(Fraction(math.comb(c, k), math.comb(n, k)))
        for k in range(1, n + 1)
    )
    outside = [(n, c, 0), (n, c, -1), (n, c, n + 1), (n, c, n + 7), (n, -1, 1), (n, n + 1, 1), (0, 0, 1)]
    values = {*at, *power}
    return {
        "defined-for-every-k-up-to-n": True,
        "equals-exact-combinatorics": exact,
        "pass-pow-k<=pass-at-1<=pass-at-k-within-0-and-1": all(
            0.0 <= p <= at[0] <= a <= 1.0 for a, p in zip(at, power, strict=True)
        ),
        "pass-at-k-never-decreases-with-k": all(low <= high for low, high in pairwise(at)),
        "pass-pow-k-never-increases-with-k": all(high >= low for high, low in pairwise(power)),
        "pass-at-1-equals-pass-pow-1-equals-c-over-n": at[0] == power[0] == c / n,
        "no-pass-gives-0-and-all-pass-gives-1": (c != 0 or values == {0.0}) and (c != n or values == {1.0}),
        "none-outside-the-valid-range": all(
            estimator(*args) is None for estimator in (unbiased_pass_at_k, unbiased_pass_pow_k) for args in outside
        ),
    }


def _estimators(rng: Random, require: Require) -> None:
    cells = [(n, c) for n in range(1, _GRID_N + 1) for c in range(n + 1)]
    cells += [(n, rng.randint(0, n)) for n in (rng.randint(_GRID_N + 1, _RANDOM_N) for _ in range(12))]
    failed: dict[str, list[str]] = {}
    for n, c in cells:
        for invariant, holds in _cell(n, c).items():
            failed.setdefault(invariant, []).extend([] if holds else [f"n={n} c={c}"])
    for invariant, where in failed.items():
        require("reliability/estimator", invariant, not where, ", ".join(where[:6]))


def _parsing(rng: Random, require: Require) -> None:
    step = "reliability/parse"
    wanted = rng.sample(range(1, 40), rng.randint(1, 6))
    parts = [f"{rng.choice(('', ' '))}{k}{rng.choice(('', ' '))}" for k in (*wanted, rng.choice(wanted))]
    rng.shuffle(parts)
    raw = ",".join(parts)
    require(step, "sorted-unique-whole-numbers", parse_pass_ks(raw) == tuple(sorted(set(wanted))), repr(raw))
    require(step, "largest-k-accepted", parse_pass_ks(str(MAX_K)) == (MAX_K,))
    accepted = [bad for bad in (*_BAD_KS, *_GARBAGE) if not _raises(lambda bad=bad: parse_pass_ks(bad))]
    require(step, "invalid-values-raise-value-error", not accepted, repr(accepted))


def _trial(task: str, index: int, reward: Any, seats: tuple[str, ...] = (), valid: bool = True) -> Trial:
    name = f"{task}__{index:03d}"
    return Trial(
        path=Path(name), trial_name=name, task=task, task_name=task, task_checksum=None, source="sim",
        agent="sim-agent", agent_version="1", model="sim/model", environment="docker", reward=reward,
        valid=valid, rewards={}, exception=None, started_at=None, finished_at=None, phase_seconds={},
        tokens_in=None, tokens_cache=None, tokens_out=None, cost_usd=None, seats=seats,
    )


def _matrix(rng: Random) -> Matrix:
    out: Matrix = {}
    for index in range(rng.randint(1, 8)):
        out[f"t{index:03d}"] = rng.choices(_REWARDS, rng.choice(_WEIGHTS), k=rng.randint(1, 6))
    return out


def _pairs(matrix: Matrix, threshold: float) -> Pairs:
    return [(len(rewards), sum(1 for reward in rewards if reward >= threshold)) for rewards in matrix.values()]


def _arm(name: str, matrix: Matrix) -> Arm:
    trials = [_trial(task, i, reward) for task, rewards in matrix.items() for i, reward in enumerate(rewards)]
    return Arm(name, tuple(trials))


def _label(n: int, c: int) -> str:
    if n < 2:
        return "insufficient"
    return "always_pass" if c == n else "always_fail" if c == 0 else "flaky"


def _exact(pairs: Pairs, k: int) -> tuple[float | None, float | None]:
    live = [(n, c) for n, c in pairs if n >= k]
    if not live:
        return None, None
    at = sum((1 - Fraction(math.comb(n - c, k), math.comb(n, k)) for n, c in live), Fraction(0)) / len(live)
    power = sum((Fraction(math.comb(c, k), math.comb(n, k)) for n, c in live), Fraction(0)) / len(live)
    return float(at), float(power)


def _matches(summary: dict[str, Any], pairs: Pairs, ks: tuple[int, ...]) -> dict[str, bool]:
    labels = [_label(n, c) for n, c in pairs]
    at, power, eligible = summary["pass_at_k"], summary["pass_pow_k"], summary["eligible_tasks"]
    exact = {k: _exact(pairs, k) for k in ks}
    return {
        "task-and-trial-counts-equal-truth": summary["total_tasks"] == len(pairs)
        and summary["trials"] == sum(n for n, _ in pairs)
        and list(eligible) == [str(k) for k in ks]
        and all(eligible[str(k)] == sum(1 for n, _ in pairs if n >= k) for k in ks),
        "macro-means-equal-exact-combinatorics": all(
            _same(at[str(k)], exact[k][0]) and _same(power[str(k)], exact[k][1]) for k in ks
        ),
        "macro-pass-pow-k<=pass-at-k-within-0-and-1": all(
            at[str(k)] is None or 0.0 <= power[str(k)] <= at[str(k)] <= 1.0 for k in ks
        ),
        "stability-counts-equal-truth-and-sum-to-tasks": summary["stability"]
        == {name: labels.count(name) for name in STABILITY},
    }


def _arms(rng: Random, require: Require) -> None:
    step = "reliability/arm"
    threshold = rng.choice(_THRESHOLDS)
    matrix = _matrix(rng)
    ks = tuple(sorted(rng.sample(range(1, 8), rng.randint(1, 4))))
    arm = _arm("a", matrix)
    clean = arm_reliability(arm, ks, Counting.VALID, threshold)
    _require_all(require, step, _matches(clean, _pairs(matrix, threshold), ks))
    require(step, "clean-solo-arm-has-no-roster-and-no-rejected-value",
            clean["by_roster"] == [] and clean["rejected_values"] == 0)
    task = rng.choice(sorted(matrix))
    junk = rng.sample(_BAD_THRESHOLDS, rng.randint(1, len(_BAD_THRESHOLDS)))
    missing = rng.randint(0, 2)
    extra = [_trial(task, 100 + i, value) for i, value in enumerate(junk)]
    extra += [_trial(task, 200 + i, None, valid=False) for i in range(missing)]
    dirty = Arm("a", (*arm.trials, *extra))
    valid = arm_reliability(dirty, ks, Counting.VALID, threshold)
    require(step, "bool-and-non-finite-and-missing-rewards-excluded-when-valid-trials-count",
            valid == {**clean, "rejected_values": len(junk)})
    every = arm_reliability(dirty, ks, Counting.ALL, threshold)
    padded = {**matrix, task: [*matrix[task], *[-1.0] * (len(junk) + missing)]}
    _require_all(require, f"{step}/all", _matches(every, _pairs(padded, threshold), ks))
    require(f"{step}/all", "bool-and-non-finite-rewards-fail-and-are-reported", every["rejected_values"] == len(junk))
    accepted = [
        bad for bad in _BAD_THRESHOLDS
        if not _raises(lambda bad=bad: arm_reliability(arm, ks, Counting.VALID, bad))
        or not _raises(lambda bad=bad: compare_reliability(arm, arm, ks, Counting.VALID, bad))
    ]
    require(step, "bool-and-non-finite-threshold-raise-value-error", not accepted, repr(accepted))


def _seated(plan: Plan, rng: Random | None) -> Arm:
    trials = []
    for task, index, reward, seats in plan:
        order = seats if rng is None else tuple(rng.sample(seats, len(seats)))
        trials.append(_trial(task, index, reward, order))
    return Arm("r", tuple(trials))


def _rosters(rng: Random, require: Require) -> None:
    step = "reliability/roster"
    matrix = _matrix(rng)
    choices = [*rng.sample(_ROSTERS, rng.randint(1, len(_ROSTERS))), ()]
    plan: Plan = [
        (task, i, reward, rng.choice(choices)) for task, rewards in matrix.items() for i, reward in enumerate(rewards)
    ]
    first, second, plain = (arm_reliability(_seated(plan, order), _KS, Counting.VALID) for order in (rng, rng, None))
    require(step, "seat-order-never-changes-the-report", first == second == plain)
    keys = sorted({seats for *_, seats in plan if seats})
    rows = first["by_roster"]
    require(step, "one-entry-for-each-sorted-roster", [tuple(row["roster"]) for row in rows] == keys)
    require(step, "roster-key-ignores-seat-order",
            all(roster_key(tuple(rng.sample(seats, len(seats)))) == seats for seats in keys))
    require(step, "roster-trials-sum-to-seated-trials",
            sum(row["trials"] for row in rows) == sum(1 for *_, seats in plan if seats))
    for row in rows:
        sub: Matrix = {}
        for task, _, reward, seats in plan:
            if seats == tuple(row["roster"]):
                sub.setdefault(task, []).append(reward)
        _require_all(require, f"{step}/{','.join(row['roster'])}", _matches(row, _pairs(sub, 1.0), _KS))


def _delta_checks(forward: dict[str, Any], reverse: dict[str, Any], same: dict[str, Any]) -> dict[str, bool]:
    rows = [
        (forward[measure][k], reverse[measure][k], same[measure][k])
        for measure in ("pass_at_k", "pass_pow_k")
        for k in forward["eligible_tasks"]
    ]
    there, back, still = forward["transitions"], reverse["transitions"], same["transitions"]
    return {
        "delta-is-candidate-minus-base": all(
            f["delta"] is None if f["base"] is None else f["delta"] == f["candidate"] - f["base"] for f, _, _ in rows
        ),
        "swapped-arms-negate-the-delta": forward["eligible_tasks"] == reverse["eligible_tasks"] and all(
            (f["base"], f["candidate"]) == (r["candidate"], r["base"])
            and (f["delta"] is None if r["delta"] is None else f["delta"] == -r["delta"])
            for f, r, _ in rows
        ),
        "self-delta-is-zero": all(s["delta"] in (None, 0.0) and s["base"] == s["candidate"] for *_, s in rows),
        "transitions-sum-to-shared-tasks": all(
            tuple(report["transitions"]) == TRANSITIONS
            and sum(report["transitions"].values()) == report["shared_tasks"]
            for report in (forward, reverse, same)
        ),
        "swapped-arms-mirror-the-transitions": there["regressed"] == back["stabilized"] + back["improved"]
        and back["regressed"] == there["stabilized"] + there["improved"]
        and all(there[name] == back[name] for name in ("still_flaky", "unchanged", "insufficient")),
        "self-has-no-stability-change": still["stabilized"] == still["improved"] == still["regressed"] == 0,
    }


def _paired(rng: Random, require: Require) -> None:
    step = "reliability/pair"
    threshold = rng.choice(_THRESHOLDS)
    left, right = _matrix(rng), _matrix(rng)
    a, b = _arm("a", left), _arm("b", right)
    forward, reverse, same = (
        compare_reliability(x, y, _KS, Counting.VALID, threshold) for x, y in ((a, b), (b, a), (a, a))
    )
    _require_all(require, step, _delta_checks(forward, reverse, same))
    shared = sorted(set(left) & set(right))
    exact = forward["shared_tasks"] == len(shared)
    for k in _KS:
        tasks = [task for task in shared if len(left[task]) >= k and len(right[task]) >= k]
        base = _exact(_pairs({task: left[task] for task in tasks}, threshold), k)
        candidate = _exact(_pairs({task: right[task] for task in tasks}, threshold), k)
        for got, index in ((forward["pass_at_k"][str(k)], 0), (forward["pass_pow_k"][str(k)], 1)):
            exact = exact and _same(got["base"], base[index]) and _same(got["candidate"], candidate[index])
        exact = exact and forward["eligible_tasks"][str(k)] == len(tasks)
    require(step, "paired-values-use-only-tasks-eligible-in-both-arms", exact)
    before = dict(zip(left, (_label(n, c) for n, c in _pairs(left, threshold)), strict=True))
    after = dict(zip(right, (_label(n, c) for n, c in _pairs(right, threshold)), strict=True))
    moves = [(before[task], after[task]) for task in shared]
    truth = {
        "stabilized": moves.count(("flaky", "always_pass")),
        "still_flaky": moves.count(("flaky", "flaky")),
        "regressed": sum(1 for move in moves if move in _DROPS),
        "insufficient": sum(1 for move in moves if "insufficient" in move),
    }
    got = {name: forward["transitions"][name] for name in truth}
    require(step, "transitions-equal-truth", got == truth, f"{got} versus {truth}")


def _fixture(root: Path, rng: Random, seed: int) -> tuple[list[Path], Matrix, int, str]:
    tasks = rng.randint(2, 6)
    attempts = [rng.randint(1, 4) for _ in range(tasks)]
    seats = [rng.choice((0, 2, 3)), rng.choice((2, 3))]
    arms = [draw(rng, [rng.choice((0.0, 0.5, 1.0)) for _ in range(tasks)], attempts) for _ in seats]
    paths = [root / f"rel-{index}" for index in range(len(arms))]
    for path, outcomes, count in zip(paths, arms, seats, strict=True):
        write_arm(path, outcomes, count)
    fault = FAULTS[seed] if seed < len(FAULTS) else rng.choice(FAULTS)
    index = 0 if fault == "duplicate-trial" else attempts[0]
    write_trial(paths[0] / "fault", TrialSpec("t000", index, 1.0, seats[0], fault))
    return paths, arms[1], seats[1], fault


def _section(step: str, argv: list[str], require: Require, capture: Capture) -> list[list[str]]:
    default, full = capture(argv).stdout, capture([*argv, "--pass-k", _K_FLAG]).stdout
    head = default.rstrip("\n")
    unchanged = bool(head) and full.startswith(head + "\n\nreliability: ")
    require(step, "default-text-unchanged-and-reliability-section-added-after-it",
            unchanged and "pass@" not in default and "pass^" not in default)
    return [line.split() for line in full[len(head):].splitlines()]


def _score_rows(step: str, rows: list[dict], arms: list[dict], binary: bool, require: Require) -> None:
    for row, arm in zip(rows, arms, strict=True):
        at, power = row["pass_at_k"], row["pass_pow_k"]
        holds = (
            row["trials"] == arm["trials"]
            and row["eligible_tasks"]["1"] == row["total_tasks"] == arm["tasks"]
            and at["1"] == power["1"]
            and (not binary or _same(at["1"], arm["score"]))
        )
        require(f"{step}/{row['name']}", "k-1-equals-the-score-and-its-counts", holds, f"{at['1']} versus {arm['score']}")


def _score(
    paths: list[Path], clean: Matrix, seats: int, fault: str, report: Report, require: Require, capture: Capture
) -> None:
    names = [f"p{index}" for index in range(1, seats + 1)]
    for counting in ("valid", "all"):
        step = f"reliability/score/{counting}"
        options = ("--trials", counting)
        plain = report(f"{step}/default", "score", paths, options=options)
        full = report(step, "score", paths, options=(*options, "--pass-k", _K_FLAG))
        if plain is None or full is None:
            continue
        rows = full.get("reliability", [])
        rest = {key: value for key, value in full.items() if key != "reliability"}
        attached = "reliability" not in plain and rest == plain and len(rows) == len(paths)
        require(step, "reliability-attached-and-default-json-unchanged", attached)
        if not attached:
            continue
        _score_rows(step, rows, full["arms"], fault != "out-of-range-reward" or counting == "valid", require)
        _require_all(require, f"{step}/clean", _matches(rows[1], _pairs(clean, 1.0), _KS))
        summary = {key: value for key, value in rows[1].items() if key not in ("name", "threshold", "by_roster")}
        require(f"{step}/clean", "one-roster-equal-to-the-arm", rows[1]["by_roster"] == [{"roster": names, **summary}])
        tails = [tokens[-4:] for tokens in _section(step, ["score", *map(str, paths), *options], require, capture)]
        wanted = [
            [k, str(row["eligible_tasks"][k]), render.pct(row["pass_at_k"][k]), render.pct(row["pass_pow_k"][k])]
            for row in rows
            for k in row["eligible_tasks"]
        ]
        require(step, "text-shows-the-json-values", all(cells in tails for cells in wanted))


def _compare(paths: list[Path], report: Report, require: Require, capture: Capture) -> None:
    step = "reliability/compare"
    flags = ("--pass-k", _K_FLAG)
    plain = report(f"{step}/default", "compare", paths)
    forward = report(step, "compare", paths, options=flags)
    reverse = report(f"{step}/swapped", "compare", paths[::-1], options=flags)
    same = report(f"{step}/self", "compare", [paths[1], paths[1]], options=flags)
    if plain is None or forward is None or reverse is None or same is None:
        return
    rest = {key: value for key, value in forward.items() if key != "reliability"}
    attached = "reliability" not in plain and rest == plain and all("reliability" in r for r in (forward, reverse, same))
    require(step, "reliability-attached-and-default-json-unchanged", attached)
    if not attached:
        return
    paired = forward["reliability"]
    _require_all(require, step, _delta_checks(paired, reverse["reliability"], same["reliability"]))
    first = paired["pass_at_k"]["1"]
    holds = (
        paired["eligible_tasks"]["1"] == paired["shared_tasks"] == forward["shared_tasks"]
        and first == paired["pass_pow_k"]["1"]
        and _same(first["base"], forward["score_baseline"])
        and _same(first["candidate"], forward["score_candidate"])
        and _same(first["delta"], forward["difference"])
    )
    require(step, "k-1-equals-the-compared-scores", holds, f"{first} versus {forward['difference']}")
    heads = [tokens[:4] for tokens in _section(step, ["compare", *map(str, paths)], require, capture)]
    wanted = [
        [k, str(tasks), render.pct(paired["pass_at_k"][k]["base"]), render.pct(paired["pass_at_k"][k]["candidate"])]
        for k, tasks in paired["eligible_tasks"].items()
    ]
    require(step, "text-shows-the-json-values", list(paired["eligible_tasks"]) == ["1", "2", "3"]
            and all(cells in heads for cells in wanted))


def _usage(rng: Random, paths: list[Path], require: Require, capture: Capture) -> None:
    commands = (("score", [str(paths[0])]), ("compare", [str(path) for path in paths]))
    cases = [
        [command, *where, f"--pass-k={raw}"]
        for command, where in commands
        for raw in (*_BAD_KS, *rng.sample(_GARBAGE, 2))
    ]
    cases += [["score", str(paths[0]), "--pass-k", raw] for raw in _BAD_KS]
    cases += [
        [command, *where, "--pass-k", "1", f"--pass-threshold={bad}"]
        for command, where in commands
        for bad in ("nan", "inf", "-inf")
    ]
    cases += [[command, *where, "--pass-threshold", "0.5"] for command, where in commands]
    cases += [[command, *where, "--pass-k", "2", "--metric", "cost_usd"] for command, where in commands]
    for argv in cases:
        out = capture(argv)
        clean = (
            out.status == 3
            and not out.exception
            and out.stdout == ""
            and out.stderr.startswith("tidegauge: --pass-")
            and out.stderr.count("\n") == 1
            and "Traceback" not in out.stderr
        )
        require("reliability/usage", "invalid-flag-exits-3-with-one-line-and-no-traceback", clean,
                f"{argv[0]} {argv[-2:]}: status {out.status} {out.exception} {out.stderr.strip()}")


def _boundaries(require: Require) -> None:
    for threshold in (-1e100, -0.5, 0.0, 0.5, 1e100):
        below = math.nextafter(threshold, -math.inf)
        matrix = {"equal": [threshold, threshold], "below": [below, below]}
        report = arm_reliability(_arm("boundary", matrix), (1, 2), Counting.VALID, threshold)
        step = f"reliability/boundary/{threshold:g}"
        _require_all(require, step, _matches(report, [(2, 2), (2, 0)], (1, 2)))
        counts = report["stability"]
        holds = counts["always_pass"] == counts["always_fail"] == 1 and counts["flaky"] == 0
        require(step, "equality-passes-and-next-float-below-fails", holds, f"{threshold!r} versus {below!r}")


def _roster_arm(name: str, matrix: Matrix, rosters: tuple[tuple[str, ...], ...]) -> Arm:
    trials = [
        _trial(task, index, reward, rosters[(index + len(task)) % len(rosters)])
        for task, rewards in matrix.items() for index, reward in enumerate(rewards)
    ]
    return Arm(name, tuple(trials))


def _multi_roster(require: Require) -> None:
    p = 0.5
    f = math.nextafter(p, -math.inf)
    left = {
        "shared": [p, f, p], "improved": [f, f], "regressed": [p, p],
        "unchanged": [p, p], "flaky": [p, f], "short": [p], "left_only": [p],
    }
    right = {
        "shared": [p, p, p], "improved": [p, p], "regressed": [f, f],
        "unchanged": [p, p], "flaky": [f, p], "short": [p, p], "right_only": [f],
    }
    base_rosters = (("a", "b"), ("c",))
    cases = (("disjoint", (("d", "e"), ("f",))), ("overlapping", (("a", "b"), ("c", "d"))))
    ks = (1, 2, 3, 4)
    for case, candidate_rosters in cases:
        a, b = _roster_arm("a", left, base_rosters), _roster_arm("b", right, candidate_rosters)
        forward, reverse, same = (compare_reliability(x, y, ks, Counting.VALID, p) for x, y in ((a, b), (b, a), (a, a)))
        step = f"reliability/multi-roster/{case}"
        _require_all(require, step, _delta_checks(forward, reverse, same))
        expected = dict(zip(TRANSITIONS, (1, 1, 1, 1, 1, 1), strict=True))
        require(step, "mixed-stability-transitions-equal-truth", forward["shared_tasks"] == 6
                and forward["transitions"] == expected, forward["transitions"])
        nulls = all(report["eligible_tasks"]["4"] == 0 and all(
            report[metric]["4"][field] is None for metric in ("pass_at_k", "pass_pow_k") for field in ("base", "candidate", "delta")
        ) for report in (forward, reverse, same))
        require(step, "k-greater-than-every-n-is-null", nulls)
        summaries = [arm_reliability(arm, ks, Counting.VALID, p) for arm in (a, b)]
        tables = all([tuple(row["roster"]) for row in summary["by_roster"]] == sorted(rosters)
                      and sum(row["trials"] for row in summary["by_roster"]) == summary["trials"]
                      for summary, rosters in zip(summaries, (base_rosters, candidate_rosters), strict=True))
        require(step, "roster-tables-are-sorted-and-complete", tables)
        for roster in sorted(set(base_rosters) & set(candidate_rosters)):
            ar = Arm("a", tuple(trial for trial in a.trials if roster_key(trial.seats) == roster))
            br = Arm("b", tuple(trial for trial in b.trials if roster_key(trial.seats) == roster))
            fwd, rev, self = (compare_reliability(x, y, ks, Counting.VALID, p) for x, y in ((ar, br), (br, ar), (ar, ar)))
            _require_all(require, f"{step}/{','.join(roster)}", _delta_checks(fwd, rev, self))
            rows = [next(row for row in summary["by_roster"] if tuple(row["roster"]) == roster) for summary in summaries]
            filtered = [arm_reliability(arm, ks, Counting.VALID, p)["by_roster"] for arm in (ar, br)]
            require(step, "roster-table-matches-filtered-arm", filtered == [[row] for row in rows])


def _invalid_rewards(rng: Random, require: Require) -> None:
    clean = _matrix(rng)
    arm = _arm("invalid", clean)
    values = (float("nan"), float("inf"), float("-inf"), True, False, -1.0, -0.25, None)
    bad = [_trial("bad", index, value, valid=index < 5) for index, value in enumerate(values)]
    dirty = Arm("invalid", (*arm.trials, *bad))
    baseline = arm_reliability(arm, _KS, Counting.VALID)
    valid = arm_reliability(dirty, _KS, Counting.VALID)
    every = arm_reliability(dirty, _KS, Counting.ALL)
    require("reliability/invalid", "invalid-rewards-excluded-when-valid-trials-count",
            valid == {**baseline, "rejected_values": 5}, valid)
    _require_all(require, "reliability/invalid/all", _matches(every, [*_pairs(clean, 1.0), (len(values), 0)], _KS))
    require("reliability/invalid/all", "invalid-rewards-fail-and-non-finite-values-are-reported",
            every["rejected_values"] == 5, every["rejected_values"])


def _render_determinism(rng: Random, require: Require) -> None:
    from tidegauge.commands.score import reliability_text
    arm = _roster_arm("render", _matrix(rng), (("a", "b"), ("c",)))
    reverse = Arm("render", tuple(reversed(arm.trials)))
    first = arm_reliability(arm, _KS, Counting.VALID)
    repeated = arm_reliability(arm, _KS, Counting.VALID)
    reversed_report = arm_reliability(reverse, _KS, Counting.VALID)
    texts = ["\n".join(reliability_text([row])).encode("utf-8") for row in (first, repeated, reversed_report)]
    require("reliability/render", "repeated-text-is-byte-identical", texts[0] == texts[1])
    require("reliability/render", "reversed-trials-preserve-report-and-text-bytes",
            first == reversed_report and texts[0] == texts[2])


def run_checks(seed: int, root: Path, report_fn: Report, require_fn: Require, capture_fn: Capture) -> None:
    assert 0 <= seed < 2**64 and root.is_dir()
    rng = Random(f"{seed}:reliability")
    _estimators(rng, require_fn)
    _parsing(rng, require_fn)
    _arms(rng, require_fn)
    _rosters(rng, require_fn)
    _paired(rng, require_fn)
    _boundaries(require_fn)
    _multi_roster(require_fn)
    _invalid_rewards(rng, require_fn)
    _render_determinism(rng, require_fn)
    home = root / "reliability"
    home.mkdir()
    paths, clean, seats, fault = _fixture(home, rng, seed)
    _score(paths, clean, seats, fault, report_fn, require_fn, capture_fn)
    _compare(paths, report_fn, require_fn, capture_fn)
    _usage(rng, paths, require_fn, capture_fn)
    _sim_weights.run_checks(seed, root, report_fn, require_fn, capture_fn)
