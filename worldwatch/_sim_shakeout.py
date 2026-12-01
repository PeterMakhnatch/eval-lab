from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from pathlib import Path
from random import Random
from typing import Any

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
    assert 0 <= faulty <= len(rewards)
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


def _clean_cli(run: SimRun, arm_a: Path, arm_b: Path, run_cli: RunCli) -> None:
    argv = ["shakeout", *_targets(arm_a, arm_b), "--seed", str(run.seed)]
    rc_json, out_json, _, exc_json = run_cli([*argv, "--json"])
    rc_gh, out_gh, _, exc_gh = run_cli([*argv, "--github"])
    rc_txt, out_txt, _, exc_txt = run_cli(argv)
    parsed = parse_strict_json(out_json)
    run.require(
        "shakeout/clean-cli",
        "json-exit-zero-command-shakeout",
        rc_json == 0 and exc_json == "" and parsed["command"] == "shakeout" and parsed["passed"] is True,
    )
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
    run.require("shakeout/clean-determinism", "two-calls-byte-identical-json", to_json(rep) == to_json(rep_again))
    _clean_cli(run, arm_a, arm_b, run_cli)
    return {"n": count, "perm_p": _checks(rep)["reward_drift"]["permutation_p"]}


def _write_split_job(job: Path, rng: Random, keys: int) -> set[str]:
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
    run.require("shakeout/split-determinism", "same-seed-byte-identical-json", to_json(rep) == to_json(rep_again))
    rc_cli, out_cli, _, exc_cli = run_cli(["shakeout", "--split", str(job), "--seed", str(run.seed), "--json"])
    run.require(
        "shakeout/split-cli",
        "split-cli-json-exit-zero",
        rc_cli == 0 and exc_cli == "" and parse_strict_json(out_cli)["command"] == "shakeout",
    )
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


def _attrition_timeouts(run: SimRun, root: Path, base: Path) -> dict[str, Any]:
    arm_b = root / "attr_b"
    for trial in _write_arm(arm_b, "Cc33Dd4", [1.0] * _BASE_TRIALS)[:_FAULTY_TRIALS]:
        _patch_result(trial, verifier_result=None, exception_info=_TIMEOUT_EXC)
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
        "attrition": _attrition_timeouts(run, root, base),
        "invalid": _invalid_rewards(run, root, base),
        "seat": _seat_liveness(run, root, base),
        "telemetry": _empty_telemetry(run, root, base),
    }
    digest["bad_input_cases"] = _bad_input(run, root, base, run_cli)
    run.record("shakeout", digest)
