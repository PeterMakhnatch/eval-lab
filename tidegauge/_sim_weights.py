from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from random import Random
from typing import Any

from tidegauge._sim_weighting_engine import exercise
from tidegauge.sim_fixture import write_json
from tidegauge.weighting import summary

Require = Callable[..., None]
Capture = Callable[[list[str]], Any]
Report = Callable[..., dict[str, Any] | None]
_FLAGS = ("--reward-key", "joint", "--task-key", "^(.+)-(?:solo|team)$", "--pass-k", "1")


def _arm(path: Path, rows: list[tuple[str, float | None, bool]]) -> None:
    assert 1 <= len(rows) <= 12
    path.mkdir()
    for i, (key, value, valid) in enumerate(rows):
        trial = path / f"trial-{i}"
        trial.mkdir()
        rewards = {"reward": 0.0, "unbounded": 1.5}
        if value is not None:
            rewards["joint"] = value
        write_json(
            trial / "result.json",
            {
                "trial_name": trial.name,
                "task_name": f"{key}-{path.name}",
                "verifier_result": {"rewards": rewards},
                "reward_valid": valid,
            },
        )


def _reject(paths: list[Path], require: Require, capture: Capture) -> None:
    left, right = map(str, paths)
    cases = [
        ("metric", right, ["--metric", "cost_usd"], "--metric reward"),
        ("count", right, ["--trials", "all"], "--trials valid"),
        ("alias", f"other={left}/../solo", [], "distinct trial paths"),
        ("nested", str(paths[0] / "trial-0"), [], "distinct trial paths"),
        ("range", right, ["--reward-key", "unbounded"], "between 0 and 1"),
        ("absent", right, ["--reward-key", "absent"], "share no task"),
    ]
    for kind, target, options, message in cases:
        result = capture(["compare", left, target, "--sensitivity", "--json", *_FLAGS[2:], *options])
        clean = result.status == 3 and not result.exception and not result.stdout
        require(f"weights/{kind}", "usage-error", clean and message in result.stderr, result.stderr)


def _unmeasured(home: Path, report: Report, require: Require, capture: Capture) -> None:
    home.mkdir()
    paths = [home / "solo", home / "team"]
    _arm(paths[0], [("a", 1.0, False), ("a", None, True), ("b", 1.0, True), ("x", 0.0, True)])
    _arm(paths[1], [("a", 0.0, True), ("b", None, True), ("y", 1.0, True)])
    args = ["compare", *map(str, paths), *_FLAGS]
    original = capture(args)
    step = "weights/unmeasured"
    require(step, "default-rejects", original.status == 3 and "share no task" in original.stderr)
    shown = report(step, "compare", paths, options=(*_FLAGS, "--sensitivity", "--tasks"))
    if shown is None:
        return
    data = shown["sensitivity"]
    attempted = data["attempted"]
    require(step, "no-point-estimate", shown["status"] == "unmeasured" and shown["shared_tasks"] == data["matched"] == 0
            and shown["score_baseline"] is shown["score_candidate"] is shown["difference"] is data["task_delta"] is None)
    require(step, "no-test", "rerun" not in shown and "tasks" not in shown and data["reversal"] is None)
    require(step, "no-reliability", shown["reliability"]["eligible_tasks"] == {"1": 0}
            and shown["reliability"]["pass_at_k"]["1"]["delta"] is None)
    require(step, "attempted-intersection", attempted["tasks"] == 2 and data["no_shared_score"] == ["a", "b"]
            and data["baseline_only"] == ["x"] and data["candidate_only"] == ["y"])
    require(step, "bounds", attempted["task_bounds"] == [-1, 0] and attempted["run_bounds"] == [-1, 0.5 - 1 / 3])
    require(step, "scenario-only", attempted["missing_as_zero"] == {"task_delta": -0.5, "run_delta": -1 / 3})
    text = capture([*args, "--sensitivity"]).stdout
    require(step, "honest-text", "unavailable" in text and "Hypothetical" in text and "verdict" not in text)


def _empty(home: Path, report: Report, require: Require) -> None:
    home.mkdir()
    paths = [home / "solo", home / "team"]
    for path in paths:
        _arm(path, [("a", None, False)])
    for paired, flags in ((True, _FLAGS[2:]), (False, ())):
        step = "weights/no-scores" if paired else "weights/no-common-attempts"
        result = report(step, "compare", paths, options=(*flags, "--sensitivity"))
        if result is None:
            continue
        data = result["sensitivity"]
        attempted = data["attempted"]
        require(step, "no-headline", result["difference"] is data["task_delta"] is data["task_bounds"] is None)
        require(step, "attempted-support", attempted["tasks"] == int(paired))
        bounds = [-1.0, 1.0] if paired else None
        require(step, "no-unsupported-bounds", attempted["task_bounds"] == attempted["run_bounds"] == bounds)
        require(step, "no-unsupported-scenario", (attempted["missing_as_zero"] is not None) == paired)


def run_checks(seed: int, root: Path, report: Report, require: Require, capture: Capture) -> None:
    assert 0 <= seed < 2**64 and root.is_dir()
    exercise()
    repeats = Random(f"{seed}:weights").randint(3, 6)
    home = root / "weights"
    home.mkdir()
    paths = [home / "solo", home / "team"]
    _arm(paths[0], [("a", 0.25, True), ("a", 1.0, False), ("c", 1.0, True)] + [("b", 1.0, True)] * repeats)
    _arm(paths[1], [("b", 1.0, True), ("b", None, True), ("c", None, True)] + [("a", 0.5, True)] * repeats)
    _reject(paths, require, capture)
    _unmeasured(home / "unmeasured", report, require, capture)
    _empty(home / "empty", report, require)
    plain = report("weights/default", "compare", paths, options=_FLAGS)
    shown = report("weights", "compare", paths, options=(*_FLAGS, "--sensitivity"))
    if plain is None or shown is None:
        return
    original = {k: v for k, v in shown.items() if k != "sensitivity"}
    require("weights", "only-adds-requested-field", original == plain and "sensitivity" in shown)
    data = shown["sensitivity"]
    require("weights", "uses-selected-reward", data["task_delta"] == shown["difference"] == 0.125)
    require("weights", "pooled-sign-reverses", data["reversal"] and data["run_delta"] < 0)
    require("weights", "same-shared-tasks", data["matched"] == shown["shared_tasks"] == 2)
    require("weights", "excludes-unmeasured", data["no_shared_score"] == ["c"] and set(data["omissions"]) == {"a", "b"})
    all_tasks = data["attempted"]
    require("weights", "broader-denominator", all_tasks["tasks"] == 3 and all_tasks["baseline"]["scored"] == repeats + 2
            and all_tasks["candidate"]["missing"] == 2)
    require("weights", "bounds-include-unmeasured-task", all_tasks["task_bounds"] == [(-0.125 - 0.5 - 1) / 3, 0.125])
    require("weights", "scenario-changes-sign", all_tasks["missing_as_zero"]["task_delta"] == -0.375)
    expected = {"scored": repeats + 1, "missing": 1}
    require("weights", "invalid-or-absent-count-as-missing", data["baseline"] == data["candidate"] == expected)
    args = ["compare", *map(str, paths), *_FLAGS]
    before, after = capture(args), capture([*args, "--sensitivity"])
    require("weights", "text-appends-summary", after.stdout == before.stdout + "\n" + "\n".join(summary(data)) + "\n")
