import contextlib
import io
import json
import random
import shutil
import subprocess
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from midgame import driver, export, freeze, runner
from midgame._sim_harbor import FOREIGN, PLAN, START, Harbor
from midgame.runner_jobs import RunPlaces
from midgame.screen_server import Server, ServerError

STRANGER = "restart-check-3"
KILL_NAMES = ("kill_launch", "late_pid", "size_kept")
RAISED_MB = 3000
BIG_STATES = {
    "size": 1_300_000_001,
    "size_later": 1_862_000_000,
    "size_raised": 4_000_000_000,
    "size_kept": 4_000_000_000,
    "size_over": 4_000_000_001,
}
CALLS_MAX = 100_000


class Killed(BaseException):
    pass


@dataclass
class Process:
    end: datetime
    whole: bool
    pid_at: datetime
    begin: Callable[[], None]
    alive: bool = True
    began: bool = False


class RunWorld:
    def __init__(self, lab: Harbor, name: str, rng: random.Random):
        self.lab, self.name, self.rng = lab, name, rng
        self.places = RunPlaces(str(lab.home), "")
        self.clock = START
        self.processes: dict[str, Process] = {}
        self.launches: Counter[str] = Counter()
        self.output: list[str] = []
        self.points = self.calls = 0
        self.kill_at: tuple[int, bool] | None = None
        self.kill_rate = 0.0
        self.armed = False
        self.low: dict[str, tuple[datetime, datetime, int]] = {}
        self.once: set[str] = set()
        self.died: dict[str, bool] = {}
        self.sizes_wrong: dict[str, int] = {}
        self.limit_mb = driver.STATE_MB_FROZEN
        self.alarm = False
        self.held: dict[str, bool] = {}
        self.allowed: set[str] = set()
        self.brief = False
        self.stuck = ""
        self.began: dict[str, tuple[datetime, int]] = {}

    def sure(self, invariant: str, good: object, detail: object = "") -> None:
        self.lab.result.require(f"runner.{self.name}", invariant, bool(good), detail)

    def first(self, event: str) -> bool:
        fresh = event not in self.once
        self.once.add(event)
        return fresh

    def value(self, what: str, normal: int) -> int:
        begin, end, value = self.low.get(what, (START, START, normal))
        return value if begin <= self.clock < end else normal

    def point(self, effect: Callable[[], Any], rate: float = 1.0) -> Any:
        if not self.armed:
            return effect()
        self.points += rate == 1.0
        self.calls += 1
        assert self.calls < CALLS_MAX, "a loop does not end"
        before = after = False
        if self.kill_at is not None and rate == 1.0 and self.points == self.kill_at[0]:
            before, after = self.kill_at[1], not self.kill_at[1]
        if self.kill_rate and self.rng.random() < self.kill_rate * rate:
            before = self.rng.random() < 0.5
            after = not before
        if before:
            raise Killed
        answer = effect()
        if after:
            raise Killed
        return answer

    def advance(self, seconds: float) -> None:
        self.clock += timedelta(seconds=seconds)
        for job, process in self.processes.items():
            if process.alive and self.clock >= process.pid_at:
                path = Path(self.places.pid(job))
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("4242\n")
                if not process.began:
                    process.began = True
                    process.begin()
            if process.alive and self.clock >= process.end:
                process.alive = False
                if process.whole:
                    self.lab.end_job(Path(self.places.config(job)))

    def alive_jobs(self) -> list[str]:
        alive = [job for job, process in self.processes.items() if process.alive]
        return [*alive, *([STRANGER] if self.value("stranger", 0) else [])]

    def check_launch(self, job: str, path: Path) -> None:
        home, work = self.lab.home, self.lab.home / "supervisor-test"
        self.sure("a_job_starts_with_20_gb", self.value("disk", 20480) >= 20480, job)
        self.sure("a_job_starts_with_memory", self.value("memory", 2000) >= 2000, job)
        self.sure("1_job_at_once", not self.alive_jobs(), (job, self.alive_jobs()))
        self.sure("no_start_with_a_stop_file", not Path(self.places.stop).exists(), job)
        self.sure("no_start_over_the_quota", (self.lab.quota or 0) < 0.78, job)
        self.sure("no_start_without_permission", (work / "POOL-ALLOWED").exists(), job)
        self.sure("the_freeze_check_passes_at_launch", freeze.check(self.lab.experiment) == [], job)
        both = self.name != "other_disk" or {"home", "docker"} <= self.once
        self.sure("each_folder_is_on_the_measured_disk", both, self.once)
        empty = self.died.get(job) is False
        self.sure("a_job_starts_once", not self.launches[job] or empty, job)
        ended = json.loads(Path(self.places.state).read_text())["ended"]
        others = [other for other in home.glob("st-*.json") if other != path]
        pending = [o.stem for o in others if not export.job_ended(o) and o.stem not in ended]
        base = job.split("-again-")[0]
        other = [name for name in pending if name.split("-again-")[0] != base]
        self.sure("each_earlier_job_has_ended", not other, (job, other))
        self.sure("no_job_after_a_task_left", self.leaving() <= self.allowed, job)
        if job == "st-a":
            table = json.loads((work / "gates.json").read_text())
            names = {name.rsplit("-", 2)[0] for name in self.states_of(path)}
            good = all(table[t][g][0] == "pass" for t in names for g in driver.GATES[:2])
            self.sure("batch_a_has_only_tasks_with_passed_gates", names and good, table)
        kind = base.removeprefix("st-")
        allowed = not self.held.get(base) or Path(self.places.retry_permission(kind)).exists()
        self.sure("a_retry_waits_for_its_permission", job == base or allowed, job)
        if job == "st-b":
            self.sure("batch_b_waits_for_batch_a", (work / "export-a.jsonl.done").exists())

    def leaving(self) -> set[str]:
        work = self.lab.home / "supervisor-test"
        table = json.loads(text.read_text()) if (text := work / "gates.json").exists() else {}
        found = set()
        for task in json.loads((work / "tasks.json").read_text())["tasks"]:
            path = work / f"draw-{task}.json"
            drawn = path.exists() and json.loads(path.read_text())["leaves"]
            found |= {task} if drawn or table.get(task, {}).get("leaves") else set()
        return found

    def check_sizes(self) -> None:
        work, sizes = self.lab.home / "supervisor-test", {**self.lab.images, **self.sizes_wrong}
        for task, row in json.loads((work / "gates.json").read_text()).items():
            if row.get("stored_state", ["unmeasured"])[0] == "unmeasured":
                continue
            drawn = json.loads((work / f"draw-{task}.json").read_text())
            most = max(sizes[moment["image"]] for moment in drawn["moments"])
            over = most - sizes[f"base/{task}:1"] > self.limit_mb * 1_000_000
            detail = (task, most, self.limit_mb, row)
            left = "stored_state" in row["leaves"]
            self.sure("a_task_leaves_for_its_size_only_over_the_limit", left == over, detail)
            raised = f" (limit {self.limit_mb} MB, frozen value 300 MB)"
            told = row["stored_state"][1].endswith(raised)
            plain = "limit" not in row["stored_state"][1]
            self.sure("a_raised_limit_is_told", plain if self.limit_mb == 300 else told, detail)

    def states_of(self, path: Path) -> list[str]:
        return [Path(task["path"]).name for task in json.loads(path.read_text())["tasks"]]

    def launch(self, job: str) -> None:
        lab, path = self.lab, Path(self.places.config(job))
        self.check_launch(job, path)
        self.launches[job] += 1
        cells = export.expected_cells(json.loads(path.read_text()))
        limit = max(180, 5 * sum(cells.values()))
        long = {"long_inside": limit - 1, "long_over": 2 * limit + 90}.get(self.name)
        long = 2 if self.name == "late_pid" else long if job == "st-a" else None
        minutes = timedelta(minutes=long or self.rng.randint(1, 90))
        self.began[job] = self.clock, limit
        late = {"kill_launch": 5, "late_pid": 120}.get(self.name) or self.rng.choice((0, 5))
        empty = self.name == "die_empty" and job == "st-a" and self.first("die")
        count = None if empty else self.prepare(job, path, minutes)

        def begin() -> None:
            if not empty:
                lab.play_trials(path, 0.0 if job.startswith("st-final") else lab.fault_rate, count)
            if "-again-" not in job:
                self.held[job] = self.is_held(job)

        whole, pid_at = not empty and count is None, self.clock + timedelta(seconds=late)
        self.processes[job] = Process(self.clock + minutes, whole, pid_at, begin)
        if empty:
            self.died[job] = False
        self.advance(0)

    def is_held(self, job: str) -> bool:
        reasons: dict[str, list[bool]] = {}
        for row in self.lab.truth:
            if row["job"] == job:
                reasons.setdefault(row["state"], []).append(bool(row["reason"]))
        lost, runs = sum(map(sum, reasons.values())), sum(map(len, reasons.values()))
        return any(map(all, reasons.values())) or lost > max(8, runs / 10)

    def prepare(self, job: str, path: Path, minutes: timedelta) -> int | None:
        if job.startswith("st-final"):
            self.set_finals(job, path)
        if self.name == "tokens" and job == "st-a":
            self.lab.bad_tokens[self.states_of(path)[0]] = "st-a"
        if self.name == "login" and job == "st-a":
            self.lab.login_from = self.lab.runs + self.rng.randint(1, 20)
        if self.name == "quota_reset" and job == "st-a":
            self.lab.quota, self.lab.quota_reset = 0.03, self.lab.runs + 10
        if self.name == "quota" and job == "st-a":
            self.lab.quota = 0.78
        if self.name == "fill" and job == "st-a":
            self.low["disk"] = self.clock, self.clock + minutes + timedelta(hours=1), 5119
        retry = job.startswith("st-a-again") and self.name == "die_retry"
        if (self.name == "die" and job == "st-a") or (retry and self.first("die")):
            self.died[job] = True
            return 1
        return None

    def set_finals(self, job: str, path: Path) -> None:
        for state in self.states_of(path):
            name = f"draw-{state.rsplit('-', 2)[0]}.json"
            drawn = json.loads((self.lab.home / "supervisor-test" / name).read_text())
            wrong = self.name in ("final", "late_fewer") and self.first("final")
            reward = bool(drawn["final"]["reward"]) != wrong
            self.lab.exact[job.split("-again-")[0], state, export.AS_IT_IS] = [reward]

    def docker(self, *words: str) -> subprocess.CompletedProcess:
        if words[0] == "info":
            return subprocess.CompletedProcess(words, 0, "/docker\n", "")
        if self.name == "stuck_image" and words[1] == "rm":
            self.stuck = self.stuck or words[2]
            if words[2] == self.stuck:
                return subprocess.CompletedProcess(words, 1, "", "image is in use")
        if words[:2] != ("image", "inspect"):
            if self.name == "long_inside" and words[1] == "rm" and self.first("stuck"):
                return subprocess.CompletedProcess(words, 1, "", "image is in use")
            return self.lab.docker(*words)
        names, images = words[2:], self.lab.images
        if self.name in BIG_STATES and self.first("size"):
            self.sizes_wrong[names[1]] = BIG_STATES[self.name]
        if self.name == "open_gate" and self.first("open"):
            del images[names[1]]
        rows = [
            {
                "RepoTags": [name],
                "Size": self.sizes_wrong.get(name, images[name]),
                "Config": {"Env": ["HIDDEN=1"]},
            }
            for name in names
            if name in images
        ]
        lost = [name for name in names if name not in images]
        text = "".join(f"Error response from daemon: No such image: {name}\n" for name in lost)
        return subprocess.CompletedProcess(words, int(bool(lost)), json.dumps(rows), text)

    def began_runs(self, job: str) -> list[int]:
        text = Path(self.places.config(job)).read_text()
        return list(export.expected_cells(json.loads(text)).values())

    def check_status(self, server: Server) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = runner.status(server, self.places, None)
        rows = [row for row in self.lab.truth if row["job"] == "st-a" and "trial" in row]
        done = [
            row
            for row in rows
            if (self.lab.home / "jobs/st-a" / row["trial"] / "result.json").exists()
        ]
        graded = sum(row["reason"] == "" for row in done)
        minutes = (self.clock - self.began["st-a"][0]).total_seconds() / 60
        for text in (
            "job in work: st-a, running\n",
            f"runs done: {len(done)} of ",
            f"graded {graded}, unmeasured {len(done) - graded}\n",
            f"runs without a result yet: {sum(self.began_runs('st-a')) - len(done)}\n",
            f"minutes since its start: {minutes:.0f}, limit {self.began['st-a'][1]}\n",
        ):
            self.sure("the_status_is_true", code == 0 and text in out.getvalue(), out.getvalue())
        line = f"size limit for a stored state: {self.limit_mb} MB (frozen value 300 MB)\n"
        told = (line in out.getvalue()) == (self.limit_mb != 300)
        self.sure("the_status_tells_a_raised_limit", told, out.getvalue())

    def check_exports(self) -> None:
        for kind in ("pool", "final", "a", "b"):
            path = self.lab.home / "supervisor-test" / f"export-{kind}.jsonl"
            rows = [json.loads(line) for line in path.read_text().splitlines()]
            seen = Counter(
                (
                    row["state"],
                    row["move"],
                    row["unmeasured_reason"] or "",
                    row["reward"] if row["graded"] else None,
                )
                for row in rows
            )
            truth: Counter = Counter()
            for name in {row["job"] for row in self.lab.truth}:
                if name == f"st-{kind}" or name.startswith(f"st-{kind}-"):
                    truth += self.lab.true_counts(name)
            self.sure("each_run_is_exported_once", seen == truth, (kind, seen - truth))
            done = path.with_name(f"{path.name}.done").read_text()
            self.sure("each_export_is_complete", done == f"{len(rows)}\n", kind)

    def check_end(self) -> None:
        lab, work = self.lab, self.lab.home / "supervisor-test"
        jobs = {path.stem for path in lab.home.glob("st-*.json")}
        self.sure("each_job_ran", set(self.launches) == jobs, (jobs, self.launches))
        self.sure("no_process_is_left", not self.alive_jobs())
        self.check_exports()
        kept = set()
        for path in work.glob("draw-*.json"):
            drawn = json.loads(path.read_text())
            kept |= {moment["image"] for moment in drawn["moments"]}
            kept |= {drawn["final"]["image"]} if drawn["final"] else set()
        cut = tuple(f"midgame/{name.lower().replace('__', '-')}:" for name in lab.cut)
        left = {name for name in lab.images if name.startswith("midgame/")} - {*FOREIGN}
        left = {name for name in left - kept if not name.startswith(cut)}
        self.sure("unused_images_are_gone", not left, left)
        self.sure("no_other_image_goes", set(FOREIGN) <= set(lab.images))
        text = Path(self.places.sizes).read_text()
        self.sure("the_sizes_have_no_environment", "HIDDEN" not in text)

    def picture(self) -> dict[str, str]:
        home, found = self.lab.home, {}
        for path in sorted(home.rglob("*")):
            name = str(path.relative_to(home))
            if path.is_file() and not name.startswith("runner/") and not name.endswith(".new"):
                text = path.read_bytes().decode("utf-8", errors="replace")
                found[name] = text.replace(str(self.lab.root), "")
        starts = {f"start {job}": str(count) for job, count in self.launches.items()}
        return {**found, **starts, "images": " ".join(sorted(self.lab.images))}


class FakeRunServer(Server):
    def __init__(self, world: RunWorld):
        super().__init__(world.places)
        self.world = world

    def now(self) -> datetime:
        return self.world.clock

    def sleep(self, seconds: float) -> None:
        world = self.world
        stop = Path(world.places.stop)
        running = "st-a" in world.alive_jobs() and world.processes["st-a"].began
        if running and world.first("status"):
            world.check_status(self)
        world.sure("the_disk_watch_makes_a_stop_file", stop.exists() or not world.alarm)
        world.alarm = False
        if world.name == "stop" and world.launches["st-a"] and world.first("stop"):
            stop.write_text("")
        if world.brief and world.launches and world.armed:
            raise Killed
        world.point(lambda: world.advance(seconds), 0.02)

    def say(self, text: str) -> None:
        self.world.output.append(text)

    def lock(self) -> bool:
        busy = self.world.name == "lock" and self.world.first("lock")
        return super().lock() and not busy

    def disk_mb(self) -> int:
        free = self.world.value("disk", 20480)
        self.world.alarm = free < 5120 and bool(self.world.alive_jobs())
        return free

    def device(self, path: str) -> int:
        world = self.world
        other = {"home": str(world.lab.home), "docker": "/docker"}
        name = next((name for name, place in other.items() if place == path), "")
        return 2 if world.name == "other_disk" and name and world.first(name) else 1

    def memory_mb(self) -> int:
        return self.world.value("memory", 2000)

    def write(self, path: str, text: str) -> None:
        world, plain = self.world, super().write
        if world.name == "write_error" and world.launches["st-a"] and world.first("write"):
            raise ServerError(f"cannot write {path}")
        world.point(lambda: plain(path, text))
        noted = path == world.places.state and "st-a" in json.loads(text)["started"]
        if world.name == "late_stop" and noted and world.first("late stop"):
            world.sure("the_stop_comes_before_the_launch", not world.launches["st-a"])
            Path(world.places.stop).write_text("")

    def append(self, path: str, text: str) -> None:
        plain = super().append
        self.world.point(lambda: plain(path, text), 0.02)

    def launch(self, job: str) -> None:
        world = self.world
        kinds = ("st-pool", "st-a-again") if world.name == "frozen" else ()
        for kind in kinds:
            if job.startswith(kind) and world.first(f"frozen {kind}"):
                (world.lab.experiment / "plan.md").write_text(PLAN.replace("Text", "New text"))
                raise Killed
        world.point(lambda: world.launch(job))
        if self.world.name in KILL_NAMES and self.world.first(f"kill {job}"):
            raise Killed

    def alive(self, job: str) -> bool:
        process = self.world.processes.get(job)
        return process is not None and process.alive and self.world.clock >= process.pid_at

    def harbor_runs(self) -> list[str]:
        return self.world.alive_jobs()

    def stop(self, job: str) -> bool:
        self.world.sure("the_runner_never_stops_a_job", False, job)
        return False

    def docker(self, *words: str) -> subprocess.CompletedProcess:
        return self.world.point(lambda: self.world.docker(*words))


def changes(world: RunWorld) -> tuple[tuple[Any, str, Any], ...]:
    replace, copytree = Path.replace, shutil.copytree

    def new_replace(path: Path, target: Path) -> Path:
        def effect() -> Path:
            answer = replace(path, target)
            if Path(target).name == "gates.json":
                world.check_sizes()
            return answer

        return world.point(effect)

    def new_copytree(*places: Any, **options: Any) -> Path:
        return world.point(lambda: copytree(*places, **options))

    def docker(*words: str) -> subprocess.CompletedProcess:
        return world.point(lambda: world.docker(*words))

    return (
        (driver, "docker", docker),
        (Path, "replace", new_replace),
        (shutil, "copytree", new_copytree),
        (driver, "RUNS", 3),
        (driver, "MOMENTS", {5: 1, 8: 1}),
    )
