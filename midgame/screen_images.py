import re
import tomllib
from typing import Any

from midgame.runs import TASKS_MAX, dig
from midgame.screen_sign import AGENT_KEY, COUNT_KEY, DESIGN_KEY, HOURS_KEY, SIGN_KEY

BASE_TAG = "20251031"
IMAGE_NAME_MAX = 255
CONFIG_CHARS_MAX = 100_000
REPOSITORY_PART = r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*"
IMAGE_NAME = re.compile(
    r"(?!(?:index\.)?docker\.io/|library/|midgame/)"
    rf"{REPOSITORY_PART}(?:/{REPOSITORY_PART})+:(?!latest\Z)[A-Za-z0-9_][A-Za-z0-9._-]{{0,127}}"
)
NAME_RULE = (
    "it needs PUBLISHER/NAME:TAG without the tag latest, without docker.io/, library/ or midgame/"
    " at the start and without a registry host with a port"
)
MAP_HELP = (
    "The tool reads the map base_images of the allow-list 1 time at the start; a changed map needs"
    " a restart, which the tool then refuses. The tool removes only image tags that its own list"
    " names, and an image that docker lists under another spelling counts as absent."
)
MAP_KEYS = {"base_images", "image_ids"}
ImageMap = dict[str, str] | None


def is_image_name(name: Any) -> bool:
    return (
        isinstance(name, str)
        and len(name) <= IMAGE_NAME_MAX
        and IMAGE_NAME.fullmatch(name) is not None
    )


def map_problem(named: Any, tasks: tuple[str, ...]) -> str:
    assert 0 < len(tasks) <= TASKS_MAX
    if not isinstance(named, dict):
        return "base_images is not a map from task name to image name"
    missing = [task for task in tasks if task not in named]
    if missing:
        return f"base_images has no entry for {missing[0]}"
    extra = [name for name in named if name not in tasks]
    if extra:
        return f"base_images names {extra[0][:80]!r}, which is not in screen_order"
    owners: dict[str, str] = {}
    for task in tasks:
        image = named[task]
        if not is_image_name(image):
            text = f"base_images has no usable image name for {task}: {str(image)[:80]!r}"
            return f"{text}, {NAME_RULE}"
        if image in owners:
            return f"base_images gives {owners[image]} and {task} the same image {image}"
        owners[image] = task
    assert len(owners) == len(named) == len(tasks)
    return ""


def base_image(task: str, named: ImageMap) -> str:
    if named is None:
        return f"alexgshaw/{task}:{BASE_TAG}"
    assert is_image_name(named[task])
    return named[task]


def names_image(config: str, image: str, named: ImageMap) -> bool:
    if named is None:
        return f'"{image}"' in config
    if len(config) > CONFIG_CHARS_MAX:
        return False
    try:
        return dig(tomllib.loads(config), "environment", "docker_image") == image
    except (ValueError, RecursionError):
        return False


def empty_state(
    tasks: tuple[str, ...],
    named: ImageMap,
    sign: str | None,
    real: bool = False,
    agent: dict | None = None,
    hours: int | None = None,
    design: dict | None = None,
) -> dict[str, Any]:
    state: dict[str, Any] = {
        "version": 1,
        "tasks": list(tasks),
        "current": None,
        "launched": [],
        "jobs": [],
        "failed_starts": {},
        "cleaned": {},
    }
    state |= {} if sign is None else {SIGN_KEY: sign}
    state |= {COUNT_KEY: True} if real else {}
    state |= {} if agent is None else {AGENT_KEY: agent}
    state |= {} if hours is None else {HOURS_KEY: hours}
    state |= {} if design is None else {DESIGN_KEY: design}
    return state if named is None else state | {"base_images": named, "image_ids": {}}


def state_problem(state: Any, named: ImageMap) -> str:
    if named is None:
        return ""
    if dig(state, "base_images") != named:
        return "base_images is not the map that this screen started with"
    ids = dig(state, "image_ids")
    usable = isinstance(ids, dict) and all(
        task in named and isinstance(value, str) and value for task, value in ids.items()
    )
    if not usable:
        return "the saved image IDs are not readable"
    cleaned = dig(state, "cleaned")
    usable = isinstance(cleaned, dict) and all(
        task in named and isinstance(value, bool | str) for task, value in cleaned.items()
    )
    return "" if usable else "the saved list of cleaned images is not readable"


def left_reason(found: str, known: str | None) -> str:
    assert found
    if known is None:
        return "has no recorded image ID"
    return "" if found == known else "changed since the start"
