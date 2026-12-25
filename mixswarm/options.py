from midgame.play import STEPS_MAX
from mixswarm.chat import REPLY_SECONDS_MAX, REPLY_SECONDS_MIN

SWITCH = {"on": True, "off": False}
QUEUE = {**SWITCH, "true": True, "false": False}
WORDS = {
    "budget": {"told": True, "hidden": False},
    "teammates": {"told": True, "hidden": False},
    "extra_blocks": {"told": True, "silent": False},
    "snapshots": SWITCH,
    "strip_tags": SWITCH,
}
SPANS = {
    "steps_max": (1, STEPS_MAX),
    "blocks": (1, 8),
    "nudge": (0, 5),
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


def teammates_choice(value: str, queue: bool) -> str:
    choice = value or ("told" if queue else "hidden")
    if queue and not switch("teammates", choice):
        raise ValueError("teammates needs told when the queue is on")
    switch("teammates", choice)
    return choice
