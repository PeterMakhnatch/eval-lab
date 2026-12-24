import contextlib
import io
import json
import sys
import time
import traceback
from collections import Counter
from datetime import datetime, timedelta
from typing import Any, cast

from midgame import screen
from midgame._sim_fakes import Result
from midgame._sim_screen_world import JOB_FAULTS, START, World, recount
from midgame.screen_server import Server, ServerError

CALLS_MAX = 60000


RESTARTS_MAX = 120


CALM_AFTER = 40
ROUNDS = 10
SEED_STEP = 100_000
SCREEN_FAULTS = tuple(f"screen {name}" for name in sorted(set(JOB_FAULTS)))
SEEDS = (*range(1, 21), 20261223, 20261224, 20261225)


class Killed(BaseException):
    pass


class FakeServer:
    def __init__(self, world: World):
        self.world = world
        self.output: list[str] = []
        self.late_looks = 0
        self.disk_alarm = False
        self.write_failed = False
        self.calls = 0

    def step(self, name: str, effect: Any = None) -> Any:
        world = self.world
        self.calls += 1
        assert self.calls < CALLS_MAX, "a loop does not end"
        world.truth.counts[name] += 1
        rate = (
            0.0
            if world.calm
            else world.kill_rate * (0.1 if name in ("alive", "read", "sleep", "now", "disk") else 1)
        )
        dies = world.rng.random() < rate
        if dies and world.rng.random() < 0.5:
            raise Killed(name)
        answer = effect() if effect else None
        if dies:
            raise Killed(name)
        return answer

    def flaky(self, name: str, rate: float = 0.02) -> None:
        if not self.world.calm and self.world.rng.random() < rate * self.world.fault_rate:
            self.write_failed = name == "write"
            raise ServerError(f"{name} failed in the simulation")

    def now(self) -> datetime:
        return self.step("now", lambda: self.world.clock)

    def sleep(self, seconds: float) -> None:
        stopped = self.world.stop_text() is not None
        self.world.sure(
            stopped or self.write_failed or (not self.disk_alarm),
            "the disk watch fired and made no stop file",
        )
        self.write_failed = False
        self.step("sleep", lambda: self.world.advance(seconds))

    def say(self, text: str) -> None:
        self.output.append(text)

    def lock(self) -> bool:
        return self.step(
            "lock",
            lambda: self.world.calm or self.world.rng.random() > 0.05 * self.world.fault_rate,
        )

    def is_low(self, what: str) -> bool:
        begin, end = self.world.low.get(what, (START, START))
        return begin <= self.world.clock < end

    def disk_mb(self) -> int:
        free = self.step("disk", self.world.free_disk)
        running = [process.job for process in self.world.processes.values() if process.alive]
        for job in running:
            self.world.lowest[job] = min(free, self.world.lowest.get(job, free))
        if free < 5120 and running:
            self.disk_alarm = True
            self.world.truth.counts["disk watch fired"] += 1
        return free

    def memory_mb(self) -> int:
        return self.step("memory", lambda: 1999 if self.is_low("memory") else 2000)

    def exists(self, path: str) -> bool:
        world = self.world
        parent, _, name = path.rpartition("/")
        return self.step("exists", lambda: path in world.files or name in world.dirs[parent])

    def read(self, path: str) -> str | None:
        if path == self.world.places.stop:
            return self.step("read", self.world.stop_text)
        return self.step("read", lambda: self.world.files.get(path))

    def folders(self, path: str) -> list[str]:
        return self.step("folders", lambda: sorted(self.world.dirs[path]))

    def write(self, path: str, text: str) -> None:
        if path == self.world.places.ledger:
            check_ledger(self.world, self.world.files.get(path, ""), text)
        if path == self.world.places.stop:
            self.world.sure(
                self.world.stop_text() is None and text.startswith("disk watch"),
                "a stop file of the operator is lost",
            )
        self.flaky("write", 0.01)
        self.step("write", lambda: self.world.files.__setitem__(path, text))

    def launch(self, job: str) -> None:
        self.step("launch", lambda: self.do_launch(job))

    def do_launch(self, job: str) -> None:
        world = self.world
        config = json.loads(world.files[world.places.config(job)])
        check_launch(world, job, config, self)
        fault = ""
        if not world.calm and world.rng.random() < world.fault_rate:
            fault = world.rng.choice(JOB_FAULTS)
        if not world.calm and world.clock < world.broken_until:
            fault = "empty"
        world.truth.counts[f"fault {fault or 'none'}"] += 1
        if fault == "raise":
            raise ServerError("cannot start in the simulation")
        world.truth.launches.append(config)
        world.start_process(config, fault)
        world.advance(0)
        disturb(world)

    def alive(self, job: str) -> bool:
        process = self.world.processes.get(job)
        known = self.world.places.pid(job) in self.world.files
        if (
            process
            and process.alive
            and (self.world.clock - process.begin > timedelta(hours=self.world.hours, minutes=2))
        ):
            self.late_looks += 1
            self.world.sure(self.late_looks <= 4, f"{job} lives longer than its limit")
        return self.step("alive", lambda: bool(process and process.alive and known))

    def harbor_runs(self) -> list[str]:
        own = [process.job for process in self.world.processes.values() if process.alive]
        return [*own, *self.world.other_runs()]

    def stop(self, job: str) -> bool:
        return self.step("stop", lambda: self.do_stop(job))

    def do_stop(self, job: str) -> bool:
        process = self.world.processes[job]
        self.world.sure(
            self.world.clock - process.begin >= timedelta(hours=self.world.hours),
            "the child was stopped before its limit",
        )
        process.end = self.world.clock + timedelta(seconds=20)
        for trial in process.trials:
            if trial.began and (not trial.ended):
                trial.fault, trial.end = ("exception", self.world.clock)
        self.world.advance(30)
        return not process.alive

    def images(self) -> list[str]:
        self.flaky("images", 0.1)
        return self.step("images", lambda: sorted(self.world.images))

    def image_ids(self) -> dict[str, str]:
        self.world.sure(self.world.named is not None, "a list without a map reads image IDs")
        self.flaky("images", 0.1)
        return self.step("images", self.world.image_ids)

    def remove_image(self, name: str) -> bool:
        self.world.sure(self.world.named is None, "a mapped image is removed without its check")
        return self.step("remove", lambda: self.do_remove(name))

    def remove_base_image(self, name: str, owned: frozenset[str]) -> bool:
        self.world.sure(self.world.named is not None, "a list without a map has another removal")
        self.world.sure(
            owned == {self.world.image_of(task) for task in self.world.tasks},
            "the images that may go are not the base images of the list",
        )
        return self.step("remove", lambda: self.do_remove(name))

    def do_remove(self, name: str) -> bool:
        world = self.world
        check_remove(world, name)
        if not world.calm and world.rng.random() < 0.05 * world.fault_rate:
            return False
        world.images.discard(name)
        world.truth.removed.add(name)
        return True


def expected_config(
    job: str, tasks: list[str], runs: int, options: dict[str, bool] | None = None
) -> str:
    config = {
        "schema_version": 2,
        "job_name": job,
        "jobs_dir": "/root/midgame/jobs",
        "n_samples": runs,
        "n_concurrent_trials": 3,
        "environment": {"type": "docker", "extra_docker_compose": ["/root/midgame/bridge.yaml"]},
        "agents": [
            {
                "import_path": "midgame.harbor_agent:MidgameAgent",
                "model_name": "claude-haiku-5-5",
                "kwargs": {"steps_max": 24, **(options or {})},
            }
        ],
        "tasks": [{"path": f"/root/midgame/tasks/{task}"} for task in tasks],
    }
    return json.dumps(config, indent=1)


def check_config(world: World, job: str, config: dict) -> None:
    tasks = [item["path"].rsplit("/", 1)[1] for item in config["tasks"]]
    world.sure(
        world.files[world.places.config(job)]
        == expected_config(job, tasks, config["n_samples"], world.agent),
        "the job config has other bytes",
    )
    for task in tasks:
        world.sure(
            world.image_in_config(task) == world.image_of(task),
            f"{task} starts with an image that is not its base image",
        )


def check_launch(world: World, job: str, config: dict, server: FakeServer) -> None:
    check_config(world, job, config)
    world.sure(
        config["job_name"] == job and config["n_concurrent_trials"] == 3,
        "config['job_name'] == job and config['n_concurrent_trials'] == 3",
    )
    world.sure(
        config["agents"][0]["kwargs"] == {"steps_max": 24, **world.agent},
        "config['agents'][0]['kwargs'] == {'steps_max': 24}",
    )
    old = world.processes.get(job)
    traced = old and (
        world.places.pid(job) in world.files or any(trial.began for trial in old.trials)
    )
    world.sure(not traced, f"{job} runs a second time")
    world.sure(
        not any(process.alive for process in world.processes.values()), "2 harbor runs are alive"
    )
    world.sure(not world.other_runs(), "a job starts beside another harbor run of the home")
    world.sure(
        world.free_disk() >= 20480 and (not server.is_low("memory")), "a job starts without room"
    )
    world.sure(world.stop_text() is None, "a job starts after the stop file")
    world.sure(not server.disk_alarm, "a job starts after the disk watch fired")
    done = [
        trial
        for trial in world.trials()
        if trial.ended
        and trial.quota
        and (trial.fault not in ("missing", "half", "no_login", "exception"))
    ]
    done = [
        trial for trial in done if world.quota_since is None or trial.begin >= world.quota_since
    ]
    if done:
        last = max(done, key=lambda trial: trial.begin).job
        world.sure(
            max(trial.quota for trial in done if trial.job == last) < 0.78,
            "a job starts above the quota limit",
        )
    tasks = [item["path"].rsplit("/", 1)[1] for item in config["tasks"]]
    ledger = world.files.get(world.places.ledger, "")
    truth = recount(world, ledger)
    graded = Counter(row["task"] for row in map(json.loads, ledger.splitlines()) if row["graded"])
    for task in tasks:
        before = {trial.job for trial in world.trials() if trial.task == task}
        world.sure(len(before) < 2, f"{task} gets a third attempt")
        world.sure(truth[task][0] in ("not run", "retry"), f"{task} is decided but runs again")
        world.sure(config["n_samples"] == 8 - graded[task], "wrong number of runs")
    if job.split("-")[2] == "a1":
        in_band = sum((label == "in band" for label, _ in truth.values()))
        world.sure(in_band < world.enough, "the screen goes on after 8 tasks in band")


def check_remove(world: World, name: str) -> None:
    owners = [task for task, made in world.truth.made.items() if name in made]
    world.sure(
        name not in world.strangers and len(owners) == 1,
        f"removed an image of another owner: {name}",
    )
    world.sure(
        name == world.image_of(owners[0]), f"removed another name than the base image {name}"
    )
    world.sure(name not in world.moved, f"removed an image that changed since the start: {name}")
    label = recount(world, world.files[world.places.ledger])[owners[0]][0]
    world.sure(label in ("out", "unmeasured"), f"removed an image of {owners[0]}, which is {label}")


def check_ledger(world: World, before: str, after: str) -> None:
    world.sure(after.startswith(before), "the ledger lost lines")
    trials = {(trial.job, trial.name): trial for trial in world.trials()}
    sizes: Counter = Counter()
    seen = set()
    for line in after.splitlines():
        row = json.loads(line)
        sizes[row["job"], row["task"]] += 1
        if row["trial"] is None:
            world.sure(
                not row["graded"]
                and row["reward"] is None
                and (row["unmeasured_reason"] == "missing"),
                "not row['graded'] and row['reward'] is None and (row['unmeasured_reason'] == 'missing')",
            )
            continue
        key = (row["job"], row["trial"])
        world.sure(key not in seen, "a run is in the ledger 2 times")
        seen.add(key)
        trial = trials[key]
        world.sure(trial.task == row["task"], "trial.task == row['task']")
        world.sure(
            row["graded"] == world.real_grade(trial),
            f"wrong graded value for a run with fault {trial.fault!r}",
        )
        world.sure(
            row["unmeasured_reason"] == world.expected_reason(trial),
            f"wrong reason for a run with fault {trial.fault!r}",
        )
        if row["graded"]:
            world.sure(row["reward"] == float(trial.passed), "row['reward'] == float(trial.passed)")
            world.sure(
                row["commands"] == world.count_of(trial),
                "row['commands'] == world.count_of(trial)",
            )
            world.sure(row["quota_used"] == trial.quota, "row['quota_used'] == trial.quota")
            world.sure(
                row["start_hour_et"] == (trial.begin - timedelta(hours=5)).hour,
                "row['start_hour_et'] == (trial.begin - timedelta(hours=5)).hour",
            )
    for config in world.truth.launches:
        for item in config["tasks"]:
            count = sizes.pop((config["job_name"], item["path"].rsplit("/", 1)[1]), None)
            world.sure(
                count in (None, config["n_samples"]), "a job does not have 1 line for each run"
            )
    world.sure(not sizes, "the ledger has a job that never started")


def check_always(world: World) -> None:
    world.sure(world.strangers <= world.images, "an image of another owner is gone")
    for task, (label, _) in recount(world, world.files.get(world.places.ledger, "")).items():
        if label in ("in band", "retry", "not run"):
            world.sure(
                world.truth.made[task] <= world.images, f"{task} is {label} and lost an image"
            )


def is_named(image: str, printed: str) -> bool:
    line = f"IMAGE LEFT: {image}"
    known = (line, f"{line} changed since the start", f"{line} has no recorded image ID")
    return any(text in known for text in printed.splitlines())


def check_silent_line(world: World, printed: str) -> None:
    rows = [json.loads(line) for line in world.files[world.places.ledger].splitlines()]
    trials = {(trial.job, trial.name): trial for trial in world.trials()}
    seen = [trials[row["job"], row["trial"]] for row in rows if row["trial"]]
    silent = sum(world.expected_reason(trial) == "verifier_not_started" for trial in seen)
    line = f"runs whose verifier did not start: {silent} of {len(rows)}"
    good = "runs whose verifier" not in printed if world.sign is None else line in printed
    world.sure(good, f"the summary counts the silent verifiers wrong, true is {silent}")


def check_end(world: World, printed: str) -> None:
    answer = recount(world, world.files[world.places.ledger])
    labels = [answer[task][0] for task in world.tasks]
    in_band = labels.count("in band")
    waves = [labels[start : start + 4] for start in range(0, len(labels), 4)]
    ran = [wave for wave in waves if wave != ["not run"] * len(wave)]
    world.sure(
        "retry" not in labels and all("not run" not in wave for wave in ran),
        "'retry' not in labels and all(('not run' not in wave for wave in ran))",
    )
    world.sure(waves[: len(ran)] == ran, "waves[:len(ran)] == ran")
    world.sure(len(ran) == len(waves) or in_band >= world.enough, "the screen ended early")
    world.sure(
        sum(label == "in band" for wave in ran[:-1] for label in wave) < world.enough,
        "the screen ended late",
    )
    notes = {
        job["name"]: job["disk_min_mb"]
        for job in json.loads(world.files[world.places.state])["jobs"]
    }
    world.sure(
        set(notes)
        == {json.loads(line)["job"] for line in world.files[world.places.ledger].splitlines()},
        "set(notes) == {json.loads(line)['job'] for line in world.files[world.places.ledger].splitlines()}",
    )
    if world.kill_rate == 0 and (not world.truth.counts["exit 10"]):
        world.sure(
            all(notes[job] == world.lowest.get(job) for job in notes),
            "the lowest free disk is wrong",
        )
    check_silent_line(world, printed)
    word = "go" if in_band >= 5 else "stop"
    world.sure(
        f"FINAL VERDICT: {word} ({in_band} tasks in band)" in printed,
        "the verdict is not the recount",
    )
    for task, (label, passes) in answer.items():
        line = next(line for line in printed.splitlines() if line.split()[:1] == [task])
        world.sure(
            line.endswith(f" {label}") and int(line.split()[2]) == passes,
            "line.endswith(f' {label}') and int(line.split()[2]) == passes",
        )
        if label in ("out", "unmeasured"):
            left = world.truth.made[task] & world.images
            world.sure(
                not left or is_named(world.image_of(task), printed),
                f"{task} is {label} and keeps an image in silence",
            )


def disturb(world: World) -> None:
    if world.calm:
        return
    world.move_tag()
    for what in ("disk", "memory"):
        if world.rng.random() < world.fault_rate / 3:
            begin = world.clock + timedelta(minutes=world.rng.uniform(0, 60))
            world.low[what] = (begin, begin + timedelta(minutes=world.rng.choice((5, 25, 90))))
    if world.rng.random() < world.fault_rate / 20:
        world.broken_until = world.clock + timedelta(hours=2)
    if world.stop_at is None and world.rng.random() < world.fault_rate / 5:
        world.stop_at = world.clock + timedelta(minutes=world.rng.uniform(0, 90))


def repair(world: World, code: int) -> None:
    if code == screen.SETUP and world.moved:
        world.moved.clear()
        return
    known = (
        screen.BUSY,
        screen.DISK,
        screen.MEMORY,
        screen.QUOTA,
        screen.NO_START,
        screen.NO_GRADE,
        screen.STOPPED,
        screen.SERVER,
        screen.DISK_WATCH,
    )
    world.sure(code in known, f"unexpected exit code {code}")
    if code == screen.STOPPED:
        world.sure(world.stop_text() == "", "world.stop_text() == ''")
        world.stop_at = None
    if code == screen.DISK_WATCH:
        world.sure(world.stop_text() is not None, "exit 11 without a stop file")
        world.files.pop(world.places.stop, None)
        world.fill = (START, START, 0)
        if world.stop_at is not None and world.clock >= world.stop_at:
            world.stop_at = None
    if code == screen.QUOTA:
        world.sure(world.quota_used >= 0.78, "world.quota_used >= 0.78")
        world.advance(3600)
        world.quota_used, world.quota_since = (0.05, world.clock)
    world.advance(world.rng.choice((1, 600, 7200)))


def play(seed: int, mapped: bool | None = None, signed: bool | None = False) -> World:
    world = World(seed, mapped, signed)
    disturb(world)
    for restart in range(RESTARTS_MAX):
        world.calm = restart >= CALM_AFTER
        server = FakeServer(world)
        printed = io.StringIO()
        try:
            with contextlib.redirect_stdout(printed):
                code = screen.act(
                    cast(Server, server), world.places, "run", False, world.quota_since
                )
        except Killed:
            world.truth.counts["killed"] += 1
            world.advance(world.rng.choice((0, 1, 60, 1800, 20000)))
            if world.rng.random() < 0.1:
                world.truth.counts["reboot"] += 1
                world.reboot()
            check_always(world)
            continue
        check_always(world)
        world.truth.counts[f"exit {code}"] += 1
        if code == screen.DONE:
            check_end(world, "\n".join(server.output))
            again = world.files[world.places.ledger]
            launched = len(world.truth.launches)
            world.sure(
                finish_again(world) and world.files[world.places.ledger] == again,
                "finish_again(world) and world.files[world.places.ledger] == again",
            )
            world.sure(len(world.truth.launches) == launched, "a complete screen started a job")
            return world
        repair(world, code)
    raise AssertionError(f"no end after {RESTARTS_MAX} restarts")


def finish_again(world: World) -> bool:
    world.calm = True
    server = FakeServer(world)
    done = (
        screen.act(cast(Server, server), world.places, "run", False, world.quota_since)
        == screen.DONE
    )
    check_end(world, "\n".join(server.output))
    return done


def screen_world(result: Result) -> None:
    for turn in range(ROUNDS):
        number = result.seed * SEED_STEP + turn
        try:
            world = play(number, None, None)
        except Exception as error:
            place = traceback.extract_tb(error.__traceback__)[-1]
            text = f"{type(error).__name__} in {place.name}: {error}"
            result.require(f"screen.round{number}", "the_round_passes", False, text)
            return
        counts = world.truth.counts
        result.checks += world.checks
        result.faults.update(
            {f"screen {name}": counts[f"fault {name}"] for name in set(JOB_FAULTS)}
        )
        result.scenarios += 1
        result.events.append(sorted(counts.items()))


def long_check(rounds: int) -> int:
    assert 1 <= rounds <= SEED_STEP
    total, begin = Counter(), time.monotonic()
    for seed in SEEDS:
        for turn in range(rounds):
            number = seed * SEED_STEP + turn
            try:
                total += play(number, None, None).truth.counts
            except Exception as error:
                print(f"Failure: round {number}: {type(error).__name__}: {error}", file=sys.stderr)
                return 1
        print(f"seed {seed}: {rounds} rounds pass", flush=True)
    print(f"{len(SEEDS) * rounds} rounds in {time.monotonic() - begin:.1f} s")
    for name, count in sorted(total.items()):
        print(f"  {name}: {count}")
    return 0
