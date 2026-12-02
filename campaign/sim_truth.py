from __future__ import annotations

import json
import os
import re
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

from campaign import evidence, fill, ledger
from campaign.plan import RERUN_TAG, Plan, base_arm, sha256_file
from campaign.runner import Stop
from campaign.sim_base import Proc, SimBase
from campaign.sim_fixture import (
    FOREIGN_ODD_MICRO,
    FOREIGN_SLOW_MICRO,
    FOREIGN_WINDOW_SECONDS,
    FOREIGN_YOUNG_AGE,
    FOREIGN_YOUNG_MICRO,
    iso,
    usd,
)

_SHUTDOWN = ("interrupted", "crash", "tick-limit")


def _open_in_window(path: Path, campaign: str, now: float, skip: str) -> float:
    reserves: dict[str, list[dict[str, Any]]] = {}
    settles: Counter[str] = Counter()
    for item in ledger.entries(path, campaign):
        if item["event"] == "reserve":
            reserves.setdefault(item["arm"], []).append(item)
        else:
            settles[item["arm"]] += 1
    oldest = evidence.parse_utc(iso(now - FOREIGN_WINDOW_SECONDS, precise=False))
    assert oldest is not None
    total = 0.0
    for arm, items in reserves.items():
        for item in items[settles[arm]:]:
            stamp = evidence.parse_utc(item.get("ts_utc"))
            if arm != skip and (stamp is None or stamp > oldest):
                total += float(item["reserved_usd"])
    return total


class SimTruth(SimBase):
    def _judge(self, proc: Proc, event: dict[str, str]) -> None:
        self.run.check(self._stop_is_true(proc, event), "stop-reason-is-true",
                       f"{event['reason']} in lane {event['lane']} before {event['before']}")

    def _job_reason(self, proc: Proc, lane: str, reason: str) -> bool:
        plan = proc.runner.plan
        if reason == "pilot":
            pilots = [arm for arm in plan.lane(lane).arms if plan.arm(arm).pilot]
            return any(self.pilot_short(plan, arm) for arm in pilots)
        pid = self.last_job.get((proc.owner, lane))
        if pid is None:
            return False
        job = self.world.jobs[pid]
        if reason == "arm-exit":
            return job.top_exit not in (None, 0)
        assert reason == "timeout"
        limit = plan.max_arm_minutes * 60
        gone = job.gone_at
        return self.world.t - job.started >= limit and (gone is None or gone >= job.started + limit)

    def _held_items(self, plan: Plan, skip: str) -> dict[str, float]:
        items: dict[str, float] = {}
        for name, item in ledger.state(plan.ledger, plan.id).items():
            if name != skip and item.open and item.reserves:
                items[f"own {name}"] = item.reserved_usd * (item.reserves - item.settles) / item.reserves
        for path in self.plan_paths():
            other = self.plan(path)
            if other.id != plan.id:
                items[f"plan {other.id}"] = _open_in_window(plan.ledger, other.id, self.world.t, "")
        young = self.case.foreign_lines and self.world.t < FOREIGN_WINDOW_SECONDS - FOREIGN_YOUNG_AGE
        items["foreign"] = self._foreign_truth()
        items["foreign slow-1"] = usd(FOREIGN_SLOW_MICRO) if young and self._slow_open() else 0.0
        return items

    def _held(self, plan: Plan, skip: str, owner: int = 0) -> float:
        now = self._held_items(plan, skip)
        before = self.held_before.get(owner, {})
        return sum(max(now.get(key, 0.0), before.get(key, 0.0)) for key in now.keys() | before.keys())

    def _slow_open(self) -> bool:
        return self.case.foreign_settle and not self.slow_settled

    def _probe_start(self, owner: int) -> None:
        proc = self.procs.get(owner)
        plan = proc.runner.plan if proc is not None else self.plan()
        self.held_before[owner] = self._held_items(plan, "")

    def _settle_slow(self) -> None:
        if self.phase != "run" or not self.procs or not self.case.foreign_lines or not self._slow_open():
            return
        self.slow_settled = True
        line = {"ts_utc": iso(self.world.t, precise=False), "event": "settle", "experiment": "night", "arm": "slow-1",
                "status": "ended"}
        with self.plan().ledger.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(line) + "\n")

    def _foreign_truth(self) -> float:
        if not self.case.foreign_lines or self.world.t >= FOREIGN_WINDOW_SECONDS - FOREIGN_YOUNG_AGE:
            return 0.0
        total = FOREIGN_YOUNG_MICRO
        if self.case.foreign_lines == "odd":
            total += FOREIGN_ODD_MICRO + max(arm.reserve_micro for arm in self.case.arms)
        return usd(total)

    def _usable(self, owner: int) -> float | None:
        probe = self.world.probes.get(owner)
        if probe is None or probe.time != self.world.t or probe.value is None:
            return None
        key = self.world.key_truth()
        return probe.value if key is None else min(probe.value, key)

    def _balance_low(self, proc: Proc, before: str) -> bool:
        plan = proc.runner.plan
        usable = self._usable(proc.owner)
        if usable is None:
            return False
        arm = plan.arm(base_arm(before))
        reserve = arm.rerun_reserve_usd if RERUN_TAG in before else arm.reserve_usd
        return usable < round(plan.floor_usd + reserve + self._held(plan, "", proc.owner), 6)

    def _orphan_is_true(self, proc: Proc, lane: str) -> bool:
        plan = proc.runner.plan
        if self.lane_jobs(plan, lane) or self.world.ps_failed_at == self.world.t:
            return True
        info = evidence.read_json(plan.lane_dir() / f"{lane}.json")
        if not isinstance(info, dict) or not isinstance(info.get("child"), int):
            return False
        start = info.get("child_start")
        return isinstance(start, str) and self.world.start_time(info["child"]) == start

    def _cap_micro(self, plan: Plan, skip: str = "") -> int:
        spent = self.world.truth.charged_by_arm
        remaining = sum(max(0, round(item.reserved_usd * (item.reserves - item.settles) / item.reserves * 1_000_000)
                            - spent[plan.output_root / name])
                        for name, item in ledger.state(plan.ledger, plan.id).items() if name != skip and item.open)
        return self.world.truth.charged_micro + remaining

    def _cap_is_true(self, plan: Plan, text: str) -> bool:
        match = re.search(r"next reserve \$[0-9.e+-]+ for (\S+) exceeds the cap", text)
        if match is None:
            return self.world.truth.charged_micro >= self.case.cap_micro
        name = match[1]
        arm = plan.arm(base_arm(name))
        reserve = arm.rerun_reserve_usd if RERUN_TAG in name else arm.reserve_usd
        return self._cap_micro(plan) + round(reserve * 1_000_000) > self.case.cap_micro

    def _stop_is_true(self, proc: Proc, event: dict[str, str]) -> bool:
        reason, lane, before = event["reason"], event["lane"], event["before"]
        plan, world = proc.runner.plan, self.world
        if reason == "cap":
            text = event["text"]
            if event["kind"] == "STOPPING":
                current = next(run for run in proc.runner.lanes if run.lane.name == lane)
                assert current.job is not None and current.job.stop is not None
                text = current.job.stop.detail
            return self._cap_is_true(plan, text)
        truths: dict[str, Callable[[], bool]] = {
            "stop-file": lambda: plan.stop_file.exists(),
            "plan-changed": lambda: sha256_file(proc.plan_path) != proc.start_sha,
            "cap-root": lambda: any(not root.is_dir() for root in plan.cap_roots if root != plan.output_root),
            "streak": lambda: world.truth_streak(plan.output_root, proc.runner.since),
            "balance-low": lambda: self._balance_low(proc, before),
            "orphan": lambda: self._orphan_is_true(proc, lane),
            "harbor-alive": lambda: bool(self.lane_jobs(plan, lane)) or world.ps_failed_at == world.t,
            "spawn": lambda: before == self.case.spawn_fail_arm,
            "detector": lambda: self.case.detector_fail,
            "ledger": lambda: plan.ledger.exists() and not os.access(plan.ledger, os.W_OK),
        }
        if reason in _SHUTDOWN:
            return self.interrupting == proc.owner
        if reason == "balance-unreadable":
            probe = world.probes.get(proc.owner)
            credits_failed = probe is not None and probe.time == world.t and probe.value is None
            return credits_failed or world.key_failed.get(proc.owner) == world.t
        if reason == "lane-held":
            holder = world.locks.get(plan.lane_dir() / f"{lane}.lock")
            return holder is not None and holder != proc.owner and holder in world.live_owners
        if reason in ("arm-exit", "timeout", "pilot"):
            return self._job_reason(proc, lane, reason)
        return reason in truths and truths[reason]()

    def _on_spawn(self, argv: list[str], owner: int) -> None:
        proc = self.procs[owner]
        plan, world, check = proc.runner.plan, self.world, self.run.check
        out = Path(argv[3])
        name, base = out.name, base_arm(out.name)
        lane = plan.lane_of(base)
        saved, self.run.step = self.run.step, f"{self.phase}/spawn"
        check(str(out) not in self.spawned and not out.exists(), "single-start", str(out))
        check(int(argv[5]) == lane.concurrency, "lane-concurrency", f"{name} got {argv[5]}")
        busy = [job.out.name for job in self.lane_jobs(plan, lane.name)]
        check(not busy, "one-arm-per-lane", f"{name} starts while {busy} runs")
        load = sum(job.concurrency for job in self.alive_jobs() if job.out.parent == plan.output_root)
        check(load + lane.concurrency <= plan.max_trials_at_once, "trials-at-once", f"{load} + {lane.concurrency}")
        lines = [item for item in ledger.entries(plan.ledger, plan.id) if item["arm"] == name]
        check(bool(lines) and lines[-1]["event"] == "reserve", "reserve-before-start", f"{name}: {lines}")
        self._spawn_money(proc, name)
        check(not plan.stop_file.exists(), "stop-file-before-start", name)
        check(not world.truth_streak(plan.output_root, proc.runner.since), "streak-before-start", name)
        check(sha256_file(proc.plan_path) == proc.start_sha, "plan-unchanged-at-start", name)
        wrapper = Path(argv[6])
        same = wrapper == plan.wrapper_path() and wrapper.read_text() == plan.wrapper_text()
        check(same and "snap=sim-v1" in wrapper.read_text(), "wrapper-from-plan", str(wrapper))
        if RERUN_TAG in name:
            self._rerun_truth(plan, name, argv)
        else:
            earlier = lane.arms[: lane.arms.index(base)]
            short = [arm for arm in earlier if plan.arm(arm).pilot and self.pilot_short(plan, arm)]
            check(not short, "pilot-gate", f"{name} starts after short pilot {short}")
        self.spawned[str(out)] = owner
        self.last_job[(owner, lane.name)] = world.next_pid
        self.run.step = saved

    def _spawn_money(self, proc: Proc, name: str) -> None:
        plan, world, check = proc.runner.plan, self.world, self.run.check
        arm = plan.arm(base_arm(name))
        reserve = arm.rerun_reserve_usd if RERUN_TAG in name else arm.reserve_usd
        need = round(plan.floor_usd + reserve + self._held(plan, name, proc.owner), 6)
        value = self._usable(proc.owner)
        if world.key_failed.get(proc.owner) == world.t:
            value = None
        check(value is not None and value >= need - 1e-9, "balance-before-start",
              f"{name}: the smaller of account credits and key limit left {value} is below floor + reserve + "
              f"every open reserve in the ledger {need}")
        check(world.locks.get(proc.runner.money_lock()) == proc.owner, "money-lock-held-at-start", name)
        exposure = self._cap_micro(plan, name) + round(reserve * 1_000_000)
        check(exposure <= self.case.cap_micro, "cap-before-start", f"{name}: {exposure} > {self.case.cap_micro}")
        missing = [str(root) for root in plan.cap_roots if root != plan.output_root and not root.is_dir()]
        check(not missing, "cap-roots-present", f"{name} starts while {missing} is missing")

    def _rerun_truth(self, plan: Plan, name: str, argv: list[str]) -> None:
        match = re.fullmatch(rf"([a-z0-9-]+){re.escape(RERUN_TAG)}([0-9]+)", name)
        self.run.check(match is not None and int(match.group(2)) == int(argv[4]), "one-rerun-round", name)
        if match is None:
            return
        base = match.group(1)
        arm = plan.arm(base)
        try:
            record = fill.load_record(plan, base)
        except Stop as stop:
            self.run.check(False, "one-rerun-round", stop.detail)
            return
        outs = [group["out"] for group in record["groups"]] if record else []
        self.run.check(name in outs, "one-rerun-round", f"{name} not in the record {outs}")
        stalled = self.stalled(plan.output_root / base)
        listed = frozenset(record["detected"]) if record else frozenset()
        self.run.check(listed == stalled, "detector-recorded", f"{sorted(listed)} != {sorted(stalled)}")
        measured = Counter(trial.split("__")[0] for trial in self.rewarded(plan.output_root / base, stalled))
        missing = int(match.group(2))
        want = [inst for inst in self.case.arm(base).instances if arm.attempts - measured[inst] == missing]
        staged = sorted(path.name for path in Path(argv[1]).iterdir())
        self.run.check(staged == want, "rerun-covers-unmeasured", f"{name}: {staged} != {want}")
