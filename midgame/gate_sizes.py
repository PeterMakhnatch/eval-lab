import json
import sys
from pathlib import Path

from midgame.desk import Desk
from midgame.points import write_whole


def read_sizes(path: Path) -> dict[str, int]:
    sizes = {}
    for image in json.loads(path.read_text(encoding="utf-8")):
        for name in image.get("RepoTags") or []:
            sizes[name] = int(image["Size"])
    return sizes


def keep_sizes(desk: Desk, given: Path, sizes: dict[str, int], whole: bool) -> None:
    kept = desk.home / "runner" / "sizes.json"
    if given.resolve() == kept.resolve():
        return
    if not whole:
        print(f"{given} has not each size, so {kept} is not changed", file=sys.stderr)
        return
    listed = [{"RepoTags": [name], "Size": size} for name, size in sizes.items()]
    write_whole(kept, json.dumps(listed, indent=1) + "\n")


def started_jobs(desk: Desk) -> dict[str, list[Path]]:
    started: dict[str, list[Path]] = {}
    for kind in ("a", "b"):
        for path in desk.jobs(kind) if desk.job(kind).exists() else ():
            if (desk.home / "jobs" / path.stem).exists():
                started.setdefault(kind, []).append(path)
                continue
            text = f"{path.stem} has no job folder: the token gate reads no run of it"
            print(text, file=sys.stderr)
    return started
