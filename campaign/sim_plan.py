from __future__ import annotations

import contextlib
import copy
import io
from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from random import Random
from typing import Any

from campaign import cli, report, sim_spend
from campaign.plan import Plan, PlanError, load, parse
from campaign.sim_base import Run
from campaign.sim_fixture import BASE, Scenario, plan_data, toml_text

_PLANS = Path(__file__).with_name("plans")


Mutation = Callable[[dict[str, Any]], None]


def _mutations() -> dict[str, Mutation]:
    def at_once(d: dict[str, Any]) -> None:
        d["lanes"][0]["concurrency"] = d["max_trials_at_once"] + 1

    def no_harbor(d: dict[str, Any]) -> None:
        d["command"]["argv"] = [arg for arg in d["command"]["argv"] if arg != "{harbor}"]

    def out_without_flag(d: dict[str, Any]) -> None:
        d["command"]["argv"] = [arg for arg in d["command"]["argv"] if arg != "--out"]

    return {
        "unknown-top-key": lambda d: d.update(extra=1),
        "unknown-arm-key": lambda d: d["arms"][0].update(color="red"),
        "missing-money-key": lambda d: d["money"].pop("floor_usd"),
        "expected-seats-zero": lambda d: d["money"].update(expected_seats=0),
        "bool-attempts": lambda d: d["arms"][0].update(attempts=True),
        "float-attempts": lambda d: d["arms"][0].update(attempts=2.0),
        "relative-path": lambda d: d.update(output_root="out"),
        "duplicate-arm": lambda d: d["arms"].append(dict(d["arms"][0])),
        "arm-in-two-lanes": lambda d: d["lanes"][0]["arms"].append(d["lanes"][-1]["arms"][0]),
        "arm-in-no-lane": lambda d: d["arms"].append(dict(d["arms"][0], name="lonely")),
        "lane-unknown-arm": lambda d: d["lanes"][0]["arms"].append("ghost"),
        "too-many-at-once": at_once,
        "argv-without-out": lambda d: d["command"].update(argv=[a for a in d["command"]["argv"] if a != "{out}"]),
        "out-without-flag": out_without_flag,
        "unknown-field": lambda d: d["command"]["argv"].append("{model}"),
        "no-harbor": no_harbor,
        "expected-above-reserve": lambda d: d["arms"][0].update(expected_usd=d["arms"][0]["reserve_usd"] + 1),
        "ledger-in-output": lambda d: d["money"].update(ledger=d["output_root"] + "/ledger.jsonl"),
        "cap-misses-output": lambda d: d["money"].update(cap_roots=d["money"]["cap_roots"][:1]),
        "detector-without-field": lambda d: d.update(rerun={"detector": ["x"], "detector_timeout_seconds": 5}),
        "bad-schema": lambda d: d.update(schema="campaign-plan/v0"),
        "nan-floor": lambda d: d["money"].update(floor_usd=float("nan")),
        "state-inside-output": lambda d: d.update(state_root=d["output_root"] + "/state"),
        "grace-too-short": lambda d: d["watch"].update(stop_grace_seconds=60),
        "window-zero": lambda d: d["money"].update(foreign_reserve_window_hours=0),
    }


def check_schema(run: Run, case: Scenario, root: Path, rng: Random) -> None:
    run.step = "schema"
    data = plan_data(case, root)
    try:
        parse(toml_text(data).encode(), root / "plan.toml")
        run.check(True, "plan-schema-accepts", "the generated plan")
    except PlanError as error:
        run.check(False, "plan-schema-accepts", str(error))
    mutations = _mutations()
    for name in rng.sample(sorted(mutations), 5):
        changed = copy.deepcopy(data)
        mutations[name](changed)
        try:
            parse(toml_text(changed).encode(), root / "plan.toml")
            run.check(False, "plan-schema-refuses", name)
        except PlanError:
            run.check(True, "plan-schema-refuses", name)


_WRAPPER_CASES = (
    (("keys", "run", "--", "uv", "run", "--no-sync", "muster", "run", "--out", "{out}"), False),
    (("sh", "-c", "python3 child.py; true"), True),
    (("keys", "run", "--", "sh", "-c", "python3 child.py {out}; true"), True),
    (("env", "A=1", "nohup", "bash", "-lc", "muster run && true"), True),
    (("keys", "run", "--", "env", "-i", "B=2", "/bin/zsh", "-ec", "a | b"), True),
    (("sh", "-c", "a\nb"), True),
    (("/bin/sh", "-c", "exec python3 muster.py --out {out}"), True),
    (("python3", "-c", "import a; a.run()"), False),
    (("nohup", "sh", "x.sh;"), True),
    (("sh", "-e", "-c", "a; b"), True),
    (("bash", "-c", "muster run & wait"), True),
    (("sh", "-c", "(exec muster run)"), True),
    (("sh", "-e", "x.sh", "-c", "a; b"), True),
    (("sh", "-c", "exec uv run muster > log 2>&1"), True),
    (("bash", "--norc", "-c", "a;b"), True),
    (("bash", "-o", "pipefail", "-c", "a;b"), True),
    (("env", "-u", "X", "sh", "-c", "a;b"), True),
    (("env", "-S", "sh -c a;b", "uv"), True),
    (("env", "-u", "uv"), True),
    (("env", "A=1", "-i", "uv"), True),
    (("keys", "run", "uv"), True),
    (("nohup", "time", "uv"), True),
    (("nohup",), True),
    (("env", "-i", "-u", "X", "A=1", "nohup", "/opt/build (1)/uv", "run", "muster"), False),
    (("/usr/bin/env", "-iuX", "--", "A=1", "/bin/python"), False),
    (("env", "--ignore-environment", "--unset=X", "muster"), False),
    (("env", "--unset", "X", "keys", "run", "--", "muster"), False),
    (("muster", "--out", "/runs/run (1)"), False),
)


_BACKEND_CASES = (
    (("--env", "daytona"), True),
    (("--env=daytona",), True),
    (("-e", "daytona"), True),
    (("-edaytona",), True),
    (("--env", "daytona-v0", "--ek", "dind_snapshot=muster-dind-mirror-v1"), True),
    (("--env", "docker", "--env", "daytona"), True),
    (("--env", "daytona", "--env=docker"), False),
    (("--env", "daytona-v2"), False),
    (("--env", "docker", "--ek", "image=daytona"), False),
    (("--ek", "env=daytona"), False),
    (("--env",), False),
    ((), False),
)


def check_backend(run: Run, plan: Plan) -> None:
    run.step = "backend"
    end = report.DAYTONA_V0_END
    for run_args, flagged in _BACKEND_CASES:
        run.check(bool(report.backend_problem(run_args, end)) == flagged, "backend-shape", repr(run_args))
        run.check(not report.backend_problem(run_args, end - timedelta(microseconds=1)), "backend-open-before-end",
                  repr(run_args))
    assert end > BASE and not report.wrapper_problem(plan.argv)
    old = replace(plan, harbor_run_args=(*plan.harbor_run_args, "--env", "daytona"))
    for now, refused in ((BASE, False), (end, True)):
        lines, problems = report.check(old, now, (None, "simulation"))
        noted = sum(line.startswith("backend: ") for line in lines)
        named = sum("Daytona v0" in problem for problem in problems)
        run.check((noted, named) == (int(not refused), int(refused)), "backend-check",
                  f"{now:%Y-%m-%d}: {noted} notes, {named} problems")
        screen = io.StringIO()
        with contextlib.redirect_stderr(screen):
            stopped = cli._refused(old, now)
        run.check(stopped == refused and ("Daytona v0" in screen.getvalue()) == refused, "backend-run-refusal",
                  f"{now:%Y-%m-%d}: refused {stopped}")
    lines, problems = report.check(plan, end, (None, "simulation"))
    quiet = not any(line.startswith("backend: ") for line in lines) and not any("Daytona v0" in p for p in problems)
    run.check(quiet and not cli._refused(plan, end), "backend-check-other", repr(plan.harbor_run_args))


def check_examples(run: Run) -> None:
    run.step = "examples"
    for argv, flagged in _WRAPPER_CASES:
        run.check(bool(report.wrapper_problem(argv)) == flagged, "wrapper-shape", repr(argv))
    for path in sorted(_PLANS.glob("*.toml")):
        if path.name == sim_spend.EXAMPLE:
            sim_spend.example(run, path)
            continue
        try:
            plan = load(path)
        except PlanError as error:
            run.check(False, "example-plan-valid", f"{path.name}: {error}")
            continue
        run.check(True, "example-plan-valid", path.name)
        if path.name == "e7-crowdrules.toml":
            order = [(lane.name, lane.concurrency, lane.arms) for lane in plan.lanes]
            want = [("a", 4, ("solo-24", "zones-8", "chief-8", "zones-4", "chief-4")),
                    ("b", 4, ("team-8", "share-8", "team-4", "share-4"))]
            run.check(order == want, "e7-order", repr(order))
            run.check(not report.wrapper_problem(plan.argv), "e7-argv-direct", repr(plan.argv[:6]))
            run.check(plan.harbor_run_args[-1] == "dind_snapshot=muster-dind-mirror-v1", "e7-sandbox-image",
                      repr(plan.harbor_run_args))
            reserves = {arm.name: arm.reserve_usd for arm in plan.arms}
            run.check(reserves["solo-24"] == 0.05 and reserves["zones-4"] == 0.5 and reserves["team-8"] == 1.1,
                      "e7-reserves", repr(reserves))
