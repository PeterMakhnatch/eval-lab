import contextlib
import io
import json
import random
import tempfile
from pathlib import Path
from typing import Any

from midgame import driver, export, freeze, points
from midgame._sim_driver import play_finals
from midgame._sim_fakes import Result, patched
from midgame._sim_harbor import TOKENS, Harbor
from midgame.criteria import total_cost
from midgame.export import CALL_COUNTS, RESULT_COUNTS
from midgame.play import RECORD_FILE, START_FILE
from midgame.runs import Job
from midgame.screen_images import empty_state
from midgame.screen_listing import rows_digest
from midgame.screen_rows import make_row

CHECK: dict[str, Any] = {"agent_settings": {"first_request_check": True}}
FIRST = TOKENS[0]
LISTED_TWICE = "the numbers per request do not add up to the total"
BLIND = "no numbers per request"
BAND = 5
SCREENS_MAX = 50
Signs = dict[str, Any]


def read(path: Path) -> dict:
    return json.loads(path.read_text())


def signs_of(stops: int | None, requests: int | None, unknown: str | None) -> Signs:
    first = FIRST if requests else None
    told = {"stops": stops, "refused": False, "category": None, "requests": requests}
    return told | {"first_input_tokens": first, "requests_unknown": unknown}


REPLIES: dict[str, tuple[int, Signs | None, str]] = {
    "clean": (FIRST, signs_of(0, 1, None), ""),
    "two": (2 * FIRST, signs_of(0, 2, None), ""),
    "blind": (FIRST, signs_of(0, None, BLIND), "its first request is not known"),
    "zero": (FIRST, {**signs_of(0, 2, None), "first_input_tokens": 0}, "its first request is not"),
    "no_stops": (FIRST, signs_of(None, 1, None), ""),
    "old": (FIRST, None, ""),
    "stop": (2 * FIRST, signs_of(1, 2, None), "it had a safety stop"),
    "refused": (FIRST, {**signs_of(0, 1, None), "refused": True}, "it had a safety stop"),
    "unknown": (2 * FIRST, signs_of(0, None, LISTED_TWICE), "its first request is not known"),
    "no_signs": (FIRST, signs_of(None, None, BLIND), "its first request is not known"),
}
GOOD = [kind for kind, (_, _, problem) in REPLIES.items() if not problem]
KEEPS = {
    "clean": (FIRST, FIRST, "good"),
    "bad_stopped": (FIRST, 40, "bad"),
    "stop": (2 * FIRST, FIRST, "good"),
    "bad": (FIRST + 1, FIRST + 1, "bad"),
    "unknown": (2 * FIRST, 2 * FIRST, "unknown"),
}


class SignedHarbor(Harbor):
    def __init__(self, result: Result, root: Path, given: dict[str, Any]) -> None:
        super().__init__(result, root, 12)
        self.fault_rate, self.given = 0.0, given
        self.signs_rng = random.Random(f"midgame-first/{result.seed}")
        self.replies: dict[str, tuple[int, str]] = {}
        self.keeps: dict[str, str] = {}
        self.modes: dict[str, str] = {}
        self.kinds: list[str] = []
        self.wrong: str | None = None
        self.stopped: str | None = None
        path = self.experiment / "allowlist.json"
        path.write_text(json.dumps(json.loads(path.read_text()) | given))
        (self.experiment / "frozen.json").unlink()
        assert freeze.write(self.experiment) == []

    def trial(self, folder: Path, state: Path, agent: dict, rate: float) -> None:
        super().trial(folder, state, agent, rate)
        name, move = self.played[-1]["trial"], export.move_of(state.name, agent)
        path = folder / name / "agent" / RECORD_FILE
        if move == "pool":
            self.sign_pool(name, path)
        if move == "keep":
            self.sign_keep(name, path, state.name)

    def sign_pool(self, name: str, path: Path) -> None:
        record, why = json.loads(path.read_text()), ""
        for place, call in enumerate(record["calls"]):
            kind = self.signs_rng.choice([*REPLIES, *(GOOD * 4)])
            total, signs, problem = REPLIES[kind]
            call["input_tokens"] = total
            call |= {} if signs is None else {"signs": signs}
            why = problem if place == record["kept_step"] else why
        self.replies[name] = len(record["calls"]), why
        path.write_text(json.dumps(record))

    def sign_keep(self, name: str, path: Path, state: str) -> None:
        checks = bool(self.given)
        likely = ("clean", "stop", "unknown") if checks else ("clean", "clean", "unknown")
        kind = "bad" if state == self.wrong else self.signs_rng.choice(likely)
        if checks and state == self.stopped and "bad_stopped" not in self.kinds:
            kind = "bad_stopped"
        self.kinds.append(kind)
        total, seen, outcome = KEEPS[kind]
        if not checks:
            seen, outcome = total, "good" if total == FIRST else "bad"
        self.keeps[name] = outcome
        record = json.loads(path.read_text())
        record["calls"][0]["input_tokens"] = total
        mode = "first_request" if checks and outcome != "unknown" else "total"
        check = {"mode": mode, "wanted": FIRST, "seen": seen, "outcome": outcome}
        record["token_check"], self.modes[name] = check, mode
        path.write_text(json.dumps(record))
        if outcome == "good":
            return
        text = f"the restored chat has {seen} tokens, not {FIRST}"
        unknown = {"exception_type": "FirstRequestUnknownError"}
        unknown["exception_message"] = f"the first request is not known: {LISTED_TWICE}"
        error = {"exception_type": "ChatError", "exception_message": text}
        place = path.parent.parent / "result.json"
        result = json.loads(place.read_text())
        result["exception_info"] = unknown if outcome == "unknown" else error
        if kind == "bad_stopped":
            other = {"exception_type": "RuntimeError", "exception_message": "execution error"}
            result["exception_info"] = other
        place.write_text(json.dumps(result))

    def choose(self) -> list[str]:
        for _ in range(SCREENS_MAX):
            ledger = self.screen(BAND)
            if len(self.band) == BAND:
                break
        assert len(self.band) == BAND
        jobs: dict[str, list[dict]] = {}
        for row in map(json.loads, ledger.read_text().splitlines()):
            jobs.setdefault(row["job"], []).append(row)
        done = [{"name": job, "ledger_sha256": rows_digest(rows)} for job, rows in jobs.items()]
        state = empty_state(tuple(self.tasks), None, None) | {"jobs": done} | self.given
        ledger.with_name("state.json").write_text(json.dumps(state))
        self.expect("tasks", "--ledger", str(ledger))
        return self.band


def check_pool(lab: SignedHarbor, task: str) -> dict:
    require = lab.result.require
    lab.expect("pool", task)
    lab.play(lab.home / f"st-pool-{task}.json", 0.0)
    code, _, err = lab.run("draw", task)
    require("first.draw", "the_draw_ends", code == 0, err[-600:])
    drawn = json.loads((lab.home / "supervisor-test" / f"draw-{task}.json").read_text())
    mine = {name: row for name, row in lab.replies.items() if name.startswith(f"{task}__")}
    long_runs = {name: why for name, (replies, why) in mine.items() if replies >= 2}
    good = {name for name, why in long_runs.items() if not why}
    chosen = {moment["trial"] for moment in drawn["moments"]}
    fair = chosen <= good and bool(drawn["leaves"]) == (len(good) < 4)
    require("first.draw", "no_moment_before_a_stopped_reply", fair, (chosen, long_runs))
    lines = err.splitlines()
    said = all(
        any(line.startswith(f"{name}: ") and why in line for line in lines)
        for name, why in long_runs.items()
        if why
    )
    require("first.draw", "the_draw_names_each_left_run", said, err[-600:])
    for moment in drawn["moments"]:
        path = lab.home / "states-st" / moment["state"] / "environment" / START_FILE
        saved = json.loads(path.read_text())["next_input_tokens"]
        require("first.draw", "the_first_request_is_saved", saved == FIRST, (moment, saved))
    return drawn


def check_batch(lab: SignedHarbor, drawn: list[dict]) -> None:
    require, sizes = lab.result.require, ("gates", "--sizes", str(lab.sizes()))
    staying = {item["task"]: item for item in drawn if not item["leaves"]}
    lab.expect(*sizes)
    play_finals(lab, drawn)
    lab.expect(*sizes)
    lab.expect("batch", "a", "--fewer")
    lab.wrong = min(item["moments"][0]["state"] for item in staying.values())
    states = [Path(task["path"]).name for task in read(lab.home / "st-a.json")["tasks"]]
    others = [state for state in states if state[:7] != lab.wrong[:7] and state[-3:] != "-s0"]
    lab.stopped = others[0] if others else None
    lab.play(lab.home / "st-a.json", 0.0)
    lab.expect(*sizes)
    table = json.loads((lab.home / "supervisor-test" / "gates.json").read_text())
    rows = [row for row in export.job_rows(lab.home / "st-a.json") if row["move"] == "keep"]
    require("first.batch", "each_keep_run_is_read", {r["trial"] for r in rows} == {*lab.keeps})
    for task in staying:
        kinds = {lab.keeps[row["trial"]] for row in rows if row["task"] == task}
        wanted = "fail" if "bad" in kinds else "pass" if "good" in kinds else "unmeasured"
        good = table[task]["tokens"][0] == wanted
        require("first.batch", "only_a_wrong_count_fails_the_gate", good, (kinds, table[task]))
    for row in rows:
        outcome = lab.keeps[row["trial"]]
        good = row["graded"] == (outcome == "good")
        message = row["exception_type"] == "ChatError"
        good = good and row["token_check_failed"] == message == (outcome == "bad" and message)
        good = good and (row["first_input_tokens"] is None) == (outcome == "unknown")
        require("first.batch", "an_unknown_count_is_unmeasured", good, (outcome, row))
        told = {"outcome": outcome, "mode": lab.modes[row["trial"]]}
        good = row.get("token_check") == told
        require("first.batch", "each_run_tells_its_token_outcome", good, (told, row))
        good = row["input_tokens"] == TOKENS[0]
        require("first.batch", "the_cost_stays_the_total", good, row)


def check_graded_unknown(lab: SignedHarbor) -> None:
    names = sorted(name for name, outcome in lab.keeps.items() if outcome == "good")
    folder = lab.home / "jobs" / "st-a" / names[0]
    path = folder / "agent" / RECORD_FILE
    record = json.loads(path.read_text())
    record["token_check"]["outcome"] = "unknown"
    path.write_text(json.dumps(record))
    rows = export.job_rows(lab.home / "st-a.json")
    row = next(row for row in rows if row["trial"] == names[0])
    good = row["unmeasured_reason"] == "missing" and row["first_input_tokens"] is None
    lab.result.require("first.batch", "an_unknown_count_is_unmeasured", good, row)


def usage(calls: list[tuple], told: tuple | None) -> tuple[dict, dict]:
    record = {"steps": [], "calls": [dict(zip(CALL_COUNTS, call, strict=True)) for call in calls]}
    given = None if told is None else dict(zip(RESULT_COUNTS, told, strict=True))
    return {"agent_result": given}, record


def check_costs(result: Result) -> None:
    require, job = result.require, Job("screen-w01-a1", 1, 1, ("alpha",), 8)
    for calls, told, wanted in (
        ([(9, 5, 3), (20, 9, 1)], (29, 14, 4), (29, 14, 4)),
        ([(9, 5, 3), (20, 9, 1)], None, (29, 14, 4)),
        ([(-1, 0, 3)], (-1, 0, 3), None),
        ([(-1, 0, 3), (201, 0, 3)], (200, 0, 6), None),
        ([(-1, 0, 3), (201, 0, 3)], None, None),
        ([(9, 5, 3), (None, 0, 3)], (9, 5, 6), None),
        ([(9, 5, 3)], (9, -5, 3), None),
        ([(9.5, 5, 3)], (9.5, 5, 3), None),
        ([(9, 5, True)], (9, 5, 3), None),
    ):
        whole, record = usage(calls, told)
        spent = export.spent_tokens(whole, record)
        good = spent == ([None] * 3 if wanted is None else [*wanted])
        require("first.cost", "a_bad_count_is_no_number", good, (calls, told, spent))
        row = make_row(job, "alpha", "alpha__AAAAAAA", whole, record, False, True)
        counts = [row[f"{name}_tokens"] for name in ("input", "cache", "output")]
        seen = [None] * 3 if wanted is None or told is None else [*wanted]
        require("first.cost", "a_bad_count_is_no_number", counts == seen, (calls, counts))
        rows = [row, {**row, "input_tokens": 100, "cache_tokens": 0, "output_tokens": 0}]
        item = total_cost(rows, 5)
        unknown = f"{int(None in counts)} runs have no token count"
        require("first.cost", "a_bad_count_has_the_highest_price", unknown in item.text, item)
        result.scenarios += 1


def play_first(result: Result, given: dict[str, Any]) -> None:
    with (
        tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw,
        contextlib.redirect_stderr(io.StringIO()),
    ):
        lab = SignedHarbor(result, Path(raw).resolve(), given)
        before = len(result.violations)
        drawn = [check_pool(lab, task) for task in lab.choose()]
        if len(result.violations) == before and any(not item["leaves"] for item in drawn):
            check_batch(lab, drawn)
            if given:
                check_graded_unknown(lab)
        result.scenarios += lab.runs


def first_world(result: Result) -> None:
    check_costs(result)
    play_first(result, CHECK)
    play_first(result, {})


def total_count(record: dict, step: int) -> tuple[int, str]:
    return record["calls"][step]["input_tokens"], ""


def never_stopped(record: dict, step: int) -> tuple[int, str]:
    return record["calls"][step].get("signs", {}).get("first_input_tokens") or FIRST, ""


def first_cases(result: Result) -> None:
    unknown, gate = "an_unknown_count_is_unmeasured", "only_a_wrong_count_fails_the_gate"
    bugs = (
        ((points, "next_count", total_count), "the_first_request_is_saved"),
        ((driver, "gives_moment", lambda *_: True), "the_draw_ends"),
        ((points, "next_count", never_stopped), "no_moment_before_a_stopped_reply"),
        ((export, "checks_first", lambda _: False), gate),
        ((export, "checked_count", lambda record: record["token_check"]["seen"]), gate),
        ((export, "checked_count", lambda _: FIRST), unknown),
        ((export, "bad_usage", lambda *_: False), "a_bad_count_is_no_number"),
        ((export, "told_check", lambda *_: {}), "each_run_tells_its_token_outcome"),
    )
    for bug, wanted in bugs:
        planted = Result(result.seed)
        with patched(bug), contextlib.suppress(ValueError, AssertionError, OSError):
            check_costs(planted)
            play_first(planted, CHECK)
        seen = {violation.invariant for violation in planted.violations}
        result.require("first.planted", "a_planted_bug_is_caught", wanted in seen, (wanted, seen))
