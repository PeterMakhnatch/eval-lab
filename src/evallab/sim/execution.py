from __future__ import annotations

import errno
import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import UUID

from evallab.eventlog import event_log_paths
from evallab.execution_contracts import RunRequest, TransientHarnessFailure
from evallab.queue import (
    DEFAULT_LEASE_STALE_SECONDS,
    QUEUE_STATES,
    DirectoryQueue,
    Executor,
    load_events,
)
from evallab.results import load_job
from evallab.schemas import AutoRunRule, QueueEvent, QueueState, StandingApprovalsPolicy
from evallab.sim.engine import Fault, ProcessCrash, Simulation, spec_for

Mode = Literal[
    "success", "retry", "backend-error", "detached", "ingest-crash", "timeout", "partial"
]
_MODES: tuple[Mode, ...] = (
    "success",
    "retry",
    "backend-error",
    "detached",
    "ingest-crash",
    "timeout",
)
_EDGES = {
    "submitted": (None, "pending"),
    "policy_admitted": ("pending", "approved"),
    "dispatch_started": ("approved", "running"),
    "dispatch_completed": ("running", "done"),
    "dispatch_failed": ("running", "failed"),
    "running_reconciled": ("running", "done"),
    "running_reconcile_failed": ("running", "failed"),
    "dispatch_retry_scheduled": (None, None),
}
_TERMINAL: tuple[QueueState, ...] = ("done", "failed")


@dataclass(slots=True)
class Job:
    name: str
    mode: Mode
    job_id: str
    trial_id: str
    reward: int
    write_fault: Fault = "none"
    spec_id: str = ""
    attempts: int = 0
    ingests: int = 0
    replays_match: bool = True
    due: int | None = None
    source: tuple[tuple[str, str], ...] = ()
    approved_bytes: bytes = b""
    successor: str | None = None

    @property
    def terminal(self) -> QueueState:
        return "failed" if self.mode in ("backend-error", "timeout") else "done"


class ExecutionSimulation:
    def __init__(self, sim: Simulation, root: Path) -> None:
        self.sim = sim
        self.root = root
        self.queue = DirectoryQueue(
            root / "queue", events_max_bytes=900, event_backups=20, runtime=sim.runtime
        )
        self.policy = StandingApprovalsPolicy(
            daily_cost_ceiling_usd=1,
            per_job_cost_ceiling_usd=1,
            quiet_failure_rule=2,
            auto_run=[AutoRunRule(name="simulation", agents=["oracle"])],
        )
        self.jobs: dict[str, Job] = {}
        self.catalog: dict[str, tuple[object, ...]] = {}
        self.trials: dict[str, tuple[str, float | None]] = {}
        self.settled: dict[str, tuple[QueueState, int, int]] = {}
        self.launches_fenced = True
        self.history: list[QueueEvent] = []
        self.ledger: dict[str, QueueState] = {}

    def executor(self) -> Executor:
        return Executor(
            repo_root=self.root,
            queue=self.queue,
            policy=self.policy,
            runner=self.backend,
            ingester=self.ingest,
            credential_probe=frozenset,
            spent_today=lambda: 0.0,
            consecutive_harness_failures=lambda: 0,
            sleeper=self.backoff,
            watch_enabled=False,
            parallel=1,
        )

    def run(self) -> None:
        start = self.sim.step
        rng = self.sim.rng
        modes = rng.sample(_MODES, 3)
        if self.sim.terminal_write_fault != "none":
            modes[0] = "success"
        for index, mode in enumerate(modes):
            job = Job(
                name=f"work-{index}",
                mode=mode,
                job_id=str(UUID(int=rng.getrandbits(128))),
                trial_id=str(UUID(int=rng.getrandbits(128))),
                reward=rng.randrange(2),
                write_fault=self.sim.terminal_write_fault if index == 0 else "none",
            )
            self.submit(job)
        jobs = list(self.jobs.values())
        for _ in range(13):
            if rng.randrange(3) == 0:
                seconds = rng.randint(1, 6)
                self.sim.begin("clock", seconds=seconds)
                self.advance(seconds)
            else:
                self.tick(rng.choice(jobs))
        for _ in range(len(jobs) + 1):
            self.tick(after_seconds=11)
        random_state, seconds = rng.getstate(), self.sim.runtime.seconds
        try:
            self.crash_recovery()
        finally:
            rng.setstate(random_state)
            self.sim.runtime.seconds = seconds
        self.sim.begin("execution-drained")
        states = self.check()
        self.sim.require(self.sim.step - start <= 25, "execution_step_budget")
        for job in self.jobs.values():
            self.sim.require(states[job.spec_id] == job.terminal, "admitted_job_reaches_terminal")
            self.sim.require(
                job.attempts == (2 if job.mode == "retry" else 1), "expected_launch_count"
            )
            deliveries = 2 if job.mode in ("ingest-crash", "partial") else 1
            self.sim.require(
                job.ingests == (0 if job.terminal == "failed" else deliveries),
                "expected_ingest_count",
            )

    def submit(self, job: Job) -> None:
        self.sim.begin("submit", job=job.name, mode=job.mode, write_fault=job.write_fault)
        submitted = spec_for(job.name)
        original = submitted.model_dump_json()
        path, decision = self.executor().submit(submitted)
        self.sim.require(submitted.model_dump_json() == original, "submission_input_immutable")
        job.approved_bytes = path.read_bytes()
        spec_id = self.queue.load(path).spec_id
        self.sim.require(bool(spec_id) and decision.admitted, "free_spec_admitted")
        assert spec_id is not None
        job.spec_id = spec_id
        self.jobs[job.name] = job
        self.check()

    def tick(self, job: Job | None = None, *, after_seconds: int = 0) -> None:
        sim = self.sim
        sim.begin("tick", target=job.name if job else None, after_seconds=after_seconds)
        if after_seconds:
            self.advance(after_seconds)
        fault = "none"
        try:
            dispatched = self.executor().tick(spec_ids=[job.spec_id] if job else None)
            sim.note(dispatched=dispatched)
        except ProcessCrash:
            fault = "process-crash"
        except OSError as exc:
            if exc.errno != errno.ENOSPC:
                raise
            fault = "disk-full"
        sim.note(tick_fault=fault)
        self.check()

    def advance(self, seconds: int) -> None:
        sim = self.sim
        sim.note(clock_from=sim.runtime.seconds, clock_to=sim.runtime.seconds + seconds)
        end = sim.runtime.seconds + seconds
        for job in self.jobs.values():
            if job.due is not None and job.due <= end:
                sim.runtime.seconds = job.due
                self.publish(job, self.root / "runs" / job.name)
                job.due = None
        sim.runtime.seconds = end
        self.check()

    def backoff(self, seconds: float) -> None:
        assert 0 < seconds <= 30 and seconds == int(seconds)
        self.sim.note(retry_backoff_seconds=seconds)
        self.sim.runtime.seconds += int(seconds)

    def backend(self, request: RunRequest) -> Path:
        job = self.jobs[request.name]
        self.launches_fenced &= (
            request.lease_path is not None
            and request.lease_generation is not None
            and self.queue.lease_generation(request.lease_path) == request.lease_generation
        )
        self.sim.note(backend=job.name, attempt=job.attempts + 1, lease=request.lease_generation)
        job.attempts += 1
        if job.mode == "backend-error":
            raise RuntimeError("simulated permanent backend error")
        if job.mode == "retry" and job.attempts == 1:
            raise TransientHarnessFailure("simulation_backend_unavailable")
        if job.mode == "partial":
            self.publish_trial(job, request.jobs_dir / request.name)
            self.race_lease(job, request)
            raise ProcessCrash
        if job.mode == "detached":
            job.due = self.sim.runtime.seconds + self.sim.rng.randint(1, 8)
            self.sim.note(detached_completion_due=job.due)
            raise ProcessCrash
        if job.mode == "timeout":
            state = request.jobs_dir / ".executor" / f"{job.name}.state.json"
            state.parent.mkdir(parents=True, exist_ok=True)
            state.write_text(
                json.dumps(
                    {
                        "status": "running",
                        "started_at": self.sim.runtime.now().isoformat(),
                        "job_timeout_seconds": request.timeout_seconds,
                    }
                )
            )
            raise ProcessCrash
        path = request.jobs_dir / request.name
        self.publish(job, path)
        return path

    def publish(self, job: Job, path: Path) -> None:
        self.publish_trial(job, path)
        self.publish_manifest(job, path)

    def publish_trial(self, job: Job, path: Path) -> None:
        self.write_evidence(
            job,
            path,
            "trial/result.json",
            {
                "id": job.trial_id,
                "task_name": "simulation-task",
                "trial_name": "trial",
                "verifier_result": {"rewards": {"reward": job.reward}},
            },
        )

    def publish_manifest(self, job: Job, path: Path) -> None:
        self.write_evidence(
            job,
            path,
            "result.json",
            {
                "id": job.job_id,
                "finished_at": self.sim.runtime.now().isoformat(),
                "n_total_trials": 1,
                "stats": {},
            },
        )

    def write_evidence(self, job: Job, path: Path, name: str, data: dict[str, object]) -> None:
        target = path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(data, sort_keys=True).encode()
        with target.open("xb") as handle:
            handle.write(payload)
        job.source = tuple(sorted((*job.source, (name, hashlib.sha256(payload).hexdigest()))))
        self.sim.note(published=job.name, source=job.source)

    def ingest(self, path: Path) -> None:
        job = self.jobs[path.name]
        result = load_job(path)
        row = (
            result.id,
            tuple((trial.id, trial.primary_reward) for trial in result.trials),
            tuple((file.relative_path, file.sha256) for file in result.files),
        )
        job.ingests += 1
        for trial in result.trials:
            value = (result.id, trial.primary_reward)
            job.replays_match &= self.trials.setdefault(trial.id, value) == value
        if job.mode == "partial" and job.ingests == 1:
            self.sim.note(ingest_crash_after_trial=job.trial_id)
            raise ProcessCrash
        prior = self.catalog.get(result.id)
        self.catalog[result.id] = row
        job.replays_match &= prior is None or prior == row
        self.sim.note(ingested=job.name, delivery=job.ingests, replay_matches=job.replays_match)
        if job.mode == "ingest-crash" and job.ingests == 1:
            raise ProcessCrash
        if job.mode == "partial" or job.ingests == 1:
            self.sim.runtime.event_fault = job.write_fault

    def check(self) -> dict[str, QueueState]:
        sim = self.sim
        states: dict[str, QueueState] = {}
        for state in QUEUE_STATES:
            for path, spec in self.queue.list_specs(state):
                spec_id = str(spec.spec_id)
                sim.require(spec_id not in states, "unique_spec_state")
                states[spec_id] = state
                sim.require(spec.name in self.jobs, "admitted_spec_name_retained")
                job = self.jobs[spec.name]
                sim.require(path.read_bytes() == job.approved_bytes, "approved_input_immutable")
        sim.require(
            states.keys() == {job.spec_id for job in self.jobs.values()}, "admitted_specs_retained"
        )
        sim.note(queue=states, catalog=sorted(self.catalog))
        self.check_events(states)
        sim.require(self.launches_fenced, "backend_launch_requires_lease")
        sim.require(
            self.catalog.keys() <= {job.job_id for job in self.jobs.values()},
            "no_foreign_catalog_rows",
        )
        sim.require(
            self.trials.keys() == {j.trial_id for j in self.jobs.values() if j.ingests},
            "no_missing_or_foreign_trial_rows",
        )
        for job in self.jobs.values():
            self.check_job(job, states[job.spec_id])
        return states

    def check_job(self, job: Job, state: QueueState) -> None:
        sim = self.sim
        sim.require(
            job.attempts <= (2 if job.mode == "retry" else 1), "no_duplicate_backend_launch"
        )
        row = self.catalog.get(job.job_id)
        if job.source:
            root = self.root / "runs" / job.name
            hashes = tuple(
                (file, hashlib.sha256((root / file).read_bytes()).hexdigest())
                for file, _ in job.source
            )
            sim.require(hashes == job.source, "published_source_immutable")
        if job.ingests:
            sim.require(job.replays_match, "duplicate_ingest_is_idempotent")
            sim.require(
                self.trials.get(job.trial_id) == (job.job_id, job.reward), "trial_matches_source"
            )
            if job.mode == "partial" and job.ingests == 1:
                sim.require(row is None and state == "running", "partial_ingest_not_committed")
            else:
                sim.require(
                    row == (job.job_id, ((job.trial_id, job.reward),), job.source),
                    "catalog_matches_source",
                )
        snapshot = (state, job.attempts, job.ingests)
        if job.spec_id in self.settled:
            sim.require(self.settled[job.spec_id] == snapshot, "terminal_state_immutable")
        if state in _TERMINAL:
            self.settled.setdefault(job.spec_id, snapshot)
            sim.require(state == job.terminal, "terminal_outcome_matches_backend")
            sim.require(state != "done" or row is not None, "completion_requires_catalog")

    def check_events(self, states: dict[str, QueueState]) -> None:
        sim = self.sim
        try:
            events = load_events(self.queue.events_path)
        except (OSError, ValueError):
            sim.require(False, "event_ledger_readable")
            raise
        previous = len(self.history)
        sim.require(events[:previous] == self.history, "committed_event_prefix_immutable")
        sim.require(len({event.event_id for event in events}) == len(events), "event_ids_unique")
        for event in events[previous:]:
            spec_id = event.spec_id
            state = self.ledger.get(spec_id)
            sim.require(state not in _TERMINAL, "terminal_has_no_successor_events")
            edge = (event.from_state, event.to_state)
            sim.require(
                event.event in _EDGES and edge == _EDGES[event.event], "event_transition_legal"
            )
            if event.event == "dispatch_retry_scheduled":
                sim.require(state == "running", "retry_has_active_dispatch")
            else:
                sim.require(state == event.from_state, "event_chain_ordered")
                assert event.to_state is not None
                self.ledger[spec_id] = event.to_state
            sim.note(event=event.model_dump(mode="json", exclude_none=True))
        sim.require(self.ledger == states, "event_ledger_matches_queue")
        self.history = events

    def race_lease(self, job: Job, request: RunRequest) -> None:
        sim = self.sim
        lease, owner = request.lease_path, request.lease_generation
        assert lease is not None and owner is not None
        successor = sim.runtime.new_generation()
        assert successor != owner
        job.successor = successor
        sim.runtime.seconds += int(DEFAULT_LEASE_STALE_SECONDS)
        for expired in (False, True):
            sim.runtime.seconds += int(expired)
            reconcile_first = bool(sim.rng.getrandbits(1))
            sim.note(time=sim.runtime.seconds, expired=expired, reconcile_first=reconcile_first)
            if reconcile_first:
                self.executor().reconcile_running()
            claim = self.queue.acquire_lease(lease, owner_pid=11, lease_generation=successor)
            sim.require(claim == (lease if expired else None), "takeover_only_after_expiry")
            if not reconcile_first:
                self.executor().reconcile_running()
            expected_owner = successor if expired else owner
            sim.require(
                self.queue.lease_generation(lease) == expected_owner, "lease_owner_after_race"
            )
            sim.require(
                self.check()[job.spec_id] == "running" and not job.ingests,
                "trial_without_manifest_not_settled",
            )

    def raw_events(self) -> bytes:
        return b"".join(path.read_bytes() for path in event_log_paths(self.queue.events_path))

    def deliver(self, ids: Sequence[str], expected_reason: str) -> None:
        executor = self.executor()
        dispatched = executor.tick(spec_ids=ids)
        self.sim.note(
            duplicate_dispatch=ids,
            time=self.sim.runtime.seconds,
            dispatched=dispatched,
            reason=executor.last_tick_reason,
        )
        self.sim.require(
            dispatched == 0 and executor.last_tick_reason == expected_reason,
            "duplicate_dispatch_fenced",
        )

    def crash_recovery(self) -> None:
        sim = self.sim
        rng = sim.rng
        job = Job(
            "recovery",
            "partial",
            str(UUID(int=rng.getrandbits(128))),
            str(UUID(int=rng.getrandbits(128))),
            rng.randrange(2),
            write_fault="torn",
        )
        self.submit(job)
        ids = [job.spec_id] * rng.randint(2, 4)
        sim.begin("duplicate-dispatch-and-expiry", deliveries=len(ids))
        with self.queue.tick_lock() as acquired:
            assert acquired
            self.deliver(ids, "executor_busy")
        prefix = self.raw_events()
        garbage = b'{"event_id":"' + bytes([rng.randrange(128, 256)])
        with self.queue.events_path.open("ab") as active:
            active.write(garbage)
        self.check()
        try:
            self.executor().tick(spec_ids=ids)
        except ProcessCrash:
            pass
        else:
            sim.require(False, "partial_dispatch_crashed")
        sim.require(self.check()[job.spec_id] == "running", "crashed_dispatch_retained")
        record = self.history[-1]
        sim.require(
            record.event == "dispatch_started"
            and record.spec_id == job.spec_id
            and self.raw_events()
            == prefix + (record.model_dump_json(exclude_none=True) + "\n").encode(),
            "corrupt_suffix_repaired_on_append",
        )
        assert job.successor is not None
        lease = self.queue.lease_path(job.spec_id)
        sim.require(self.queue.lease_generation(lease) == job.successor, "old_cleanup_fenced")
        sim.begin("late-tick-on-partial-output")
        self.advance(-int(DEFAULT_LEASE_STALE_SECONDS) - rng.randint(2, 8))
        for _ in range(len(ids)):
            self.deliver(ids, "running_specs_unresolved")
            sim.require(
                self.check()[job.spec_id] == "running" and job.ingests == 0,
                "duplicate_tick_preserves_partial_output",
            )
        sim.require(
            self.queue.release_lease(lease, lease_generation=job.successor),
            "successor_releases_own_lease",
        )
        self.publish_manifest(job, self.root / "runs" / job.name)
        self.recover_ingest(job, len(ids))
        sim.require(self.executor().tick(spec_ids=ids) == 0, "terminal_dispatch_is_noop")
        self.check()

    def recover_ingest(self, job: Job, duplicates: int) -> None:
        sim = self.sim
        sim.begin("redeliver-reconciliation", duplicates=duplicates)
        prefix = self.raw_events()
        fragment = b""
        for attempt in range(2 + duplicates):
            crashed = False
            try:
                self.executor().reconcile_running()
            except ProcessCrash:
                crashed = True
            sim.note(reconcile_attempt=attempt + 1, crashed=crashed, ingests=job.ingests)
            sim.require(crashed == (attempt < 2), "reconcile_crash_cut_reached")
            state = self.check()[job.spec_id]
            sim.require(state == ("running" if crashed else "done"), "reconcile_commit_boundary")
            raw = self.raw_events()
            if attempt == 0:
                sim.require(
                    raw == prefix and job.ingests == 1, "trial_checkpoint_before_job_commit"
                )
            elif attempt == 1:
                fragment = raw[len(prefix) :]
                sim.require(
                    raw.startswith(prefix) and bool(fragment) and not fragment.endswith(b"\n"),
                    "terminal_append_was_truncated",
                )
            else:
                terminal = self.history[-1]
                line = (terminal.model_dump_json(exclude_none=True) + "\n").encode()
                sim.require(
                    terminal.spec_id == job.spec_id
                    and terminal.event == "running_reconciled"
                    and line.startswith(fragment)
                    and len(fragment) < len(line)
                    and raw == prefix + line
                    and job.ingests == 2,
                    "terminal_intent_recovered_exactly_once",
                )
