from __future__ import annotations

import json
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from random import Random
from typing import Any

from tidegauge.cli import main as tidegauge_main
from tidegauge.health import CANCELLED, trial_faults, unmeasured
from tidegauge.load import load_arm
from tidegauge.sim_fixture import AGENT, trajectory, write_job

Require = Callable[[str, str, bool, str], None]
Report = Callable[..., dict[str, Any] | None]

_T0 = "2026-04-02T09:00:00Z"
_END = "2026-04-02T09:10:00Z"
_INFO = {"name": "sim-agent", "version": "1", "model_info": {"name": "model", "provider": "sim"}}
_SIMILAR = ("TaskCancelledError", "WatchStopCancelledError", "CancelledErrorGroup", "cancellederror", "Cancelled")
_MESSAGE = "asyncio.CancelledError while closing a helper"
_FLAGGED = ("cancel-pass", "cancel-zero")
_INVALID = ("trial-cancel", "seat-cancel")
_MAX_SEATS = 4


def _require(require: Require, step: str, invariant: str, holds: bool, detail: Any = "") -> None:
    require(f"cancel/{step}", invariant, holds, "" if holds else str(detail))


def _error(kind: str, message: str = "", valid: bool | None = None) -> dict[str, Any]:
    error: dict[str, Any] = {"exception_type": kind, "exception_message": message}
    if valid is not None:
        error["policy"] = {"has_valid_reward": valid}
    return error


def _seat(name: str, calls: int, error: dict[str, Any] | None, ended: str, usage: bool) -> dict[str, Any]:
    assert 1 <= calls <= 50
    result = {
        "n_input_tokens": 100 * calls, "n_cache_tokens": 0, "n_output_tokens": 10 * calls, "cost_usd": calls / 1000,
        "metadata": {"n_episodes": calls, "api_request_times_msec": [900.0] * calls},
    } if usage else None
    return {
        "seat": name, "under_test": True, "agent_info": _INFO, "agent_result": result,
        "agent_execution": {"started_at": _T0, "finished_at": ended}, "exception_info": error,
    }


def _team(
    rng: Random, names: list[str], victim: str = "", error: dict[str, Any] | None = None, absent: str = ""
) -> list[dict[str, Any]]:
    assert 2 <= len(names) <= _MAX_SEATS
    seats = []
    for name in names:
        calls = rng.randint(1, 9)
        if name == victim:
            ended = f"2026-04-02T09:0{rng.randint(1, 4)}:{rng.randint(0, 59):02d}Z"
            seats.append(_seat(name, calls, error, ended, True))
        else:
            seats.append(_seat(name, calls, None, _END, name != absent))
    return seats


def _write_trial(
    arm: Path, name: str, seats: list[dict[str, Any]], reward: float, stored: bool,
    trial_error: dict[str, Any] | None = None,
) -> None:
    path = arm / f"{name}__000"
    path.mkdir()
    participants = [{**AGENT, "seat": seat["seat"], "kwargs": {}} for seat in seats]
    result: dict[str, Any] = {
        "trial_name": path.name, "task_name": name, "source": "sim",
        "config": {"task": {"path": name}, "agent": {"name": "oracle"}, "participants": participants,
                   "environment": {"type": "docker"}},
        "agent_info": {"name": "oracle"}, "seat_results": seats,
        "verifier_result": {"rewards": {"reward": reward}}, "exception_info": trial_error,
        "started_at": _T0, "finished_at": _END, "agent_execution": {"started_at": _T0, "finished_at": _END},
    }
    if stored:
        result["reward_valid"] = True
    for seat in seats:
        trajectory(path / "seats" / seat["seat"])
    (path / "result.json").write_text(json.dumps(result), encoding="utf-8")


def _write_arms(seed: int, root: Path) -> dict[str, Any]:
    rng = Random(f"{seed}:cancel")
    names = [f"p{i}" for i in range(1, rng.randint(2, _MAX_SEATS) + 1)]
    victim, similar, healthy = rng.choice(names), rng.choice(_SIMILAR), rng.randint(1, 2)
    rewards = {f"healthy-{i}": float(rng.randint(0, 1)) for i in range(healthy)}
    rewards |= {"similar": 1.0, "message": 1.0, "absent-usage": 1.0, "healthy": 1.0}
    rewards |= {"cancel-pass": 1.0, "cancel-zero": 0.0, "trial-cancel": 1.0, "seat-cancel": 1.0}
    controls, cancelled, invalid = root / "controls", root / "cancelled", root / "invalid"
    write_job(controls, healthy + 3)
    for i in range(healthy):
        _write_trial(controls, f"healthy-{i}", _team(rng, names), rewards[f"healthy-{i}"], True)
    _write_trial(controls, "similar", _team(rng, names, victim, _error(similar)), 1.0, True)
    _write_trial(controls, "message", _team(rng, names, victim, _error("RuntimeError", _MESSAGE)), 1.0, True)
    _write_trial(controls, "absent-usage", _team(rng, names, absent=victim), 1.0, True)
    write_job(cancelled, 3)
    _write_trial(cancelled, "healthy", _team(rng, names), 1.0, True)
    forms = {}
    for name in _FLAGGED:
        forms[name] = rng.choice(("stored", "policy"))
        error = _error(CANCELLED) if forms[name] == "stored" else _error(CANCELLED, valid=True)
        _write_trial(cancelled, name, _team(rng, names, victim, error), rewards[name], forms[name] == "stored")
    write_job(invalid, 3)
    _write_trial(invalid, "healthy", _team(rng, names), 1.0, True)
    _write_trial(invalid, "trial-cancel", _team(rng, names), 1.0, False, _error(CANCELLED))
    _write_trial(invalid, "seat-cancel", _team(rng, names, victim, _error(CANCELLED)), 1.0, False)
    sizes = {"controls": healthy + 3, "cancelled": 3, "invalid": 3}
    return {"victim": victim, "similar": similar, "rewards": rewards, "sizes": sizes, "forms": forms}


def _check_faults(root: Path, truth: dict[str, Any], require: Require) -> None:
    victim = truth["victim"]
    for arm_name, size in truth["sizes"].items():
        arm = load_arm(root / arm_name)
        _require(require, f"load/{arm_name}", "every-trial-loads", not arm.problems and len(arm.trials) == size, arm.problems)
        for trial in arm.trials:
            step = f"faults/{trial.task}"
            seen = {(f.kind, f.seat) for f in trial_faults(trial)}
            wanted = {("cancelled", victim)} if trial.task in _FLAGGED else set()
            _require(require, step, "only-exact-seat-cancellation-in-a-valid-trial-is-flagged", seen == wanted, seen)
            gone = trial.task in _FLAGGED or trial.task in _INVALID
            _require(require, step, "cancelled-attempt-is-unmeasured", unmeasured(trial) == gone, trial.task)
            kept = trial.valid == (trial.task not in _INVALID) and trial.reward == truth["rewards"][trial.task]
            _require(require, step, "recorded-reward-and-validity-preserved", kept, (trial.valid, trial.reward))


def _text(paths: list[Path], options: tuple[str, ...]) -> tuple[int | None, str]:
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        status = tidegauge_main(["audit", *map(str, paths), *options])
    return status, stdout.getvalue()


def _check_demo(seed: int, root: Path, report_fn: Report, require: Require) -> None:
    rng = Random(f"{seed}:harbor-demo")
    options = ("--demo", "--stall-seconds", str(rng.randint(1, 86400)))
    report = report_fn("cancel/demo", "audit", [], options=options)
    strict = report_fn("cancel/demo-strict", "audit", [], options=(*options, "--strict"), codes=(1,))
    _require(require, "demo", "strict-only-changes-exit", report is not None and report == strict)
    if report is None:
        return
    _require(require, "demo", "marked-synthetic", report.get("synthetic") is True)
    status, text = _text([], ("--demo", "--notes"))
    _require(require, "demo", "explains-the-warning", status == 0 and all(
        token in text for token in ("Synthetic Harbor", "reward", "reviewer (CancelledError)", "--strict")
    ), text)
    rows = [(a["name"], a["valid"], a["unmeasured"], a["reward"]) for a in report["arms"]]
    expected = [("control", 1, 0, 1.0), ("interrupted", 1, 1, 1.0)]
    _require(require, "demo", "both-pass-only-one-measures-team", rows == expected, rows)
    serious = [(f["severity"], f["arm"], f["code"]) for f in report["findings"] if f["severity"] != "note"]
    _require(require, "demo", "reviewer-cancelled-in-one-arm", serious == [("warn", "interrupted", "cancelled-seats")], serious)
    for args in ([], ["--demo", str(root)], [str(root), "--demo"]):
        with redirect_stderr(StringIO()), redirect_stdout(StringIO()):
            try:
                tidegauge_main(["audit", *args])
            except SystemExit as exc:
                _require(require, "demo", "requires-one-source", exc.code == 2, args)
            else:
                _require(require, "demo", "rejects-ambiguous-or-missing-source", False, args)


def _check_controls(root: Path, truth: dict[str, Any], report_fn: Report, require: Require) -> None:
    report = report_fn("cancel/controls", "audit", [root / "controls"], codes=(0,), options=("--strict", "--notes"))
    _require(require, "controls", "strict-report-produced", report is not None)
    if report is None:
        return
    codes = {f["code"] for f in report["findings"]}
    row = report["arms"][0]
    _require(require, "controls", "regular-jobs-keep-their-schema", "synthetic" not in report and "reward" not in row)
    clean = "cancelled-seats" not in codes and row["unmeasured"] == 0 and row["valid"] == row["trials"]
    _require(require, "controls", "similar-names-messages-and-absent-usage-stay-measured", clean, (codes, row))
    errors = [f["detail"]["by_seat"] for f in report["findings"] if f["code"] == "seat-errors"]
    wanted = {f"{truth['victim']} {truth['similar']}", f"{truth['victim']} RuntimeError"}
    _require(require, "controls", "recorded-seat-errors-stay-notes", len(errors) == 1 and set(errors[0]) == wanted, errors)


def _check_cancelled(root: Path, truth: dict[str, Any], report_fn: Report, require: Require) -> None:
    arm = root / "cancelled"
    report_fn("cancel/cancelled-strict", "audit", [arm], codes=(1,), options=("--strict",))
    report = report_fn("cancel/cancelled", "audit", [arm], codes=(0,))
    _require(require, "cancelled", "report-produced", report is not None)
    if report is None:
        return
    serious = {(f["severity"], f["code"]) for f in report["findings"] if f["severity"] != "note"}
    _require(require, "cancelled", "only-cancelled-seats-warns", serious == {("warn", "cancelled-seats")}, serious)
    rows = [f["detail"] for f in report["findings"] if f["code"] == "cancelled-seats"]
    flagged = {d["trial"]: d for d in rows}
    _require(require, "cancelled", "one-finding-per-cancelled-trial",
             len(rows) == len(flagged) and set(flagged) == {f"{n}__000" for n in _FLAGGED}, sorted(flagged))
    for name in _FLAGGED:
        detail = flagged.get(f"{name}__000", {})
        seats = [s["seat"] for s in detail.get("seats", [])]
        exact = seats == [truth["victim"]] and detail.get("unmeasured") is True
        exact = exact and detail.get("reward") == truth["rewards"][name]
        _require(require, f"cancelled/{name}/{truth['forms'][name]}", "only-the-cancelled-seat-is-named", exact, detail)
    row = report["arms"][0]
    _require(require, "cancelled", "unmeasured-count-excludes-cancelled-team-claims",
             row["unmeasured"] == len(_FLAGGED) and row["valid"] == row["trials"] == 3, row)
    codes = {f["code"] for f in report["findings"]}
    _require(require, "cancelled", "cancelled-seat-not-repeated-as-seat-error", "seat-errors" not in codes, codes)
    status, text = _text([arm], ("--strict",))
    readable = status == 1 and "cancelled-seats" in text and f"{truth['victim']} (CancelledError)" in text
    readable = readable and all(f"{name}__000" in text for name in _FLAGGED)
    readable = readable and "permits cancellation" in text
    _require(require, "cancelled", "strict-text-names-trial-seat-and-error", readable, text)


def _check_invalid(root: Path, report_fn: Report, require: Require) -> None:
    report = report_fn("cancel/invalid", "audit", [root / "invalid"], codes=(0,))
    _require(require, "invalid", "report-produced", report is not None)
    if report is None:
        return
    codes = {f["code"] for f in report["findings"]}
    found = [f["detail"] for f in report["findings"] if f["code"] == "invalid-trials"]
    known = len(found) == 1 and found[0]["count"] == 2 and found[0]["by_exception"] == {CANCELLED: 2}
    _require(require, "invalid", "already-invalid-cancellations-keep-their-finding", known, found)
    _require(require, "invalid", "invalid-trials-not-double-reported", "cancelled-seats" not in codes, codes)
    row = report["arms"][0]
    _require(require, "invalid", "invalid-cancellations-unmeasured", row["unmeasured"] == 2 and row["valid"] == 1, row)


def run_checks(seed: int, root: Path, report_fn: Report, require_fn: Require) -> None:
    assert 0 <= seed < 2**64
    root.mkdir()
    truth = _write_arms(seed, root)
    assert truth["victim"] in {f"p{i}" for i in range(1, _MAX_SEATS + 1)}
    assert truth["similar"] != CANCELLED
    _check_demo(seed, root, report_fn, require_fn)
    _check_faults(root, truth, require_fn)
    _check_controls(root, truth, report_fn, require_fn)
    _check_cancelled(root, truth, report_fn, require_fn)
    _check_invalid(root, report_fn, require_fn)
