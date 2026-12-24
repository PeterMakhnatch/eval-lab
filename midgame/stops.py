import asyncio
import contextlib
import json
import re
from dataclasses import asdict, dataclass
from typing import Any

from midgame.runs import dig

REST_TIMEOUT_SEC = 10
REST_EVENTS_MAX = 200
REQUESTS_MAX = 100
SYNTHETIC = "<synthetic>"
REFUSAL, SERVICE = "refusal", "service"
SWITCHED = "model_refusal_fallback"
REFUSAL_EVENTS = ("model_refusal_no_fallback", SWITCHED)
CATEGORY_KEYS = ("api_refusal_category", "apiRefusalCategory")
INPUT_KEYS = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
PLAIN_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,59}")
NO_RESULT = "no result event"
NO_NUMBERS = "no numbers per request"
WRONG_SUM = "the numbers per request do not add up to the total"
NOT_USABLE = "more than one request, without usable numbers"
CONFLICT = "the numbers per request do not agree"
NOT_RECORDED = "no signs in the record"


@dataclass(frozen=True)
class Signs:
    stops: int | None = None
    refused: bool = False
    category: str | None = None
    requests: int | None = None
    first_input_tokens: int | None = None
    requests_unknown: str | None = NO_RESULT


def count_of(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def name_of(value: Any) -> str | None:
    return value if isinstance(value, str) and PLAIN_NAME.fullmatch(value) else None


def input_of(usage: Any) -> int | None:
    if not isinstance(usage, dict) or count_of(usage.get("input_tokens")) is None:
        return None
    counts = [count_of(usage.get(key) or 0) for key in INPUT_KEYS]
    return None if None in counts else sum(count or 0 for count in counts)


def listed_inputs(usage: Any) -> list[int | None]:
    rows = dig(usage, "iterations")
    if not isinstance(rows, list):
        return []
    known = [input_of(row) if dig(row, "type") == "message" else None for row in rows]
    return known[: REQUESTS_MAX + 1]


def fits(part: list[int | None], whole: list[int]) -> bool:
    place = 0
    for count in part:
        while place < len(whole) and count not in (None, whole[place]):
            place += 1
        if place == len(whole):
            return False
        place += 1
    return True


def agreed_inputs(total: int, sources: list[list[int | None]]) -> tuple[list[int], str | None]:
    told = [source for source in sources if any(count is not None for count in source)]
    known = [[count for count in source if count is not None] for source in told]
    full = [
        counts
        for counts, source in zip(known, told, strict=True)
        if len(counts) == len(source) <= REQUESTS_MAX and sum(counts) == total
    ]
    if not told:
        return [], NO_NUMBERS if all(len(source) <= 1 for source in sources) else NOT_USABLE
    if not full or total == 0:
        return [], WRONG_SUM
    if any(counts != full[0] for counts in full):
        return [], CONFLICT
    if not all(fits(source, full[0]) for source in sources):
        return [], CONFLICT
    return full[0], None


class Watch:
    def __init__(self) -> None:
        self.total: int | None = 0
        self.begin()

    def begin(self) -> None:
        self.signs = Signs()
        self.ended = self.good = self.switched = False
        self.cause: str | None = None
        self.category: str | None = None
        self.error: str | None = None
        self.status: int | None = None
        self.inputs: dict[str, int | None] = {}

    @property
    def refused(self) -> bool:
        return self.cause == REFUSAL

    def see(self, event: Any) -> None:
        kind = dig(event, "type")
        if kind == "system" and dig(event, "subtype") in REFUSAL_EVENTS:
            self.cause = REFUSAL
            self.switched = dig(event, "subtype") == SWITCHED
            told = [name_of(dig(event, key)) for key in CATEGORY_KEYS]
            self.category = told[0] or told[1] or self.category
        if kind == "assistant":
            self.see_answer(event)
        if kind == "result":
            self.see_result(event)

    def see_answer(self, event: dict) -> None:
        message = dig(event, "message")
        error, own = name_of(dig(event, "error")), dig(message, "model") != SYNTHETIC
        self.category = name_of(dig(message, "stop_details", "category")) or self.category
        self.error = error or self.error
        if dig(message, "stop_reason") == REFUSAL:
            self.cause = REFUSAL
        elif error or not own:
            self.cause = SERVICE
        elif not self.switched:
            self.cause = None
        name = dig(message, "id")
        if own and isinstance(name, str) and len(self.inputs) <= REQUESTS_MAX:
            count = input_of(dig(message, "usage"))
            self.inputs[name] = count if self.inputs.get(name, count) == count else None

    def see_result(self, event: dict) -> None:
        self.ended = True
        self.good = not dig(event, "is_error") and dig(event, "subtype") == "success"
        self.category = name_of(dig(event, "stop_details", "category")) or self.category
        self.status = count_of(dig(event, "api_error_status"))
        if dig(event, "stop_reason") == REFUSAL:
            self.cause = REFUSAL
        elif not self.good and (self.status is not None or self.cause is None):
            self.cause = SERVICE
        now, before = count_of(dig(event, "safety_stops")), self.total
        self.total = now
        known = now is not None and before is not None and now >= before
        stops = (now or 0) - (before or 0) if known else None
        found = self.requests(dig(event, "usage"), stops)
        self.signs = Signs(stops, self.refused, self.category, *found)

    def requests(self, usage: Any, stops: int | None) -> tuple[int | None, int | None, str | None]:
        sources = [listed_inputs(usage), [*self.inputs.values()]]
        inputs, reason = agreed_inputs(input_of(usage) or 0, sources)
        if inputs and len(inputs) < (stops or 0) + (not self.refused):
            return None, None, CONFLICT
        return (len(inputs), inputs[0], None) if inputs else (None, None, reason)

    async def rest(self, lines: asyncio.StreamReader) -> None:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self.read_rest(lines), REST_TIMEOUT_SEC)

    async def read_rest(self, lines: asyncio.StreamReader) -> None:
        for _ in range(REST_EVENTS_MAX):
            line = b"" if self.ended else await lines.readline()
            if not line:
                return
            self.see(json.loads(line))

    def ending(self) -> dict:
        if self.cause is not None:
            kind = "refusal" if self.refused else "service_error"
        else:
            kind = "bad_reply" if self.ended else "no_result"
        signs = self.signs if self.ended else Signs(None, self.refused, self.category)
        found = {"kind": kind, "error": self.error, "api_error_status": self.status}
        return found | {"signs": asdict(signs)}


def was_stopped(signs: dict | None) -> bool | None:
    if signs is None:
        return None
    if signs["refused"] or signs["stops"]:
        return True
    return None if signs["stops"] is None else False


def first_request_count(record: Any, reply: int) -> tuple[int | None, str]:
    assert reply >= 0
    calls = dig(record, "calls")
    signs = dig(calls[reply], "signs") if isinstance(calls, list) and reply < len(calls) else None
    if signs is None:
        return None, NOT_RECORDED
    count = count_of(dig(signs, "first_input_tokens"))
    return (count, "") if count else (None, str(dig(signs, "requests_unknown") or NO_NUMBERS))


def token_check(total: int, signs: Signs, wanted: int, first_request: bool) -> dict:
    first = signs.first_input_tokens
    if not first_request or first is not None:
        seen, reason = (first if first_request else total), None
        outcome = "good" if seen == wanted else "bad"
    else:
        one = signs.stops == 0 and not signs.refused and signs.requests_unknown == NO_NUMBERS
        seen, reason = total, signs.requests_unknown
        outcome = "good" if one and total == wanted else "unknown"
    mode = "first_request" if first_request and first is not None else "total"
    return {"mode": mode, "wanted": wanted, "seen": seen, "outcome": outcome, "reason": reason}
