from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from random import Random
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

from campaign import evidence, ledger
from campaign.plan import PlanError, load, parse
from campaign.runner import Runner, Step, expand_first_run
from campaign.sim_fixture import (
    ArmSpec,
    FakeJob,
    FakeTrial,
    LaneSpec,
    World,
    iso,
    plan_data,
    scenario,
    toml_text,
    usd,
)

if TYPE_CHECKING:
    from campaign.sim_base import Run

MUTATIONS = {
    "cap-omit-next-reserve": "cap-admission-exposure",
    "ignore-resultless-trials": "resultless-lane-respects-cap",
}
UNKNOWN_SEAT = 75_000


class AdmissionWorld(World):
    shape: str

    def _trials(self, pid: int, tasks: Path, attempts: int) -> list[FakeTrial]:
        costs = {"script": (), "overlap": (25_000,), "missing": (0, 0)}[self.shape]
        return [FakeTrial(f"task__{pid}-{attempt}", "task", "ok", 1.0 if attempt == 0 else 10.0, costs)
                for attempt in range(attempts)]

    def _finish(self, job: FakeJob, trial: FakeTrial, at: float) -> None:
        if self.shape == "overlap":
            super()._finish(job, trial, at)
        else:
            trial.end = at


class Admission:
    def __init__(self, run: Run, root: Path, shape: str, counts: tuple[int, ...], reserve: int, cap: int,
                 *, attempts: int = 1, prior: int = 0, reverse: bool = False, concurrency: int = 1,
                 total: int | None = None) -> None:
        lanes = tuple(LaneSpec(f"l{i}", concurrency, tuple(f"l{i}-arm{j}" for j in range(count)))
                      for i, count in enumerate(counts))
        arms = tuple(ArmSpec(name, lane.name, ("task",), attempts, reserve, False)
                     for lane in lanes for name in lane.arms)
        if reverse:
            lanes, arms = tuple(reversed(lanes)), tuple(reversed(arms))
        case = replace(scenario(run.seed), lanes=lanes, arms=arms,
                       total=concurrency * len(lanes) if total is None else total, cap_micro=cap,
                       unknown_seat_micro=UNKNOWN_SEAT, preexisting_micro=prior, floor_micro=0,
                       probe_mode="steady", balance_micro=100_000_000, probe_seconds=0, key_mode="", lock_hold=None,
                       spawn_fail_arm="", crash_rate=0, top_death_rate=0, cleanups=(1.0,), ignore_term_rate=0,
                       unstoppable_rate=0, hangs=(0,), ps_fail_rate=0, strays=False, churn=False, detector=False,
                       twin=False, foreign_lines="", ancestor_mentions=False)
        self.run = run
        self.events: list[dict[str, str]] = []
        self.world = AdmissionWorld(case, root, Random(run.seed))
        self.world.shape = shape
        self.world.spawn_hook = self._spawn
        self.data = plan_data(case, root)
        path = root / "plan.toml"
        path.parent.mkdir(parents=True)
        path.write_text(toml_text(self.data))
        self.plan = load(path)
        for arm in self.plan.arms:
            arm.tasks.mkdir(parents=True)
            (arm.tasks / "task.toml").write_text('name = "task"\n')
        other = root / "other"
        other.mkdir()
        if prior:
            _json(other / "prior__1" / "result.json", {"trial_name": "prior__1", "agent_result": {"cost_usd": usd(prior)}})

    def runner(self, index: int) -> Runner:
        owner = 2000 + index
        self.world.live_owners.add(owner)
        runner = Runner(self.plan, self.world, owner, self.events.append, [self.plan.lanes[index]], expand_first_run)
        runner.open()
        return runner

    def _exposure(self) -> tuple[int, int, int]:
        own = ledger.state(self.plan.ledger, self.plan.id)
        charged = self.world.truth.charged_micro
        held, overlap = 0, 0
        for name, arm in own.items():
            if arm.open:
                reserve = round(arm.reserved_usd * 1_000_000)
                assert arm.reserves == 1
                held += reserve
                overlap += min(reserve, self.world.truth.charged_by_arm[self.plan.output_root / name])
        return charged, held, overlap

    def _spawn(self, argv: list[str], owner: int) -> None:
        charged, held, overlap = self._exposure()
        self.run.check(charged + held - overlap <= self.world.case.cap_micro, "cap-admission-exposure", argv[3])
        lock = self.plan.ledger.with_name(self.plan.ledger.name + ".lock")
        self.run.check(self.world.locks.get(lock) == owner, "cap-admission-holds-lock", argv[3])

    def observe(self) -> None:
        charged, held, overlap = self._exposure()
        scan = evidence.scan_cost([root for root in self.plan.cap_roots if root.is_dir()])
        actual = round(scan.charged(self.plan.unknown_seat_usd) * 1_000_000)
        self.run.check(actual == charged, "cap-scan-matches-trial-evidence", f"{actual} != {charged}")
        self.run.check(actual + held <= self.world.case.cap_micro + overlap, "cap-exposure-overlap-bound",
                       f"{actual} + {held}; cap {self.world.case.cap_micro}; overlap {overlap}")

    def tick(self, runner: Runner) -> bool:
        active = runner.tick()
        self.observe()
        return active

    def advance(self, seconds: float) -> None:
        self.world.advance(seconds)
        self.observe()


def _json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


def _equality(run: Run, root: Path, reserve: int, prior: int = 0) -> None:
    run.step = "admission/reserve-equality"
    sim = Admission(run, root, "script", (1, 1, 1), reserve, prior + 2 * reserve, prior=prior)
    plan = sim.plan
    ledger.append(plan.ledger, {"experiment": "other", "event": "reserve", "arm": "foreign-arm",
                                "reserved_usd": usd(reserve), "ts_utc": iso(0)})
    a, b, c = (sim.runner(i) for i in range(3))
    sim.tick(a)

    def overlap(owner: int) -> None:
        if owner == b.owner:
            sim.tick(c)

    sim.world.probe_hook = overlap
    sim.tick(b)
    sim.world.probe_hook = None
    run.check(sim._exposure() == (prior, 2 * reserve, 0) and len(sim.world.jobs) == 2,
              "cap-reserve-only-equality-admits", "2 starts reach the cap; foreign reserve applies to balance only")
    run.check(any(event["reason"] == "money-lock" for event in sim.events), "cap-lanes-contend-for-lock", "third lane")
    _refusal(run, sim, c)
    sim.advance(2)
    run.check(not sim.tick(a) and not sim.tick(b) and a.exit_code() == b.exit_code() == 0,
              "cap-equality-completes", "both admitted scripted arms complete")
    scan = evidence.scan_cost([plan.output_root])
    run.check(scan.trials == 2 and scan.seats_without_cost == 0 and len(scan.problems) == 2,
              "resultless-scripted-free", "2 scripted trial configs without results")


def _refusal(run: Run, sim: Admission, runner: Runner) -> None:
    before_ledger = sim.plan.ledger.read_bytes() if sim.plan.ledger.exists() else b""
    before_jobs = len(sim.world.jobs)
    active = sim.tick(runner)
    stop = sim.events[-1]
    amounts = ("recorded charged cost $", "own open reserves $", "next reserve $")
    run.check(not active and runner.exit_code() == 1 and stop["reason"] == "cap"
              and all(amount in stop["text"] for amount in amounts), "cap-refusal-reports-amounts", stop["text"])
    after_ledger = sim.plan.ledger.read_bytes() if sim.plan.ledger.exists() else b""
    run.check(len(sim.world.jobs) == before_jobs and before_ledger == after_ledger,
              "cap-refusal-has-no-side-effects", stop["before"])


def _overlap(run: Run, root: Path, reserve: int) -> None:
    run.step = "admission/open-arm-with-evidence"
    sim = Admission(run, root, "overlap", (1, 1), reserve, 2 * reserve, attempts=2)
    a, b = (sim.runner(i) for i in range(2))
    sim.tick(a)
    sim.advance(2)
    sim.tick(b)
    charged, held, overlap = sim._exposure()
    run.check(charged > 0 and charged + held > 2 * reserve and charged + held - overlap == 2 * reserve,
              "cap-credits-cost-of-open-arm", f"charged {charged}; open {held}; overlap {overlap}")
    sim.advance(12)
    run.check(not sim.tick(a) and not sim.tick(b) and a.exit_code() == b.exit_code() == 0,
              "cap-fitting-plan-completes", "both arms finish, including the arm admitted during partial results")


def _missing(run: Run, root: Path) -> None:
    run.step = "admission/resultless-lane"
    reserve = 2 * UNKNOWN_SEAT
    sim = Admission(run, root, "missing", (4,), reserve, 2 * reserve + UNKNOWN_SEAT)
    plan = sim.plan
    folder = plan.output_root / "job__not-a-trial"
    _json(folder / "config.json", {"job_name": folder.name, "tasks": [],
                                    "participants": [{"model_name": "sim/model"}]})
    runner = sim.runner(0)
    for _ in range(5):
        if not sim.tick(runner):
            break
        sim.advance(2)
    scan = evidence.scan_cost([plan.output_root])
    started = len(sim.world.jobs)
    run.check(started == 2 and runner.exit_code() == 1 and sim.events[-1]["reason"] == "cap",
              "resultless-lane-respects-cap", f"{started} arms started; cap admits 2")
    run.check(scan.trials == 2 and scan.unknown_trials == 2 and scan.seats_without_cost == 4
              and len(scan.problems) == 2 and all(p.endswith(": no result file") for p in scan.problems),
              "resultless-config-counts-models-not-jobs", repr(scan))


def _largest_reserve(run: Run, sim: Admission, reserve: int) -> None:
    run.step = "admission/plan-cap"
    for field in ("reserve_usd", "rerun_reserve_usd"):
        arm = sim.data["arms"][0]
        sim.data["arms"][0] = arm | {field: usd(reserve + 1)}
        try:
            parse(toml_text(sim.data).encode(), sim.plan.path)
        except PlanError as error:
            run.check("exceeds money.cap_usd" in str(error), "plan-refuses-oversized-reserve", str(error))
        else:
            run.check(False, "plan-refuses-oversized-reserve", field)
        sim.data["arms"][0] = arm


def _near_cap(run: Run, root: Path, reserve: int) -> None:
    run.step = "admission/near-cap"
    sim = Admission(run, root, "script", (1,), reserve, reserve, prior=reserve - 10_000)
    _refusal(run, sim, sim.runner(0))
    _largest_reserve(run, sim, reserve)


def _config_shapes(run: Run, root: Path) -> None:
    run.step = "admission/resultless-config-shapes"
    scripts = [{"name": "oracle"}, {"name": "nop"}, {"name": "script"}, {"import_path": "agents:ScriptAgent"}]
    modeled = {"name": "terminus-2", "model_name": "sim/model"}
    shapes = (
        ("scripted", {"participants": scripts}, 0, False),
        ("mapped", {"participants": {"a": modeled, "b": modeled, "c": scripts[0]}}, 2, False),
        ("solo", {"agent": modeled}, 1, False),
        ("no-agent-info", {}, 3, False),
        ("invalid-result", {"participants": [modeled]}, 3, True),
    )
    for label, config, seats, unreadable in shapes:
        folder = root / f"trial__{label}"
        _json(folder / "config.json", {"trial_name": folder.name, "task": {"path": "task"}, **config})
        result = folder / "result.json"
        if unreadable:
            result.write_text("{")
        cost = evidence.scan_cost([folder], expected_seats=3)
        run.check(cost.seats_without_cost == seats and cost.unreadable_results == int(unreadable)
                  and len(cost.problems) == int(not unreadable), "resultless-config-shape", f"{label}: {cost}")


def _cap_boundaries(run: Run, root: Path, reserve: int) -> None:
    run.step = "admission/exact-cap-boundaries"
    prior = 123_457
    admitted = Admission(run, root / "admit", "script", (1,), reserve, prior + reserve, prior=prior)
    runner = admitted.runner(0)
    run.check(admitted.tick(runner) and len(admitted.world.jobs) == 1
              and admitted.events[-1]["kind"] == "START", "cap-exact-equality-admits", "charged + reserve == cap")
    refused = Admission(run, root / "refuse", "script", (1,), reserve, prior + reserve - 1, prior=prior)
    _refusal(run, refused, refused.runner(0))


def _concurrent_missing(run: Run, root: Path) -> None:
    run.step = "admission/concurrent-resultless-lanes"
    reserve = 2 * UNKNOWN_SEAT
    sim = Admission(run, root, "missing", (1, 1, 1), reserve, 2 * reserve)
    runners = [sim.runner(i) for i in range(3)]
    sim.tick(runners[0])
    sim.tick(runners[1])
    trials = [trial for job in sim.world.jobs.values() for trial in job.trials]
    run.check(len(sim.world.jobs) == 2 and sim.world.t == 0 and len(trials) == 2
              and all(trial.end is None for trial in trials), "concurrent-resultless-active", "2 starts before time")
    _refusal(run, sim, runners[2])
    scan = evidence.scan_cost([sim.plan.output_root])
    run.check(scan.trials == 2 and scan.unknown_trials == 2 and scan.seats_without_cost == 4
              and len(scan.problems) == 2 and all(p.endswith(": no result file") for p in scan.problems),
              "concurrent-resultless-config-counts-models", repr(scan))


def _slot_missing(run: Run, root: Path) -> None:
    run.step = "admission/concurrent-resultless-slots"
    reserve = 2 * UNKNOWN_SEAT
    sim = Admission(run, root, "missing", (1, 1), reserve, 5 * UNKNOWN_SEAT,
                    attempts=2, concurrency=2, total=4)
    first, second = (sim.runner(i) for i in range(2))
    sim.tick(first)
    _refusal(run, sim, second)
    scan = evidence.scan_cost([sim.plan.output_root])
    run.check(len(sim.world.jobs) == 1 and second.exit_code() == 1 and sim.events[-1]["reason"] == "cap",
              "resultless-lane-respects-cap", "4 missing seats + next 2-seat reserve exceed 5 seats")
    run.check(scan.trials == 2 and scan.seats_without_cost == 4 and scan.unknown_trials == 2,
              "concurrent-slot-missing-costs", repr(scan))


def _overbooked_spawn(run: Run, root: Path) -> None:
    run.step = "admission/resultless-spawn-overbooks-cap"
    reserve = 2 * UNKNOWN_SEAT
    sim = Admission(run, root, "missing", (2,), reserve, 3 * UNKNOWN_SEAT, attempts=2, concurrency=2)
    runner = sim.runner(0)
    active = runner.tick()
    charged, held, overlap = sim._exposure()
    run.check(active and len(sim.world.jobs) == 1, "resultless-spawn-started", "one 2-trial arm")
    run.check(charged == 4 * UNKNOWN_SEAT and charged + held - overlap == 4 * UNKNOWN_SEAT,
              "resultless-spawn-exposure-counted", f"charged={charged}, held={held}, overlap={overlap}")
    active = runner.tick()
    stopping = [event for event in sim.events if event["kind"] == "STOPPING"]
    run.check(active and len(stopping) == 1 and stopping[0]["reason"] == "cap",
              "resultless-spawn-triggers-cap-stop", repr(sim.events))
    for _ in range(runner.max_ticks()):
        if not active:
            break
        sim.world.advance(sim.plan.poll_seconds)
        active = runner.tick()
    open_after = any(arm.open for arm in ledger.state(sim.plan.ledger, sim.plan.id).values())
    run.check(not active and runner.exit_code() == 1 and len(sim.world.jobs) == 1
              and sim.events[-1]["kind"] == "STOP" and sim.events[-1]["reason"] == "cap"
              and not open_after, "cap-admission-exposure",
              f"jobs={len(sim.world.jobs)}, open={open_after}, events={sim.events[-2:]}")


def _plan_refusal(run: Run, label: str, raw: bytes, path: Path) -> None:
    try:
        parse(raw, path)
    except PlanError as error:
        run.check(True, "hostile-plan-rejected", f"{label}: {error}")
    except Exception as error:
        run.check(False, "hostile-plan-rejected", f"{label}: {type(error).__name__}: {error}")
    else:
        run.check(False, "hostile-plan-rejected", f"{label}: silently accepted")


def _hostile_plans(run: Run, root: Path) -> None:
    run.step = "admission/hostile-plan-values"
    cases = (
        ("money-cap-bool", "money", "cap_usd", True),
        ("money-cap-zero", "money", "cap_usd", 0),
        ("money-cap-nan", "money", "cap_usd", float("nan")),
        ("money-cap-infinity", "money", "cap_usd", float("inf")),
        ("money-cap-negative", "money", "cap_usd", -0.01),
        ("money-seat-corrupt", "money", "unknown_seat_usd", "corrupt"),
        ("watch-poll-bool", "watch", "poll_seconds", True),
        ("watch-poll-nan", "watch", "poll_seconds", float("nan")),
        ("watch-limit-negative", "watch", "max_arm_minutes", -1),
        ("watch-grace-infinity", "watch", "stop_grace_seconds", float("inf")),
        ("top-total-bool", "", "max_trials_at_once", True),
        ("top-total-negative", "", "max_trials_at_once", -1),
        ("top-total-float", "", "max_trials_at_once", 1.5),
        ("arm-attempts-bool", "arms", "attempts", True),
        ("arm-attempts-negative", "arms", "attempts", -1),
        ("arm-reserve-nan", "arms", "reserve_usd", float("nan")),
        ("arm-reserve-infinity", "arms", "reserve_usd", float("inf")),
        ("arm-expected-negative", "arms", "expected_usd", -1),
        ("arm-expected-corrupt", "arms", "expected_usd", "corrupt"),
    )
    for label, section, key, value in cases:
        data = plan_data(scenario(run.seed), root)
        target = data["arms"][0] if section == "arms" else data[section] if section else data
        target[key] = value
        _plan_refusal(run, label, toml_text(data).encode(), root / f"{label}.toml")
    for label, raw in (("invalid-utf8", b"\xff"), ("malformed-toml", b"[money\n")):
        _plan_refusal(run, label, raw, root / f"{label}.toml")


def _hostile_own_ledger(run: Run, root: Path) -> None:
    run.step = "admission/hostile-own-ledger"
    cases = (("bool", True), ("string", "1"), ("negative", -1.0), ("zero", 0.0),
             ("nan", float("nan")), ("infinity", float("inf")))
    for label, value in cases:
        sim = Admission(run, root / label, "script", (1, 1), 1_000_000, 2_000_000)
        record = {"ts_utc": iso(0), "event": "reserve", "campaign": sim.plan.id, "experiment": sim.plan.id,
                  "arm": "rogue-own", "reserved_usd": value}
        if label in ("nan", "infinity"):
            sim.plan.ledger.parent.mkdir(parents=True)
            sim.plan.ledger.write_text(json.dumps(record) + "\n")
        else:
            ledger.append(sim.plan.ledger, record)
        before = sim.plan.ledger.read_bytes()
        runner = sim.runner(0)
        active = sim.tick(runner)
        stop = sim.events[-1]
        run.check(not active and runner.exit_code() == 1 and stop["reason"] == "ledger"
                  and not sim.world.jobs and sim.plan.ledger.read_bytes() == before,
                  "hostile-own-reserve-ledger-stop", f"{label}: {stop['text']}")


def _damaged_ledgers(run: Run, root: Path) -> None:
    run.step = "admission/damaged-ledger"
    for label, raw in (("json", b"{\n"), ("utf8", b"\xff\n"), ("event", None)):
        sim = Admission(run, root / label, "script", (1,), 1_000_000, 1_000_000)
        if raw is None:
            record = {"campaign": sim.plan.id, "event": "bogus", "arm": "rogue-own"}
            raw = (json.dumps(record) + "\n").encode()
        sim.plan.ledger.parent.mkdir(parents=True)
        sim.plan.ledger.write_bytes(raw)
        before = sim.plan.ledger.read_bytes()
        runner = sim.runner(0)
        stop = sim.events[-1]
        run.check(runner.exit_code() == 1 and stop["reason"] == "ledger" and not sim.world.jobs
                  and sim.plan.ledger.read_bytes() == before, "damaged-ledger-clean-stop", f"{label}: {stop['text']}")


def _foreign_guesses(run: Run, root: Path) -> None:
    run.step = "admission/foreign-invalid-reserves"
    values = (True, "1", -1.0, float("nan"), float("inf"), None)
    root.mkdir(parents=True)
    path = root / "foreign.jsonl"
    records = ({"experiment": "other", "event": "reserve", "arm": f"a{i}", "provider": "sim",
                "reserved_usd": value, "ts_utc": iso(0)} for i, value in enumerate(values))
    path.write_text("".join(json.dumps(record) + "\n" for record in records))
    now = evidence.parse_utc(iso(0))
    assert now is not None
    found = ledger.foreign_open(path, "own", "sim", now, 6, 2.5)
    run.check(len(found) == len(values) and all(item.guessed and item.reserved_usd == 2.5 for item in found),
              "foreign-invalid-reserve-uses-largest", repr(found))


def _hostile_paths(run: Run, root: Path) -> None:
    run.step = "admission/hostile-real-paths"
    inside = root / "out" / "ledger"
    inside.mkdir(parents=True)
    alias = root / "ledger-alias"
    alias.symlink_to(inside, target_is_directory=True)
    data = plan_data(scenario(run.seed), root)
    data["money"]["ledger"] = str(alias / "spend.jsonl")
    _plan_refusal(run, "ledger-symlink-parent-inside-output", toml_text(data).encode(), root / "ledger.toml")
    other = root / "other"
    other.mkdir()
    cap_alias = root / "cap-alias"
    cap_alias.symlink_to(other, target_is_directory=True)
    data = plan_data(scenario(run.seed), root)
    data["money"]["cap_roots"] = [str(cap_alias)]
    _plan_refusal(run, "real-cap-roots-miss-output", toml_text(data).encode(), root / "roots.toml")


def _symlink_ledgers(run: Run, root: Path) -> None:
    run.step = "admission/symlink-ledgers"
    root.mkdir(parents=True)
    target = root / "append-target.jsonl"
    target.write_bytes(b"")
    link = root / "append.jsonl"
    link.symlink_to(target)
    before = target.read_bytes()
    refused, detail = False, "append succeeded"
    try:
        ledger.append(link, {"event": "reserve", "arm": "valid", "reserved_usd": 1.0})
    except ledger.LedgerError as error:
        refused, detail = True, str(error)
    except Exception as error:
        detail = f"{type(error).__name__}: {error}"
    run.check(refused and target.read_bytes() == before, "ledger-append-rejects-symlink", detail)
    sim = Admission(run, root / "runner", "script", (1,), 1_000_000, 1_000_000)
    external = root / "runner-target.jsonl"
    external.write_bytes(b"")
    sim.plan.ledger.parent.mkdir(parents=True)
    sim.plan.ledger.symlink_to(external)
    runner = sim.runner(0)
    stop = sim.events[-1]
    run.check(runner.exit_code() == 1 and stop["reason"] == "ledger" and not sim.world.jobs
              and external.read_bytes() == b"", "runner-symlink-ledger-clean-stop", stop["text"])


def _evidence_symlinks(run: Run, root: Path) -> None:
    run.step = "admission/symlink-evidence"
    for micro in (0, 250_000):
        folder = root / f"result-{micro}" / "task__0001"
        folder.mkdir(parents=True)
        config = {"trial_name": folder.name, "task": {"path": "task"},
                  "participants": [{"model_name": "sim/model"}, {"model_name": "sim/model"}]}
        _json(folder / "config.json", config)
        external = root / f"result-{micro}.json"
        _json(external, {"trial_name": folder.name, "agent_result": {"cost_usd": usd(micro)}})
        (folder / "result.json").symlink_to(external)
        cost = evidence.scan_cost([folder.parent], expected_seats=3)
        run.check(cost.recorded_usd == 0 and cost.seats_without_cost == 3 and cost.unreadable_results == 1
                  and cost.unknown_trials == 1, "evidence-symlink-result-fails-closed", f"{micro}: {cost}")
    folder = root / "config" / "task__0001"
    folder.mkdir(parents=True)
    external = root / "config.json"
    _json(external, {"trial_name": folder.name, "task": {"path": "task"},
                     "participants": [{"model_name": "sim/model"}]})
    (folder / "config.json").symlink_to(external)
    cost = evidence.scan_cost([folder.parent], expected_seats=3)
    run.check(cost.recorded_usd == 0 and cost.trials == 1 and cost.unknown_trials == 1
              and cost.seats_without_cost == 3, "evidence-symlink-config-fails-closed", repr(cost))
    external_dir = root / "external-dir"
    _json(external_dir / "task__0001" / "result.json",
          {"trial_name": "task__0001", "agent_result": {"cost_usd": usd(250_000)}})
    cap = root / "cap"
    cap.mkdir()
    (cap / "linked").symlink_to(external_dir, target_is_directory=True)
    cost = evidence.scan_cost([cap], expected_seats=3)
    run.check(cost.recorded_usd == 0 and cost.trials == 0 and cost.seats_without_cost == 0,
              "evidence-symlink-directory-not-traversed", repr(cost))


def _order_case(run: Run, root: Path, reserve: int, reverse: bool) -> str:
    sim = Admission(run, root, "script", (1, 1, 1), reserve, 3 * reserve, reverse=reverse)
    runners = {sim.plan.lanes[i].name: sim.runner(i) for i in range(3)}
    for name in sorted(runners):
        run.check(sim.tick(runners[name]), "order-independent-lane-start", name)
    sim.advance(2)
    for name in sorted(runners):
        run.check(not sim.tick(runners[name]) and runners[name].exit_code() == 0,
                  "order-independent-lane-done", name)
    fields = ("kind", "lane", "reason", "text")
    events = [{key: event[key] for key in fields} for event in sim.events]
    events.sort(key=lambda event: tuple(event[key] for key in fields))
    coverage = {(event["lane"], event["kind"]) for event in sim.events}
    run.check(all((lane, kind) in coverage for lane in runners for kind in ("START", "DONE")),
              "order-independent-start-done-coverage", repr(sorted(coverage)))
    verdict = {name: runner.exit_code() for name, runner in runners.items()}
    return json.dumps({"events": events, "verdict": verdict}, sort_keys=True, separators=(",", ":"))


def _order_determinism(run: Run, root: Path, reserve: int) -> None:
    run.step = "admission/independent-lane-order"
    normal = _order_case(run, root / "normal", reserve, False)
    reversed_order = _order_case(run, root / "reversed", reserve, True)
    run.check(normal == reversed_order, "order-independent-canonical-verdict-schedules", "semantic JSON differs")


def replay(run: Run, seed: int, root: Path, mutation: str | None = None) -> None:
    reserve = Random(seed).randint(1, 3) * 1_000_000
    if mutation == "cap-omit-next-reserve":
        original = Runner._gate_commitment

        def drop(runner: Runner, step: Step) -> None:
            original(runner, replace(step, reserve_usd=0))

        with patch.object(Runner, "_gate_commitment", drop):
            _equality(run, root / "equal", reserve)
        return
    if mutation == "ignore-resultless-trials":
        with patch.object(evidence, "_missing_result", return_value=False):
            _missing(run, root / "missing")
            _slot_missing(run, root / "missing-slots")
        return
    assert mutation is None
    _equality(run, root / "equal", reserve)
    _equality(run, root / "equal-prior", reserve, 137_911)
    _cap_boundaries(run, root / "boundaries", reserve)
    _near_cap(run, root / "near", reserve)
    _overlap(run, root / "overlap", reserve)
    _missing(run, root / "missing")
    _concurrent_missing(run, root / "concurrent-missing")
    _slot_missing(run, root / "missing-slots")
    _overbooked_spawn(run, root / "overbooked")
    _hostile_plans(run, root / "hostile-plans")
    _hostile_own_ledger(run, root / "own-ledger")
    _damaged_ledgers(run, root / "damaged-ledger")
    _foreign_guesses(run, root / "foreign")
    _hostile_paths(run, root / "paths")
    _symlink_ledgers(run, root / "symlink-ledger")
    _evidence_symlinks(run, root / "symlink-evidence")
    _order_determinism(run, root / "order", reserve)
    _config_shapes(run, root / "shapes")
