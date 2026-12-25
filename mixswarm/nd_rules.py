import json
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

MODELS = {"S": "claude-sonnet-5-6", "O": "claude-opus-5-6"}
OTHER = {"S": "O", "O": "S"}
BUGS = {
    "click": 13,
    "isort": 11,
    "pint": 13,
    "pendulum": 9,
    "mpmath": 16,
    "networkx": 18,
    "optuna": 7,
    "arrow-py": 4,
}
STEPS_OF = {
    2: ("base", "grade", "grade2", "fresh", "swap"),
    3: ("base", "grade", "grade2", "fresh", "freshtold", "swap"),
    5: ("base", "grade"),
    6: ("base", "grade", "grade2", "grade3", "grade4", "grade5"),
}
MODEL_STEPS = ("base", "fresh", "freshtold", "swap")
PRICES = {"claude-sonnet-5-6": (2.00, 0.10, 10.00), "claude-opus-5-6": (4.00, 0.20, 20.00)}
TOKENS = ("input_tokens", "cached_tokens", "output_tokens")
DESIGN: dict[str, Any] = {
    "plugin": "v8",
    "protocol": 4,
    "steps_max": 200,
    "budget": "hidden",
    "nudge": 2,
}
DESIGN_3: dict[str, Any] = {**DESIGN, "plugin": "v9", "nudge_told": 2}
DESIGN_5: dict[str, Any] = {**DESIGN, "plugin": "v10", "nudge": 1, "nudge_told": 1}
DESIGN_6: dict[str, Any] = {**DESIGN_5, "nudge": 5}
DESIGNS = {2: DESIGN, 3: DESIGN_3, 5: DESIGN_5, 6: DESIGN_6}
DESIGNS_IN = {2: (2,), 3: (2, 3), 4: (2, 3), 5: (2, 3, 5), 6: (2, 3, 5, 6)}
TOLD_DESIGNS = (3, 5, 6)
OTHER_KINDS = ("demand", "claim")
PUSH_MESSAGES = (1, 2, 3, 4, 5)
PUSH_PATCHES = {"patch3", "patch4", "patch5"}
RUNS_5 = (5, 6)
RUNS_6 = (7, 8)
FIRST_RUN_3 = 3
NUDGE_TEXTS = ("neutral", "told")
MODEL_OPTIONS = {
    "steps_max": 200,
    "budget": "hidden",
    "blocks": 5,
    "queue": False,
    "relay": 1,
    "snapshots": True,
    "strip_tags": True,
}
ENDINGS = ("done", "cap", "quit")
STATE_KEYS = {"patch", "patch2", "note", "design", "plugin"}
PLUGIN = re.compile(r"v(\d+) [0-9a-f]{12}")
PLUGIN_2, PLUGIN_FIRST_3 = 8, 10
UNIT_NAME = re.compile(r"([SO])-([A-Za-z0-9][A-Za-z0-9_.-]*)-(\d+)")
JOB_NAME = re.compile(r"([A-Za-z0-9][A-Za-z0-9_.-]*)-s(\d+)-n(\d+)-\d{4}T\d{6}")
LOG_LINE = re.compile(
    r"\S+ \S+ \[([SO]-[A-Za-z0-9_.-]+-\d+)-(base|grade[2-5]?|fresh|freshtold|swap)\] try (\d+) exit -?\d+ quota [\d.]+ (NOT A MEASUREMENT|counted):"
)
NO_COMPLETE = "the chat ended before a first complete"
FIRST_LOST = "the first complete has no saved patch"
TOLD_UNSENT = "keeptold: the told nudge was not sent, so this is the end state without it"
SECOND_NONE = "none: the chat has no second complete"
SECOND_LOST = "lost: the second complete has no saved patch"
ARMS_OF = {
    2: ("keep", "keep2", "fresh", "swap"),
    3: ("keep", "keeptold", "fresh", "freshtold", "swap"),
    5: ("toldfirst",),
    6: ("toldfirst",),
}
ARMS = ("keep", "keep2", "keeptold", "fresh", "freshtold", "swap")
ARMS_5 = ("keep", "keep2", "keeptold", "toldfirst", "fresh", "freshtold", "swap")
COLD_ARMS = ("keep", "keep2", "keeptold", "toldfirst")
PRIMARY = ("freshtold", "keeptold")
JOINS = {"same_model": "fresh", "other_model": "swap"}
DEPTH_STEPS = ("fresh2", "fresh3")
REPEATS = {"fresh": "fresh_b", "freshtold": "freshtold_b"}
PAIRS = (
    ("fresh", "keep"),
    ("swap", "keep"),
    ("swap", "fresh"),
    ("fresh", "keep2"),
    ("swap", "keep2"),
)
TOLD_PAIRS = (
    ("keeptold", "keep"),
    ("keeptold", "fresh"),
    ("freshtold", "fresh"),
    ("freshtold", "keeptold"),
)
CELLS = {
    "same chat, not told": "keep",
    "same chat, told": "keeptold",
    "new chat, not told": "fresh",
    "new chat, told": "freshtold",
}
SEQUENCES = (
    ("S alone", "S", None),
    ("S + nudge", "S", "keep"),
    ("S then S", "S", "fresh"),
    ("S then O", "S", "swap"),
    ("O alone", "O", None),
    ("O + nudge", "O", "keep"),
    ("O then O", "O", "fresh"),
    ("O then S", "O", "swap"),
)
ROW_KEYS_4 = ("plugin", "reply_limits", "stopped_replies")
VERSIONS = (2, 3, 4, 5, 6)
TRIES_MAX = 2
UNITS_MAX = 200
JOBS_MAX = 5000
LOG_LINES_MAX = 200000


class Stop(Exception):
    pass


class Lost(Exception):
    pass


def must(fact: object, text: str) -> None:
    if not fact:
        raise Stop(text)


def usable(fact: object, text: str) -> None:
    if not fact:
        raise Lost(text)


def given_up(tries: Iterable[tuple[str, str, int, bool]]) -> dict[str, list[str]]:
    highest: dict[tuple[str, str], tuple[int, bool]] = {}
    for unit, step, number, counted in tries:
        if number >= highest.get((unit, step), (0, False))[0]:
            highest[unit, step] = (number, counted)
    lost: dict[str, list[str]] = {}
    for (unit, step), (number, counted) in highest.items():
        if number >= TRIES_MAX and not counted:
            lost.setdefault(unit, []).append(step)
    return lost


def matched(pattern: re.Pattern[str], text: str, reason: str) -> re.Match[str]:
    found = pattern.fullmatch(text)
    if found is None:
        raise Stop(reason)
    return found


def read_json(path: Path) -> dict:
    assert isinstance(path, Path)
    try:
        data = json.loads(path.read_text())
    except ValueError:
        raise Stop(f"{path} is not whole JSON") from None
    must(isinstance(data, dict), f"{path} is not a JSON object")
    return data
