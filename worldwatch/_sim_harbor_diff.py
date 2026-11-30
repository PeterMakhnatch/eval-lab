from __future__ import annotations

import json
from pathlib import Path
from random import Random
from typing import Any

from worldwatch._render_github import (
    _md_cell,
    render_audit_github,
    render_compare_github,
    render_pace,
    render_pace_github,
)
from worldwatch._sim_cases import SimRun
from worldwatch._sim_cooper_audit import _write_cooper_trial
from worldwatch.compare import run_diff, run_pace
from worldwatch.model import InputError
from worldwatch.sim_fixture import encode_jsonl, write_bespoke_trial, write_olam_trial

_STEP = "s11/diff-and-pace"


def _write_json(path: Path, value: dict[str, Any]) -> None:
    path.write_text(json.dumps(value, sort_keys=True), encoding="utf-8")


def _write_diff_trial(arm: Path, index: int, reward: float, cost: float, tokens: int) -> None:
    name = f"probe__shared__i{index:02d}"
    trial = arm / name
    write_olam_trial(trial, trial_name=name, seats=("p1",), reward=reward, cost_per_seat=cost)
    config_path = trial / "config.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["task"] = {"path": f"/sim/{name}", "name": name}
    _write_json(config_path, config)
    (trial / "proxy-usage.jsonl").write_bytes(encode_jsonl([{"total_tokens": tokens, "usd": cost}]))


def _check_two_arm_diff(run: SimRun, root: Path) -> dict[str, Any]:
    left, right = root / "left", root / "right"
    for index, reward in ((1, 1.0), (2, 0.0)):
        _write_diff_trial(left, index, reward, 0.10, 100)
        _write_diff_trial(right, index, 1.0, 0.40, 200)
    html_path = root / "diff.html"
    report, code = run_diff([f"left|pipe\nlabel={left}", f"right={right}"], html_path=html_path, seed=run.seed)
    arms = {arm["arm"]: arm for arm in report["arms"]}
    left_arm = arms["left|pipe\nlabel"]
    pair = report["pairs"][0]
    expected_left = (
        left_arm["cost_per_success_usd"] == 0.2 and left_arm["cost_per_reward_usd"] == 0.2
        and left_arm["reward_per_usd"] == 5.0 and left_arm["success_per_100_usd"] == 500.0
        and left_arm["tokens_per_success"] == 200.0
    )
    expected_pair = (
        pair["cost_ratio"] == 0.25 and pair["cost_per_success_delta_usd"] == -0.2
        and pair["cost_per_success_ratio"] == 0.5 and pair["reward_per_usd_delta"] == 2.5
        and pair["token_delta"] == -100.0
    )
    markdown = render_compare_github(report)
    html = html_path.read_text(encoding="utf-8")
    run.require(_STEP, "two-arm-diff", code == 0 and report["command"] == "diff" and report["triad"] is None and pair["n_paired"] == 2)
    run.require(_STEP, "per-usd-hand-values", expected_left and expected_pair, str({"left": left_arm, "pair": pair}))
    run.require(_STEP, "github-pipe-safe", "left\\|pipe label" in markdown and "left|pipe\nlabel" not in markdown and "\\$" not in markdown)
    run.require(_STEP, "diff-html", "Harbor Diff" in html and "$/Success" in html and "frame-ancestors" not in html)
    cell = _md_cell("a|b\r\nc\ud800\\$1")
    run.require(_STEP, "markdown-cell-sanitized", cell == "a\\|b c\ufffd$1")
    return {"cost_ratio": pair["cost_ratio"], "token_delta": pair["token_delta"]}


def _retitle_cooper(trial: Path, mode: str, hash7: str) -> None:
    slug = f"repo/django__django-1042-{mode}-{hash7}"
    result_path = trial / "result.json"
    config_path = trial / "config.json"
    result = json.loads(result_path.read_text(encoding="utf-8"))
    config = json.loads(config_path.read_text(encoding="utf-8"))
    result["task_name"] = slug
    result["trial_name"] = slug
    config["task"] = {"path": slug, "name": slug}
    config["trial_name"] = slug
    result["config"] = config
    _write_json(result_path, result)
    _write_json(config_path, config)


def _write_cooper_flat(root: Path, rng: Random) -> dict[str, Path]:
    trials = {}
    for mode, fixture_mode, hash7 in (("solo", "solo", "abcdefg"), ("silent", "silent", "b2c3d4e"), ("talk", "talk_clean", "c3d4e5f")):
        trial = _write_cooper_trial(root, fixture_mode, rng)
        _retitle_cooper(trial, mode, hash7)
        trials[mode] = trial
    return trials


def _check_cooper_pace(run: SimRun, root: Path, rng: Random) -> dict[str, Any]:
    trials = _write_cooper_flat(root / "flat", rng)
    split_report, split_code = run_diff([str(root / "flat")], seed=run.seed)
    labels = {arm["arm"] for arm in split_report["arms"]}
    roles = (split_report.get("triad") or {}).get("roles") or {}
    pairs_ok = all(pair["pairing_mode"] == "family_instance" and pair["n_paired"] == 1 for pair in split_report["pairs"])
    run.require(
        _STEP, "flat-cooper-mode-split",
        split_code == 0 and labels == {"solo", "silent", "talk"} and pairs_ok
        and roles == {"S1": "solo", "S0k": "silent", "Sk": "talk", "Sk_guard": None},
        str({"labels": labels, "roles": roles, "pairs": split_report["pairs"]}),
    )
    html_path = root / "pace.html"
    pace_report, pace_code = run_pace(
        [f"{mode}={trials[mode]}" for mode in ("solo", "silent", "talk")],
        html_path=html_path, seed=run.seed,
    )
    html = html_path.read_text(encoding="utf-8")
    github = render_pace_github(pace_report)
    plain = render_pace(pace_report)
    run.require(_STEP, "three-arm-cooper-pace", pace_code == 0 and pace_report["command"] == "pace" and pace_report["triad"]["Sk"]["arm"] == "talk")
    run.require(_STEP, "pace-html", "Harbor PACE Analysis" in html and "frame-ancestors" not in html)
    run.require(_STEP, "pace-renderers", "Coordination Gain (Sk - S0k)" in github and "Headcount (S0k - S1)" in plain and "\\$" not in github + plain)
    return {"split_arms": sorted(labels), "pairing": split_report["pairs"][0]["pairing_mode"]}


def _write_bespoke_arm(root: Path, label: str, suffix: str, reward: float) -> Path:
    arm = root / label
    trial = arm / f"{label}-i01"
    slots = ("agent-0",) if label == "solo" else ("agent-0", "agent-1")
    write_bespoke_trial(trial, trial_name=f"{label}-i01", slots=slots, facings=tuple(f"face-{idx}" for idx in range(len(slots))), reward=reward)
    task_path = f"/sim/demo-i01-{suffix}/task"
    config_path = trial / "config.json"
    result_path = trial / "result.json"
    result = json.loads(result_path.read_text(encoding="utf-8"))
    config = dict(result["config"])
    config["task"]["path"] = task_path
    result["config"] = config
    _write_json(config_path, config)
    _write_json(result_path, result)
    return arm


def _check_bespoke_guard(run: SimRun, root: Path) -> None:
    arms = {
        label: _write_bespoke_arm(root, label, suffix, reward)
        for label, suffix, reward in (("solo", "solo", 0.4), ("silent", "silent", 0.5), ("talk", "team", 0.8), ("guard", "guard", 0.9))
    }
    report, code = run_pace([f"{label}={path}" for label, path in arms.items()], seed=run.seed)
    triad = report["triad"]
    run.require(
        _STEP, "four-arm-bespoke-guard",
        code == 0 and triad["roles"]["Sk_guard"] == "guard" and triad["guard_delta"] == 0.1
        and all(pair["n_paired"] == 1 for pair in report["pairs"]),
        str({"roles": triad["roles"], "pairs": report["pairs"]}),
    )
    incomplete = False
    try:
        run_pace([f"{label}={arms[label]}" for label in ("solo", "silent", "guard")], seed=run.seed)
    except InputError:
        incomplete = True
    run.require(_STEP, "incomplete-triad-rejected", incomplete)


def _check_audit_github(run: SimRun) -> None:
    report = {
        "verdict": "WARN", "counts": {"error": 0, "warn": 1, "note": 0},
        "arms": [{"arm": "a|b", "total_trials": 1, "measured": 1, "unmeasured": 0, "unmeasured_rate": 0.0, "mean_measured_reward": 1.0, "formats": {"olam": 1}}],
        "findings": [{"severity": "warn", "code": "cost", "arm": "a|b", "message": "cost \\$1\r\nnext"}],
        "detectors": {"detector_names": [], "summary": {}}, "trials": [],
    }
    markdown = render_audit_github(report)
    run.require(_STEP, "audit-github-safe", "a\\|b" in markdown and "cost $1 next" in markdown and "\\$" not in markdown)


def exercise_s11_diff_and_pace(run: SimRun, root: Path, rng: Random) -> None:
    run.scenarios += 1
    root.mkdir(parents=True, exist_ok=True)
    diff = _check_two_arm_diff(run, root / "two_arm")
    cooper = _check_cooper_pace(run, root / "cooper", rng)
    _check_bespoke_guard(run, root / "bespoke")
    _check_audit_github(run)
    run.record("s11_diff_pace", {"diff": diff, "cooper": cooper})
