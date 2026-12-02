from __future__ import annotations

import json
import os
from collections.abc import Callable, Sequence
from math import nextafter
from pathlib import Path
from random import Random
from typing import Any
from unittest.mock import patch

from worldwatch._io import discover_trials
from worldwatch._sim_cases import SimRun
from worldwatch._sim_workflow import _write_paired_trial
from worldwatch.model import parse_strict_json
from worldwatch.render import to_json
from worldwatch.shakeout import CHECK_NAMES, run_shakeout
from worldwatch.sim_fixture import write_olam_trial

_FAMILY = "probe_v1"
_BASE_TRIALS = 6
_FAULTY_TRIALS = 5
_TIMEOUT_EXC = {"exception_type": "VerifierTimeoutError"}
_RATE_CHECKS = (
    ("attrition_parity", "unmeasured"),
    ("seat_liveness", "inactive_slots"),
    ("seat_liveness", "faulted_trials"),
    ("verifier_faults", "faults"),
    ("verifier_faults", "timeouts"),
    ("telemetry", "zero_trials"),
)

RunCli = Callable[[list[str]], tuple[int, str, str, str]]


def _write_arm(arm_dir: Path, suffix: str, rewards: Sequence[float], *, faulty: int = 0, **fault_knobs: Any) -> list[Path]:
    assert 0 <= faulty <= len(rewards) <= 32
    paths: list[Path] = []
    for idx, reward in enumerate(rewards, start=1):
        knobs = fault_knobs if idx <= faulty else {}
        paths.append(
            _write_paired_trial(arm_dir, family=_FAMILY, condition="ctrl", inst_idx=idx, suffix=suffix, reward=reward, **knobs)
        )
    assert len(paths) == len(rewards)
    return paths


def _patch_result(trial_dir: Path, **fields: Any) -> None:
    res_path = trial_dir / "result.json"
    doc = json.loads(res_path.read_text(encoding="utf-8"))
    doc.update(fields)
    res_path.write_text(json.dumps(doc), encoding="utf-8")


def _write_no_model_arm(arm_dir: Path, count: int) -> None:
    assert 0 < count <= 32
    for idx in range(1, count + 1):
        name = f"{_FAMILY}__ctrl__i{idx:02d}__Cc33Dd4"
        write_olam_trial(arm_dir / name, trial_name=name, seats=("p1", "p2"), events=[], no_model=True, reward=1.0)


def _targets(arm_a: Path, arm_b: Path, swap: bool = False) -> list[str]:
    pair = [f"a={arm_a}", f"b={arm_b}"]
    return pair[::-1] if swap else pair


def _checks(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {row["check"]: row for row in report["checks"]}


def _p_signature(report: dict[str, Any]) -> list[Any]:
    checks = _checks(report)
    sig: list[Any] = [report["passed"], checks["reward_drift"]["permutation_p"]]
    sig.extend(checks[name][field]["fisher_p"] for name, field in _RATE_CHECKS)
    for row in checks["seat_liveness"]["seats"]:
        sig.extend([row["seat"], row["active"]["fisher_p"], row["traced"]["fisher_p"], row["faulted"]["fisher_p"]])
    return sig


class _ReverseDirectoryOrder:
    def __getattr__(self, name: str) -> Any:
        return getattr(os, name)

    def scandir(self, path: Path) -> list[os.DirEntry[str]]:
        with os.scandir(path) as entries:
            result = list(entries)
        result.reverse()
        return result


def _reverse_trial_scan(path: Path) -> list[tuple[Path, str]]:
    trials = discover_trials(path)
    trials.reverse()
    return trials


def _arm_schema(arm: Any, label: str) -> bool:
    if not isinstance(arm, dict) or arm.get("arm") != label:
        return False
    counts = [arm.get(key) for key in ("measured", "unmeasured", "total_trials")]
    if not all(isinstance(n, int) and not isinstance(n, bool) and 0 <= n <= 32 for n in counts):
        return False
    names = arm.get("trial_names")
    return (isinstance(names, list) and len(names) == arm["total_trials"] == arm["measured"] + arm["unmeasured"]
            and all(isinstance(name, str) for name in names) and names == sorted(names))


def _json_cli(run: SimRun, run_cli: RunCli, argv: list[str], report: dict[str, Any], outcome: str) -> None:
    expected_failed = {"clean": [], "split": [], "subthreshold": [], "drift": ["reward_drift"]}[outcome]
    step = f"shakeout/cli-{outcome}"
    rc, out, err, exc = run_cli(["shakeout", *argv, "--seed", str(run.seed), "--json"])
    run.require(step, "exit-and-streams", rc == int(bool(expected_failed)) and not err and not exc, f"rc={rc}")
    run.require(step, "cli-bytes-match-api-json", out == to_json(report) + "\n")
    try:
        doc = parse_strict_json(out)
    except ValueError:
        run.require(step, "strict-json-object", False)
        return
    keys = {"command", "mode", "alpha", "stall_seconds", "max_reward_gap", "max_rate_gap", "min_count_gap",
            "seed", "passed", "failed_checks", "arms", "checks"}
    split = outcome == "split"
    if split:
        keys.add("source")
    if not isinstance(doc, dict) or doc.keys() != keys:
        run.require(step, "report-keys", False)
        return
    rows, arms = doc["checks"], doc["arms"]
    run.require(step, "header-and-verdict", doc["command"] == "shakeout" and isinstance(doc["seed"], int)
                and not isinstance(doc["seed"], bool) and doc["seed"] == run.seed
                and doc["mode"] == ("split" if split else "arms") and doc["passed"] is (not expected_failed)
                and doc["failed_checks"] == expected_failed)
    run.require(step, "ordered-checks-status-and-reasons", isinstance(rows, list) and len(rows) == len(CHECK_NAMES)
                and all(isinstance(row, dict) and row.get("check") == name
                        and row.get("status") == ("fail" if name in expected_failed else "pass")
                        and isinstance(row.get("reasons"), list) and bool(row["reasons"]) == (name in expected_failed)
                        for name, row in zip(CHECK_NAMES, rows, strict=True)))
    labels = ["arm_a", "arm_b"] if split else ["a", "b"]
    run.require(step, "arm-accounting", isinstance(arms, list) and len(arms) == 2
                and all(_arm_schema(arm, label) for arm, label in zip(arms, labels, strict=True)))


def _clean_cli(run: SimRun, arm_a: Path, arm_b: Path, run_cli: RunCli) -> None:
    argv = ["shakeout", *_targets(arm_a, arm_b), "--seed", str(run.seed)]
    rc_gh, out_gh, _, exc_gh = run_cli([*argv, "--github"])
    rc_txt, out_txt, _, exc_txt = run_cli(argv)
    divider = any(
        line.startswith("|") and set(line.replace("|", "").replace(" ", "")) <= {"-", ":"} and "-" in line
        for line in out_gh.splitlines()
    )
    run.require(
        "shakeout/clean-github",
        "github-exit-zero-heading-and-table-divider",
        rc_gh == 0 and exc_gh == "" and bool(out_gh) and "## Harbor Shakeout" in out_gh and divider and "\\$" not in out_gh,
    )
    run.require(
        "shakeout/clean-text",
        "text-exit-zero-starts-with-pass",
        rc_txt == 0 and exc_txt == "" and out_txt.startswith("shakeout: PASS"),
    )


def _clean_arms(run: SimRun, root: Path, rng: Random, run_cli: RunCli) -> dict[str, Any]:
    arm_a, arm_b = root / "clean_a", root / "clean_b"
    count = rng.randint(4, 7)
    rewards = [round(rng.random(), 4) for _ in range(count)]
    _write_arm(arm_a, "Aa11Bb2", rewards)
    _write_arm(arm_b, "Cc33Dd4", rewards)
    rep, rc = run_shakeout(_targets(arm_a, arm_b), seed=run.seed)
    reverse = _ReverseDirectoryOrder()
    with patch("worldwatch._io.os", reverse), patch("worldwatch._audit_discover.os", reverse):
        rep_again, _ = run_shakeout(_targets(arm_a, arm_b), seed=run.seed)
    rows = rep["checks"]
    run.require(
        "shakeout/clean-arms",
        "same-condition-arms-pass-all-checks",
        rc == 0
        and rep["passed"] is True
        and rep["failed_checks"] == []
        and rep["mode"] == "arms"
        and len(rows) == len(CHECK_NAMES) == 5
        and [row["check"] for row in rows] == list(CHECK_NAMES)
        and all(row["status"] == "pass" and row["reasons"] == [] for row in rows),
        f"rc={rc} failed={rep['failed_checks']}",
    )
    run.require("shakeout/clean-determinism", "reversed-scan-byte-identical-json", to_json(rep) == to_json(rep_again))
    _json_cli(run, run_cli, _targets(arm_a, arm_b), rep, "clean")
    _clean_cli(run, arm_a, arm_b, run_cli)
    return {"n": count, "perm_p": _checks(rep)["reward_drift"]["permutation_p"]}


def _write_split_job(job: Path, rng: Random, keys: int) -> set[str]:
    assert 3 <= keys <= 5
    names: set[str] = set()
    for idx in range(1, keys + 1):
        reward = round(rng.random(), 4)
        for suffix in ("Aa11Bb2", "Cc33Dd4"):
            names.add(_write_paired_trial(job, family=_FAMILY, condition="ctrl", inst_idx=idx, suffix=suffix, reward=reward).name)
    assert len(names) == 2 * keys
    return names


def _clean_split(run: SimRun, root: Path, rng: Random, run_cli: RunCli) -> dict[str, Any]:
    job = root / "split_job"
    keys = rng.randint(3, 5)
    names = _write_split_job(job, rng, keys)
    rep, rc = run_shakeout([str(job)], split=True, seed=run.seed)
    with patch("worldwatch._audit_discover.discover_trials", side_effect=_reverse_trial_scan) as scan:
        rep_again, _ = run_shakeout([str(job)], split=True, seed=run.seed)
    arm_a, arm_b = rep["arms"]
    set_a, set_b = set(arm_a["trial_names"]), set(arm_b["trial_names"])
    run.require(
        "shakeout/split-pass",
        "paired-split-passes-with-arm-labels",
        rc == 0 and rep["passed"] is True and rep["mode"] == "split" and (arm_a["arm"], arm_b["arm"]) == ("arm_a", "arm_b"),
        f"rc={rc} failed={rep['failed_checks']}",
    )
    run.require(
        "shakeout/split-partition",
        "equal-sizes-disjoint-names-union-is-all-trials",
        arm_a["total_trials"] == arm_b["total_trials"] == keys
        and not (set_a & set_b)
        and (set_a | set_b) == names
        and len(arm_a["trial_names"]) == keys,
        f"a={arm_a['total_trials']} b={arm_b['total_trials']} keys={keys}",
    )
    run.require("shakeout/split-determinism", "reversed-scan-byte-identical-json",
                scan.called and to_json(rep) == to_json(rep_again))
    _json_cli(run, run_cli, ["--split", str(job)], rep, "split")
    return {"keys": keys, "perm_p": _checks(rep)["reward_drift"]["permutation_p"]}


def _reward_drift(run: SimRun, root: Path, run_cli: RunCli) -> dict[str, Any]:
    arm_a, arm_b = root / "drift_a", root / "drift_b"
    _write_arm(arm_a, "Aa11Bb2", [1.0] * 6)
    _write_arm(arm_b, "Cc33Dd4", [0.0] * 6)
    rep, rc = run_shakeout(_targets(arm_a, arm_b), seed=run.seed)
    rep_swap, rc_swap = run_shakeout(_targets(arm_a, arm_b, swap=True), seed=run.seed)
    drift = _checks(rep)["reward_drift"]
    run.require(
        "shakeout/drift-exact",
        "all-ones-vs-all-zeros-fails-reward-drift-only",
        rc == 1
        and rep["passed"] is False
        and rep["failed_checks"] == ["reward_drift"]
        and drift["gap_exceeded"] is True
        and drift["permutation_exact"] is True
        and drift["permutation_p"] <= 0.05
        and "mean-gap-exceeded" in drift["reasons"]
        and "permutation-significant" in drift["reasons"],
        f"rc={rc} failed={rep['failed_checks']} p={drift['permutation_p']}",
    )
    run.require(
        "shakeout/drift-swap",
        "swapped-arms-same-verdict-and-permutation-p",
        rc_swap == 1 and _p_signature(rep) == _p_signature(rep_swap),
    )
    run.require("shakeout/drift-swap", "labeled-target-order-byte-identical-json", to_json(rep) == to_json(rep_swap),
                f"arm order {[a['arm'] for a in rep['arms']]} vs {[a['arm'] for a in rep_swap['arms']]}")
    _json_cli(run, run_cli, _targets(arm_a, arm_b), rep, "drift")
    rc_cli, _, _, exc_cli = run_cli(["shakeout", *_targets(arm_a, arm_b), "--seed", str(run.seed)])
    run.require("shakeout/drift-cli", "reward-drift-cli-exit-one", rc_cli == 1 and exc_cli == "", f"rc={rc_cli}")
    return {"perm_p": drift["permutation_p"], "failed": rep["failed_checks"]}


def _reward_drift_monte_carlo(run: SimRun, root: Path, rng: Random) -> dict[str, Any]:
    arm_a, arm_b = root / "mc_a", root / "mc_b"
    _write_arm(arm_a, "Aa11Bb2", [round(0.85 + 0.10 * rng.random(), 4) for _ in range(10)])
    _write_arm(arm_b, "Cc33Dd4", [round(0.05 + 0.10 * rng.random(), 4) for _ in range(10)])
    rep, rc = run_shakeout(_targets(arm_a, arm_b), seed=run.seed)
    drift = _checks(rep)["reward_drift"]
    run.require(
        "shakeout/drift-monte-carlo",
        "twenty-trials-use-seeded-monte-carlo-and-fail",
        rc == 1
        and drift["permutation_exact"] is False
        and drift["permutations"] > 0
        and drift["permutation_p"] <= 0.05,
        f"exact={drift['permutation_exact']} p={drift['permutation_p']}",
    )
    return {"perm_p": drift["permutation_p"]}


def _attrition_timeouts(run: SimRun, root: Path, base: Path, run_cli: RunCli) -> dict[str, Any]:
    arm_b = root / "attr_b"
    trials = _write_arm(arm_b, "Cc33Dd4", [1.0] * _BASE_TRIALS)
    for idx, trial in enumerate(trials[:_FAULTY_TRIALS]):
        _patch_result(trial, verifier_result=None, exception_info=_TIMEOUT_EXC)
        if idx == 0:
            mild, _ = run_shakeout(_targets(base, arm_b), seed=run.seed)
            run.require("shakeout/cli-subthreshold", "one-timeout-visible-without-drift",
                        mild["arms"][1]["timeouts"] == mild["arms"][1]["unmeasured"] == 1 and mild["passed"] is True)
            _json_cli(run, run_cli, _targets(base, arm_b), mild, "subthreshold")
    rep, rc = run_shakeout(_targets(base, arm_b), seed=run.seed)
    rep_swap, _ = run_shakeout(_targets(base, arm_b, swap=True), seed=run.seed)
    checks = _checks(rep)
    run.require(
        "shakeout/attrition",
        "verifier-timeouts-fail-attrition-and-verifier-checks",
        rc == 1
        and "attrition_parity" in rep["failed_checks"]
        and "verifier_faults" in rep["failed_checks"]
        and checks["attrition_parity"]["unmeasured"]["fisher_p"] <= 0.05
        and checks["verifier_faults"]["by_kind_b"].get("verifier-timeout") == _FAULTY_TRIALS
        and checks["verifier_faults"]["timeouts"]["drift"] is True,
        f"rc={rc} failed={rep['failed_checks']} kinds={checks['verifier_faults']['by_kind_b']}",
    )
    run.require("shakeout/attrition-swap", "swapped-arms-same-p-values", _p_signature(rep) == _p_signature(rep_swap))
    return {"failed": rep["failed_checks"], "fisher_p": checks["attrition_parity"]["unmeasured"]["fisher_p"]}


def _invalid_rewards(run: SimRun, root: Path, base: Path) -> dict[str, Any]:
    arm_b = root / "invalid_b"
    _write_arm(arm_b, "Cc33Dd4", [1.0] * _BASE_TRIALS, faulty=_FAULTY_TRIALS, reward_valid=False)
    rep, rc = run_shakeout(_targets(base, arm_b), seed=run.seed)
    verifier = _checks(rep)["verifier_faults"]
    kinds = verifier["by_kind_b"]
    counted = max(kinds.get("invalid-reward", 0), kinds.get("missing-reward", 0))
    run.require(
        "shakeout/invalid-reward",
        "invalid-rewards-fail-verifier-faults",
        rc == 1 and "verifier_faults" in rep["failed_checks"] and counted == _FAULTY_TRIALS,
        f"rc={rc} failed={rep['failed_checks']} kinds={kinds}",
    )
    return {"failed": rep["failed_checks"], "faults_p": verifier["faults"]["fisher_p"]}


def _seat_liveness(run: SimRun, root: Path, base: Path) -> dict[str, Any]:
    arm_b = root / "stall_b"
    _write_arm(arm_b, "Cc33Dd4", [1.0] * _BASE_TRIALS, faulty=_FAULTY_TRIALS, stalled_seat="p1", duration_s=450.0)
    rep, rc = run_shakeout(_targets(base, arm_b), seed=run.seed)
    liveness = _checks(rep)["seat_liveness"]
    rows = {row["seat"]: row for row in liveness["seats"]}
    run.require(
        "shakeout/seat-liveness",
        "stalled-seat-in-most-trials-flags-p1-only",
        rc == 1
        and "seat_liveness" in rep["failed_checks"]
        and liveness["faulted_trials"]["drift"] is True
        and set(rows) == {"p1", "p2"}
        and rows["p1"]["drift"] is True
        and rows["p2"]["drift"] is False,
        f"rc={rc} failed={rep['failed_checks']} drift={ {s: r['drift'] for s, r in rows.items()} }",
    )
    return {"failed": rep["failed_checks"], "p1_p": rows["p1"]["faulted"]["fisher_p"]}


def _empty_telemetry(run: SimRun, root: Path, base: Path) -> dict[str, Any]:
    arm_b = root / "empty_b"
    _write_no_model_arm(arm_b, _BASE_TRIALS)
    rep, rc = run_shakeout(_targets(base, arm_b), seed=run.seed)
    telemetry = _checks(rep)["telemetry"]
    run.require(
        "shakeout/telemetry",
        "arm-without-events-or-steps-is-empty",
        rc == 1 and "telemetry" in rep["failed_checks"] and telemetry["empty_arms"] == ["b"],
        f"rc={rc} failed={rep['failed_checks']} empty={telemetry['empty_arms']}",
    )
    return {"failed": rep["failed_checks"], "zero_p": telemetry["zero_trials"]["fisher_p"]}


def _malformed_rewards(run: SimRun, root: Path, base: Path, rng: Random) -> None:
    arm = root / "malformed_reward"
    faulty = rng.sample(_write_arm(arm, "Cc33Dd4", [1.0] * 3), 2)
    cases = (
        ("true", {"reward": True}), ("false", {"reward": False}), ("nan", {"reward": float("nan")}),
        ("inf", {"reward": float("inf")}), ("negative-inf", {"reward": float("-inf")}),
        ("string", {"reward": "1"}), ("object", {"reward": {}}), ("array", {"reward": [1]}),
        ("null", {"reward": None}), ("primary-with-aux", {"reward": True, "score_component": 0.25}),
        ("truncated", b'{"trial_name":'), ("corrupt", b"\xff"),
    )
    for name, payload in cases:
        unreadable = isinstance(payload, bytes)
        for trial in faulty:
            if isinstance(payload, bytes):
                (trial / "result.json").write_bytes(payload)
            else:
                _patch_result(trial, verifier_result={"rewards": payload})
        rep, rc = run_shakeout(_targets(base, arm), seed=run.seed)
        summary = parse_strict_json(to_json(rep))["arms"][1]
        kinds = _checks(rep)["verifier_faults"]["by_kind_b"]
        fault_types = {"unreadable-result"} if unreadable else {"invalid-reward", "missing-reward"}
        reason = "unreadable-result" if unreadable else "invalid-reward"
        run.require(f"shakeout/reward-{name}", "only-valid-primary-is-measured",
                    rc == 1 and summary["measured"] == 1 and summary["mean_reward"] == 1.0
                    and summary["attrition_by_reason"] == {reason: 2}
                    and set(kinds) <= fault_types and sum(kinds.values()) == 2,
                    f"measured={summary['measured']} mean={summary['mean_reward']} faults={kinds}")
        run.record(f"reward-{name}", [summary["measured"], summary["mean_reward"], kinds])


def _malformed_telemetry(run: SimRun, root: Path, base: Path, rng: Random) -> None:
    invalid = (True, float("nan"), float("inf"), [], {})
    wrong_steps = {"schema_version": "ATIF-v1.6", "steps": [{"source": value} for value in invalid]}
    for kind in ("trajectory", "events"):
        arm = root / f"malformed_{kind}"
        faulty = rng.sample(_write_arm(arm, "Cc33Dd4", [1.0] * 3), 2)
        atif = kind == "trajectory"
        paths = ("seats/p1/agent/trajectory.json", "seats/p2/agent/trajectory.json") if atif else ("verifier/events.jsonl",)
        wrong = json.dumps(wrong_steps) if atif else 'true\n{"seq":NaN}\n{"seq":Infinity}\n[]\n'
        for name, payload in (("truncated", b'{"partial":'), ("corrupt", b"\xff"), ("wrong-types", wrong.encode())):
            for trial in faulty:
                for path in paths:
                    (trial / path).write_bytes(payload)
            rep, rc = run_shakeout(_targets(base, arm), seed=run.seed)
            summary = parse_strict_json(to_json(rep))["arms"][1]
            counts = (summary["world_events"], summary["agent_steps"], summary["measured"])
            expected = (9, 4, 3) if atif else (3, 12, 1)
            reason = {} if atif else {"corrupt-world-log": 2}
            run.require(f"shakeout/{kind}-{name}", "invalid-evidence-cannot-supply-activity",
                        rc == 1 and counts == expected and summary["attrition_by_reason"] == reason
                        and summary["mean_reward"] == 1.0, f"counts={counts} reasons={summary['attrition_by_reason']}")


def _rate_boundaries(run: SimRun, root: Path, rng: Random) -> None:
    a, b = root / "boundary_a", root / "boundary_b"
    bad = {rng.randint(1, 3), 4}
    previous = 0
    for n in (3, 4, 9, 10, 11):
        for i in range(previous + 1, n + 1):
            for arm in (a, b):
                faulty = arm == b and i in bad
                trial = arm / f"trial-{i:02d}"
                write_olam_trial(trial, trial_name=trial.name, seats=("p1",), reward=None if faulty else 1.0,
                                 events=[] if faulty else None, no_model=faulty, missing_sr_seat="p1" if faulty else None)
                if faulty:
                    _patch_result(trial, exception_info=_TIMEOUT_EXC)
        previous = n
        k = 1 if n == 3 else 2
        p = 1.0 if k == 1 else round((n - 1) / (2 * n - 1), 8)
        gap = n in (4, 9)
        levels = ((0.05, False), (p, True), (nextafter(p, 0.0), False)) if n == 10 else ((0.05, False),)
        for alpha, significant in levels:
            rep, rc = run_shakeout(_targets(a, b), seed=run.seed, alpha=alpha)
            checks = _checks(rep)
            drift = gap or significant
            step = f"shakeout/rate-{k}-of-{n}-alpha-{alpha}"
            for check, field in _RATE_CHECKS:
                row = checks[check][field]
                run.require(step, f"{check}-{field}-boundary",
                            (row["count_a"], row["total_a"], row["count_b"], row["total_b"]) == (0, n, k, n)
                            and row["rate_gap"] == round(k / n, 6) and row["fisher_p"] == p
                            and row["significant"] is significant and row["gap_exceeded"] is gap
                            and row["drift"] is drift, f"row={row}")
            failed = list(CHECK_NAMES[1:]) if drift else []
            run.require(step, "four-rate-verdicts", rep["failed_checks"] == failed and rc == int(drift),
                        f"failed={rep['failed_checks']}")
            run.record(step, rep["failed_checks"])


def _mixed_rates(run: SimRun, root: Path, rng: Random) -> None:
    a, b = root / "mixed_a", root / "mixed_b"
    for arm, timeouts, scripted in ((a, 1, 1), (b, 3, 2)):
        kinds = ["missing"] + ["timeout"] * timeouts + ["no-model"] * scripted + ["healthy"] * (5 - timeouts - scripted)
        rng.shuffle(kinds)
        for idx, kind in enumerate(kinds):
            trial = arm / f"trial-{idx}"
            write_olam_trial(trial, trial_name=trial.name, finished=kind != "missing", no_model=kind == "no-model",
                             events=[] if kind == "no-model" else None, reward=None if kind == "timeout" else 1.0)
            if kind == "timeout":
                _patch_result(trial, exception_info=_TIMEOUT_EXC)
    rep, rc = run_shakeout(_targets(a, b), seed=run.seed)
    checks = _checks(rep)
    counts = ((2, 4, 6, True), (2, 4, 12, False), (0, 0, 6, False),
              (1, 3, 6, True), (1, 3, 6, True), (1, 2, 6, False))
    for (check, field), (ca, cb, total, drift) in zip(_RATE_CHECKS, counts, strict=True):
        row = checks[check][field]
        run.require("shakeout/mixed", f"{field}-population-and-drift",
                    (row["count_a"], row["count_b"], row["total_a"], row["total_b"]) == (ca, cb, total, total)
                    and row["drift"] is drift, f"row={row}")
    for label, arm, timeouts in zip(("a", "b"), rep["arms"], (1, 3), strict=True):
        run.require("shakeout/mixed", f"{label}-timeout-versus-missing-versus-scripted",
                    arm["attrition_by_reason"] == {"unfinished-trial": 1, "invalid-reward": timeouts}
                    and checks["verifier_faults"][f"by_kind_{label}"] == {"verifier-timeout": timeouts}
                    and arm["mean_reward"] == 1.0, f"attrition={arm['attrition_by_reason']}")
    run.require("shakeout/mixed", "only-attrition-and-verifier-drift",
                rc == 1 and rep["failed_checks"] == ["attrition_parity", "verifier_faults"])


def _symlink_isolation(run: SimRun, root: Path, base: Path, rng: Random, run_cli: RunCli) -> None:
    arm, outside = root / "links", root / "outside"
    victim = rng.choice(_write_arm(arm, "Cc33Dd4", [1.0] * _BASE_TRIALS))
    token = f"outside-content-{run.seed}"
    write_olam_trial(outside, trial_name=token, reward=17.5, events=[{"kind": token, "seat": token}])
    artifacts = (outside / "result.json", outside / "verifier/events.jsonl")
    original = tuple(path.read_bytes() for path in artifacts)
    targets = _targets(base, arm)
    cases = (
        ("result", victim / "result.json", artifacts[0]),
        ("trial", arm / "trial-alias", outside),
        ("artifact", victim / "verifier/events.jsonl", artifacts[1]),
        ("ancestor", victim / "verifier", outside / "verifier"),
    )
    for kind, link, external in cases:
        saved = link.with_name(".saved-" + link.name)
        if kind != "trial":
            link.rename(saved)
        for escaping in (False, True):
            target = external if escaping else victim if kind == "trial" else saved
            link.symlink_to(target, target_is_directory=kind in ("trial", "ancestor"))
            rc, out, err, exc = run_cli(["shakeout", *targets, "--seed", str(run.seed), "--json"])
            link.unlink()
            step = f"shakeout/link-{kind}-{'outside' if escaping else 'inside'}"
            run.require(step, "no-sentinel-content-in-any-stream", token not in (out + err + exc))
            if escaping:
                run.require(step, "escape-rejected-without-report", rc == 3 and not exc and not out and bool(err),
                            f"rc={rc}")
                continue
            run.require(step, "safe-in-tree-report", rc == 0 and not err and not exc, f"rc={rc}")
            if rc != 0 or exc:
                continue
            summary = parse_strict_json(out)["arms"][1]
            reasons = {} if kind == "trial" else {"unreadable-result" if kind == "result" else "corrupt-world-log": 1}
            events = 15 if kind in ("artifact", "ancestor") else 18
            run.require(step, "alias-neither-duplicates-nor-supplies-evidence",
                        summary["total_trials"] == _BASE_TRIALS and summary["measured"] == _BASE_TRIALS - bool(reasons)
                        and summary["mean_reward"] == 1.0 and summary["attrition_by_reason"] == reasons
                        and summary["world_events"] == events, f"reasons={summary['attrition_by_reason']}")
        if kind != "trial":
            saved.rename(link)
    run.require("shakeout/link-sentinel", "sentinel-bytes-unchanged", original == tuple(path.read_bytes() for path in artifacts))


def _bad_input(run: SimRun, root: Path, base: Path, run_cli: RunCli) -> int:
    arm_b, small = root / "attr_b", root / "small_job"
    _write_arm(small, "Aa11Bb2", [1.0] * 3)
    cases = {
        "split-three-trials": ["--split", str(small)],
        "missing-directory": [str(root / "does_not_exist"), str(base)],
        "one-target-without-split": [str(base)],
        "three-targets": [str(base), str(arm_b), str(small)],
        "github-with-json": [*_targets(base, arm_b), "--github", "--json"],
    }
    for name, argv in cases.items():
        rc, _, err, exc = run_cli(["shakeout", *argv])
        run.require(
            "shakeout/bad-input",
            f"{name}-exits-three-with-stderr",
            rc == 3 and exc == "" and err.strip() != "",
            f"rc={rc} exc={exc!r}",
        )
    return len(cases)


def exercise_shakeout(run: SimRun, root: Path, rng: Random, run_cli: RunCli) -> None:
    run.scenarios += 1
    root.mkdir(parents=True, exist_ok=True)
    base = root / "base"
    _write_arm(base, "Aa11Bb2", [1.0] * _BASE_TRIALS)
    digest: dict[str, Any] = {
        "clean": _clean_arms(run, root, rng, run_cli),
        "split": _clean_split(run, root, rng, run_cli),
        "drift": _reward_drift(run, root, run_cli),
        "mc": _reward_drift_monte_carlo(run, root, rng),
        "attrition": _attrition_timeouts(run, root, base, run_cli),
        "invalid": _invalid_rewards(run, root, base),
        "seat": _seat_liveness(run, root, base),
        "telemetry": _empty_telemetry(run, root, base),
    }
    _malformed_rewards(run, root, base, rng)
    _malformed_telemetry(run, root, base, rng)
    _rate_boundaries(run, root, rng)
    _mixed_rates(run, root, rng)
    _symlink_isolation(run, root, base, rng, run_cli)
    digest["bad_input_cases"] = _bad_input(run, root, base, run_cli)
    run.record("shakeout", digest)
