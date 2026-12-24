import asyncio
import json
import random
import tempfile
import uuid
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any, cast

from midgame import _sim_agent, chat, play, stops
from midgame._sim_agent import Lab, freeze, make_pool, run_trial
from midgame._sim_fakes import MODEL, FakeClaude, Result, patched
from midgame._sim_quota import TalkProcess
from midgame.harbor_agent import MidgameAgent
from midgame.play import RECORD_FILE
from midgame.stops import NO_NUMBERS, NO_RESULT, SYNTHETIC, WRONG_SUM, Signs

TURNS = 14
CATEGORY = "reasoning_extraction"
TALK_KINDS = ("plain", "plain", "stop", "stop", "listed", "half", "no_numbers", "old", "reset")
ENDS = ("refusal", "late_refusal", "overloaded", "status", "other_model", "no_text", "cut")
AGENT_KINDS = ("clean", "stop", "wrong_stop", "no_numbers", "half", "old", "refusal", "overloaded")
STATES_TRIED = 6


def usage_of(inputs: list[int]) -> dict:
    total = sum(inputs)
    return {
        "input_tokens": total - total // 2,
        "cache_read_input_tokens": total // 2,
        "output_tokens": 5,
    }


def rows_of(inputs: list[int]) -> list[dict]:
    return [{"type": "message", **usage_of([count])} for count in inputs]


def answer(name: str, inputs: int | None, **words: Any) -> dict:
    message = {"model": MODEL, "id": name} | ({"usage": usage_of([inputs])} if inputs else {})
    return {"type": "assistant", "uuid": name, "message": message} | words


def result_of(usage: dict, total: int | None, **words: Any) -> dict:
    found = {"type": "result", "subtype": "success", "is_error": False, "result": "hello"}
    told = {} if total is None else {"safety_stops": total}
    return found | {"stop_reason": "end_turn", "usage": usage} | told | words


def declined_events(category: str | None, total: int | None) -> list[dict]:
    told = {} if category is None else {"api_refusal_category": category}
    message = {"model": SYNTHETIC, "stop_reason": "refusal", "usage": usage_of([0])}
    words = {"is_error": True, "stop_reason": "refusal", "result": "declined"}
    return [
        {"type": "system", "subtype": "model_refusal_no_fallback", **told},
        {"type": "assistant", "uuid": "s", "error": "invalid_request", "message": message},
        result_of(usage_of([0]), total, **words),
    ]


def failed_events(error: str | None, status: int, total: int | None) -> list[dict]:
    words = {"is_error": True, "api_error_status": status, "result": "failed"}
    message = {"model": SYNTHETIC, "stop_reason": "stop_sequence"}
    said = [{"type": "assistant", "uuid": "s", "error": error, "message": message}]
    return [*(said if error else []), result_of(usage_of([0]), total, **words)]


class Story:
    def __init__(self, rng: random.Random) -> None:
        self.rng = rng
        self.total = 0
        self.known: int | None = 0

    def told(self, count: int) -> int | None:
        before, self.total = self.known, self.total + count
        self.known = self.total
        return None if before is None else count

    def reply(self, kind: str, turn: int) -> tuple[list[dict], Signs]:
        count = {"plain": 0, "reset": 0}.get(kind, self.rng.randint(1, 2))
        first = self.rng.randint(100, 9000)
        inputs = [first] * (count + 1)
        usage, says = usage_of(inputs), [answer(f"m{turn}", None)]
        if kind == "old":
            self.known, self.total = None, self.total + count
            return [*says, result_of(usage, None)], Signs(requests_unknown=NO_NUMBERS)
        if kind == "reset":
            seen = None if self.known is None or self.total else 0
            self.total = self.known = 0
        else:
            seen = self.told(count)
        if kind == "listed":
            says = [answer(f"m{turn}-{part}", first) for part in range(count + 1)]
        elif kind == "half":
            usage["iterations"] = rows_of(inputs[:1])
            says = [answer(f"m{turn}", first)]
        elif kind != "no_numbers":
            usage["iterations"] = rows_of(inputs)
        events = [*says, result_of(usage, self.total)]
        if kind in ("half", "no_numbers"):
            return events, Signs(seen, requests_unknown=WRONG_SUM if kind == "half" else NO_NUMBERS)
        return events, Signs(seen, False, None, count + 1, first, None)

    def end(self, kind: str) -> tuple[list[dict], dict]:
        refused = kind in ("refusal", "late_refusal")
        category = CATEGORY if kind == "refusal" else None
        seen = None if kind == "cut" else self.told(refused * self.rng.randint(1, 2))
        reason = NO_RESULT if kind == "cut" else NO_NUMBERS
        signs = Signs(seen, refused, category, requests_unknown=reason)
        words = {"other_model": ("bad_reply", None, None), "no_text": ("bad_reply", None, None)}
        words |= {"cut": ("no_result", None, None), "status": ("service_error", None, 529)}
        words |= {"overloaded": ("service_error", "overloaded", 529)}
        name, error, status = words.get(kind, ("refusal", "invalid_request", None))
        events = failed_events("overloaded" if kind == "overloaded" else None, 529, self.total)
        if refused:
            events = declined_events(category, self.total)
        if kind == "other_model":
            other = {"type": "assistant", "uuid": "o", "message": {"model": "claude-other-1"}}
            events = [other, result_of(usage_of([0]), self.total)]
        if kind == "no_text":
            events = [answer("e", None), result_of(usage_of([0]), self.total, result=" ")]
        ending = {"kind": name, "error": error, "api_error_status": status, "signs": asdict(signs)}
        return ([] if kind == "cut" else events), ending


class CutProcess(TalkProcess):
    async def readline(self) -> bytes:
        return await super().readline() if self.events else b""


def check_talk(result: Result) -> None:
    for part, last in enumerate(ENDS):
        rng = random.Random(f"midgame-stops/{result.seed}/{part}")
        story, process = Story(rng), CutProcess([])
        talk = chat.ClaudeChat(MODEL, "s", session=str(uuid.UUID(int=part)), branch=None)
        talk.process = cast(Any, process)
        kinds = [rng.choice(TALK_KINDS) for _ in range(rng.randrange(TURNS))]
        for turn, kind in enumerate(kinds):
            events, wanted = story.reply(kind, turn)
            process.events += events
            signs = asyncio.run(talk.ask("go on")).signs
            case = (kinds[: turn + 1], signs, wanted)
            result.require("stops.talk", "each_reply_has_its_own_stops", signs == wanted, case)
            result.require("stops.talk", "a_good_reply_is_no_failure", not talk.failed, case)
        events, ending = story.end(last)
        process.events += events
        try:
            asyncio.run(talk.ask("go on"))
            good = False
        except chat.ChatError:
            good = talk.failed and talk.watch.ending() == ending
        case = (kinds, last, talk.watch.ending(), ending)
        result.require("stops.talk", "a_refusal_is_told_apart", good, case)
        result.scenarios += 1


def changed_result(kind: str) -> Callable[..., None]:
    def result_event(self: FakeClaude, text: str, tokens: int, *, failed: bool = False) -> None:
        assert not failed
        stopped = self.trial.asked == 1 and kind not in ("clean", "old")
        first = tokens + 7 * (kind == "wrong_stop")
        inputs = [first, first] if stopped else [tokens]
        usage = usage_of(inputs)
        if kind == "half":
            usage["iterations"] = rows_of(inputs[-1:])
        elif kind not in ("old", "no_numbers"):
            usage["iterations"] = rows_of(inputs)
        told = None if kind == "old" else int(kind != "clean")
        self.emit(result_of(usage, told, result=text))
        self.trial.replies += 1

    return result_event


async def refuses(self: FakeClaude, _text: str) -> None:
    for event in declined_events(CATEGORY, 2):
        self.emit(event)


async def fails(self: FakeClaude, _text: str) -> None:
    for event in failed_events("overloaded", 529, 0):
        self.emit(event)


def without_faults(lab: Lab) -> None:
    make = lab.new_trial

    def new_trial(*words: Any) -> Any:
        trial = make(*words)
        trial.fault = ""
        return trial

    cast(Any, lab).new_trial = new_trial


def wanted_end(kind: str, move: str, option: bool) -> dict:
    ends = {"refusal": "refusal", "overloaded": "service_error"}
    stopped = {"clean": False, "overloaded": False, "old": None}.get(kind, True)
    found = {"ending": ends.get(kind), "first_reply_stopped": stopped, "check": None}
    if move == "keep" and kind not in ends:
        numbers = kind not in ("no_numbers", "half", "old")
        reason = {"half": WRONG_SUM}.get(kind, NO_NUMBERS) if option and not numbers else None
        good = kind in ("clean", "old") or (kind == "stop" and option)
        found["check"] = ("first_request" if option and numbers else "total", good, reason)
    failed = kind in ends or (found["check"] is not None and not found["check"][1])
    return found | {"error": failed}


def check_move(lab: Lab, state: Path, move: str, kind: str, option: bool) -> tuple[dict, dict]:
    changes = {"refusal": refuses, "overloaded": fails}
    change = (FakeClaude, "answer", changes[kind]) if kind in changes else None
    change = change or (FakeClaude, "result_event", changed_result(kind))
    words = {"steps_max": 6, "resume": move == "keep"}
    words |= {"first_request_check": True} if option else {}
    job = lab.root / "jobs" / f"stops-{lab.trials}"
    with patched(change):
        run_trial(lab, job, state, {"model_name": MODEL, "kwargs": words}, move)
    path = next(job.glob(f"*/agent/{RECORD_FILE}"))
    record, told = (
        json.loads(path.read_text()),
        json.loads((path.parents[1] / "result.json").read_text()),
    )
    check = record["token_check"]
    found = {
        "ending": (record["ending"] or {}).get("kind"),
        "first_reply_stopped": record["first_reply_stopped"],
        "check": check and (check["mode"], check["good"], check["reason"]),
        "error": told["exception_info"] is not None,
    }
    return found, wanted_end(kind, move, option)


def check_moves(result: Result) -> None:
    calm = patched((_sim_agent, "FAULT_RATE", 0.0))
    with tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw, calm:
        lab = Lab(Result(result.seed), Path(raw).resolve())
        (lab.home / "empty").mkdir(parents=True)
        without_faults(lab)
        for _ in range(STATES_TRIED):
            moved, starts = freeze(lab, make_pool(lab))[1:]
            if moved:
                break
        assert moved, "the pool has no state"
        for kind in AGENT_KINDS:
            for option in (False, True):
                for move, state in (
                    ("keep", moved[0]),
                    ("clear", moved[0]),
                    ("restart", starts[0]),
                ):
                    found, wanted = check_move(lab, state, move, kind, option)
                    case = (kind, option, move, found, wanted)
                    name = f"the_record_tells_{'the_token_check' if move == 'keep' else 'a_stop'}"
                    result.require("stops.agent", name, found == wanted, case)
                    result.scenarios += 1


def check_options(result: Result) -> None:
    for value in ("false", 1, None):
        try:
            wrong = cast(Any, value)
            MidgameAgent(Path("/tmp/x/agent"), model_name=MODEL, first_request_check=wrong)
            good = False
        except ValueError:
            good = True
        result.require("stops.agent", "a_wrong_option_is_refused", good, value)


def stops_world(result: Result) -> None:
    check_talk(result)
    check_moves(result)
    check_options(result)


def zero_when_missing(value: Any) -> int:
    return value if type(value) is int else 0


def last_only(usage: Any) -> list[int | None]:
    rows = (usage or {}).get("iterations") or [usage]
    return [stops.input_of(rows[-1])]


def stops_cases(result: Result) -> None:
    own, apart = "each_reply_has_its_own_stops", "a_refusal_is_told_apart"
    first = "the_record_tells_the_token_check"
    total = (
        MidgameAgent,
        "check_tokens",
        lambda _self, call, wanted: stops.token_check(call.input_tokens, Signs(), wanted, False),
    )
    for bug, check, wanted in (
        ((stops, "count_of", zero_when_missing), check_talk, own),
        ((stops, "REFUSAL_EVENTS", ()), check_talk, apart),
        ((stops, "REST_EVENTS_MAX", 0), check_talk, apart),
        ((stops, "listed_inputs", last_only), check_talk, own),
        (total, check_moves, first),
        ((play, "was_stopped", lambda _: False), check_moves, "the_record_tells_a_stop"),
    ):
        planted = Result(result.seed)
        with patched(bug):
            check(planted)
        seen = {violation.invariant for violation in planted.violations}
        result.require("stops.planted", "a_planted_bug_is_caught", wanted in seen, (wanted, seen))
