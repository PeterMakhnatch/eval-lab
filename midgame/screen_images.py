import re
import tomllib
from typing import Any

from midgame.runs import TASKS_MAX, dig

BASE_TAG = "20251031"
IMAGE_NAME_MAX = 255
REPOSITORY_PART = r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*"
IMAGE_NAME = re.compile(
    r"(?!(?:index\.)?docker\.io/|library/|midgame/)"
    rf"{REPOSITORY_PART}(?:/{REPOSITORY_PART})+:(?!latest\Z)[A-Za-z0-9_][A-Za-z0-9._-]{{0,127}}"
)
NAME_RULE = (
    "it needs PUBLISHER/NAME:TAG without the tag latest, without docker.io/, library/ or midgame/"
    " at the start and without a registry host with a port"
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
    try:
        return dig(tomllib.loads(config), "environment", "docker_image") == image
    except tomllib.TOMLDecodeError:
        return False


def state_problem(state: Any, named: ImageMap) -> str:
    if named is None:
        return ""
    if dig(state, "base_images") != named:
        return "base_images is not the map that this screen started with"
    ids = dig(state, "image_ids")
    usable = isinstance(ids, dict) and all(
        task in named and isinstance(value, str) and value for task, value in ids.items()
    )
    return "" if usable else "the saved image IDs are not readable"


def left_reason(found: str, known: str | None) -> str:
    assert found
    if known is None:
        return "has no recorded image ID"
    return "" if found == known else "changed since the start"
