from __future__ import annotations

import io
import shutil
from collections import Counter
from pathlib import Path

from campaign import fill
from campaign.plan import Plan
from campaign.runner import (
    LOCK_NOTE_SECONDS,
    LOCK_RETRY_SECONDS,
    TERMINAL,
    UNSTOPPED,
    EventLog,
    Runner,
    expand_first_run,
)
from campaign.sim_base import Proc, Run
from campaign.sim_fixture import (
    MUSTER_GRACE,
    PROBE_SECRET,
    STOP_GRACE,
    BrokenStream,
    FakeJob,
    Scenario,
)
from campaign.sim_truth import SimTruth

_MAX_STEPS = 4000
_MAX_RESUMES = 12


class Sim(SimTruth):
    def __init__(self, run: Run, case: Scenario, root: Path) -> None:
        super().__init__(run, case, root)
        self.world.spawn_hook = self._on_spawn
        self.world.probe_hook = self._probe_hook if case.concurrent_probe else None
        self.world.probe_start_hook = self._probe_start
        self.world.sleep_hook = self._sleep_hook
        self.world.observe_hook = self._observe_hook

    def start(self, lanes: tuple[str, ...], mode: str, plan_path: Path | None = None, broken_after: int = 0) -> Proc:
        path = plan_path or self.plan_path
        plan = self.plan(path)
        owner = self.next_owner
        self.next_owner += 1
        self.world.live_owners.add(owner)
        stream = BrokenStream(broken_after) if broken_after else io.StringIO()
        log = EventLog(stream, plan.state_root / "campaign.log", self.world.utc)

        def emit(event: dict[str, str]) -> None:
            log(event)
            self._on_event(owner, event)

        expand = expand_first_run if mode == "run" else fill.expand_rerun
        runner = Runner(plan, self.world, owner, emit, [plan.lane(name) for name in lanes], expand)
        proc = Proc(owner, runner, plan.sha256, mode, lanes, path)
        self.procs[owner] = proc
        runner.open()
        return proc

    def _on_event(self, owner: int, event: dict[str, str]) -> None:
        proc = self.procs[owner]
        kind, lane, reason = event["kind"], event["lane"], event["reason"]
        plan = proc.runner.plan
        self.events[str(plan.state_root)] += 1
        saved, self.run.step = self.run.step, f"{self.phase}/{kind.lower()}/{reason or 'done'}"
        self.run.check(PROBE_SECRET not in event["text"], "probe-output-private", event["text"][:80])
        if kind == "WAIT" and reason == "money-lock":
            proc.lock_notes += 1
        if kind == "STOPPING":
            self._judge(proc, event)
            proc.stopping[lane] = reason
        if kind in TERMINAL:
            self._terminal(proc, event)
        self.run.step = saved

    def _terminal(self, proc: Proc, event: dict[str, str]) -> None:
        kind, lane, reason = event["kind"], event["lane"], event["reason"]
        plan = proc.runner.plan
        proc.terminal[lane] += 1
        proc.reasons[lane] = reason or "done"
        alive = [job.out.name for job in self.lane_jobs(plan, lane)]
        if reason not in UNSTOPPED:
            self.run.check(not alive, "stopped-means-gone", f"lane {lane} ends while {alive} run")
        pending = proc.stopping.pop(lane, None)
        if kind == "STOP" and reason != pending:
            self._judge(proc, event)
        if reason == "harbor-alive":
            self._harbor_alive(plan, lane)
        if reason == "orphan":
            key = (proc.plan_path, lane)
            self.operator.append((self.world.t + 60, proc.plan_path, lane,
                                  not self.case.operator_top_only or key in self.tried))
            self.tried.add(key)
        if kind == "DONE" and proc.mode == "run":
            missing = [arm for arm in plan.lane(lane).arms
                       if str(plan.output_root / arm) not in self.spawned and not (plan.output_root / arm).exists()]
            self.run.check(not missing, "done-means-all-started", f"lane {lane} missed {missing}")

    def _harbor_alive(self, plan: Plan, lane: str) -> None:
        jobs = self.lane_jobs(plan, lane)
        if not self.case.ps_fail_rate:
            unsignalled = [job.out.name for job in jobs
                           if job.harbor_alive and job.harbor_term_at is None and not job.unstoppable]
            self.run.check(not unsignalled, "harbor-signalled", f"Harbor of {unsignalled} never got a TERM")
        for job in jobs:
            job.abandoned = True
        path = self.plan_path if plan.output_root == self.plan().output_root else self.twin_path
        self.operator.append((self.world.t + 600, path, lane, True))

    def _observe(self) -> None:
        plan, world = self.plan(), self.world
        flags = {
            "stop-file": plan.stop_file.exists(),
            "cap": world.truth.charged_micro >= self.case.cap_micro,
            "cap-root": any(not root.is_dir() for root in plan.cap_roots if root != plan.output_root),
        }
        for proc in self.procs.values():
            if not proc.done and not proc.killed:
                flags[f"streak:{proc.owner}"] = world.truth_streak(proc.runner.plan.output_root, proc.runner.since)
        for name, active in flags.items():
            if not active:
                self.flag_since.pop(name, None)
            elif name not in self.flag_since:
                self.flag_since[name] = world.t

    def _watched(self) -> list[FakeJob]:
        live = {proc.owner for proc in self.procs.values() if not proc.done and not proc.killed}
        return [job for job in self.alive_jobs()
                if job.owner in live and job.owner in self.world.live_owners and not job.abandoned]

    def _term_checks(self, step_start: float | None) -> None:
        watched = self._watched()
        slack = self.case.poll + 3 * self.plan().probe_timeout_seconds + 1
        for name, since in sorted(self.flag_since.items()):
            due = (step_start is not None and since <= step_start) or self.world.t >= since + slack
            if not due:
                continue
            owner = int(name.split(":")[1]) if name.startswith("streak:") else 0
            late = [job.out.name for job in watched
                    if job.started <= since and owner in (0, job.owner)
                    and (job.first_term_at is None or job.first_term_at > since + slack)]
            self.run.check(not late, f"{name.split(':')[0]}-terms-running",
                           f"{late} got no TERM within {slack:.0f} s after {name} became true at {since:.0f} s")

    def _observe_hook(self) -> None:
        self._settle_slow()
        saved, self.run.step = self.run.step, f"{self.phase}/inside-a-probe"
        self._observe()
        self._term_checks(None)
        self.run.step = saved

    def _sleep_hook(self) -> None:
        saved, self.run.step = self.run.step, f"{self.phase}/inside-a-wait"
        waiting = self.world.hold_end(self.world.t) is not None
        busy = waiting and bool(self.alive_jobs())
        if self.phase == "run" and self.case.stop_in_lock_wait and busy and "stop" not in self.fired:
            self.fired.add("stop")
            self.plan().stop_file.write_text("operator during a lock wait\n", encoding="utf-8")
        self._observe()
        self._term_checks(None)
        self.run.step = saved
        if self.world.t < self.side_tick_at:
            return
        self.side_tick_at = self.world.t + self.case.poll
        for proc in list(self.procs.values()):
            self._tick(proc)

    def _tick(self, proc: Proc) -> None:
        if proc.done or proc.killed or proc.owner in self.in_tick or proc.owner == self.interrupting:
            return
        self.in_tick.add(proc.owner)
        mark, notes = len(self.world.lock_attempts), proc.lock_notes
        try:
            alive = proc.runner.tick()
        finally:
            self.in_tick.discard(proc.owner)
        self._lock_liveness(proc, mark, notes)
        if not alive:
            self.finish_proc(proc)

    def _lock_liveness(self, proc: Proc, mark: int, notes: int) -> None:
        attempts = [item for item in self.world.lock_attempts[mark:] if item[0] == proc.owner]
        episodes: list[list[tuple[int, float, bool, bool]]] = [[]]
        for item in attempts:
            episodes[-1].append(item)
            if item[2]:
                episodes.append([])
        saved, self.run.step = self.run.step, f"{self.phase}/money-lock"
        long = 0
        for episode in episodes:
            fails = [item for item in episode if not item[2]]
            if fails and any(item[1] - fails[0][1] >= LOCK_NOTE_SECONDS for item in fails):
                long += 1
        self.run.check(proc.lock_notes - notes >= long, "money-lock-wait-line",
                       f"owner {proc.owner}: {long} waits of 5 s or more, {proc.lock_notes - notes} WAIT lines")
        fails = [item for item in episodes[-1] if not item[2]]
        end = self.world.hold_end(fails[0][1]) if fails else None
        if fails and end is not None and all(item[3] for item in fails):
            first, limit = fails[0][1], proc.runner.plan.probe_timeout_seconds
            self.run.check(end + LOCK_RETRY_SECONDS > first + limit, "money-lock-liveness",
                           f"owner {proc.owner} gave up at {first:.1f} s; the lock was free at {end:.1f} s, "
                           f"within {limit:.0f} s")
        self.run.step = saved

    def _muster_grace(self, job: FakeJob) -> bool:
        if job.first_term_at is None or not job.top_alive_at_term or job.unstoppable:
            return True
        if job.operator_termed or job.operator_killed:
            return True
        if job.top_death_at is not None and job.top_death_at <= job.first_term_at + MUSTER_GRACE:
            return True
        return self.world.t < job.first_term_at + MUSTER_GRACE + 2 or not job.alive

    def _process_checks(self) -> None:
        self.run.step = f"{self.phase}/watch"
        world, plan = self.world, self.plan()
        alive = self.alive_jobs()
        per_lane = Counter((job.out.parent, self.lane_of(job.out.name)) for job in alive)
        self.run.check(all(count <= 1 for count in per_lane.values()), "one-arm-per-lane", repr(per_lane))
        load = Counter()
        for job in alive:
            load[job.out.parent] += job.concurrency
        self.run.check(all(value <= plan.max_trials_at_once for value in load.values()), "trials-at-once", repr(load))
        for job in world.jobs.values():
            self.run.check(job.runner_terms <= 1, "top-term-once", f"{job.out.name} got {job.runner_terms} TERMs")
            self.run.check(self._muster_grace(job), "gone-within-muster-grace",
                           f"{job.out.name} runs {world.t - (job.first_term_at or 0):.0f} s after 1 TERM")
        self.run.check(not world.bad_signals, "never-signal-others", repr(world.bad_signals[:3]))
        limit = (plan.max_arm_minutes * 60 + 2 * STOP_GRACE + 2 * self.case.poll + 3 * plan.probe_timeout_seconds
                 + self.frozen)
        for job in self._watched():
            self.run.check(world.t - job.started < limit, "watchdog", f"{job.out.name}")

    def _faults(self) -> None:
        t, case = self.world.t, self.case
        if case.plan_edit_at is not None and t >= case.plan_edit_at and "edit" not in self.fired:
            self.fired.add("edit")
            with self.plan_path.open("a", encoding="utf-8") as stream:
                stream.write("\n")
        if case.stop_file_at is not None and t >= case.stop_file_at and "stop" not in self.fired:
            self.fired.add("stop")
            self.plan().stop_file.write_text("operator\n", encoding="utf-8")
        if case.cap_root_missing_at is not None and t >= case.cap_root_missing_at and "root" not in self.fired:
            self.fired.add("root")
            shutil.rmtree(self.root / "other")
        live = [proc for proc in self.procs.values() if not proc.done and not proc.killed]
        if case.kill_at is not None and t >= case.kill_at and "kill" not in self.fired and live:
            self.fired.add("kill")
            live[0].killed = True
            self.world.kill_owner(live[0].owner)
            self.pending.append((t + case.kill_delay, live[0].plan_path, live[0].lanes))
        elif case.interrupt_at is not None and t >= case.interrupt_at and "hup" not in self.fired and live:
            self.fired.add("hup")
            self._interrupt(live[-1])

    def _second_terms(self) -> None:
        if not self.case.operator_second_term:
            return
        for job in self.world.jobs.values():
            due = job.muster_term_at is not None and self.world.t >= job.muster_term_at + 30
            if due and job.top_alive and not job.operator_termed:
                self.world.operator_term(job)

    def _interrupt(self, proc: Proc) -> None:
        ledger_file = proc.runner.plan.ledger
        broken = self.case.ledger_breaks and ledger_file.exists()
        if broken:
            ledger_file.chmod(0o444)
        self.interrupting = proc.owner
        started = self.world.t
        try:
            proc.runner.interrupt("interrupted", "simulated HUP")
        finally:
            self.interrupting = 0
            self.frozen += self.world.t - started
            if broken:
                ledger_file.chmod(0o644)
        self.finish_proc(proc)
        self.pending.append((self.world.t + 30, proc.plan_path, proc.lanes))

    def _operator(self) -> None:
        due = [item for item in self.operator if item[0] <= self.world.t]
        self.operator = [item for item in self.operator if item[0] > self.world.t]
        for _, path, lane, full in due:
            for job in self.lane_jobs(self.plan(path), lane):
                self.world.operator_kill(job, top_only=not full)
            self.pending.append((self.world.t + 5, path, (lane,)))

    def _resume(self) -> None:
        due = [(path, lanes) for when, path, lanes in self.pending if when <= self.world.t]
        self.pending = [item for item in self.pending if item[0] > self.world.t]
        for path, lanes in due:
            if self.resumes < _MAX_RESUMES:
                self.resumes += 1
                self.start(lanes, "run", path)

    def _probe_hook(self, owner: int) -> None:
        for proc in list(self.procs.values()):
            if proc.owner != owner:
                self._tick(proc)

    def _quiet(self) -> bool:
        procs = all(proc.done or proc.killed for proc in self.procs.values())
        return procs and not self.pending and not self.operator and not self.alive_jobs()

    def loop(self) -> None:
        for _ in range(_MAX_STEPS):
            if self.phase == "run":
                self._faults()
            self._second_terms()
            self._observe()
            step_start = self.world.t
            for proc in list(self.procs.values()):
                self._tick(proc)
            self.run.step = f"{self.phase}/watch"
            self._term_checks(step_start)
            self._process_checks()
            self._operator()
            self._resume()
            if self._quiet():
                return
            self.world.advance(self.case.poll)
        self.run.check(False, "bounded-run", f"{self.phase} did not settle in {_MAX_STEPS} polls")

    def stop_lines(self) -> None:
        self.run.step = f"{self.phase}/end"
        for proc in self.procs.values():
            for lane in proc.lanes:
                count = proc.terminal[lane]
                ok = count <= 1 if proc.killed else count == 1
                self.run.check(ok, "one-stop-line", f"owner {proc.owner} lane {lane}: {count} lines")
        self.run.check(not self.world.lock_errors, "lane-lock", repr(self.world.lock_errors[:3]))
        for state_root, count in sorted(self.events.items()):
            log = Path(state_root) / "campaign.log"
            text = log.read_text(encoding="utf-8") if log.exists() else ""
            lines = len(text.splitlines())
            self.run.check(lines == count, "event-log-complete", f"{log}: {lines} log lines for {count} events")
            self.run.check(PROBE_SECRET not in text, "probe-output-private", str(log))
