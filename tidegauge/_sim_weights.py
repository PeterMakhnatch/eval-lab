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
    expected = {"scored": repeats + 1, "missing": 1}
    require("weights", "invalid-or-absent-count-as-missing", data["baseline"] == data["candidate"] == expected)
    args = ["compare", *map(str, paths), *_FLAGS]
    before, after = capture(args), capture([*args, "--sensitivity"])
    require("weights", "text-appends-summary", after.stdout == before.stdout + "\n" + "\n".join(summary(data)) + "\n")
