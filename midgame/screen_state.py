import contextlib
import json
from collections.abc import Iterator, Sequence
from datetime import datetime

from midgame.disk import DISK_WATCH_MIN_MB
from midgame.runs import Job
from midgame.screen_images import ImageMap
from midgame.screen_listing import DISK_WATCH, SETUP, STOPPED
from midgame.screen_server import Places, Server, ServerError

DISK_NOTE_STEP_MB = 512
WATCH_MARK = "disk watch"
Problem = str | tuple[int, str]


class ScreenState:
    def __init__(self, server: Server, places: Places, quota_since: datetime | None):
        assert quota_since is None or quota_since.tzinfo is not None
        self.server, self.places, self.quota_since = server, places, quota_since
        self.tasks: tuple[str, ...] = ()
        self.named: ImageMap = None
        self.sign: str | None = None
        self.real, self.strict = False, False
        self.agent: dict | None = None
        self.hours: int | None = None
        self.design: dict | None = None
        self.words = False
        self.rows: list[dict] = []
        self.state: dict = {}
        self.fresh, self.saved = False, False
        self.failed_starts = 0
        self.told_changes: set[str] = set()
        self.told_blind = ""
        self.watch_fired, self.stop_due = False, ""
        self.disk_low: int | None = None
        self.low_due = False

    def save(self) -> None:
        self.server.write(self.places.state, json.dumps(self.state, indent=1))
        self.saved, self.low_due = True, False

    def current(self) -> Job | None:
        saved = self.state["current"]
        if saved is None:
            return None
        fields = {key: saved[key] for key in ("name", "wave", "attempt", "samples")}
        return Job(tasks=tuple(saved["tasks"]), **fields)

    def unfinished(self) -> Job | None:
        job = self.current()
        return None if job and any(row["job"] == job.name for row in self.rows) else job

    def tell_blind(self, blind: str) -> None:
        if blind not in ("", self.told_blind):
            self.server.say(blind)
        self.told_blind = blind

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

    def stop_problems(self) -> list[tuple[int, str]]:
        self.write_stop()
        stop = self.server.read(self.places.stop)
        if self.watch_fired or (stop or "").startswith(WATCH_MARK):
            text = f"the disk watch made the stop file {self.places.stop}: {stop}"
            return [(DISK_WATCH, text)]
        return [] if stop is None else [(STOPPED, f"the stop file {self.places.stop} exists")]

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
        self.disk_low = free if self.disk_low is None else min(free, self.disk_low)
        if saved is None or free <= saved - DISK_NOTE_STEP_MB or free < DISK_WATCH_MIN_MB <= saved:
            current["disk_min_mb"], self.low_due = free, True
        try:
            self.write_stop()
            if self.low_due:
                self.save()
        except ServerError as error:
            self.server.say(f"{job.name}: the disk watch cannot write, it tries again: {error}")
