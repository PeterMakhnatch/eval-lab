from __future__ import annotations

import contextlib
import json
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from random import Random
from typing import Any

from campaign import evidence, fill, ledger, report
from campaign.plan import RERUN_TAG, Plan, PlanError
from campaign.runner import Runner, Stop, expand_first_run, first_run_step, read_funds
from campaign.sim_base import Run
from campaign.sim_driver import Sim
from campaign.sim_fixture import (
    BASE,
    FOREIGN_SLOW_MICRO,
    OTHER_PID,
    OTHER_START,
    PROBE_SECRET,
    SHELL_PID,
    Scenario,
    World,
    iso,
    usd,
)


def _check_funds(sim: Sim, lines: list[str], problems: list[str]) -> None:
    world, plan = sim.world, sim.plan()
    probe = world.probes.get(SHELL_PID)
    failed = probe is None or probe.value is None or world.key_failed.get(SHELL_PID) == world.t
    low = False
    if failed:
        want = "money now: unreadable"
    else:
        assert probe is not None and probe.value is not None
        key = world.key_truth()
        usable = probe.value if key is None else min(probe.value, key)
        binding = "key limit left" if key is not None and key < probe.value else "account credits"
        want = f"{binding} binds: ${usable:.2f}"
        low = usable < round(plan.floor_usd + min(plan.arm(lane.arms[0]).reserve_usd for lane in plan.lanes), 6)
    shown = [line for line in lines if line.startswith("money now:")]
    sim.run.check(len(shown) == 1 and want in shown[0], "check-shows-funds", f"want {want!r} in {shown}")
    money = [problem for problem in problems if problem.startswith("money: ")]
    sim.run.check(bool(money) == (failed or low), "check-funds-problem", f"failed {failed}, low {low}: {money}")


def check_purity(sim: Sim) -> None:
    sim.run.step = "check"
    plan = sim.plan()
    before = plan.ledger.read_bytes() if plan.ledger.exists() else None
    lines, problems = report.check(plan, BASE, read_funds(sim.world, plan, SHELL_PID))
    for lane in plan.lanes:
        want = f"lane {lane.name}: {lane.concurrency} trials at once: {' -> '.join(lane.arms)}"
        sim.run.check(any(line.strip() == want for line in lines), "check-shows-order", want)
    after = plan.ledger.read_bytes() if plan.ledger.exists() else None
    probes_only = set(sim.world.calls) <= {"fake-balance", "fake-key-limit"}
    untouched = not plan.state_root.exists() and before == after and probes_only
    sim.run.check(untouched, "check-writes-nothing", repr(sim.world.calls))
    sim.run.check(not any(PROBE_SECRET in line for line in lines + problems), "probe-output-private", "check")
    _check_funds(sim, lines, problems)
    if sim.case.foreign_lines:
        shown = ["night team-8: $0.30"]
        if sim.case.foreign_lines == "odd":
            shown += ["- run-arm-1: $0.20", "night np-1: $0.10", "night case-1: $0.15", "night str-1: $"]
        missing = [want for want in shown if not any(line.strip().startswith(want) for line in lines)]
        guessed = sim.case.foreign_lines != "odd" or any("str-1" in line and "not a number" in line for line in lines)
        hidden = ("e7 old-1", "night done-1", "night elsewhere", "night void-1", "- run-arm-2")
        shown_hidden = [line for line in lines if line.strip().startswith(hidden)]
        slow = usd(FOREIGN_SLOW_MICRO) if sim.case.foreign_settle else 0.0
        total = f"total ${sim._foreign_truth() + slow:.2f} in "
        sim.run.check(not missing and guessed and not shown_hidden and any(total in line for line in lines),
                      "check-shows-foreign-reserves", f"missing {missing}, hidden shown {shown_hidden}, want {total}")


def _files(folder: Path) -> list[str]:
    return sorted(str(path) for path in folder.rglob("*")) if folder.exists() else []


def _dry_run(sim: Sim) -> None:
    sim.run.step = "fill/dry-run"
    plan = sim.plan()
    before, spawns = _files(plan.state_root / "fill-tasks") + _files(plan.fill_dir()), len(sim.spawned)
    with contextlib.suppress(Stop):
        fill.dry_run(plan, sim.world, 999, list(plan.lanes))
    after = _files(plan.state_root / "fill-tasks") + _files(plan.fill_dir())
    sim.run.check(before == after and len(sim.spawned) == spawns, "dry-run-writes-nothing", repr(after))


def check_ledger_end(sim: Sim) -> None:
    sim.run.step = "end/ledger"
    for path in sim.plan_paths():
        plan = sim.plan(path)
        lines = ledger.entries(plan.ledger, plan.id)
        events = Counter((item["arm"], item["event"]) for item in lines)
        for arm in sorted({item["arm"] for item in lines}):
            reserves, settles = events[(arm, "reserve")], events[(arm, "settle")]
            failed = sum(1 for item in lines if item["arm"] == arm and item.get("status") == "spawn-failed")
            sim.run.check(reserves <= 1 + failed, "single-start", f"{arm} has {reserves} reserves, {failed} failed")
            sim.run.check(settles == reserves, "settle-after-end", f"{arm}: {reserves} reserves, {settles} settles")
            order = [item["event"] for item in lines if item["arm"] == arm]
            sim.run.check(order[0] == "reserve", "reserve-before-start", f"{arm}: {order}")
        for out in sim.spawned:
            if Path(out).parent == plan.output_root:
                sim.run.check(events[(Path(out).name, "reserve")] >= 1, "reserve-before-start", out)


def _detected(plan: Plan, name: str) -> frozenset[str]:
    record = fill.load_record(plan, name)
    return frozenset(record["detected"]) if record else frozenset()


def check_status_end(sim: Sim) -> None:
    sim.run.step = "end/status"
    plan = sim.plan()
    try:
        result = report.status(plan)
    except PlanError as error:
        sim.run.check(False, "status-readable", str(error))
        return
    for row in result["arms"]:
        name, out = row["arm"], plan.output_root / row["arm"]
        found = _detected(plan, name)
        started = sum(1 for path in sim.world.truth.trials if Path(path).parent == out)
        planned = len(sim.case.arm(name).instances) * plan.arm(name).attempts
        unmeasured = sum(count for kind, count in row["unmeasured"].items() if kind != "not-started")
        sim.run.check(row["started"] == started and row["planned"] == planned, "counts-match-truth",
                      f"{name}: {row['started']}/{row['planned']} != {started}/{planned}")
        sim.run.check(row["with_reward"] == len(sim.rewarded(out, found)), "unmeasured-not-zero",
                      f"{name}: {row['with_reward']} rewards")
        sim.run.check(row["with_reward"] + unmeasured == row["started"], "unmeasured-not-zero",
                      f"{name}: {row['with_reward']} + {unmeasured} != {row['started']}")
        sim.run.check(row["unmeasured"].get("not-started", 0) == max(planned - started, 0), "counts-match-truth",
                      f"{name}: not-started {row['unmeasured']}")
        for rerun, counts in row["reruns"].items():
            truth = len(sim.rewarded(plan.output_root / rerun, found))
            sim.run.check(counts["with_reward"] == truth, "unmeasured-not-zero", f"{rerun}: {counts}")


def check_merge_end(sim: Sim) -> None:
    sim.run.step = "end/merge"
    plan = sim.plan()
    dest = sim.root / "merged"
    try:
        report.merge(plan, dest)
    except PlanError as error:
        sim.run.check(False, "merge-measured-only", str(error))
        return
    for arm in plan.arms:
        if arm.pilot:
            sim.run.check(not (dest / arm.name).exists(), "merge-measured-only", f"pilot {arm.name} merged")
            continue
        found = _detected(plan, arm.name)
        want: set[str] = set()
        for folder in [plan.output_root / arm.name, *sorted(plan.output_root.glob(f"{arm.name}{RERUN_TAG}*"))]:
            want |= sim.rewarded(folder, found)
        got = {path.name for path in (dest / arm.name).iterdir()}
        sim.run.check(got == want, "merge-measured-only", f"{arm.name}: {sorted(got ^ want)}")
    folders = [path.name for path in plan.output_root.iterdir() if path.is_dir()] if plan.output_root.exists() else []
    for name in folders:
        ok = ".r" not in name or re.fullmatch(r"[a-z0-9-]+\.r1-m[0-9]+", name) is not None
        sim.run.check(ok, "one-rerun-round", name)


def _stale_lane_file(sim: Sim) -> None:
    case = sim.case
    if not case.pid_reuse:
        return
    plan = sim.plan()
    sim.world.others[OTHER_PID] = "sim other process"
    record: dict[str, Any] = {"owner": 1, "host": "sim-host", "arm": case.lanes[0].arms[0], "child": OTHER_PID}
    if case.pid_reuse == "start":
        record["child_start"] = OTHER_START
    plan.lane_dir().mkdir(parents=True, exist_ok=True)
    (plan.lane_dir() / f"{case.lanes[0].name}.json").write_text(json.dumps(record), encoding="utf-8")


def run_phases(sim: Sim) -> None:
    case = sim.case
    every = tuple(lane.name for lane in case.lanes)
    groups = [(name,) for name in every] if case.per_lane_runners else [every]
    _stale_lane_file(sim)
    for index, lanes in enumerate(groups):
        sim.start(lanes, "run", None, case.closed_output_after if index == 0 else 0)
    if case.twin:
        sim.start(every, "run", sim.twin_path)
    if case.duplicate:
        first = next(proc for proc in sim.procs.values() if every[0] in proc.lanes)
        holding = first.terminal[every[0]] == 0
        duplicate = sim.start((every[0],), "run")
        sim.run.step = "run/duplicate"
        held = duplicate.reasons.get(every[0]) == "lane-held"
        sim.run.check(held == holding, "lane-lock", f"first lane running {holding}, duplicate {duplicate.reasons}")
    sim.loop()
    sim.phase = "fill"
    stop_file = sim.plan().stop_file
    if stop_file.exists() and case.clears_stop:
        stop_file.unlink()
    _dry_run(sim)
    sim.start(every, "fill")
    sim.loop()
    if case.second_fill:
        sim.start(every, "fill")
        sim.loop()
    sim.stop_lines()


def check_reserve_union(run: Run, case: Scenario, plan: Plan, root: Path) -> None:
    run.step = "money/foreign-reserve-union"
    lane = plan.lanes[0]
    step = first_run_step(plan, lane.arms[0])
    for opens in (False, True):
        union = 3 if opens else 2
        need = plan.floor_usd + step.reserve_usd + union
        for cents in (-1, 0, 1):
            path = root / f"union-{union}-{cents}.jsonl"
            record = {"ts_utc": iso(0), "experiment": "bash", "provider": plan.provider}
            for arm in ("a", "b"):
                ledger.append(path, {**record, "event": "reserve", "arm": arm, "reserved_usd": 1.0})
            balance = round((need + cents / 100) * 1_000_000)
            steady = replace(case, probe_mode="steady", balance_micro=balance, probe_seconds=0)
            world = World(steady, root, Random(run.seed))
            world.probe_start_hook = _change_foreign_reserves(path, record, opens)
            runner = Runner(replace(plan, ledger=path, key_limit_probe=()), world, SHELL_PID,
                            lambda _: None, [lane], expand_first_run)
            reason = ""
            try:
                runner._gate_balance(step)
            except Stop as stop:
                reason = stop.reason
            want = "balance-low" if cents < 0 else ""
            run.check(reason == want, "foreign-reserve-union-balance",
                      f"union USD {union:.2f}, balance relative to need {cents:+d} cent: {reason or 'admit'}")


def _change_foreign_reserves(path: Path, record: dict[str, Any], opens: bool) -> Callable[[int], None]:
    def change(owner: int) -> None:
        assert owner == SHELL_PID
        ledger.append(path, {**record, "event": "settle", "arm": "a"})
        if opens:
            ledger.append(path, {**record, "event": "reserve", "arm": "c", "reserved_usd": 1.0})

    return change


def check_ledger_void_and_orphan_settle(run: Run, root: Path) -> None:
    run.step = "money/ledger-void-orphan-settle"
    now = evidence.parse_utc("2026-11-24T12:00:00Z")
    assert now is not None
    p1 = root / "void-reborn.jsonl"
    p1.write_text("\n".join((
        json.dumps({"event": "reserve", "campaign": "other", "arm": "a", "reserved_usd": 1.0, "provider": "openrouter", "ts_utc": "2026-11-24T11:50:00Z"}),
        json.dumps({"event": "void", "campaign": "other", "arms": ["a"]}),
        json.dumps({"event": "reserve", "campaign": "other", "arm": "a", "reserved_usd": 2.5, "provider": "openrouter", "ts_utc": "2026-11-24T11:55:00Z"}),
    )) + "\n", encoding="utf-8")
    f1 = ledger.foreign_open(p1, "own", "openrouter", now, 6.0, 1.0)
    run.check(len(f1) == 1 and f1[0].reserved_usd == 2.5 and f1[0].line_number == 3, "void-does-not-swallow-reborn-reserve", repr(f1))
    p2 = root / "orphan-settle.jsonl"
    p2.write_text("\n".join((
        json.dumps({"event": "settle", "campaign": "other", "arm": "b", "provider": "openrouter", "ts_utc": "2026-11-24T11:45:00Z"}),
        json.dumps({"event": "reserve", "campaign": "other", "arm": "b", "reserved_usd": 3.0, "provider": "openrouter", "ts_utc": "2026-11-24T11:55:00Z"}),
    )) + "\n", encoding="utf-8")
    f2 = ledger.foreign_open(p2, "own", "openrouter", now, 6.0, 1.0)
    run.check(len(f2) == 1 and f2[0].reserved_usd == 3.0 and f2[0].line_number == 2, "orphan-settle-does-not-swallow-reserve", repr(f2))
    run.check(ledger._stamp("99999-01-01T00:00:00Z") is None, "stamp-overflow-returns-none", "expected None on overflow year")
