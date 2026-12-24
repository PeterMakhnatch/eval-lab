import hashlib
import json
import re
from dataclasses import asdict, dataclass, replace
from typing import Any

from midgame.disk import counts_words
from midgame.runs import (
    ROW_KEYS,
    TASKS_MAX,
    WAVE_SIZE,
    Job,
    band_limits,
    dig,
    moment,
    next_job,
    parse,
)
from midgame.screen_images import MAP_KEYS, ImageMap, empty_state, map_problem, state_problem
from midgame.screen_rows import table
from midgame.screen_server import Places, Server, ServerError
from midgame.screen_sign import (
    AGENT_KEY,
    COUNT_KEY,
    DESIGN_KEY,
    HOURS_KEY,
    SIGN_KEY,
    changed_agent_problem,
    changed_count_problem,
    changed_design_problem,
    changed_hours_problem,
    changed_sign_problem,
    count_problem,
    hours_problem,
    option_problem,
    sign_problem,
)
from midgame.settings import settings_problem

DONE, SETUP, DISK, MEMORY, BUSY, QUOTA = 0, 2, 3, 4, 5, 6
NO_START, NO_GRADE, STOPPED, SERVER, DISK_WATCH = 7, 8, 9, 10, 11
EXIT_CODES = (SETUP, DISK, MEMORY, BUSY, QUOTA, NO_START, NO_GRADE, STOPPED, SERVER, DISK_WATCH)
TASK_NAME = re.compile(r"[a-z0-9][a-z0-9._-]*")
TRIAL_PREFIX_MAX = 32
UNREADABLE = "an unreadable text"
DIFFERENCE = "the ledger and the state file do not agree"
AGAIN = "Run the command again if a screen runs now"
PAIR_READS = 4
KEYS = (SIGN_KEY, COUNT_KEY, AGENT_KEY, HOURS_KEY, DESIGN_KEY)
DIGEST_KEY, PENDING_KEY = "ledger_sha256", "pending_rows"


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
    real: bool = False
    agent: dict | None = None
    hours: int | None = None
    design: dict | None = None
    words: bool = False
    reads_hours: bool = False

    @property
    def is_strict(self) -> bool:
        given = (self.sign, self.agent, self.design)
        return self.real or any(value is not None for value in given)

    @property
    def is_plain(self) -> bool:
        return self.named is None and self.hours is None and not self.is_strict

    @property
    def empty(self) -> dict[str, Any]:
        return empty_state(
            self.tasks, self.named, self.sign, self.real, self.agent, self.hours, self.design
        )

    def state_problem(self, state: Any) -> str:
        problem = changed_sign_problem(state, self.sign) or changed_count_problem(state, self.real)
        problem = problem or changed_agent_problem(state, self.agent)
        if not self.reads_hours:
            problem = problem or changed_hours_problem(state, self.hours)
        problem = problem or changed_design_problem(state, self.design)
        return problem or state_problem(state, self.named)


def read_listing(server: Server, places: Places) -> Listing:
    text = server.read(places.allowlist)
    listing = parse(text)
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
    problem = problem or count_problem(listing) or hours_problem(listing)
    problem = problem or option_problem(listing, places.job_hours) or settings_problem(listing)
    if not problem and "base_images" in listing:
        problem = map_problem(listing["base_images"], tuple(tasks))
    if problem:
        raise Halt(SETUP, f"{places.allowlist}: {problem}")
    named, sign = listing.get("base_images"), listing.get(SIGN_KEY)
    agent, hours = listing.get(AGENT_KEY), listing.get(HOURS_KEY, places.job_hours)
    return Listing(
        tuple(tasks),
        named,
        sign,
        listing.get(COUNT_KEY, False),
        agent,
        hours,
        listing.get(DESIGN_KEY),
        counts_words(text),
    )


def read_ledger(server: Server, places: Places, tasks: tuple[str, ...]) -> list[dict]:
    return parse_rows(places, server.read(places.ledger), tasks)


def parse_rows(places: Places, text: str | None, tasks: tuple[str, ...]) -> list[dict]:
    rows = [parse_safely(line) for line in (text or "").splitlines()]
    for row in rows:
        if not isinstance(row, dict) or tuple(row) != ROW_KEYS or row["task"] not in tasks:
            raise Halt(SETUP, f"{places.ledger} has a line that this tool did not write")
    return rows


def parse_safely(text: str | None) -> Any:
    try:
        return parse(text)
    except RecursionError:
        return UNREADABLE


def is_count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def is_flat(row: dict) -> bool:
    return isinstance(row["job"], str) and not any(
        isinstance(value, dict | list) for value in row.values()
    )


def has_usable_rows(job: dict) -> bool:
    if DIGEST_KEY not in job and PENDING_KEY not in job:
        return True
    rows = job.get(PENDING_KEY)
    return (
        isinstance(rows, list)
        and len(rows) == len(job["tasks"]) * job["samples"]
        and all(isinstance(row, dict) and tuple(row) == ROW_KEYS and is_flat(row) for row in rows)
        and all(row["job"] == job["name"] and row["task"] in job["tasks"] for row in rows)
        and rows_digest(rows) == job.get(DIGEST_KEY)
    )


def is_current(job: Any, listed: tuple[str, ...]) -> bool:
    tasks, low = dig(job, "tasks"), dig(job, "disk_min_mb")
    return (
        isinstance(job, dict)
        and {"timed_out", "disk_min_mb"} <= set(job)
        and isinstance(dig(job, "name"), str)
        and all(is_count(dig(job, key)) for key in ("wave", "attempt", "samples"))
        and isinstance(tasks, list)
        and len(tasks) > 0
        and all(isinstance(task, str) and task in listed for task in tasks)
        and len(set(tasks)) == len(tasks)
        and moment(dig(job, "started")) is not None
        and isinstance(job["timed_out"], bool)
        and (low is None or (isinstance(low, int) and not isinstance(low, bool)))
        and has_usable_rows(job)
    )


def has_usable_jobs(state: dict, listed: tuple[str, ...]) -> bool:
    jobs, current = state["jobs"], state["current"]
    failed = state["failed_starts"]
    if not isinstance(jobs, list) or not (current is None or is_current(current, listed)):
        return False
    if not isinstance(failed, dict) or not all(is_count(count) for count in failed.values()):
        return False
    names = [dig(job, "name") for job in jobs] + ([] if current is None else [current["name"]])
    return all(isinstance(name, str) for name in names) and len(set(names)) == len(names)


def rows_digest(rows: list[dict]) -> str:
    assert rows and len({row["job"] for row in rows}) == 1
    return hashlib.sha256("".join(json.dumps(row) + "\n" for row in rows).encode()).hexdigest()


def digest_problem(state: dict, rows: list[dict]) -> str:
    groups: dict[str, list[dict]] = {}
    for row in rows:
        groups.setdefault(row["job"], []).append(row)
    for job in [*state["jobs"], *([state["current"]] if state["current"] else [])]:
        name, saved = job["name"], job.get(DIGEST_KEY)
        if name in groups and saved is None:
            return (
                f"the ledger has rows of {name}, but the state file has no {DIGEST_KEY} of them:"
                " another screen or an older version of this tool wrote them."
                f" {AGAIN}. If the answer is the same, start this signed screen again in a new"
                " home folder"
            )
        if name in groups and saved != rows_digest(groups[name]):
            return (
                f"{DIFFERENCE}: the rows of {name} are not the rows that this screen wrote. {AGAIN}"
            )
    return ""


def scheduled_job(
    tasks: tuple[str, ...], rows: list[dict], failed_starts: dict, design: dict | None = None
) -> Job | None:
    job = next_job(tasks, rows, band_limits(design)[0])
    failed = failed_starts.get(job.name, 0) if job else 0
    return replace(job, name=f"{job.name}-s{failed + 1}") if job and failed else job


def schedule_problem(
    state: dict, tasks: tuple[str, ...], rows: list[dict], design: dict | None = None
) -> str:
    current, finished = state["current"], {job["name"] for job in state["jobs"]}
    if current is None:
        return ""
    before = [row for row in rows if row["job"] in finished]
    job = scheduled_job(tasks, before, state["failed_starts"], design)
    wanted = {} if job is None else {**asdict(job), "tasks": list(job.tasks)}
    wrong = [key for key, value in wanted.items() if current[key] != value]
    if wanted and not wrong:
        return ""
    text = f"the next job of this screen is {job.name if job else 'none'}"
    wrong_keys = ", ".join(wrong) or "name"
    return f"the saved job {current['name']} has a wrong {wrong_keys}: {text}. {AGAIN}"


def check_state(places: Places, listing: Listing, state: Any, rows: list[dict]) -> None:
    signed, empty = listing.is_strict, listing.empty
    bound = {*KEYS} | (set() if listing.named is None else MAP_KEYS)
    if (
        not isinstance(state, dict)
        or (set(state) ^ set(empty)) - bound
        or state["version"] != 1
        or (signed and not has_usable_jobs(state, listing.tasks))
    ):
        raise Halt(SETUP, f"{places.state} is not readable")
    if state["tasks"] != list(listing.tasks):
        raise Halt(SETUP, "the task list is not the list that this screen started with")
    problem = listing.state_problem(state)
    if problem:
        raise Halt(SETUP, problem)
    if signed and not all(is_flat(row) for row in rows):
        raise Halt(SETUP, f"{places.ledger} has a line that this tool did not write")
    finished, listed = {job["name"] for job in state["jobs"]}, {row["job"] for row in rows}
    if not finished <= listed or not listed <= finished | {dig(state["current"], "name")}:
        raise Halt(SETUP, f"{DIFFERENCE}. {AGAIN}" if signed else DIFFERENCE)
    problem = digest_problem(state, rows) if signed else ""
    problem = problem or (
        schedule_problem(state, listing.tasks, rows, listing.design) if signed else ""
    )
    if problem:
        raise Halt(SETUP, problem)


def saved_state(server: Server, places: Places, listing: Listing) -> Any:
    if not listing.is_plain:
        text = server.read(places.state)
        found = parse_safely(text)
        return None if text is None else found if isinstance(found, dict) else UNREADABLE
    try:
        state = parse_safely(server.read(places.state))
    except ServerError:
        return None
    known = any(dig(state, key) is not None for key in KEYS)
    return state if known else None


def signed_pair(
    places: Places, listing: Listing, state_text: str | None, ledger_text: str | None
) -> tuple[Any, list[dict]]:
    assert listing.is_strict
    rows = parse_rows(places, ledger_text, listing.tasks)
    if state_text is not None:
        state = parse_safely(state_text)
        check_state(places, listing, state, rows)
        return state, rows
    problem = orphan_problem(places, listing, rows)
    if problem:
        raise Halt(SETUP, problem)
    return None, rows


def orphan_problem(places: Places, listing: Listing, rows: list[dict]) -> str:
    key = AGENT_KEY if listing.agent is not None else DESIGN_KEY
    key = COUNT_KEY if listing.real else key
    key = key if listing.sign is None else SIGN_KEY
    text = f"{places.ledger} has rows, but no {places.state} shows their {key}"
    return f"{DIFFERENCE}: {text}. {AGAIN}" if rows else ""


def settled_pair(server: Server, places: Places, listing: Listing) -> tuple[Any, list[dict]]:
    pair = server.read(places.state), server.read(places.ledger)
    for _ in range(PAIR_READS):
        try:
            return signed_pair(places, listing, *pair)
        except Halt:
            again = server.read(places.state), server.read(places.ledger)
            if again == pair:
                raise
            pair = again
    raise Halt(BUSY, f"a screen changes {places.state} now, run the command again")


def for_reading(listing: Listing) -> Listing:
    return replace(listing, reads_hours=listing.hours is None)


def summary(server: Server, places: Places) -> None:
    listing = for_reading(read_listing(server, places))
    if listing.is_strict:
        state, rows = settled_pair(server, places, listing)
    else:
        state = saved_state(server, places, listing)
        problem = "" if state is None else listing.state_problem(state)
        if problem:
            raise Halt(SETUP, problem)
        rows = read_ledger(server, places, listing.tasks)
    hours = dig(state, HOURS_KEY) if listing.reads_hours else listing.hours
    print(
        table(
            listing.tasks,
            rows,
            listing.sign,
            listing.real,
            listing.agent,
            hours,
            listing.design,
        )
    )
