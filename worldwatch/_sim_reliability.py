from __future__ import annotations

import base64
import hashlib
import html
import json
import math
import os
import re
from collections.abc import Mapping
from fractions import Fraction
from pathlib import Path
from random import Random
from typing import Any
from unittest.mock import patch

from worldwatch._compare_reliability import (
    _pass_at_k_for_task,
    _pass_pow_k_for_task,
    compare_reliability_deltas,
    summarize_arm_reliability,
)
from worldwatch._sim_cases import SimRun
from worldwatch.compare import run_compare
from worldwatch.model import MAX_TRIALS, canonical_json
from worldwatch.sim_fixture import write_olam_trial

_GRID_MAX_N = 64
_GRID_SMALL_N = 12
_GRID_CELLS_MAX = 32_000
_ROUND_TOL = 5.1e-7
_SECTION_MARK = "<h2>Reliability (pass@k / pass^k)</h2>"
_XSS_LABEL = 'rel_<script>alert(2)</script><!--"-->'
_XSS_LABEL_B = "bad_'\"><img></script><svg>&"
_EMPTY_SUMMARY: dict[str, Any] = {"min_measured_per_key": 0, "pass_at_k": {}, "pass_pow_k": {}, "consistency_gap": {}}
_FAIL_REWARDS = (0.0, 0.25, 0.999)
_REAL_SCANDIR = os.scandir
_REAL_ITERDIR = Path.iterdir


def _reverse_scandir(path: str | Path) -> Any:
    with _REAL_SCANDIR(path) as scan:
        entries = list(scan)
    entries.sort(key=lambda entry: entry.name, reverse=True)
    return iter(entries)


def _reverse_iterdir(path: Path) -> Any:
    entries = list(_REAL_ITERDIR(path))
    entries.sort(key=lambda entry: entry.name, reverse=True)
    return iter(entries)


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
        bounds = (
            bounds
            and 0.0 <= p_pow[key] <= p_at["1"] <= p_at[key] <= 1.0
            and 0.0 <= gap[key] <= 1.0
        )
        gap_ok = (
            gap_ok
            and abs(gap[key] - float(want_at - want_pow)) <= _ROUND_TOL
            and abs(gap[key] - (p_at[key] - p_pow[key])) <= 2.0 * _ROUND_TOL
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
    bad: dict[str, list[str]] = {name: [] for name in ("at", "pow", "edge", "order")}
    cells = 0
    for n in range(1, _GRID_MAX_N + 1):
        ks = range(1, n + 1) if n <= _GRID_SMALL_N else sorted({*(int(k) for k in _oracle_ks(n)), n})
        for c in range(n + 1):
            for k in ks:
                cells += 1
                got_at = _pass_at_k_for_task(n, c, k)
                got_pow = _pass_pow_k_for_task(n, c, k)
                got_at_one = _pass_at_k_for_task(n, c, 1)
                checks = (
                    ("at", abs(got_at - float(_oracle_at(n, c, k))) <= 1e-12),
                    ("pow", abs(got_pow - float(_oracle_pow(n, c, k))) <= 1e-12),
                    ("edge", not ((n - c < k and got_at != 1.0) or (c < k and got_pow != 0.0) or (c == n and got_pow != 1.0))),
                    ("order", 0.0 <= got_pow <= got_at_one <= got_at <= 1.0),
                )
                for name, holds in checks:
                    if not holds and len(bad[name]) < 3:
                        bad[name].append(f"n={n} c={c} k={k} at={got_at} pow={got_pow}")
    assert _GRID_SMALL_N * (_GRID_SMALL_N + 1) * (_GRID_SMALL_N + 2) // 6 < cells <= _GRID_CELLS_MAX
    invariants = (
        ("at", "pass-at-k-matches-exact-comb"),
        ("pow", "pass-pow-k-matches-exact-comb"),
        ("edge", "saturated-cells-are-exact"),
        ("order", "pass-pow-k-le-pass-at-1-le-pass-at-k"),
    )
    for name, invariant in invariants:
        run.require("reliability/grid", invariant, not bad[name], f"cells={cells} examples={bad[name]}")

    n = rng.randint(2, _GRID_MAX_N)
    k = rng.choice([int(value) for value in _oracle_ks(n)])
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
    return {"n": n, "k": k, "p": str(p), "cells": cells}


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
    large_groups = {
        "dense": [True] * 17 + [False] * 47,
        "wide": [False] * 31 + [True] * 49,
        "void": [],
    }
    large = summarize_arm_reliability(large_groups, MAX_TRIALS)
    large_checks = _summary_checks(large, [(64, 17), (80, 49)])
    run.require(
        "reliability/large-summary",
        "large-n-exact-eligibility-values-bounds-and-gap",
        all(large_checks.values()) and "60" in large["pass_at_k"] and "64" in large["pass_at_k"],
        str(large),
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
            kind = attempt % 3
            reward = 1.0 if (inst_idx + attempt) % 2 else rng.choice(_FAIL_REWARDS)
            write_olam_trial(
                arm_dir / name,
                trial_name=name,
                reward=reward,
                reward_valid=kind != 0,
                active_timeout_seat="p1" if kind == 1 else None,
                stalled_seat="p1" if kind == 2 else None,
                duration_s=500.0,
            )


def _plan_arm(rng: Random, n_low: int, n_high: int, max_unmeasured: int) -> list[tuple[list[bool], int]]:
    rate = rng.random()
    plan = []
    for _ in range(3):
        outcomes = [rng.random() < rate for _ in range(rng.randint(n_low, n_high))]
        extra = rng.randint(0, max_unmeasured) if max_unmeasured else 0
        unmeasured = len(outcomes) + extra if max_unmeasured else 0
        plan.append((outcomes, unmeasured))
    if max_unmeasured > 0:
        plan[0] = (plan[0][0], max(3, plan[0][1]))
    return plan


def _require_arm(run: SimRun, step: str, summary: Mapping[str, Any], plan: list[tuple[list[bool], int]]) -> None:
    counts = [(len(outcomes), sum(outcomes)) for outcomes, _ in plan]
    measured = sum(n for n, _ in counts)
    passed = sum(c for _, c in counts)
    unmeasured = sum(skipped for _, skipped in plan)
    invalid = sum((skipped + 2) // 3 for _, skipped in plan)
    attrition = {"invalid-reward": invalid, "stalled-seat": unmeasured - invalid}
    checks = _summary_checks(summary, counts)
    run.require(
        step,
        "unmeasured-trials-never-inflate-n-or-count-as-failures",
        summary["measured"] == measured
        and summary["unmeasured"] == unmeasured
        and summary["total_trials"] == measured + unmeasured
        and summary["binary_pass_rate"] == round(passed / measured, 6)
        and summary["attrition_by_reason"] == attrition
        and unmeasured >= measured
        and checks["shape"]
        and checks["values"],
        str({key: summary[key] for key in ("measured", "unmeasured", "attrition_by_reason", *_EMPTY_SUMMARY)}),
    )
    run.require(step, "zero-le-pass-pow-k-le-pass-at-1-le-pass-at-k-le-one", checks["bounds"])
    run.require(step, "consistency-gap-is-pass-at-k-minus-pass-pow-k", checks["gap"])


def _check_compare_html(run: SimRun, html_file: Path, labels: list[str]) -> None:
    text = html_file.read_text(encoding="utf-8")
    escaped = [html.escape(label, quote=True) for label in labels]
    csp_values = re.findall(r'<meta http-equiv="Content-Security-Policy" content="([^"]+)">', text)
    scripts = re.findall(r"<script([^>]*)>(.*?)</script>", text, flags=re.S)
    json_scripts = [body for attrs, body in scripts if 'type="application/json"' in attrs]
    executable = [(attrs, body) for attrs, body in scripts if 'type="application/json"' not in attrs]
    directives: dict[str, list[str]] = {}
    for directive in (csp_values[0] if len(csp_values) == 1 else "").split(";"):
        parts = directive.split()
        if parts:
            directives[str(parts[0])] = [str(part) for part in parts[1:]]
    payload: Any = {}
    if len(json_scripts) == 1:
        try:
            payload = json.loads(json_scripts[0])
        except ValueError:
            payload = {}
    arms = payload.get("arms", []) if isinstance(payload, dict) else []
    json_safe = (
        len(json_scripts) == 1
        and not any(char in json_scripts[0] for char in "<>&")
        and all(token in json_scripts[0] for token in ("\\u003c", "\\u003e", "\\u0026"))
        and [arm.get("arm") for arm in arms] == labels
    )
    markup_safe = all(
        value in text and f'data-filter="{value}"' in text
        for value in escaped
    ) and f"<title>Worldwatch Compare — {escaped[0]}, {escaped[1]}</title>" in text
    raw_safe = all(raw not in text for raw in (*labels, "<script>alert(2)</script>", "<img>", "<svg>", "<!--"))
    digest = ""
    if len(executable) == 1:
        digest = base64.b64encode(hashlib.sha256(executable[0][1].encode("utf-8")).digest()).decode("ascii")
    sources = directives.get("script-src", [])
    csp_safe = (
        len(csp_values) == 1
        and directives.get("default-src") == ["'none'"]
        and len(scripts) == 2
        and len(executable) == 1
        and len(json_scripts) == 1
        and "src=" not in executable[0][0]
        and "'unsafe-inline'" not in sources
        and sources == [f"'sha256-{digest}'"]
    )
    run.require(
        "reliability/html",
        "multi-attempt-report-shows-escaped-reliability-section",
        text.count(_SECTION_MARK) == 1 and '<th class="num">k=2</th>' in text and markup_safe and raw_safe,
    )
    run.require("reliability/html-json", "embedded-json-is-inert-and-round-trips-adversarial-labels", json_safe)
    run.require("reliability/csp", "single-inline-script-has-exclusive-sha256-authorization", csp_safe, f"sources={sources}")
    run.require("reliability/html", "report-is-offline", re.search(r"https?://", text, re.IGNORECASE) is None)


def _exercise_enumeration_order(
    run: SimRun,
    specs: list[str],
    arm_dir: Path,
    html_file: Path,
    baseline: Mapping[str, Any],
) -> None:
    expected_json = canonical_json(baseline).encode("utf-8")
    expected_html = html_file.read_bytes()
    for mode in ("scandir", "iterdir"):
        patcher = patch("os.scandir", new=_reverse_scandir) if mode == "scandir" else patch.object(Path, "iterdir", new=_reverse_iterdir)
        with patcher:
            entries = list(os.scandir(arm_dir)) if mode == "scandir" else list(arm_dir.iterdir())
            report, _ = run_compare(specs, html_path=html_file.with_name(f"reliability_{mode}.html"), seed=run.seed, stall_seconds=1.0)
        names = [entry.name for entry in entries]
        actual_json = canonical_json(report).encode("utf-8")
        actual_html = html_file.with_name(f"reliability_{mode}.html").read_bytes()
        holds = names == sorted(names, reverse=True) and actual_json == expected_json and actual_html == expected_html
        run.require(
            f"reliability/enumeration-{mode}",
            "reversed-stdlib-order-preserves-byte-identical-json-and-html",
            holds,
            f"reversed={names == sorted(names, reverse=True)} json={actual_json == expected_json} html={actual_html == expected_html}",
        )


def _exercise_compare_reliability(run: SimRun, root: Path, rng: Random) -> dict[str, Any]:
    plan_a = _plan_arm(rng, 2, 5, 3)
    plan_b = [*_plan_arm(rng, 2, 5, 3), ([], 3)]
    arm_a, arm_b = root / "multi_a", root / "multi_b"
    _write_arm(arm_a, "A", plan_a, rng)
    _write_arm(arm_b, "B", plan_b, rng)
    html_file = root / "reliability.html"
    specs = [f"{_XSS_LABEL}={arm_a}", f"{_XSS_LABEL_B}={arm_b}"]
    rep_fwd, _ = run_compare(specs, html_path=html_file, seed=run.seed, stall_seconds=1.0)
    rep_rev, _ = run_compare([specs[1], specs[0]], seed=run.seed, stall_seconds=1.0)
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
    _check_compare_html(run, html_file, [_XSS_LABEL, _XSS_LABEL_B])
    _exercise_enumeration_order(run, specs, arm_a, html_file, rep_fwd)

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
