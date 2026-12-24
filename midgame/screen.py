import argparse
import contextlib
import json
import os
import re
import sys
from collections.abc import Callable, Iterator, Sequence
from dataclasses import asdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfoNotFoundError

from midgame.runs import (
    WAVE_SIZE,
    Job,
    judge,
    moment,
)
from midgame.screen_guards import disk_problems, memory_problems, quota_problems
from midgame.screen_images import (
    MAP_HELP,
    ImageMap,
    base_image,
    empty_state,
    left_reason,
    names_image,
)
from midgame.screen_listing import (
    BUSY,
    DIGEST_KEY,
    DISK,
    DISK_WATCH,
    DONE,
    MEMORY,
    NO_GRADE,
    NO_START,
    PENDING_KEY,
    QUOTA,
    SERVER,
    SETUP,
    STOPPED,
    Halt,
    check_state,
    parse_safely,
    read_ledger,
    read_listing,
    rows_digest,
    scheduled_job,
    settled_pair,
    summary,
)
from midgame.screen_rows import (
    eastern_hour,
    harvest,
    job_config,
    read_quota,
    silent_runs,
    table,
)
from midgame.screen_server import Places, Server, ServerError
from midgame.screen_sign import SIGN_HELP

DISK_WATCH_MIN_MB = 5 * 1024
DISK_NOTE_STEP_MB = 512
GUARD_TRIES, GUARD_WAIT_SEC = 30, 60
JOB_LIMIT_SEC, POLL_SEC = 3 * 3600, 30
LAUNCH_GRACE_TRIES, LAUNCH_GRACE_SEC = 10, 3
STARTS_MAX = 3
LAST_CLEAN_TRIES = 5
TURNS_MAX = 1000
WATCH_MARK = "disk watch"
Problem = str | tuple[int, str]
GuardCheck = tuple[set[int], Callable[[], list[tuple[int, str]]]]


class Screen:
    def __init__(self, server: Server, places: Places, quota_since: datetime | None):
        assert quota_since is None or quota_since.tzinfo is not None
        self.server, self.places, self.quota_since = server, places, quota_since
        self.tasks: tuple[str, ...] = ()
        self.named: ImageMap = None
        self.sign: str | None = None
        self.rows: list[dict] = []
        self.state: dict = {}
        self.fresh, self.saved = False, False
        self.failed_starts = 0
        self.told_changes: set[str] = set()
        self.told_blind = False
        self.watch_fired, self.stop_due = False, ""
        self.disk_low: int | None = None

    def load(self) -> None:
        listing = read_listing(self.server, self.places)
        self.tasks, self.named, self.sign = listing.tasks, listing.named, listing.sign
        empty = empty_state(self.tasks, self.named, self.sign)
        if self.sign is not None:
            state, self.rows = settled_pair(self.server, self.places, listing)
            self.state, self.saved = empty if state is None else state, state is not None
            return
        self.rows = read_ledger(self.server, self.places, self.tasks)
        text = self.server.read(self.places.state)
        self.state, self.saved = empty if text is None else parse_safely(text), text is not None
        check_state(self.places, listing, self.state, self.rows)

    def save(self) -> None:
        self.server.write(self.places.state, json.dumps(self.state, indent=1))
        self.saved = True

    def current(self) -> Job | None:
        saved = self.state["current"]
        if saved is None:
            return None
        fields = {key: saved[key] for key in ("name", "wave", "attempt", "samples")}
        return Job(tasks=tuple(saved["tasks"]), **fields)

    def unfinished(self) -> Job | None:
        job = self.current()
        return None if job and any(row["job"] == job.name for row in self.rows) else job

    def quota(self) -> float | None:
        quota = read_quota(self.server, self.places, self.quota_since)
        if quota.blind and not self.told_blind:
            self.server.say(quota.blind)
        self.told_blind = self.told_blind or bool(quota.blind)
        return quota.value

    def tell(self, problems: Sequence[Problem]) -> None:
        for problem in problems:
            code, text = (SETUP, problem) if isinstance(problem, str) else problem
            self.server.say(f"PROBLEM (exit code {code}): {text}")

    @contextlib.contextmanager
    def telling(self, problems: Sequence[Problem]) -> Iterator[None]:
        try:
            yield
        except ServerError:
            self.tell(problems)
            raise

    def guard_problems(self, earlier: Sequence[tuple[int, str]] = ()) -> list[tuple[int, str]]:
        problems: list[tuple[int, str]] = []
        done: set[int] = set()
        try:
            for codes, find in self.guard_checks():
                problems += find()
                done |= codes
        except ServerError:
            left = [(code, f"found in the poll before: {text}") for code, text in earlier]
            self.tell([*problems, *(old for old in left if old[0] not in done)])
            raise
        return problems

    def guard_checks(self) -> tuple[GuardCheck, ...]:
        return (
            ({DISK_WATCH, STOPPED}, self.stop_problems),
            ({QUOTA}, lambda: quota_problems(self.quota())),
            ({BUSY}, self.busy_problems),
            ({DISK}, lambda: disk_problems(self.server)),
            ({MEMORY}, lambda: memory_problems(self.server)),
        )

    def stop_problems(self) -> list[tuple[int, str]]:
        self.write_stop()
        stop = self.server.read(self.places.stop)
        if self.watch_fired or (stop or "").startswith(WATCH_MARK):
            text = f"the disk watch made the stop file {self.places.stop}: {stop}"
            return [(DISK_WATCH, text)]
        return [] if stop is None else [(STOPPED, f"the stop file {self.places.stop} exists")]

    def busy_problems(self) -> list[tuple[int, str]]:
        busy = [job for job in self.state["launched"] if self.server.alive(job)]
        text = f"a harbor run of this tool is alive: {', '.join(busy)}"
        return [(BUSY, text)] if busy else []

    def wait_guards(self) -> None:
        problems: list[tuple[int, str]] = []
        for turn in range(GUARD_TRIES):
            problems = self.guard_problems(problems)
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
        problems: list[str] = []
        with self.telling(problems):
            self.find_setup_problems(tasks, problems)
        return problems

    def find_setup_problems(self, tasks: tuple[str, ...], missing: list[str]) -> None:
        needed = [self.places.harbor, f"{self.places.home}/bridge.yaml", f"{self.places.home}/tmp"]
        missing += [f"{path} is missing" for path in needed if not self.server.exists(path)]
        for task in tasks:
            text = self.server.read(f"{self.places.home}/tasks/{task}/task.toml")
            if text is None:
                missing.append(f"{self.places.home}/tasks/{task}/task.toml is missing")
            elif not names_image(text, self.image(task), self.named):
                missing.append(f"{task}/task.toml does not name the image {self.image(task)}")

    def look(self, tasks: tuple[str, ...]) -> tuple[list[str], dict[str, str]]:
        if self.named is None:
            return [], {}
        ids = self.server.image_ids()
        return self.changed_images(tasks, ids), self.fresh_ids(ids)

    def changed_images(self, tasks: tuple[str, ...], ids: dict[str, str]) -> list[str]:
        known = self.state["image_ids"]
        return [
            f"{self.image(task)} changed since the start"
            for task in tasks
            if task in known and ids.get(self.image(task), known[task]) != known[task]
        ]

    def look_dry(self, tasks: tuple[str, ...], job: Job | None) -> list[str]:
        if self.named is None:
            return []
        ids = self.server.image_ids()
        for task in job.tasks if job else ():
            if self.image(task) not in ids:
                self.server.say(f"NOTE: {task}: docker does not list {self.image(task)} here")
        return self.changed_images(tasks, ids)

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
            with self.telling(changed):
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
        with self.telling(problems):
            problems += self.check_images(job.tasks, problems)
        if problems:
            raise Halt(SETUP, f"{job.name} not started: {'; '.join(problems)}")

    def next_start(self) -> Job | None:
        return scheduled_job(self.tasks, self.rows, self.state["failed_starts"])

    def prepare(self, job: Job) -> None:
        assert self.state["current"] is None
        name = job.name
        checked = job.tasks if self.named is None else self.undecided()
        assert set(job.tasks) <= set(checked)
        problems = self.setup_problems(checked)
        if name in self.state["launched"] or self.server.exists(f"{self.places.jobs}/{name}"):
            problems.append(
                f"{self.places.jobs}/{name} exists, but this tool did not finish that job"
            )
        with self.telling(problems):
            problems += self.check_images(checked, problems)
        if problems:
            raise Halt(SETUP, "; ".join(problems))
        self.wait_guards()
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

    def close(self, job: Job) -> None:
        current = self.state["current"]
        lows = [low for low in (current["disk_min_mb"], self.disk_low) if low is not None]
        note = {"ended": self.server.now().isoformat(), "disk_min_mb": min(lows) if lows else None}
        assert job.name not in {done["name"] for done in self.state["jobs"]}
        kept = {key: value for key, value in current.items() if key != PENDING_KEY}
        self.state["jobs"].append({**kept, **note})
        self.state["current"], self.disk_low = None, None
        self.save()

    def unwritten(self) -> list[dict]:
        current = self.state["current"] or {}
        written = any(row["job"] == current.get("name") for row in self.rows)
        return [] if written else current.get(PENDING_KEY, [])

    def measure(self, job: Job) -> list[dict]:
        self.launch(job)
        self.wait_end(job)
        self.watch_ids(job)
        rows = harvest(self.server, self.places, job, self.sign)
        if all(row["trial"] is None for row in rows) and not self.state["current"]["timed_out"]:
            self.count_failed_start(job)
            return []
        if self.sign is not None:
            self.state["current"] |= {DIGEST_KEY: rows_digest(rows), PENDING_KEY: rows}
            self.save()
        return rows

    def finish_current(self) -> None:
        job = self.current()
        if job is None:
            return
        if any(row["job"] == job.name for row in self.rows):
            self.close(job)
            return
        rows = self.unwritten() or self.measure(job)
        if not rows:
            return
        self.server.write(
            self.places.ledger, "".join(json.dumps(row) + "\n" for row in self.rows + rows)
        )
        self.rows += rows
        self.close(job)
        graded = sum(row["graded"] for row in rows)
        self.server.say(f"{job.name}: finished, {graded} of {len(rows)} runs are graded")
        silent = silent_runs(rows)
        if silent:
            self.server.say(f"{job.name}: the verifier did not start in {silent} runs")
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
        self.server.say("the screen is complete\n" + table(self.tasks, self.rows, self.sign))
        return DONE

    def run(self) -> int:
        self.load()
        for _ in range(TURNS_MAX):
            self.finish_current()
            self.clean()
            job = self.next_start()
            assert self.state["current"] is None
            if job is None:
                return self.finish()
            self.prepare(job)
        raise Halt(SERVER, f"no end after {TURNS_MAX} turns")

    def dry_run(self) -> int:
        self.load()
        self.rows += self.unwritten()
        current = self.unfinished()
        job = current or self.next_start()
        for start in range(0, len(self.tasks), WAVE_SIZE):
            self.server.say(
                f"wave {start // WAVE_SIZE + 1}: {', '.join(self.tasks[start : start + WAVE_SIZE])}"
            )
        self.server.say(f"in progress: {current}")
        self.server.say(
            "next job file: "
            + (json.dumps(job_config(self.places, job), indent=1) if job else "none")
        )
        left = self.undecided()
        wrong = self.setup_problems(left)
        self.tell(wrong)
        changed = self.look_dry(left, job)
        self.tell(changed)
        guards = self.guard_problems()
        self.tell(guards)
        problems = [(SETUP, text) for text in wrong + changed] + guards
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
            summary(server, places)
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
        prog="python -m midgame.screen", epilog=f"{MAP_HELP} {SIGN_HELP}", allow_abbrev=False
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
