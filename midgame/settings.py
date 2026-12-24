import json
from pathlib import Path
from typing import Any

from midgame.export import refuse_private
from midgame.runs import dig, parse
from midgame.screen_sign import AGENT_KEY, DESIGN_KEY, SIGN_KEY, design_problem, sign_problem

BATCH_SIGN_KEY = "batch_start_sign"
AGENT_OPTIONS = ("strip_tags", "first_request_check")
RECORD_KEY = "settings"
RECORD_FILE = "tasks.json"
Settings = dict[str, Any]


def agent_problem(value: Any) -> str:
    usable = isinstance(value, dict) and value and set(value) <= {*AGENT_OPTIONS}
    if usable and all(isinstance(choice, bool) for choice in value.values()):
        return ""
    return f"{AGENT_KEY} is not usable: it needs true or false for {' or '.join(AGENT_OPTIONS)}"


def private_problem(sign: str, key: str) -> str:
    try:
        refuse_private(sign, (Path.home().name,))
    except ValueError as error:
        return f"{key} is not usable, an export with this text would be refused: {error}"
    return ""


def settings_problem(listing: Any) -> str:
    if not isinstance(listing, dict):
        return ""
    problem = agent_problem(listing[AGENT_KEY]) if AGENT_KEY in listing else ""
    if not problem and DESIGN_KEY in listing:
        problem = design_problem(listing[DESIGN_KEY], listing.get("screen_order"))
    if not problem and BATCH_SIGN_KEY in listing:
        problem = sign_problem(listing[BATCH_SIGN_KEY], BATCH_SIGN_KEY)
    signs = [key for key in (SIGN_KEY, BATCH_SIGN_KEY) if isinstance(listing.get(key), str)]
    problems = [problem, *(private_problem(listing[key], key) for key in signs)]
    return next(filter(None, problems), "")


def settings_of(listing: Any) -> Settings:
    problem = settings_problem(listing)
    if problem:
        raise ValueError(f"the allow-list: {problem}")
    if not isinstance(listing, dict):
        return {}
    return {key: listing[key] for key in (BATCH_SIGN_KEY, AGENT_KEY, DESIGN_KEY) if key in listing}


def set_agent(agent: dict, options: dict | None) -> dict:
    assert agent["kwargs"] and not set(agent["kwargs"]) & {*AGENT_OPTIONS}
    return {**agent, "kwargs": {**agent["kwargs"], **(options or {})}}


def check_agents(name: str, job: Any, settings: Settings) -> None:
    wanted = settings.get(AGENT_KEY, {})
    for agent in dig(job, "agents") or []:
        given = dig(agent, "kwargs") or {}
        found = {key: given[key] for key in AGENT_OPTIONS if key in given}
        if dig(agent, "name") != "nop" and found != wanted:
            text = f"has the agent settings {json.dumps(found)}, the test has {json.dumps(wanted)}"
            raise ValueError(f"the job file of {name} {text}")


def read_text(path: Path) -> str | None:
    return path.read_text(encoding="utf-8") if path.exists() else None


def recorded_settings(work: Path) -> Settings:
    return dig(parse(read_text(work / RECORD_FILE)), RECORD_KEY) or {}


def traces(work: Path) -> list[Path]:
    home = work.parent
    named = [(home, "st-*.json"), (home / "jobs", "st-*"), (work, "gates.json")]
    named += [(work, f"{head}-*") for head in ("choice", "draw", "export")]
    return [path for folder, form in named for path in sorted(folder.glob(form))]


def test_settings(experiment: Path, work: Path) -> Settings:
    listed = settings_of(parse(read_text(experiment / "allowlist.json")))
    if (work / RECORD_FILE).exists():
        kept = recorded_settings(work)
        changed = [key for key in {**kept, **listed} if kept.get(key) != listed.get(key)]
        if changed:
            values = f"{RECORD_FILE} names {json.dumps(kept)}, the allow-list {json.dumps(listed)}"
            raise ValueError(f"{changed[0]} is not the value that this test started with: {values}")
    elif found := traces(work):
        text = f"{found[0]} shows that the test began, but no {RECORD_FILE} names its settings"
        raise ValueError(f"{text}: bring {RECORD_FILE} back")
    return listed


def settings_lines(settings: Settings) -> list[str]:
    return [f"settings of the test: {json.dumps(settings)}"] if settings else []
