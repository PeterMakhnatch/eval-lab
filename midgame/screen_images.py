import re
from typing import Any

from midgame.points import IMAGE_LINE
from midgame.runs import TASKS_MAX

BASE_TAG = "20251031"
IMAGE_NAME_MAX = 255
REPOSITORY_PART = r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*"
IMAGE_NAME = re.compile(
    r"(?!(?:index\.)?docker\.io/|library/)"
    rf"{REPOSITORY_PART}(?:/{REPOSITORY_PART})+:[A-Za-z0-9_][A-Za-z0-9._-]{{0,127}}"
)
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
            return f"base_images has no usable image name for {task}: {str(image)[:80]!r}"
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
    lines = IMAGE_LINE.findall(config)
    return len(lines) == 1 and lines[0].split("=", 1)[1].strip() == f'"{image}"'
