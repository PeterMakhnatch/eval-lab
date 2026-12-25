from midgame.play import STEPS_MAX
from mixswarm.chat import REPLY_SECONDS_MAX, REPLY_SECONDS_MIN

SWITCH = {"on": True, "off": False}
QUEUE = {**SWITCH, "true": True, "false": False}
WORDS = {
    "budget": {"told": True, "hidden": False},
    "teammates": {"told": True, "hidden": False},
    "extra_blocks": {"told": True, "silent": False},
    "snapshots": SWITCH,
    "outside_files": SWITCH,
    "strip_tags": SWITCH,
    "earlier": {"told": True, "hidden": False},
}
NUDGE_KINDS = ("told", "demand", "claim")
SPANS = {
    "steps_max": (1, STEPS_MAX),
    "blocks": (1, 8),
    "nudge": (0, 5),
    "nudge_told": (0, 5),
    "relay": (1, 8),
    "reply_seconds": (REPLY_SECONDS_MIN, REPLY_SECONDS_MAX),
}


def number(name: str, value: int | str) -> int:
    least, most = SPANS[name]
    found = int(str(value))
    if not least <= found <= most:
        raise ValueError(f"{name} needs a number from {least} to {most}")
    return found


def switch(name: str, value: str) -> bool:
    words = WORDS[name]
    if value not in words:
        raise ValueError(f"{name} needs {' or '.join(words)}")
    return words[value]


def queue_choice(value: str | bool, seats: int) -> bool:
    choice = str(value).lower() or ("on" if seats > 1 else "off")
    if choice not in QUEUE:
        raise ValueError("queue needs on or off")
    return QUEUE[choice]


def nudge_told_choice(value: int | str, nudge: int) -> int:
    first = number("nudge_told", value)
    if first > nudge:
        raise ValueError("nudge_told needs a nudge option that is not below it")
    return first


def nudge_kind_choice(value: str, nudge_told: int) -> str:
    if value not in NUDGE_KINDS:
        raise ValueError(f"nudge_kind needs {' or '.join(NUDGE_KINDS)}")
    if value != NUDGE_KINDS[0] and not nudge_told:
        raise ValueError(f"nudge_kind={value} needs nudge_told above 0")
    return value


def earlier_choice(value: str, start_patch: bool) -> bool:
    found = switch("earlier", value)
    if found and not start_patch:
        raise ValueError("earlier=told needs start_patch")
    return found


def outside_files_choice(value: str, snapshots: bool) -> bool:
    found = switch("outside_files", value)
    if found and not snapshots:
        raise ValueError("outside_files=on needs snapshots=on")
    return found


def teammates_choice(value: str, queue: bool) -> str:
    choice = value or ("told" if queue else "hidden")
    if queue and not switch("teammates", choice):
        raise ValueError("teammates needs told when the queue is on")
    switch("teammates", choice)
    return choice
