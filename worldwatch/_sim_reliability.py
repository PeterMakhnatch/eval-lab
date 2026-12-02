from __future__ import annotations

import math
from collections.abc import Mapping
from fractions import Fraction
from pathlib import Path
from random import Random
from typing import Any

from worldwatch._compare_reliability import (
    _pass_at_k_for_task,
    _pass_pow_k_for_task,
    compare_reliability_deltas,
    summarize_arm_reliability,
)
from worldwatch._sim_cases import SimRun
from worldwatch.compare import run_compare
from worldwatch.model import MAX_TRIALS
from worldwatch.sim_fixture import write_olam_trial

_GRID_MAX_N = 12
_GRID_CELLS = 728
_ROUND_TOL = 5.1e-7
_SECTION_MARK = "<h2>Reliability (pass@k / pass^k)</h2>"
_XSS_LABEL = 'rel_<script>alert(2)</script><!--"-->'
_EMPTY_SUMMARY: dict[str, Any] = {"min_measured_per_key": 0, "pass_at_k": {}, "pass_pow_k": {}, "consistency_gap": {}}
_FAIL_REWARDS = (0.0, 0.25, 0.999)


def _oracle_at(n: int, c: int, k: int) -> Fraction:
    return 1 - Fraction(math.comb(n - c, k), math.comb(n, k))


def _oracle_pow(n: int, c: int, k: int) -> Fraction:
    return Fraction(math.comb(c, k), math.comb(n, k))


def _oracle_ks(limit: int) -> list[str]:
    return [str(k) for k in range(1, limit + 1) if k % 5 == 0 or (k & (k - 1)) == 0]


def _summary_checks(summary: Mapping[str, Any], counts: list[tuple[int, int]]) -> dict[str, bool]:
    live = [(n, c) for n, c in counts if n > 0]
    floor_n = min((n for n, _ in live), default=0)
    ks = _oracle_ks(floor_n)
    p_at, p_pow, gap = summary["pass_at_k"], summary["pass_pow_k"], summary["consistency_gap"]
    shape = summary["min_measured_per_key"] == floor_n and list(p_at) == ks and list(p_pow) == ks and list(gap) == ks
    values = bounds = gap_ok = shape
    for key in ks if shape else []:
        k = int(key)
        want_at = sum((_oracle_at(n, c, k) for n, c in live), Fraction(0)) / len(live)
        want_pow = sum((_oracle_pow(n, c, k) for n, c in live), Fraction(0)) / len(live)
        values = values and abs(p_at[key] - float(want_at)) <= _ROUND_TOL and abs(p_pow[key] - float(want_pow)) <= _ROUND_TOL
        bounds = bounds and 0.0 <= p_pow[key] <= p_at[key] <= 1.0
        gap_ok = (
            gap_ok
            and abs(gap[key] - float(want_at - want_pow)) <= _ROUND_TOL
            and abs(gap[key] - (p_at[key] - p_pow[key])) <= 3.0 * _ROUND_TOL
        )
    return {"shape": shape, "values": values, "bounds": bounds, "gap": gap_ok}


def _deltas_flip(
    left: Mapping[str, Any],
    right: Mapping[str, Any],
    forward: tuple[Mapping[str, float], Mapping[str, float]],
    backward: tuple[Mapping[str, float], Mapping[str, float]],
) -> bool:
    holds = True
    for field, fwd, rev in (("pass_at_k", forward[0], backward[0]), ("pass_pow_k", forward[1], backward[1])):
        shared = [k for k in left[field] if k in right[field]]
        holds = (
            holds
            and list(fwd) == shared
            and list(rev) == shared
            and all(fwd[k] == -rev[k] for k in shared)
            and all(fwd[k] == round(left[field][k] - right[field][k], 6) for k in shared)
        )
    return holds


def _exercise_estimator_grid(run: SimRun, rng: Random) -> dict[str, Any]:
    grid = [(n, c, k) for n in range(1, _GRID_MAX_N + 1) for c in range(n + 1) for k in range(1, n + 1)]
    assert len(grid) == _GRID_CELLS
    at_bad = pow_bad = edge_bad = order_bad = 0
    for n, c, k in grid:
        got_at, got_pow = _pass_at_k_for_task(n, c, k), _pass_pow_k_for_task(n, c, k)
        at_bad += abs(got_at - float(_oracle_at(n, c, k))) > 1e-12
        pow_bad += abs(got_pow - float(_oracle_pow(n, c, k))) > 1e-12
        edge_bad += (n - c < k and got_at != 1.0) or (c < k and got_pow != 0.0) or (c == n and got_pow != 1.0)
        order_bad += not (0.0 <= got_pow <= got_at <= 1.0)
    run.require("reliability/grid", "pass-at-k-matches-exact-comb", at_bad == 0, f"mismatches={at_bad}")
    run.require("reliability/grid", "pass-pow-k-matches-exact-comb", pow_bad == 0, f"mismatches={pow_bad}")
    run.require("reliability/grid", "saturated-cells-are-exact", edge_bad == 0, f"mismatches={edge_bad}")
    run.require("reliability/grid", "pass-pow-k-never-exceeds-pass-at-k", order_bad == 0, f"mismatches={order_bad}")

    n = rng.randint(2, _GRID_MAX_N)
    k = rng.randint(1, n)
    p = Fraction(rng.randint(1, 19), 20)
    mean_at = mean_pow = Fraction(0)
    for c in range(n + 1):
        weight = math.comb(n, c) * p**c * (1 - p) ** (n - c)
        mean_at += weight * Fraction(_pass_at_k_for_task(n, c, k))
        mean_pow += weight * Fraction(_pass_pow_k_for_task(n, c, k))
    run.require(
        "reliability/unbiased",
        "binomial-expectation-recovers-true-pass-at-k-and-pass-pow-k",
        abs(float(mean_at - (1 - (1 - p) ** k))) <= 1e-12 and abs(float(mean_pow - p**k)) <= 1e-12,
        f"n={n} k={k} p={p}",
    )
    return {"n": n, "k": k, "p": str(p)}


def _random_groups(rng: Random, floor_n: int) -> dict[str, list[bool]]:
    rate = rng.random()
    return {
        f"key{idx}": [rng.random() < rate for _ in range(floor_n + rng.randint(0, 4))]
        for idx in range(rng.randint(1, 6))
    }


def _exercise_summary_properties(run: SimRun, rng: Random) -> dict[str, Any]:
    groups = _random_groups(rng, rng.choice((1, 2, 3, 5, 8, 10, 16)))
    other = _random_groups(rng, rng.choice((1, 2, 4, 5, 9, 20)))
    counts = [(len(v), sum(v)) for v in groups.values()]
    base = summarize_arm_reliability(groups, MAX_TRIALS)
    other_summary = summarize_arm_reliability(other, MAX_TRIALS)
    checks = _summary_checks(base, counts)
    run.require("reliability/summary", "min-measured-and-eligible-k-match-oracle", checks["shape"], str(base))
    run.require("reliability/summary", "macro-estimates-match-exact-fractions", checks["values"], str(base))
    run.require("reliability/summary", "zero-le-pass-pow-k-le-pass-at-k-le-one", checks["bounds"], str(base))
    run.require("reliability/summary", "consistency-gap-is-pass-at-k-minus-pass-pow-k", checks["gap"], str(base))

    padded = summarize_arm_reliability({**groups, "void_a": [], "void_b": ()}, MAX_TRIALS)
    as_failure = summarize_arm_reliability({**groups, "void_a": [False]}, MAX_TRIALS)
    run.require(
        "reliability/unmeasured",
        "zero-measured-keys-are-excluded-not-failed",
        padded == base and as_failure["pass_at_k"]["1"] <= base["pass_at_k"]["1"] and as_failure["min_measured_per_key"] == 1,
    )
    run.require(
        "reliability/unmeasured",
        "no-measured-key-returns-empty-summary",
        summarize_arm_reliability({}, MAX_TRIALS) == _EMPTY_SUMMARY
        and summarize_arm_reliability({"void": []}, MAX_TRIALS) == _EMPTY_SUMMARY,
    )
    size = rng.randint(2, 20)
    all_pass = summarize_arm_reliability({"a": [True] * size, "b": [True] * (size + 1)}, MAX_TRIALS)
    all_fail = summarize_arm_reliability({"a": [False] * size}, MAX_TRIALS)
    run.require(
        "reliability/extremes",
        "all-pass-is-one-and-all-fail-is-zero-at-every-k",
        set(all_pass["pass_pow_k"].values()) == {1.0}
        and set(all_pass["consistency_gap"].values()) == {0.0}
        and set(all_fail["pass_at_k"].values()) == {0.0}
        and all_pass["min_measured_per_key"] == all_fail["min_measured_per_key"] == size,
    )
    forward = compare_reliability_deltas(base, other_summary)
    backward = compare_reliability_deltas(other_summary, base)
    self_at, self_pow = compare_reliability_deltas(base, base)
    run.require(
        "reliability/deltas",
        "reversal-negates-deltas-over-shared-k",
        _deltas_flip(base, other_summary, forward, backward)
        and set(self_at.values()) == {0.0}
        and set(self_pow.values()) == {0.0},
        f"{forward} vs {backward}",
    )
    return {"base": base, "shared_k": list(forward[0])}


def _write_arm(arm_dir: Path, tag: str, plan: list[tuple[list[bool], int]], rng: Random) -> None:
    for inst_idx, (outcomes, unmeasured) in enumerate(plan, 1):
        stem = f"relfam__cond__i{inst_idx:02d}"
        for attempt, passed in enumerate(outcomes):
            name = f"{stem}__{tag}m{attempt:02d}Qx"
            write_olam_trial(arm_dir / name, trial_name=name, reward=1.0 if passed else rng.choice(_FAIL_REWARDS))
        for attempt in range(unmeasured):
            name = f"{stem}__{tag}u{attempt:02d}Qx"
            write_olam_trial(arm_dir / name, trial_name=name, reward=rng.choice((0.0, 1.0)), stalled_seat="p1", duration_s=500.0)


def _plan_arm(rng: Random, n_low: int, n_high: int, max_unmeasured: int) -> list[tuple[list[bool], int]]:
    rate = rng.random()
    plan = [
        ([rng.random() < rate for _ in range(rng.randint(n_low, n_high))], rng.randint(0, max_unmeasured))
        for _ in range(3)
    ]
    if max_unmeasured > 0:
        plan[0] = (plan[0][0], max(1, plan[0][1]))
    return plan


def _require_arm(run: SimRun, step: str, summary: Mapping[str, Any], plan: list[tuple[list[bool], int]]) -> None:
    counts = [(len(outcomes), sum(outcomes)) for outcomes, _ in plan]
    measured = sum(n for n, _ in counts)
    unmeasured = sum(skipped for _, skipped in plan)
    checks = _summary_checks(summary, counts)
    run.require(
        step,
        "unmeasured-trials-never-inflate-n-or-count-as-failures",
        summary["measured"] == measured
        and summary["unmeasured"] == unmeasured
        and summary["total_trials"] == measured + unmeasured
        and checks["shape"]
        and checks["values"],
        str({key: summary[key] for key in ("measured", "unmeasured", *_EMPTY_SUMMARY)}),
    )
    run.require(step, "zero-le-pass-pow-k-le-pass-at-k-le-one", checks["bounds"])
    run.require(step, "consistency-gap-is-pass-at-k-minus-pass-pow-k", checks["gap"])


def _exercise_compare_reliability(run: SimRun, root: Path, rng: Random) -> dict[str, Any]:
    plan_a = _plan_arm(rng, 2, 5, 2)
    plan_b = [*_plan_arm(rng, 2, 5, 2), ([], 1)]
    arm_a, arm_b = root / "multi_a", root / "multi_b"
    _write_arm(arm_a, "A", plan_a, rng)
    _write_arm(arm_b, "B", plan_b, rng)
    html_file = root / "reliability.html"
    rep_fwd, _ = run_compare([f"{_XSS_LABEL}={arm_a}", f"rel_b={arm_b}"], html_path=html_file, seed=run.seed)
    rep_rev, _ = run_compare([f"rel_b={arm_b}", f"{_XSS_LABEL}={arm_a}"], seed=run.seed)
    sum_a, sum_b = rep_fwd["arms"]
    _require_arm(run, "reliability/compare-a", sum_a, plan_a)
    _require_arm(run, "reliability/compare-b", sum_b, plan_b)
    pair_fwd, pair_rev = rep_fwd["pairs"][0], rep_rev["pairs"][0]
    run.require(
        "reliability/compare-deltas",
        "reversing-arms-negates-pass-at-k-and-pass-pow-k-deltas",
        "2" in pair_fwd["pass_at_k_deltas"]
        and _deltas_flip(
            sum_a, sum_b,
            (pair_fwd["pass_at_k_deltas"], pair_fwd["pass_pow_k_deltas"]),
            (pair_rev["pass_at_k_deltas"], pair_rev["pass_pow_k_deltas"]),
        ),
        f"{pair_fwd['pass_at_k_deltas']} vs {pair_rev['pass_at_k_deltas']}",
    )
    html_txt = html_file.read_text(encoding="utf-8")
    run.require(
        "reliability/html",
        "multi-attempt-report-shows-escaped-reliability-section",
        html_txt.count(_SECTION_MARK) == 1
        and '<th class="num">k=2</th>' in html_txt
        and "rel_&lt;script&gt;alert(2)&lt;/script&gt;" in html_txt
        and "<script>alert(2)</script>" not in html_txt
        and "<!--" not in html_txt
        and "default-src 'none'" in html_txt
        and "http://" not in html_txt
        and "https://" not in html_txt,
    )

    solo_a, solo_b = root / "single_a", root / "single_b"
    plan_solo_a, plan_solo_b = _plan_arm(rng, 1, 1, 0), _plan_arm(rng, 1, 1, 0)
    _write_arm(solo_a, "A", plan_solo_a, rng)
    _write_arm(solo_b, "B", plan_solo_b, rng)
    solo_html = root / "single.html"
    rep_solo, _ = run_compare([f"solo_a={solo_a}", f"solo_b={solo_b}"], html_path=solo_html, seed=run.seed)
    run.require(
        "reliability/html",
        "single-attempt-report-reports-k-one-and-omits-section",
        [list(arm["pass_at_k"]) for arm in rep_solo["arms"]] == [["1"], ["1"]]
        and list(rep_solo["pairs"][0]["pass_pow_k_deltas"]) == ["1"]
        and _SECTION_MARK not in solo_html.read_text(encoding="utf-8"),
    )
    return {"a": {k: sum_a[k] for k in _EMPTY_SUMMARY}, "b": {k: sum_b[k] for k in _EMPTY_SUMMARY}, "deltas": pair_fwd["pass_pow_k_deltas"]}


def exercise_reliability(run: SimRun, root: Path, rng: Random) -> None:
    run.scenarios += 1
    root.mkdir(parents=True, exist_ok=True)
    grid = _exercise_estimator_grid(run, rng)
    props = _exercise_summary_properties(run, rng)
    compared = _exercise_compare_reliability(run, root, rng)
    run.record("reliability", {"grid": grid, "props": props, "compare": compared})
