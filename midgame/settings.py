import json
from pathlib import Path
from typing import Any

from midgame.export import refuse_private
from midgame.runs import dig, parse
from midgame.screen_sign import sign_problem

BATCH_SIGN_KEY = "batch_start_sign"
RECORD_KEY = "settings"
RECORD_FILE = "tasks.json"
Settings = dict[str, Any]


def settings_problem(listing: Any) -> str:
    if not isinstance(listing, dict) or BATCH_SIGN_KEY not in listing:
        return ""
    problem = sign_problem(listing[BATCH_SIGN_KEY], BATCH_SIGN_KEY)
    if problem:
        return problem
    try:
        refuse_private(listing[BATCH_SIGN_KEY], ())
    except ValueError as error:
        return f"{BATCH_SIGN_KEY} is not usable, each export would be refused: {error}"
    return ""


def settings_of(listing: Any) -> Settings:
    problem = settings_problem(listing)
    if problem:
        raise ValueError(f"the allow-list: {problem}")
    if not isinstance(listing, dict):
        return {}
    return {key: listing[key] for key in (BATCH_SIGN_KEY,) if key in listing}


def read_text(path: Path) -> str | None:
    return path.read_text(encoding="utf-8") if path.exists() else None


def recorded_settings(work: Path) -> Settings:
    return dig(parse(read_text(work / RECORD_FILE)), RECORD_KEY) or {}


def test_settings(experiment: Path, work: Path) -> Settings:
    listed = settings_of(parse(read_text(experiment / "allowlist.json")))
    if (work / RECORD_FILE).exists():
        kept = recorded_settings(work)
        changed = [key for key in {**kept, **listed} if kept.get(key) != listed.get(key)]
        if changed:
            values = f"{RECORD_FILE} names {json.dumps(kept)}, the allow-list {json.dumps(listed)}"
            raise ValueError(f"{changed[0]} is not the value that this test started with: {values}")
    elif listed and any(work.parent.glob("st-*.json")):
        text = f"the test has jobs, but no {RECORD_FILE} names its settings"
        raise ValueError(f"{text}: bring {RECORD_FILE} back")
    return listed


def settings_lines(settings: Settings) -> list[str]:
    return [f"settings of the test: {json.dumps(settings)}"] if settings else []
