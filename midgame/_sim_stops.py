import asyncio
import contextlib
import json
import random
import tempfile
import uuid
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any, cast

from midgame import _sim_agent, chat, harbor_agent, play, stops
from midgame._sim_agent import Lab, freeze, make_pool, run_trial
from midgame._sim_fakes import MODEL, FakeClaude, Result, patched
from midgame._sim_quota import TalkProcess
from midgame.harbor_agent import MidgameAgent
from midgame.play import RECORD_FILE, START_FILE
from midgame.stops import (
    CONFLICT,
    NO_NUMBERS,
    NO_RESULT,
    NOT_USABLE,
    SYNTHETIC,
    WRONG_SUM,
    Signs,
    first_request_count,
)

TURNS = 14
CATEGORY = "reasoning_extraction"
TALK_KINDS = (
    *("plain", "plain", "stop", "stop", "listed", "part_listed", "half", "no_numbers", "old"),
    *("reset", "turned", "one_and_two", "hidden_stop", "no_usage"),
)
ENDS = (
    *("refusal", "late_refusal", "overloaded", "status", "other_model", "no_text", "cut"),
    *("fallback_then_overloaded", "refusal_then_error", "refusal_then_success", "refusal_text"),
    "broken_rest",
)
AGENT_KINDS = (
    *("clean", "stop", "wrong_stop", "last_fits", "no_numbers", "sum_fits", "half", "turned"),
    *("old", "one", "one_wrong", "negative", "refusal", "overloaded", "refusal_text"),
)
UNKNOWN = {
    **dict.fromkeys(("no_numbers", "sum_fits", "old", "one_wrong", "negative"), NO_NUMBERS),
    **{"half": WRONG_SUM, "turned": CONFLICT},
}
ENDINGS = {"refusal": "refusal", "refusal_text": "refusal", "overloaded": "service_error"}
PROBLEMS = {
    "bad": "the restored chat has",
    "unknown": "the first request is not known",
    "failed": "<synthetic> answered, not",
}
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
        one = kind in ("plain", "reset", "one_and_two", "hidden_stop")
        count = 0 if one else self.rng.randint(1, 2)
        first = self.rng.randint(100, 9000)
        inputs = [first + 20 * part for part in range(count + 1)]
        usage, says = usage_of(inputs), [answer(f"m{turn}", None)]
        each = [answer(f"m{turn}-{part}", size) for part, size in enumerate(inputs)]
        if kind == "old":
            self.known, self.total = None, self.total + count
            return [*says, result_of(usage, None)], Signs(requests_unknown=NO_NUMBERS)
        if kind == "reset":
            seen = None if self.known is None or self.total else 0
            self.total = self.known = 0
        else:
            seen = self.told(1 if kind == "hidden_stop" else count)
        if kind not in ("listed", "half", "no_numbers", "no_usage"):
            usage["iterations"] = rows_of(inputs)
        if kind == "half":
            usage["iterations"] = rows_of(inputs[:1])
        says = {"listed": each, "part_listed": each[-1:], "half": each[:1]}.get(kind, says)
        if kind == "turned":
            says = each[::-1]
        if kind == "one_and_two":
            says = [answer(f"m{turn}-{part}", part * 10 + 40) for part in range(2)]
        if kind == "no_usage":
            says = [answer(f"m{turn}-{part}", None) for part in range(count + 1)]
        reasons: dict[str, str | None] = {
            "half": WRONG_SUM,
            "no_numbers": NO_NUMBERS,
            "no_usage": NOT_USABLE,
        }
        reasons |= dict.fromkeys(("turned", "one_and_two"), CONFLICT)
        reasons |= {"hidden_stop": CONFLICT if seen else None}
        events = [*says, result_of(usage, self.total)]
        if reasons.get(kind):
            return events, Signs(seen, requests_unknown=reasons[kind])
        return events, Signs(seen, False, None, count + 1, first, None)

    def end(self, kind: str) -> tuple[list[dict], dict]:
        refused = "refusal" in kind
        ended = kind not in ("cut", "broken_rest")
        category = CATEGORY if kind == "refusal" else None
        seen = self.told(refused * self.rng.randint(1, 2)) if ended else None
        reason = NO_NUMBERS if ended else NO_RESULT
        signs = Signs(seen, refused, category, requests_unknown=reason)
        name, error, status = END_WORDS.get(kind, ("refusal", None, None))
        ending = {"kind": name, "error": error, "api_error_status": status, "signs": asdict(signs)}
        return end_events(kind, category, self.total), ending


END_WORDS = {
    "refusal": ("refusal", "invalid_request", None),
    "refusal_then_success": ("refusal", "invalid_request", None),
    "other_model": ("bad_reply", None, None),
    "no_text": ("bad_reply", None, None),
    "cut": ("no_result", None, None),
    "broken_rest": ("no_result", None, None),
    "status": ("service_error", None, 529),
    "overloaded": ("service_error", "overloaded", 529),
    "fallback_then_overloaded": ("service_error", "overloaded", 529),
}


def end_events(kind: str, category: str | None, total: int) -> list[dict]:
    none, declines = usage_of([0]), {"stop_reason": "refusal"}
    other = {"type": "assistant", "uuid": "o", "message": {"model": "claude-other-1"}}
    stopped = answer("e", None)
    stopped["message"] |= declines
    overloaded = failed_events("overloaded", 529, total)
    fallback = {"type": "system", "subtype": "model_refusal_fallback"}
    failed = {"is_error": True, "subtype": "error_during_execution"}
    return {
        "refusal": declined_events(category, total),
        "late_refusal": [answer("e", None), result_of(none, total, is_error=True, **declines)],
        "overloaded": overloaded,
        "status": failed_events(None, 529, total),
        "other_model": [other, result_of(none, total)],
        "no_text": [answer("e", None), result_of(none, total, result=" ")],
        "cut": [],
        "fallback_then_overloaded": [fallback, *overloaded],
        "refusal_then_error": [stopped, result_of(none, total, **failed)],
        "refusal_then_success": [*declined_events(None, total)[1:2], result_of(none, total)],
        "refusal_text": [answer("e", None), result_of(none, total, **declines)],
        "broken_rest": [other],
    }[kind]


class CutProcess(TalkProcess):
    breaks = False

    async def readline(self) -> bytes:
        if self.breaks and not self.events:
            raise ConnectionResetError("the pipe is closed")
        return await super().readline() if self.events else b""


async def failure_of(talk: chat.ClaudeChat) -> str:
    try:
        await talk.ask("go on")
    except (chat.ChatError, OSError) as error:
        return f"{type(error).__name__}: {error}"
    return ""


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
        process.events, process.breaks = [*process.events, *events], last == "broken_rest"
        error = asyncio.run(failure_of(talk))
        case = (kinds, last, talk.ending(), ending)
        result.require("stops.talk", "a_refusal_is_told_apart", talk.ending() == ending, case)
        good = error.startswith("ChatError: ") != (last == "refusal_text")
        good = good and ("claude-other-1" in error) == (last in ("other_model", "broken_rest"))
        result.require("stops.talk", "the_first_error_stays", good, (last, error))
        result.scenarios += 1


def first_inputs(kind: str, tokens: int) -> list[int]:
    part = tokens // 3
    known = {
        "wrong_stop": [tokens + 7, tokens + 27],
        "last_fits": [tokens + 20, tokens],
        "sum_fits": [part, tokens - part],
        "one_wrong": [tokens + 7],
    }
    return known.get(kind, [tokens] if one_request(kind) else [tokens, tokens + 20])


def one_request(kind: str) -> bool:
    return kind in ("clean", "old", "one", "one_wrong", "negative", "refusal_text")


def changed_result(kind: str) -> Callable[..., None]:
    def result_event(self: FakeClaude, text: str, tokens: int, *, failed: bool = False) -> None:
        assert not failed
        inputs = first_inputs(kind, tokens) if self.trial.asked == 1 else [tokens]
        usage = usage_of(inputs)
        if kind == "half":
            usage["iterations"] = rows_of(inputs[-1:])
        elif kind not in ("no_numbers", "sum_fits", "old", "one", "one_wrong", "negative"):
            usage["iterations"] = rows_of(inputs)
        if kind == "negative" and self.trial.asked == 1:
            usage = {"input_tokens": -1, "output_tokens": 5}
        if kind == "turned" and self.trial.asked == 1:
            for part, count in enumerate(inputs[::-1]):
                self.emit(answer(f"t{part}", count))
        told = None if kind == "old" else int(not one_request(kind) or kind == "refusal_text")
        words = {"stop_reason": "refusal"} if kind == "refusal_text" else {}
        self.emit(result_of(usage, told, result=text, **words))

    return result_event


async def refuses(self: FakeClaude, _text: str) -> None:
    for event in declined_events(CATEGORY, 2):
        self.emit(event)


async def fails(self: FakeClaude, _text: str) -> None:
    for event in failed_events("overloaded", 529, 0):
        self.emit(event)


def without_faults(lab: Lab, problem: str = "") -> Any:
    make = Lab.new_trial

    def new_trial(*words: Any) -> Any:
        trial = make(lab, *words)
        trial.fault, trial.injected = "", problem
        return trial

    return (lab, "new_trial", new_trial)


def wanted_check(kind: str, option: bool, saved: int) -> dict | None:
    if kind in ("refusal", "overloaded"):
        return None
    inputs = [-1] if kind == "negative" else first_inputs(kind, saved)
    listed = option and kind not in UNKNOWN and kind != "one"
    seen = inputs[0] if listed else sum(inputs)
    unknown = option and kind in UNKNOWN
    return {
        "mode": "first_request" if listed else "total",
        "wanted": saved,
        "seen": seen,
        "outcome": "unknown" if unknown else "good" if seen == saved else "bad",
        "reason": UNKNOWN.get(kind, NO_NUMBERS) if option and not listed else None,
    }


def check_move(result: Result, lab: Lab, state: Path, move: str, kind: str, option: bool) -> None:
    changes = {"refusal": refuses, "overloaded": fails}
    change = (FakeClaude, "answer", changes[kind]) if kind in changes else None
    change = change or (FakeClaude, "result_event", changed_result(kind))
    start = state / "environment" / START_FILE
    saved = json.loads(start.read_text())["next_input_tokens"] if move == "keep" else 0
    check = wanted_check(kind, option, saved) if move == "keep" else None
    problem = "failed" if kind in changes else (check or {"outcome": "good"})["outcome"]
    problem = "" if problem == "good" else problem
    words = {"steps_max": 6, "resume": move == "keep"}
    words |= {"first_request_check": True} if option else {}
    job, before = lab.root / "jobs" / f"stops-{lab.trials}", len(lab.result.violations)
    texts = (_sim_agent, "FAULTS", _sim_agent.FAULTS | PROBLEMS)
    with patched(change, texts, without_faults(lab, problem)):
        run_trial(lab, job, state, {"model_name": MODEL, "kwargs": words}, move)
    path = next(job.glob(f"*/agent/{RECORD_FILE}"), None)
    result.require("stops.agent", "a_bad_count_still_leaves_a_record", path is not None, kind)
    if path is None:
        return
    record = json.loads(path.read_text())
    told = json.loads((path.parents[1] / "result.json").read_text())["exception_info"]
    stops = {"clean": False, "overloaded": False, "old": None}
    stops |= dict.fromkeys(("one", "one_wrong", "negative"), False)
    ending = (record["ending"] or {}).get("kind")
    unknown = (told or {}).get("exception_type") == "FirstRequestUnknownError"
    name = f"the_record_tells_{'the_token_check' if move == 'keep' else 'a_stop'}"
    for invariant, seen, wanted in (
        (name, record["token_check"], check),
        ("the_record_tells_a_stop", record["first_reply_stopped"], stops.get(kind, True)),
        ("the_record_tells_the_ending", ending, ENDINGS.get(kind)),
        ("an_unknown_count_has_its_own_error", unknown, problem == "unknown"),
        ("the_trial_keeps_its_rules", lab.result.violations[before:], []),
    ):
        case = (kind, option, move, seen, wanted)
        result.require("stops.agent", invariant, seen == wanted, case)
    check_count(result, record, kind, saved)
    result.scenarios += 1


def check_count(result: Result, record: dict, kind: str, saved: int) -> None:
    count, reason = first_request_count(record, 0)
    known = kind not in (*UNKNOWN, "one", "refusal", "overloaded")
    good = (count is None) != known and (count is None) == bool(reason)
    good = good and (
        not known
        or not saved
        or not record["token_check"]
        or count == (first_inputs(kind, saved)[0])
    )
    result.require("stops.agent", "one_function_gives_the_first_count", good, (kind, count, reason))
    late = first_request_count(record, len(record["calls"]))[0]
    result.require("stops.agent", "no_reply_has_no_count", late is None, late)


def check_moves(result: Result) -> None:
    calm = patched((_sim_agent, "FAULT_RATE", 0.0))
    with tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw, calm:
        lab = Lab(Result(result.seed), Path(raw).resolve())
        (lab.home / "empty").mkdir(parents=True)
        with patched(without_faults(lab)):
            for _ in range(STATES_TRIED):
                moved, starts = freeze(lab, make_pool(lab))[1:]
                if moved:
                    break
        assert moved, "the pool has no state"
        good = not lab.result.violations
        result.require("stops.agent", "the_trial_keeps_its_rules", good, lab.result.violations[:2])
        for kind in AGENT_KINDS:
            for option in (False, True):
                for move, state in (
                    ("keep", moved[0]),
                    ("clear", moved[0]),
                    ("restart", starts[0]),
                ):
                    check_move(result, lab, state, move, kind, option)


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


def only_the_clock(*_kinds: type[BaseException]) -> Any:
    return SUPPRESS(TimeoutError, ValueError)


def zero_when_missing(value: Any) -> int:
    return value if type(value) is int else 0


def takes_the_last(total: int, sources: list[list[int | None]]) -> tuple[list[int], str | None]:
    inputs, reason = AGREED(total, sources)
    return inputs[::-1], reason


def first_source(total: int, sources: list[list[int | None]]) -> tuple[list[int], str | None]:
    return AGREED(total, [source for source in sources if source][:1])


def guesses(total: int, signs: Signs, wanted: int, first_request: bool) -> dict:
    check = CHECK(total, signs, wanted, first_request)
    return check | {"outcome": "good" if check["seen"] == wanted else "bad"}


def stops_at_a_bad_count(total: int, signs: Signs, wanted: int, first_request: bool) -> dict:
    assert total >= 0
    return CHECK(total, signs, wanted, first_request)


SUPPRESS = contextlib.suppress
AGREED, CHECK = stops.agreed_inputs, stops.token_check


def stops_cases(result: Result) -> None:
    own, apart = "each_reply_has_its_own_stops", "a_refusal_is_told_apart"
    first, left = "the_record_tells_the_token_check", "a_bad_count_still_leaves_a_record"
    for bug, check, wanted in (
        ((stops, "count_of", zero_when_missing), check_talk, own),
        ((stops, "REFUSAL_EVENTS", ()), check_talk, apart),
        ((stops, "REST_EVENTS_MAX", 0), check_talk, apart),
        ((stops, "agreed_inputs", takes_the_last), check_talk, own),
        ((stops, "agreed_inputs", takes_the_last), check_moves, first),
        ((stops, "agreed_inputs", first_source), check_talk, own),
        ((stops.contextlib, "suppress", only_the_clock), check_talk, "the_first_error_stays"),
        ((harbor_agent, "token_check", guesses), check_moves, first),
        ((harbor_agent, "token_check", stops_at_a_bad_count), check_moves, left),
        ((play, "was_stopped", lambda _: False), check_moves, "the_record_tells_a_stop"),
    ):
        planted = Result(result.seed)
        with patched(bug):
            check(planted)
        seen = {violation.invariant for violation in planted.violations}
        result.require("stops.planted", "a_planted_bug_is_caught", wanted in seen, (wanted, seen))
