import asyncio
import contextlib
import json
import random
import tempfile
import uuid
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

from midgame import chat, runner, runner_jobs, screen, screen_rows
from midgame._sim_fakes import MODEL, WEEKLY, Result, patched
from midgame._sim_runner import Test
from midgame._sim_screen import SEED_STEP, FakeServer
from midgame._sim_screen_dry import run_dry
from midgame._sim_screen_ids import calm_world, run_act
from midgame._sim_screen_world import World
from midgame.runner_jobs import Jobs, RunPlaces
from midgame.screen_server import Server

KNOWN_USE = chat.weekly_use
WEEK = ("rate_limit_info", "unifiedWindows", "seven_day", "utilization")
NEW_VALUE, OLD_STAYS = "a_new_value_is_read", "the_last_known_value_stays"
NO_VALUE = "quota: no run showed a weekly value, the quota guard cannot work"
OLD_VALUE = "quota: the newest run showed no weekly value, the guard uses the last known value"
LOST_VALUE = (
    "quota: a run without a readable result can be the newest, it showed no weekly value,"
    " the guard uses the last known value"
)
LOST = ("missing", "broken", "undated")
Timed = tuple[str, int, int, float | None, str]
ORDERS = 40
CUT: list[Timed] = [("st-a", 0, 10, 0.8, ""), ("st-a", 3, 6, 0.7, "")]
BEGIN = datetime(2026, 12, 24, 3, tzinfo=UTC)
REAL_QUOTA, REAL_READ = screen_rows.newest_quota, screen_rows.read_quota
REAL_JOB = screen_rows.job_readings
REAL_DRY = screen.Screen.dry_run
TURNS, RUNS, WORLDS = 12, 6, 10
NOP, NO_RESULT = {"nop": True}, {"no result": True}
BLIND: tuple[dict | None, ...] = ({"quota_used": None}, None, {}, NO_RESULT)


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
    texts = [{"seven_day": {"utilization": text}} for text in ("", "high", "85%", "nan", "inf")]
    kinds = (*empty, {"seven_day": {}}, {"seven_day": {"utilization": None}}, *texts)
    events, last = [], None
    for _ in range(rng.randrange(4)):
        if rng.random() < 0.3:
            last = rng.choice((0, 0.35, 0.85))
            told = rng.choice((last, str(last)))
            events.append(limit_event({"seven_day": {"utilization": told}}))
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
            if turn == 0:
                events, last = [limit_event({"seven_day": {"utilization": "0.35"}})], 0.35
            process.events += [*events, answer, end]
            await talk.ask("go on")
            wanted = wanted if last is None else last
            case = (turn, events, talk.quota_used, wanted)
            good = talk.quota_used == wanted
            told = str(chat.dig(events[-1], *WEEK)) if events else ""
            name = NEW_VALUE if last is not None and told == str(last) else OLD_STAYS
            result.require("quota.chat", name, good, case)

    asyncio.run(turns())
    result.scenarios += 1


def put_run(home: Path, run: int, metadata: dict | None) -> None:
    folder = home / "jobs" / f"st-{run % 2}" / f"a__{run:07d}"
    folder.mkdir(parents=True)
    started = (BEGIN + timedelta(minutes=run)).isoformat()
    agent = {"name": "nop"} if metadata == NOP else {"name": None}
    known = {"metadata": None} if metadata == NOP else {"metadata": metadata}
    result = {} if metadata == NO_RESULT else {"agent_result": known}
    found = {"started_at": started, "config": {"agent": agent}} | result
    (folder / "result.json").write_text(json.dumps(found))


class GuardServer(Server):
    def __init__(self, places: RunPlaces, during: list[dict | None] | None = None):
        super().__init__(places)
        self.told: list[str] = []
        self.during = during or []
        self.seen = 0

    def say(self, text: str) -> None:
        self.told.append(text)

    def sleep(self, seconds: float) -> None:
        assert seconds > 0
        put_run(Path(self.places.home), 100 + self.seen, self.during[self.seen])
        self.seen += 1

    def disk_mb(self) -> int:
        return 99_999

    def memory_mb(self) -> int:
        return 99_999

    def harbor_runs(self) -> list[str]:
        return ["st-x"] if self.seen < len(self.during) else []


def line_after(runs: list[dict | None]) -> tuple[str, float | None]:
    asked = [run for run in runs if run != NOP]
    known = [run["quota_used"] for run in asked if run is not None and run not in BLIND]
    if not known:
        return NO_VALUE, None
    return (f"{OLD_VALUE}, {float(known[-1]):.0%}" if asked[-1] in BLIND else ""), known[-1]


def guard(
    raw: str, before: list[dict | None], during: list[dict | None], since: datetime | None = None
) -> tuple[int, list[str]]:
    for run, metadata in enumerate(before):
        put_run(Path(raw), run, metadata)
    places = RunPlaces(raw, "")
    server = GuardServer(places, during)
    try:
        Jobs(server, places, Path(raw), since).wait_guards()
    except runner_jobs.Stop as stop:
        return stop.code, server.told
    return 0, server.told


def check_runner_guard(result: Result) -> None:
    rng = random.Random(f"midgame-quota-guard/{result.seed}")
    values = (0.0, 0.1, 0.77, 0.79)
    kinds = (*BLIND, NOP, *({"quota_used": value} for value in values))
    runs = [rng.choice(kinds) for _ in range(RUNS)]
    for count in range(RUNS + 1):
        with tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw:
            code, told = guard(raw, runs[:count], [])
        line, seen = line_after(runs[:count])
        case = (runs[:count], told, code)
        good = told == ([line] if line else [])
        result.require("quota.guard", "a_run_without_a_value_is_told", good, case)
        good = code == (runner_jobs.QUOTA if seen == 0.79 else 0)
        result.require("quota.guard", "the_last_known_value_counts", good, case)
        result.scenarios += 1
    with tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw:
        late = BEGIN + timedelta(days=1)
        code, told = guard(raw, [{"quota_used": 0.79}, {"quota_used": 0.1}], [], late)
    good = (code, told) == (0, [NO_VALUE])
    result.require("quota.guard", "a_run_without_a_value_is_told", good, (late, code, told))


def put_timed(home: Path, runs: list[Timed]) -> None:
    for number, (job, begin, end, value, kind) in enumerate(runs):
        folder = home / "jobs" / job / f"a__{number:07d}"
        folder.mkdir(parents=True)
        times = {"started_at": begin, "finished_at": end}
        when = {key: (BEGIN + timedelta(minutes=at)).isoformat() for key, at in times.items()}
        if kind == "undated":
            when.pop("started_at")
        found = when | {"agent_result": {"metadata": {"quota_used": value}}}
        text = json.dumps(found)
        if kind != "missing":
            (folder / "result.json").write_text(text[:40] if kind == "broken" else text)


def told_truth(runs: list[Timed], since: int) -> tuple[float | None, str]:
    dated = [run for run in runs if run[4] == ""]
    ends = {job: max(run[2] for run in dated if run[0] == job) for job in {run[0] for run in dated}}
    begun = {job: max(run[1] for run in dated if run[0] == job) for job in ends}
    dated = [run for run in dated if run[2] >= since]
    known = [run for run in dated if run[3] is not None]
    if not known:
        return None, NO_VALUE
    last = max(known, key=lambda run: (run[2], run[3], run[1]))
    text = ""
    for job, begin, end, value, kind in runs:
        late = job not in ends or ends[job] >= last[2] or begun[job] >= last[1]
        if kind and late and (job not in ends or ends[job] >= since):
            return last[3], f"{LOST_VALUE}, {last[3]:.0%}"
        if not kind and value is None and end >= since and (end >= last[2] or begin >= last[1]):
            text = f"{OLD_VALUE}, {last[3]:.0%}"
    return last[3], text


def check_order(result: Result) -> None:
    rng = random.Random(f"midgame-quota-order/{result.seed}")
    lost = [("st-a", 0, 5, 0.6, ""), ("pool", 9, 12, 0.7, "")]
    cases: list[list[Timed]] = [[lost[0], ("st-b", 9, 12, 0.7, kind)] for kind in LOST]
    cases += [[("pool", 0, 3, 0.5, kind), ("pool", 0, 3, 0.5, ""), lost[1]] for kind in LOST]
    cases += [
        [("st-a", 0, 10, 0.8, ""), ("st-a", 1, 5, 0.7, "")],
        [("st-a", 3, 5, 0.7, ""), ("st-a", 3, 4, None, "")],
        [("st-a", 0, 5, 0.6, ""), ("st-b", 9, 12, 0.0, "")],
    ]
    for _ in range(ORDERS):
        runs: list[Timed] = []
        for place, job in enumerate(rng.sample(("st-a", "st-b", "pool", "x"), 3)):
            for _ in range(rng.randrange(4)):
                begin = place * 4 + rng.randrange(6)
                value = rng.choice((None, 0.0, 0.3, 0.77, 0.79))
                kind = rng.choice(("", "", "", "", "", *LOST))
                runs.append((job, begin, begin + rng.randrange(6), value, kind))
        cases.append(runs)
    timed = [(runs, rng.randrange(14)) for runs in cases]
    timed += [(CUT, since) for since in (0, 2, 6, 10, 11)] + [(runs, 0) for runs in cases]
    for runs, since in timed:
        with tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw:
            put_timed(Path(raw), runs)
            (Path(raw) / "jobs" / "st-b" / "logs").mkdir(parents=True)
            cut = BEGIN + timedelta(minutes=since) if since else None
            code, told = guard(raw, [], [], cut)
        value, text = told_truth(runs, since)
        case = (runs, since, code, told, value, text)
        good = code == (runner_jobs.QUOTA if (value or 0) >= 0.78 else 0)
        result.require("quota.order", "the_last_end_counts", good, case)
        good = told == ([text] if text else [])
        result.require("quota.order", "each_doubt_is_told", good, case)
        result.scenarios += 1


def check_wait(result: Result) -> None:
    rng = random.Random(f"midgame-quota-wait/{result.seed}")
    kinds = (*BLIND, NOP, {"quota_used": 0.0}, {"quota_used": 0.5})
    starts: tuple[list[dict | None], ...] = ([], [{"quota_used": 0.3}], [None])
    known = {"quota_used": 0.5}
    for before in starts:
        for blind in BLIND:
            during = [*(rng.choice(kinds) for _ in range(RUNS)), known, NOP, known, blind]
            polls = [line_after([*before, *during[:turn]])[0] for turn in range(len(during) + 1)]
            wanted = [
                line
                for old, line in zip(["", *polls], polls, strict=False)
                if line not in ("", old)
            ]
            with tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw:
                code, told = guard(raw, before, during)
            told = [line for line in told if not line.startswith("wait ")]
            case = (before, during, told, wanted)
            good = code == 0 and told == wanted
            result.require("quota.wait", "a_lost_value_is_told_in_the_wait", good, case)
            result.scenarios += 1


def check_last_job(result: Result) -> None:
    with tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw:
        test = Test(result, Path(raw).resolve() / "run", "plain", 0.0)
        test.play()
        paths = [*test.lab.home.glob("jobs/*/*/result.json")]
        found = {path: json.loads(path.read_text()) for path in paths}
        paths = [path for path in paths if found[path]["config"]["agent"].get("name") != "nop"]
        paths.sort(key=lambda path: found[path]["started_at"])
        for path in paths:
            found[path]["agent_result"]["metadata"] = {"quota_used": 0.4}
            path.write_text(json.dumps(found[path]))
        for changed, wanted in (([], []), (paths[-1:], [f"{OLD_VALUE}, 40%"]), (paths, [NO_VALUE])):
            for path in changed:
                found[path]["agent_result"]["metadata"] = {}
                path.write_text(json.dumps(found[path]))
            said = len(test.world.output)
            code, told = test.start(), test.world.output[said:]
            lines = [line for line in told if WEEKLY in line]
            good = code == screen.DONE and lines == wanted and told[-1] == runner.READY
            result.require("quota.ready", "the_last_job_is_told", good, (code, told[-3:]))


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


class WholeServer(FakeServer):
    def do_launch(self, job: str) -> None:
        super().do_launch(job)
        process = self.world.processes[job]
        for trial in process.trials:
            trial.end = min(trial.end, process.end - timedelta(minutes=1))


def check_screen_guard(result: Result) -> None:
    world = calm_world(result.seed * SEED_STEP, False)
    run_act(world, WholeServer(world))
    last = newest_folder(world)
    code, lines = run_dry(world, WholeServer(world))
    good = code == screen.DONE and not any(WEEKLY in line for line in lines)
    result.require("quota.screen", "a_known_value_needs_no_word", good, (code, lines[-3:]))
    forget(world, lambda path: path.startswith(last))
    code, lines = run_dry(world, WholeServer(world))
    told = [line for line in lines if WEEKLY in line]
    good = code == screen.DONE and len(told) == 1 and told[0].startswith(OLD_VALUE)
    result.require("quota.screen", "a_run_without_a_value_is_told", good, (code, told))
    forget(world, lambda _: True)
    code, lines = run_dry(world, WholeServer(world))
    good = lines.count(NO_VALUE) == 1 and code == 0
    result.require("quota.screen", "no_value_is_its_own_state", good, lines[-4:])
    result.scenarios += 1


def last_job(seed: int) -> tuple[str, int]:
    world = calm_world(seed, False)
    run_act(world, WholeServer(world))
    rows = map(json.loads, world.files[world.places.ledger].splitlines())
    begun = [row for row in rows if row["started_utc"] is not None]
    last = max(begun, key=lambda row: row["started_utc"])["job"]
    alone = all(row["job"] == last or row["quota_used"] is None for row in begun)
    names = [config["job_name"] for config in world.truth.launches]
    return "" if alone else last, len(names) - names.index(last)


def check_screen_waits(result: Result) -> None:
    seeds = [result.seed * SEED_STEP + turn for turn in range(WORLDS)]
    found = [(seed, *last_job(seed)) for seed in seeds]
    seed, last, late = next(world for world in found if world[1])
    for name in (last, ""):
        world, real = calm_world(seed, False), World.result

        def lost(self: World, trial: Any, real: Any = real, name: str = name) -> dict:
            found = real(self, trial)
            if name in ("", trial.job):
                found["agent_result"]["metadata"].pop("quota_used")
                trial.quota = None
            return found

        with patched((World, "result", lost)):
            code, text = run_act(world, WholeServer(world))
        lines = text.splitlines()
        told = [line for line in lines if WEEKLY in line]
        end = lines.index("the screen is complete") if "the screen is complete" in lines else 0
        starts = len(world.truth.launches)
        waits = late if name else starts
        old = told[: waits - 1]
        good = code == screen.DONE and len(told) == waits
        good = good and all(line.startswith(OLD_VALUE) for line in old)
        good = good and lines[end - 1].startswith(OLD_VALUE)
        result.require("quota.screen", "each_blind_wait_is_told", good, (name, starts, late, told))
        result.scenarios += 1


def quota_world(result: Result) -> None:
    check_chat(result)
    check_runner_guard(result)
    check_wait(result)
    check_order(result)
    check_last_job(result)
    check_screen_guard(result)
    check_screen_waits(result)


def forgets(event: dict, _before: float | None) -> float | None:
    return KNOWN_USE(event, None)


def reads_no_text(event: dict, before: float | None) -> float | None:
    told = chat.number(chat.dig(event, *WEEK))
    return before if told is None else float(told)


def needs_a_null(rows: list, since: Any) -> Any:
    seen = [reading for reading in rows if reading.value is not None]
    return REAL_QUOTA(seen, since) if seen else screen_rows.Quota(None, "")


def skips_the_lost(server: Any, places: Any, job: str) -> Any:
    return [reading for reading in REAL_JOB(server, places, job) if reading.whole]


def cuts_by_the_start(readings: list, since: Any) -> Any:
    return REAL_QUOTA([one for one in readings if since is None or one.begin >= since], None)


def by_the_start(readings: list, since: Any) -> Any:
    return REAL_QUOTA([replace(reading, end=reading.begin) for reading in readings], since)


def always_known(server: Any, places: Any, since: Any) -> Any:
    return screen_rows.Quota(REAL_READ(server, places, since).value, "")


def ends_with_2(self: Any) -> int:
    return max(REAL_DRY(self), screen.SETUP)


def quota_cases(result: Result) -> None:
    waits, screens, dry = check_wait, check_screen_waits, check_screen_guard
    bugs = (
        ((chat, "weekly_use", forgets), check_chat, OLD_STAYS, NEW_VALUE),
        ((chat, "weekly_use", reads_no_text), check_chat, NEW_VALUE, ""),
        ((screen_rows, "newest_quota", needs_a_null), quota_world, "no_value_is_its_own_state", ""),
        ((runner_jobs, "read_quota", always_known), waits, "a_lost_value_is_told_in_the_wait", ""),
        ((runner, "read_quota", always_known), check_last_job, "the_last_job_is_told", ""),
        ((screen, "read_quota", always_known), screens, "each_blind_wait_is_told", ""),
        (
            (screen_rows, "asks_no_model", lambda _: False),
            waits,
            "a_lost_value_is_told_in_the_wait",
            "",
        ),
        ((screen.Screen, "last_blind", lambda _: ""), screens, "each_blind_wait_is_told", ""),
        ((screen_rows, "job_readings", skips_the_lost), check_order, "each_doubt_is_told", ""),
        ((screen_rows, "newest_quota", by_the_start), check_order, "the_last_end_counts", ""),
        ((screen_rows, "newest_quota", by_the_start), check_order, "each_doubt_is_told", ""),
        ((screen_rows, "newest_quota", cuts_by_the_start), check_order, "the_last_end_counts", ""),
        ((screen.Screen, "dry_run", ends_with_2), dry, "a_known_value_needs_no_word", ""),
        ((screen.Screen, "dry_run", ends_with_2), dry, "a_run_without_a_value_is_told", ""),
    )
    for bug, check, wanted, other in bugs:
        planted = Result(result.seed)
        with patched(bug), contextlib.suppress(AssertionError, IndexError, KeyError):
            check(planted)
        seen = {violation.invariant for violation in planted.violations}
        good = wanted in seen and other not in seen
        result.require("quota.planted", "a_planted_bug_is_caught", good, (wanted, seen))
