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
HOURS_KEY = "job_limit_hours"
HOURS_FROZEN, HOURS_MAX = 3, 24
HOURS_HELP = (
    f"The allow-list key {HOURS_KEY} is optional, a whole number from 1 to {HOURS_MAX}: a job of the"
    f" screen that runs longer is stopped. Without the key the limit is {HOURS_FROZEN} hours. Another"
    " value is refused after the start."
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
        SIGN_KEY in listing or AGENT_KEY in listing or listing.get(COUNT_KEY, False) is not False
    )


def hours_problem(listing: dict) -> str:
    value = listing.get(HOURS_KEY, HOURS_FROZEN)
    usable = type(value) is int and 1 <= value <= HOURS_MAX
    text = f"{HOURS_KEY} is not usable: it needs a whole number from 1 to {HOURS_MAX}"
    return "" if usable else text


def changed_hours_problem(state: Any, hours: int | None) -> str:
    if not isinstance(state, dict):
        return "" if hours is None else "the state file is not readable"
    same = state.get(HOURS_KEY) == hours and (HOURS_KEY in state) == (hours is not None)
    return "" if same else f"{HOURS_KEY} is not the value that this screen started with"


def changed_agent_problem(state: Any, agent: dict | None) -> str:
    if not isinstance(state, dict):
        return "" if agent is None else "the state file is not readable"
    same = state.get(AGENT_KEY) == agent and (AGENT_KEY in state) == (agent is not None)
    return "" if same else f"{AGENT_KEY} is not the value that this screen started with"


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
