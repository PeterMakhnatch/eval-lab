import asyncio
import json
import random
import tempfile
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

from midgame import chat, runner_jobs, screen_rows
from midgame._sim_fakes import MODEL, Result, patched
from midgame._sim_screen import SEED_STEP, FakeServer
from midgame._sim_screen_dry import run_dry
from midgame._sim_screen_ids import calm_world, run_act
from midgame._sim_screen_world import World
from midgame.runner_jobs import Jobs, RunPlaces
from midgame.screen_server import Server

NO_VALUE = "quota: no run showed a weekly value, the quota guard cannot work"
OLD_VALUE = "quota: the newest run showed no weekly value, the guard uses the last known value"
BEGIN = datetime(2026, 12, 24, 3, tzinfo=UTC)
TURNS, RUNS = 12, 6


class TalkProcess:
    def __init__(self, events: list[dict]) -> None:
        self.events = events
        self.stdin = self.stdout = self

    def write(self, _data: bytes) -> None:
        return None

    async def drain(self) -> None:
        return None

    async def readline(self) -> bytes:
        return (json.dumps(self.events.pop(0)) + "\n").encode()


def limit_event(windows: Any) -> dict:
    return {"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": windows}}


def quota_events(rng: random.Random) -> tuple[list[dict], float | None]:
    empty = (None, {}, {"five_hour": {"utilization": 0.2}}, {"seven_day": None})
    kinds = (*empty, {"seven_day": {}}, {"seven_day": {"utilization": None}})
    events, last = [], None
    for _ in range(rng.randrange(4)):
        if rng.random() < 0.3:
            last = rng.choice((0, 0.35, 0.85))
            events.append(limit_event({"seven_day": {"utilization": last}}))
        else:
            events.append(limit_event(rng.choice(kinds)))
    return events, last


def check_chat(result: Result) -> None:
    rng = random.Random(f"midgame-quota/{result.seed}")
    answer = {"type": "assistant", "uuid": "u", "message": {"model": MODEL}}
    end = {"type": "result", "subtype": "success", "result": "hello", "usage": {}}
    talk = chat.ClaudeChat(MODEL, "s", session=str(uuid.UUID(int=result.seed)), branch=None)
    process, wanted = TalkProcess([]), None
    talk.process = cast(Any, process)

    async def turns() -> None:
        nonlocal wanted
        for turn in range(TURNS):
            events, last = quota_events(rng)
            process.events += [*events, answer, end]
            await talk.ask("go on")
            wanted = wanted if last is None else last
            case = (turn, events, talk.quota_used, wanted)
            good = talk.quota_used == wanted
            result.require("quota.chat", "the_last_known_value_stays", good, case)

    asyncio.run(turns())
    result.scenarios += 1


def put_run(home: Path, run: int, metadata: dict | None) -> None:
    folder = home / "jobs" / f"st-{run % 2}" / f"a__{run:07d}"
    folder.mkdir(parents=True)
    started = (BEGIN + timedelta(minutes=run)).isoformat()
    found = {"started_at": started, "agent_result": {"metadata": metadata}}
    (folder / "result.json").write_text(json.dumps(found))


class GuardServer(Server):
    def __init__(self, places: RunPlaces):
        super().__init__(places)
        self.told: list[str] = []

    def say(self, text: str) -> None:
        self.told.append(text)

    def sleep(self, seconds: float) -> None:
        assert seconds > 0

    def disk_mb(self) -> int:
        return 99_999

    def memory_mb(self) -> int:
        return 99_999

    def harbor_runs(self) -> list[str]:
        return []


def check_runner_guard(result: Result) -> None:
    rng = random.Random(f"midgame-quota-guard/{result.seed}")
    values = [rng.choice((None, None, "failed", 0.0, 0.1, 0.77, 0.79)) for _ in range(RUNS)]
    for count in range(RUNS + 1):
        seen, blind = None, False
        with tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw:
            for run, value in enumerate(values[:count]):
                put_run(Path(raw), run, None if value == "failed" else {"quota_used": value})
                if value != "failed":
                    seen, blind = (seen if value is None else value), value is None
            places = RunPlaces(raw, "")
            server = GuardServer(places)
            jobs = Jobs(server, places, Path(raw), None)
            try:
                jobs.wait_guards()
                code = 0
            except runner_jobs.Stop as stop:
                code = stop.code
        line = NO_VALUE if seen is None else f"{OLD_VALUE}, {float(cast(float, seen)):.0%}"
        good = server.told == ([line] if blind else [])
        case = (values[:count], server.told, code)
        result.require("quota.guard", "a_run_without_a_value_is_told", good, case)
        good = code == (runner_jobs.QUOTA if seen == 0.79 else 0)
        result.require("quota.guard", "the_last_known_value_counts", good, case)
        result.scenarios += 1


def forget(world: World, chosen: Callable[[str], bool]) -> None:
    for path, text in world.files.items():
        found = json.loads(text) if path.endswith("/result.json") and chosen(path) else {}
        if (found.get("agent_result") or {}).get("metadata"):
            found["agent_result"]["metadata"]["quota_used"] = None
            world.files[path] = json.dumps(found)


def newest_folder(world: World) -> str:
    seen = []
    for path, text in world.files.items():
        found = json.loads(text) if path.endswith("/result.json") else {}
        if (found.get("agent_result") or {}).get("metadata"):
            when = datetime.fromisoformat(found["started_at"])
            seen.append((when, path.rsplit("/", 2)[0] + "/"))
    return max(seen)[1]


def check_screen_guard(result: Result) -> None:
    world = calm_world(result.seed * SEED_STEP, False)
    run_act(world, FakeServer(world))
    last = newest_folder(world)
    lines = run_dry(world, FakeServer(world))[1]
    good = not any("weekly value" in line for line in lines)
    result.require("quota.screen", "a_known_value_needs_no_word", good, lines[-3:])
    forget(world, lambda path: path.startswith(last))
    told = [line for line in run_dry(world, FakeServer(world))[1] if "weekly value" in line]
    good = len(told) == 1 and told[0].startswith(OLD_VALUE)
    result.require("quota.screen", "a_run_without_a_value_is_told", good, told)
    forget(world, lambda _: True)
    code, lines = run_dry(world, FakeServer(world))
    good = lines.count(NO_VALUE) == 1 and code == 0
    result.require("quota.screen", "no_value_is_its_own_state", good, lines[-4:])
    result.scenarios += 1


def quota_world(result: Result) -> None:
    check_chat(result)
    check_runner_guard(result)
    check_screen_guard(result)


def forgets(event: dict, _before: float | None) -> float:
    windows = event["rate_limit_info"].get("unifiedWindows") or {}
    return float((windows.get("seven_day") or {}).get("utilization") or 0)


def quota_cases(result: Result) -> None:
    bugs = (
        ((chat, "weekly_use", forgets), check_chat, "the_last_known_value_stays"),
        ((screen_rows, "shows_no_quota", lambda _: False), quota_world, "no_value_is_its_own"),
    )
    for bug, check, wanted in bugs:
        planted = Result(result.seed)
        with patched(bug):
            check(planted)
        seen = {violation.invariant for violation in planted.violations}
        good = any(name.startswith(wanted) for name in seen)
        result.require("quota.planted", "a_planted_bug_is_caught", good, seen)
