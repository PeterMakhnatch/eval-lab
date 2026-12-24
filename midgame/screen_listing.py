import re
from dataclasses import dataclass
from typing import Any

from midgame.runs import ROW_KEYS, TASKS_MAX, WAVE_SIZE, dig, parse
from midgame.screen_images import MAP_KEYS, ImageMap, empty_state, map_problem, state_problem
from midgame.screen_rows import table
from midgame.screen_server import Places, Server, ServerError
from midgame.screen_sign import SIGN_KEY, changed_sign_problem, sign_problem

DONE, SETUP, DISK, MEMORY, BUSY, QUOTA = 0, 2, 3, 4, 5, 6
NO_START, NO_GRADE, STOPPED, SERVER, DISK_WATCH = 7, 8, 9, 10, 11
EXIT_CODES = (SETUP, DISK, MEMORY, BUSY, QUOTA, NO_START, NO_GRADE, STOPPED, SERVER, DISK_WATCH)
TASK_NAME = re.compile(r"[a-z0-9][a-z0-9._-]*")
TRIAL_PREFIX_MAX = 32
UNREADABLE = "an unreadable state"


class Halt(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        assert code in EXIT_CODES
        self.code = code


@dataclass(frozen=True)
class Listing:
    tasks: tuple[str, ...]
    named: ImageMap
    sign: str | None

    @property
    def is_plain(self) -> bool:
        return self.named is None and self.sign is None

    def state_problem(self, state: Any) -> str:
        return changed_sign_problem(state, self.sign) or state_problem(state, self.named)


def read_listing(server: Server, places: Places) -> Listing:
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
    problem = sign_problem(listing[SIGN_KEY]) if SIGN_KEY in listing else ""
    if not problem and "base_images" in listing:
        problem = map_problem(listing["base_images"], tuple(tasks))
    if problem:
        raise Halt(SETUP, f"{places.allowlist}: {problem}")
    return Listing(tuple(tasks), listing.get("base_images"), listing.get(SIGN_KEY))


def read_ledger(server: Server, places: Places, tasks: tuple[str, ...]) -> list[dict]:
    rows = [parse(line) for line in (server.read(places.ledger) or "").splitlines()]
    for row in rows:
        if not isinstance(row, dict) or tuple(row) != ROW_KEYS or row["task"] not in tasks:
            raise Halt(SETUP, f"{places.ledger} has a line that this tool did not write")
    return rows


def parse_state(text: str | None) -> Any:
    try:
        return parse(text)
    except RecursionError:
        return UNREADABLE


def has_job_names(state: dict) -> bool:
    jobs = state["jobs"]
    return isinstance(jobs, list) and all(isinstance(dig(job, "name"), str) for job in jobs)


def check_state(places: Places, listing: Listing, state: Any, rows: list[dict]) -> None:
    empty = empty_state(listing.tasks, listing.named, listing.sign)
    bound = {SIGN_KEY} | (set() if listing.named is None else MAP_KEYS)
    if (
        not isinstance(state, dict)
        or (set(state) ^ set(empty)) - bound
        or state["version"] != 1
        or (listing.sign is not None and not has_job_names(state))
    ):
        raise Halt(SETUP, f"{places.state} is not readable")
    if state["tasks"] != list(listing.tasks):
        raise Halt(SETUP, "the task list is not the list that this screen started with")
    problem = listing.state_problem(state)
    if problem:
        raise Halt(SETUP, problem)
    finished, listed = {job["name"] for job in state["jobs"]}, {row["job"] for row in rows}
    if not finished <= listed or not listed <= finished | {dig(state["current"], "name")}:
        raise Halt(SETUP, "the ledger and the state file do not agree")


def saved_state(server: Server, places: Places, listing: Listing) -> Any:
    if not listing.is_plain:
        text = server.read(places.state)
        found = parse_state(text)
        return None if text is None else found if isinstance(found, dict) else UNREADABLE
    try:
        state = parse_state(server.read(places.state))
    except ServerError:
        return None
    return state if dig(state, SIGN_KEY) is not None else None


def summary(server: Server, places: Places) -> None:
    listing = read_listing(server, places)
    state = saved_state(server, places, listing)
    problem = "" if state is None else listing.state_problem(state)
    if problem:
        raise Halt(SETUP, problem)
    rows = read_ledger(server, places, listing.tasks)
    if listing.sign is not None and state is None and rows:
        text = f"{places.ledger} has rows, but no {places.state} shows their {SIGN_KEY}"
        raise Halt(SETUP, text)
    if listing.sign is not None and state is not None:
        check_state(places, listing, state, rows)
    print(table(listing.tasks, rows, listing.sign))
