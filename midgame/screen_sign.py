from typing import Any

from midgame.export import VERIFIER_LOGS

SIGN_KEY = "verifier_start_sign"
SIGN_CHARS_MIN, SIGN_CHARS_MAX = 8, 120
OUTPUT_LOG = "test-stdout.txt"
SIGN_HELP = (
    f"The allow-list key {SIGN_KEY} is optional: with it, a run whose verifier/{OUTPUT_LOG} is"
    " absent, is unreadable or does not contain this text is unmeasured, also with reward 1;"
    " upper and lower case are equal. The tool reads the key 1 time at the start and refuses a"
    " restart with another value."
)
assert OUTPUT_LOG in VERIFIER_LOGS


def sign_problem(sign: Any) -> str:
    usable = (
        isinstance(sign, str)
        and SIGN_CHARS_MIN <= len(sign) <= SIGN_CHARS_MAX
        and sign.isascii()
        and sign.isprintable()
        and sign == sign.strip()
    )
    if usable:
        return ""
    return (
        f"{SIGN_KEY} is not usable: it needs {SIGN_CHARS_MIN} to {SIGN_CHARS_MAX} printable ASCII"
        " characters in 1 line without a space at an end"
    )


def changed_sign_problem(state: Any, sign: str | None) -> str:
    if not isinstance(state, dict):
        return "" if sign is None else "the state file is not readable"
    same = state.get(SIGN_KEY) == sign and (SIGN_KEY in state) == (sign is not None)
    return "" if same else f"{SIGN_KEY} is not the text that this screen started with"


def has_sign(output: str | None, sign: str | None) -> bool:
    assert sign is None or not sign_problem(sign)
    return sign is None or (output is not None and sign.lower() in output.lower())
