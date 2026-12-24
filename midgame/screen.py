import argparse
import json
import os
import re
import sys
from dataclasses import asdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfoNotFoundError

from midgame.export import VERIFIER_LOGS
from midgame.runs import (
    ROW_KEYS,
    TASKS_MAX,
    WAVE_SIZE,
    Job,
    dig,
    has_disk_sign,
    judge,
    moment,
    next_job,
    parse,
)
from midgame.screen_images import (
    MAP_HELP,
    MAP_KEYS,
    ImageMap,
    base_image,
    empty_state,
    left_reason,
    map_problem,
    names_image,
    state_problem,
)
from midgame.screen_rows import eastern_hour, job_config, make_row, newest_quota, table, task_of
from midgame.screen_server import Places, Server, ServerError

QUOTA_LIMIT = 0.78
DISK_START_MIN_MB = 20 * 1024
DISK_WATCH_MIN_MB = 5 * 1024
DISK_NOTE_STEP_MB = 512
MEMORY_MIN_MB = 2000
GUARD_TRIES, GUARD_WAIT_SEC = 30, 60
JOB_LIMIT_SEC, POLL_SEC = 3 * 3600, 30
LAUNCH_GRACE_TRIES, LAUNCH_GRACE_SEC = 10, 3
STARTS_MAX = 3
LAST_CLEAN_TRIES = 5
TURNS_MAX = 1000
TRIAL_PREFIX_MAX = 32

DONE, SETUP, DISK, MEMORY, BUSY, QUOTA = 0, 2, 3, 4, 5, 6
NO_START, NO_GRADE, STOPPED, SERVER, DISK_WATCH = 7, 8, 9, 10, 11
EXIT_CODES = (SETUP, DISK, MEMORY, BUSY, QUOTA, NO_START, NO_GRADE, STOPPED, SERVER, DISK_WATCH)

TASK_NAME = re.compile(r"[a-z0-9][a-z0-9._-]*")
WATCH_MARK = "disk watch"


class Halt(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        assert code in EXIT_CODES
        self.code = code


def read_tasks(server: Server, places: Places) -> tuple[tuple[str, ...], ImageMap]:
    listing = parse(server.read(places.allowlist))
    tasks = dig(listing, "screen_order")
    if (
        not isinstance(tasks, list)
        or not 0 < len(tasks) <= TASKS_MAX
        or dig(listing, "waves_of") != WAVE_SIZE
    ):
        raise Halt(SETUP, f"{places.allowlist} has no usable screen_order and waves_of {WAVE_SIZE}")
    usable = all(
        isinstance(task, str) and TASK_NAME.fullmatch(task) and len(task) <= TRIAL_PREFIX_MAX
        for task in tasks
    )
    if not usable or len(set(tasks)) != len(tasks):
        raise Halt(
            SETUP, f"{places.allowlist} has a task name that is repeated, too long or not plain"
        )
    if "base_images" not in listing:
        return tuple(tasks), None
    problem = map_problem(listing["base_images"], tuple(tasks))
    if problem:
        raise Halt(SETUP, f"{places.allowlist}: {problem}")
    return tuple(tasks), listing["base_images"]


def read_ledger(server: Server, places: Places, tasks: tuple[str, ...]) -> list[dict]:
    rows = [parse(line) for line in (server.read(places.ledger) or "").splitlines()]
    for row in rows:
        if not isinstance(row, dict) or tuple(row) != ROW_KEYS or row["task"] not in tasks:
            raise Halt(SETUP, f"{places.ledger} has a line that this tool did not write")
    return rows


def quota_problems(quota: float | None) -> list[tuple[int, str]]:
    if quota is None or quota < QUOTA_LIMIT:
        return []
    text = f"the newest job used {quota:.0%} of the weekly quota, the limit is {QUOTA_LIMIT:.0%}"
    return [(QUOTA, text)]


def room_problems(server: Server) -> list[tuple[int, str]]:
    problems, disk = [], server.disk_mb()
    if disk < DISK_START_MIN_MB:
        problems.append((DISK, f"{disk} MB of disk is free, {DISK_START_MIN_MB} MB is necessary"))
    memory = server.memory_mb()
    if memory < MEMORY_MIN_MB:
        text = f"{memory} MB of memory is available, {MEMORY_MIN_MB} MB is necessary"
        problems.append((MEMORY, text))
    return problems


class Screen:
    def __init__(self, server: Server, places: Places, quota_since: datetime | None):
        assert quota_since is None or quota_since.tzinfo is not None
        self.server, self.places, self.quota_since = server, places, quota_since
        self.tasks: tuple[str, ...] = ()
        self.named: ImageMap = None
        self.rows: list[dict] = []
        self.state: dict = {}
        self.fresh, self.saved = False, False
        self.failed_starts = 0
        self.told_changes: set[str] = set()
        self.watch_fired, self.stop_due = False, ""
        self.disk_low: int | None = None

    def load(self) -> None:
        self.tasks, self.named = read_tasks(self.server, self.places)
        self.rows = read_ledger(self.server, self.places, self.tasks)
        text = self.server.read(self.places.state)
        empty = empty_state(self.tasks, self.named)
        self.state, self.saved = empty if text is None else parse(text), text is not None
        if (
            not isinstance(self.state, dict)
            or (set(self.state) ^ set(empty)) - (set() if self.named is None else MAP_KEYS)
            or self.state["version"] != 1
        ):
            raise Halt(SETUP, f"{self.places.state} is not readable")
        if self.state["tasks"] != list(self.tasks):
            raise Halt(SETUP, "the task list is not the list that this screen started with")
        problem = state_problem(self.state, self.named)
        if problem:
            raise Halt(SETUP, problem)
        finished, listed = (
            {job["name"] for job in self.state["jobs"]},
            {row["job"] for row in self.rows},
        )
        if not finished <= listed or not listed <= finished | {dig(self.state["current"], "name")}:
            raise Halt(SETUP, "the ledger and the state file do not agree")

    def save(self) -> None:
        self.server.write(self.places.state, json.dumps(self.state, indent=1))
        self.saved = True

    def current(self) -> Job | None:
        saved = self.state["current"]
        if saved is None:
            return None
        fields = {key: saved[key] for key in ("name", "wave", "attempt", "samples")}
        return Job(tasks=tuple(saved["tasks"]), **fields)

    def quota(self) -> float | None:
        return newest_quota(self.server, self.places, self.quota_since)

    def guard_problems(self) -> list[tuple[int, str]]:
        problems = []
        self.write_stop()
        stop = self.server.read(self.places.stop)
        if self.watch_fired or (stop or "").startswith(WATCH_MARK):
            problems.append(
                (DISK_WATCH, f"the disk watch made the stop file {self.places.stop}: {stop}")
            )
        elif stop is not None:
            problems.append((STOPPED, f"the stop file {self.places.stop} exists"))
        problems += quota_problems(self.quota())
        busy = [job for job in self.state["launched"] if self.server.alive(job)]
        if busy:
            problems.append((BUSY, f"a harbor run of this tool is alive: {', '.join(busy)}"))
        return problems + room_problems(self.server)

    def wait_guards(self) -> None:
        problems: list[tuple[int, str]] = []
        for turn in range(GUARD_TRIES):
            problems = self.guard_problems()
            if not problems:
                return
            if problems[0][0] in (DISK_WATCH, STOPPED, QUOTA):
                break
            if turn + 1 < GUARD_TRIES:
                self.server.say(f"wait {turn + 1} of {GUARD_TRIES - 1}: {problems[0][1]}")
                self.server.sleep(GUARD_WAIT_SEC)
        raise Halt(*problems[0])

    def image(self, task: str) -> str:
        assert task in self.tasks
        return base_image(task, self.named)

    def undecided(self) -> tuple[str, ...]:
        return tuple(
            task for task in self.tasks if judge(task, self.rows).label in ("not run", "retry")
        )

    def setup_problems(self, tasks: tuple[str, ...]) -> list[str]:
        needed = [self.places.harbor, f"{self.places.home}/bridge.yaml", f"{self.places.home}/tmp"]
        missing = [f"{path} is missing" for path in needed if not self.server.exists(path)]
        for task in tasks:
            text = self.server.read(f"{self.places.home}/tasks/{task}/task.toml")
            if text is None:
                missing.append(f"{self.places.home}/tasks/{task}/task.toml is missing")
            elif not names_image(text, self.image(task), self.named):
                missing.append(f"{task}/task.toml does not name the image {self.image(task)}")
        return missing

    def look(self, tasks: tuple[str, ...]) -> tuple[list[str], dict[str, str]]:
        if self.named is None:
            return [], {}
        ids, known = self.server.image_ids(), self.state["image_ids"]
        changed = [
            f"{self.image(task)} changed since the start"
            for task in tasks
            if task in known and ids.get(self.image(task), known[task]) != known[task]
        ]
        return changed, self.fresh_ids(ids)

    def fresh_ids(self, ids: dict[str, str]) -> dict[str, str]:
        new = [task for task in self.undecided() if task not in self.state["image_ids"]]
        return {task: ids[self.image(task)] for task in new if self.image(task) in ids}

    def keep_ids(self, fresh: dict[str, str]) -> None:
        assert not set(fresh) & set(self.state.get("image_ids", {}))
        if fresh:
            self.state["image_ids"].update(fresh)
            self.save()

    def check_images(self, tasks: tuple[str, ...], problems: list[str]) -> list[str]:
        changed, fresh = self.look(tasks)
        if self.saved or not (problems or changed):
            self.keep_ids(fresh)
        return changed

    def watch_ids(self, job: Job) -> None:
        if self.named is None or set(job.tasks) <= set(self.state["image_ids"]):
            return
        try:
            changed, fresh = self.look(job.tasks)
            self.keep_ids(fresh)
        except ServerError as error:
            self.server.say(f"{job.name}: cannot record the image IDs now: {error}")
            return
        for text in changed:
            if text not in self.told_changes:
                self.server.say(f"{job.name}: {text}")
                self.told_changes.add(text)

    def recheck(self, job: Job) -> None:
        if self.named is None:
            return
        problems = self.setup_problems(job.tasks)
        problems += self.check_images(job.tasks, problems)
        if problems:
            raise Halt(SETUP, f"{job.name} not started: {'; '.join(problems)}")

    def prepare(self, job: Job) -> None:
        assert self.state["current"] is None
        failed = self.state["failed_starts"].get(job.name, 0)
        name = f"{job.name}-s{failed + 1}" if failed else job.name
        checked = job.tasks if self.named is None else self.undecided()
        assert set(job.tasks) <= set(checked)
        problems = self.setup_problems(checked)
        if name in self.state["launched"] or self.server.exists(f"{self.places.jobs}/{name}"):
            problems.append(
                f"{self.places.jobs}/{name} exists, but this tool did not finish that job"
            )
        problems += self.check_images(checked, problems)
        if problems:
            raise Halt(SETUP, "; ".join(problems))
        self.wait_guards()
        job = Job(name, job.wave, job.attempt, job.tasks, job.samples)
        self.server.write(
            self.places.config(name), json.dumps(job_config(self.places, job), indent=1)
        )
        started = self.server.now().isoformat()
        self.state["current"] = {
            **asdict(job),
            "tasks": list(job.tasks),
            "started": started,
            "timed_out": False,
            "disk_min_mb": None,
        }
        self.state["launched"].append(name)
        self.save()
        self.fresh = True

    def was_launched(self, job: Job) -> bool:
        written = (self.server.read(self.places.pid(job.name)) or "").strip()
        return bool(written) or self.server.exists(f"{self.places.jobs}/{job.name}")

    def launch(self, job: Job) -> None:
        for _ in range(0 if self.fresh else LAUNCH_GRACE_TRIES):
            if self.was_launched(job):
                self.server.say(f"{job.name}: found again after a restart")
                return
            self.server.sleep(LAUNCH_GRACE_SEC)
        if not self.fresh:
            self.wait_guards()
        self.recheck(job)
        if not self.fresh:
            self.state["current"]["started"] = self.server.now().isoformat()
            self.save()
        self.fresh = False
        self.server.say(f"{job.name}: start {len(job.tasks)} tasks x {job.samples} runs")
        self.server.launch(job.name)
        for _ in range(LAUNCH_GRACE_TRIES):
            if self.was_launched(job):
                return
            self.server.sleep(LAUNCH_GRACE_SEC)
        raise Halt(
            SERVER,
            f"{job.name} started but wrote no process number, look at {self.places.log(job.name)}",
        )

    def write_stop(self) -> None:
        if self.stop_due and self.server.read(self.places.stop) is None:
            self.server.write(self.places.stop, self.stop_due + "\n")
        self.stop_due = ""

    def watch_disk(self, job: Job) -> None:
        free, current = self.server.disk_mb(), self.state["current"]
        saved = current["disk_min_mb"]
        if free < DISK_WATCH_MIN_MB and not self.watch_fired:
            self.watch_fired, self.stop_due = (
                True,
                f"{WATCH_MARK}: only {free} MB of disk was free during {job.name}",
            )
            self.server.say(f"DISK WATCH: {self.stop_due}. No new job starts. {job.name} goes on")
        try:
            self.write_stop()
            self.disk_low = free if self.disk_low is None else min(free, self.disk_low)
            if (
                saved is None
                or free <= saved - DISK_NOTE_STEP_MB
                or free < DISK_WATCH_MIN_MB <= saved
            ):
                current["disk_min_mb"] = free
                self.save()
        except ServerError as error:
            self.server.say(f"{job.name}: the disk watch cannot write, it tries again: {error}")

    def wait_end(self, job: Job) -> None:
        started = moment(self.state["current"]["started"])
        assert started is not None
        deadline = started + timedelta(seconds=JOB_LIMIT_SEC)
        for _ in range(JOB_LIMIT_SEC // POLL_SEC + 2):
            if not self.server.alive(job.name):
                return
            self.watch_disk(job)
            self.watch_ids(job)
            if self.server.now() >= deadline:
                break
            self.server.sleep(POLL_SEC)
        self.server.say(f"{job.name}: longer than {JOB_LIMIT_SEC // 3600} hours, stop it")
        self.state["current"]["timed_out"] = True
        self.save()
        if not self.server.stop(job.name):
            raise Halt(
                SERVER,
                f"{job.name} does not stop, look at the process in {self.places.pid(job.name)}",
            )

    def harvest(self, job: Job) -> list[dict]:
        found: dict[str, list[dict]] = {task: [] for task in job.tasks}
        for trial in self.server.folders(f"{self.places.jobs}/{job.name}"):
            task = task_of(trial, job.tasks)
            if task is None:
                self.server.say(f"{job.name}: the folder {trial} belongs to no task of this job")
                continue
            place = f"{self.places.jobs}/{job.name}/{trial}"
            text = self.server.read(f"{place}/result.json")
            notes = self.server.read(f"{place}/agent/midgame-record.json")
            logs = [self.server.read(f"{place}/verifier/{log}") for log in VERIFIER_LOGS]
            disk = has_disk_sign(notes, *logs)
            found[task].append(make_row(job, task, trial, parse(text), parse(notes), disk))
        rows = []
        for task, mine in found.items():
            mine.sort(
                key=lambda row: (row["started_utc"] is None, row["started_utc"] or "", row["trial"])
            )
            if len(mine) > job.samples:
                self.server.say(
                    f"{job.name}: {task} has {len(mine)} runs, only the first {job.samples} count"
                )
            rows += mine[: job.samples]
            rows += [make_row(job, task, None, None, None, False)] * (job.samples - len(mine))
        assert len(rows) == len(job.tasks) * job.samples
        return rows

    def close(self, job: Job) -> None:
        current = self.state["current"]
        lows = [low for low in (current["disk_min_mb"], self.disk_low) if low is not None]
        note = {"ended": self.server.now().isoformat(), "disk_min_mb": min(lows) if lows else None}
        assert job.name not in {done["name"] for done in self.state["jobs"]}
        self.state["jobs"].append({**current, **note})
        self.state["current"], self.disk_low = None, None
        self.save()

    def finish_current(self) -> None:
        job = self.current()
        if job is None:
            return
        if any(row["job"] == job.name for row in self.rows):
            self.close(job)
            return
        self.launch(job)
        self.wait_end(job)
        self.watch_ids(job)
        rows = self.harvest(job)
        if all(row["trial"] is None for row in rows) and not self.state["current"]["timed_out"]:
            self.count_failed_start(job)
            return
        self.server.write(
            self.places.ledger, "".join(json.dumps(row) + "\n" for row in self.rows + rows)
        )
        self.rows += rows
        self.close(job)
        graded = sum(row["graded"] for row in rows)
        self.server.say(f"{job.name}: finished, {graded} of {len(rows)} runs are graded")
        if graded == 0 and job.attempt == 1 and not self.watch_fired:
            raise Halt(
                NO_GRADE,
                f"{job.name} gave no graded run, look at {self.places.log(job.name)} before the next start",
            )

    def count_failed_start(self, job: Job) -> None:
        plain = re.sub(r"-s\d+$", "", job.name)
        self.state["failed_starts"][plain] = self.state["failed_starts"].get(plain, 0) + 1
        self.state["current"], self.disk_low = None, None
        self.save()
        self.failed_starts += 1
        self.server.say(f"{job.name}: harbor ended and made no run")
        if self.failed_starts >= STARTS_MAX:
            raise Halt(
                NO_START,
                f"harbor made no run in {STARTS_MAX} starts, look at {self.places.log(job.name)}",
            )
        self.server.sleep(GUARD_WAIT_SEC)

    def clean_task(self, task: str) -> bool:
        assert judge(task, self.rows).label in ("out", "unmeasured")
        image = self.image(task)
        present = [name for name in self.server.images() if name == image]
        assert present in ([], [image])
        gone = all([self.server.remove_image(name) for name in present])
        self.server.say(
            f"{task}: {'removed' if gone else 'could not remove'} {', '.join(present) or 'no image'}"
        )
        return gone

    def clean_mapped(self, task: str) -> bool | str:
        assert judge(task, self.rows).label in ("out", "unmeasured")
        image, owned = self.image(task), frozenset(self.image(name) for name in self.tasks)
        assert len(owned) == len(self.tasks)
        ids = self.server.image_ids()
        self.keep_ids(self.fresh_ids(ids))
        found = ids.get(image)
        if found is None:
            self.server.say(f"{task}: {image} is absent, there is nothing to remove")
            return True
        reason = left_reason(found, self.state["image_ids"].get(task))
        if reason:
            self.server.say(f"IMAGE LEFT: {image} {reason}")
            return reason
        gone = self.server.remove_base_image(image, owned)
        self.server.say(f"{task}: {'removed' if gone else 'could not remove'} {image}")
        return gone

    def clean(self) -> None:
        clean_one = self.clean_task if self.named is None else self.clean_mapped
        for task in self.dirty():
            try:
                self.state["cleaned"][task] = clean_one(task)
            except ServerError as error:
                self.server.say(f"{task}: the image stays for now: {error}")
                continue
            self.save()

    def dirty(self) -> list[str]:
        decided = [
            task for task in self.tasks if judge(task, self.rows).label in ("out", "unmeasured")
        ]
        return [task for task in decided if not self.state["cleaned"].get(task)]

    def finish(self) -> int:
        for _ in range(LAST_CLEAN_TRIES):
            if not self.dirty():
                break
            self.server.sleep(GUARD_WAIT_SEC)
            self.clean()
        for task in self.dirty():
            self.server.say(f"IMAGE LEFT: {self.image(task)}")
        for task, reason in self.state["cleaned"].items() if self.named is not None else ():
            if isinstance(reason, str):
                self.server.say(f"IMAGE LEFT: {self.image(task)} {reason}")
        self.server.say("the screen is complete\n" + table(self.tasks, self.rows))
        return DONE

    def run(self) -> int:
        self.load()
        for _ in range(TURNS_MAX):
            self.finish_current()
            self.clean()
            job = next_job(self.tasks, self.rows)
            assert self.state["current"] is None
            if job is None:
                return self.finish()
            self.prepare(job)
        raise Halt(SERVER, f"no end after {TURNS_MAX} turns")

    def dry_run(self) -> int:
        self.load()
        job = self.current() or next_job(self.tasks, self.rows)
        for start in range(0, len(self.tasks), WAVE_SIZE):
            self.server.say(
                f"wave {start // WAVE_SIZE + 1}: {', '.join(self.tasks[start : start + WAVE_SIZE])}"
            )
        self.server.say(f"in progress: {self.current()}")
        self.server.say(
            "next job file: "
            + (json.dumps(job_config(self.places, job), indent=1) if job else "none")
        )
        left = self.undecided()
        wrong = self.setup_problems(left) + self.look(left)[0]
        problems = [(SETUP, text) for text in wrong] + self.guard_problems()
        for code, text in problems:
            self.server.say(f"PROBLEM (exit code {code}): {text}")
        self.server.say(
            f"quota: {self.quota()}, disk: {self.server.disk_mb()} MB, memory: {self.server.memory_mb()} MB"
        )
        self.server.say("nothing was started" + ("" if problems else ", all guards pass"))
        return problems[0][0] if problems else DONE


def act(
    server: Server, places: Places, command: str, dry: bool, quota_since: datetime | None
) -> int:
    assert command in ("run", "summary")
    try:
        eastern_hour(server.now())
        if command == "summary":
            tasks, named = read_tasks(server, places)
            saved = None if named is None else server.read(places.state)
            problem = "" if saved is None else state_problem(parse(saved), named)
            if problem:
                raise Halt(SETUP, problem)
            print(table(tasks, read_ledger(server, places, tasks)))
            return DONE
        screen = Screen(server, places, quota_since)
        if dry:
            return screen.dry_run()
        if not server.lock():
            raise Halt(BUSY, "another copy of this tool runs")
        return screen.run()
    except Halt as halt:
        server.say(f"EXIT {halt.code}: {halt}")
        return halt.code
    except (ServerError, ZoneInfoNotFoundError) as error:
        server.say(f"EXIT {SERVER}: {error}")
        return SERVER


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m midgame.screen", epilog=MAP_HELP, allow_abbrev=False
    )
    parser.add_argument("command", nargs="?", choices=("run", "summary"))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--home", default="/root/midgame")
    parser.add_argument("--allowlist", default=None)
    parser.add_argument("--quota-since", default=None, metavar="UTC_TIME")
    options = parser.parse_args(argv)
    if options.command is None and not options.dry_run:
        parser.error("give run, summary or --dry-run")
    since = moment(options.quota_since)
    if options.quota_since is not None and since is None:
        parser.error("--quota-since needs a time such as 2026-12-28T00:00:00Z")
    home = os.path.abspath(options.home)
    places = Places(home, options.allowlist or f"{home}/screen/allowlist.json")
    return act(Server(places), places, options.command or "run", options.dry_run, since)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
