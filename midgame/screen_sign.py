from typing import Any

from midgame.runs import DISK_SIGNS

SIGN_KEY = "verifier_start_sign"
COUNT_KEY = "count_real_commands"
SIGN_CHARS_MIN, SIGN_CHARS_MAX = 8, 120
OUTPUT_LOG = "test-stdout.txt"
VERIFIER_LOGS = (OUTPUT_LOG, "test-stderr.txt")
SIGN_HELP = (
    f"The allow-list key {SIGN_KEY} is optional: with it, a run whose verifier/{OUTPUT_LOG} is"
    " absent, is unreadable or does not contain this text is unmeasured, also with reward 1;"
    " upper and lower case are equal. The tool reads the key 1 time at the start and refuses a"
    " restart with another value."
)
AGENT_KEY = "agent_settings"
AGENT_HELP = (
    f"The allow-list key {AGENT_KEY} is optional: a map of the agent options strip_tags and"
    " first_request_check, each true or false. It goes into each job file of the screen, and the"
    " same allow-list gives it to the pool, the 2 batches and the retries of the test. Another"
    " value is refused after the start."
)
HOURS_KEY, HOURS_OPTION = "job_limit_hours", "--job-hours"
HOURS_FROZEN, HOURS_MAX = 3, 24
HOURS_HELP = (
    f"The allow-list key {HOURS_KEY} is optional, a whole number from 1 to {HOURS_MAX}: a job of the"
    f" screen that runs longer is stopped. Without the key the limit is {HOURS_FROZEN} hours. Another"
    " value is refused after the start."
)
DESIGN_KEY = "test_design"
DESIGN_BOUNDS = {"tasks": (5, 40), "moments": (1, 8), "runs": (6, 16)}
BATCH_RUNS_MAX = 5000
DESIGN_HELP = (
    f"The allow-list key {DESIGN_KEY} is optional: tasks, moments for each task and runs for each move"
    " of the test. The screen then ends when it has that number of tasks in band. Another value is"
    " refused after the start."
)
COUNT_HELP = (
    f"The allow-list key {COUNT_KEY} is optional, true or false: with true, the commands of a run are"
    " its replies with a command that ran, a reply without a command does not count, and a run"
    " without a record has no count. Without the key each reply before the last counts."
)


def sign_problem(sign: Any, key: str = SIGN_KEY) -> str:
    usable = (
        isinstance(sign, str)
        and SIGN_CHARS_MIN <= len(sign) <= SIGN_CHARS_MAX
        and sign.isascii()
        and sign.isprintable()
        and sign == sign.strip()
    )
    if usable:
        marks = [mark for mark in DISK_SIGNS if mark in sign.lower()]
        return (
            f"{key} is not usable: it contains {marks[0]!r}, which is the sign of a full disk,"
            " so each good run would be unmeasured with the reason disk"
            if marks
            else ""
        )
    return (
        f"{key} is not usable: it needs {SIGN_CHARS_MIN} to {SIGN_CHARS_MAX} printable ASCII"
        " characters in 1 line without a space at an end"
    )


def changed_sign_problem(state: Any, sign: str | None) -> str:
    if not isinstance(state, dict):
        return "" if sign is None else "the state file is not readable"
    same = state.get(SIGN_KEY) == sign and (SIGN_KEY in state) == (sign is not None)
    return "" if same else f"{SIGN_KEY} is not the text that this screen started with"


def is_strict(listing: Any) -> bool:
    return isinstance(listing, dict) and (
        any(key in listing for key in (SIGN_KEY, AGENT_KEY, DESIGN_KEY))
        or listing.get(COUNT_KEY, False) is not False
    )


def design_problem(design: Any, order: Any) -> str:
    text = f"{DESIGN_KEY} is not usable"
    wanted = " and ".join(f"{key} {low} to {most}" for key, (low, most) in DESIGN_BOUNDS.items())
    if not isinstance(design, dict) or set(design) != set(DESIGN_BOUNDS):
        return f"{text}: it needs {wanted}"
    if not all(
        type(design[key]) is int and low <= design[key] <= most
        for key, (low, most) in DESIGN_BOUNDS.items()
    ):
        return f"{text}: it needs {wanted}"
    runs = design["tasks"] * 2 * (design["moments"] + 1) * design["runs"]
    if runs > BATCH_RUNS_MAX:
        return f"{text}: a batch has {runs} runs, the limit is {BATCH_RUNS_MAX}"
    if isinstance(order, list) and design["tasks"] > len(order):
        return f"{text}: the list has only {len(order)} tasks"
    return ""


def changed_design_problem(state: Any, design: dict | None) -> str:
    return changed_value_problem(state, DESIGN_KEY, design)


def changed_value_problem(state: Any, key: str, value: Any) -> str:
    if not isinstance(state, dict):
        return "" if value is None else "the state file is not readable"
    same = state.get(key) == value and (key in state) == (value is not None)
    return "" if same else f"{key} is not the value that this screen started with"


def hours_problem(listing: dict) -> str:
    value = listing.get(HOURS_KEY, HOURS_FROZEN)
    usable = type(value) is int and 1 <= value <= HOURS_MAX
    text = f"{HOURS_KEY} is not usable: it needs a whole number from 1 to {HOURS_MAX}"
    return "" if usable else text


def option_problem(listing: dict, given: int | None) -> str:
    if given is None:
        return ""
    problem = hours_problem({HOURS_KEY: given})
    if problem or listing.get(HOURS_KEY, given) == given:
        return problem
    return f"{HOURS_KEY} is {listing[HOURS_KEY]}, but {HOURS_OPTION} is {given}"


def changed_hours_problem(state: Any, hours: int | None) -> str:
    problem = changed_value_problem(state, HOURS_KEY, hours)
    if not problem or not isinstance(state, dict):
        return problem
    names = [value or "not given" for value in (state.get(HOURS_KEY), hours)]
    return f"{problem}: at the start {names[0]}, now {names[1]} ({HOURS_OPTION})"


def changed_agent_problem(state: Any, agent: dict | None) -> str:
    return changed_value_problem(state, AGENT_KEY, agent)


def count_problem(listing: dict) -> str:
    usable = isinstance(listing.get(COUNT_KEY, False), bool)
    return "" if usable else f"{COUNT_KEY} is not usable: it needs true or false"


def changed_count_problem(state: Any, real: bool) -> str:
    if not isinstance(state, dict):
        return "the state file is not readable" if real else ""
    same = state[COUNT_KEY] is real if COUNT_KEY in state else not real
    return "" if same else f"{COUNT_KEY} is not the value that this screen started with"


def has_sign(output: str | None, sign: str | None) -> bool:
    assert sign is None or not sign_problem(sign)
    return sign is None or (output is not None and sign.lower() in output.lower())
