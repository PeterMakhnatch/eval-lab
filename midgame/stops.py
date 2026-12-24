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
USAGE_KEYS = (*INPUT_KEYS, "output_tokens")
SIGNS_VERSION = 3
PLAIN_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,59}")
NO_RESULT = "no result event"
NO_NUMBERS = "no numbers per request"
WRONG_SUM = "the numbers per request do not add up to the total"
NOT_USABLE = "more than one request, without usable numbers"
CONFLICT = "the numbers per request do not agree"
BAD_NUMBER = "a number is negative or not an integer"
NOT_RECORDED = "no signs in the record"
OLD_SIGNS = "the signs in the record are from an older version"


@dataclass(frozen=True)
class Signs:
    stops: int | None = None
    refused: bool = False
    category: str | None = None
    requests: int | None = None
    first_input_tokens: int | None = None
    requests_unknown: str | None = NO_RESULT
    bad_numbers: tuple[str, ...] = ()
    version: int = SIGNS_VERSION


def count_of(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def name_of(value: Any) -> str | None:
    return value if isinstance(value, str) and PLAIN_NAME.fullmatch(value) else None


def bad_numbers(usage: Any) -> tuple[str, ...]:
    found = [(key, dig(usage, key)) for key in USAGE_KEYS]
    return tuple(key for key, value in found if value is not None and count_of(value) is None)


def valid_request(value: Any) -> int | None:
    return count_of(value) or None


def input_of(usage: Any) -> int | None:
    if dig(usage, "input_tokens") is None or bad_numbers(usage):
        return None
    return valid_request(sum(usage.get(key) or 0 for key in INPUT_KEYS))


def spent_of(usage: Any) -> tuple[int | None, int | None, int | None]:
    bad = bad_numbers(usage)
    fresh, cached, written, spent = (dig(usage, key) or 0 for key in USAGE_KEYS)
    return (
        None if set(bad) & set(INPUT_KEYS) else fresh + cached + written,
        None if "cache_read_input_tokens" in bad else cached,
        None if "output_tokens" in bad else spent,
    )


def rows_in(usage: Any) -> list:
    rows = dig(usage, "iterations")
    return rows[: REQUESTS_MAX + 1] if isinstance(rows, list) else []


def fits(part: list[int | None], whole: list[int]) -> bool:
    place = 0
    for count in part:
        while place < len(whole) and count not in (None, whole[place]):
            place += 1
        if place == len(whole):
            return False
        place += 1
    return True


def agreed_inputs(
    total: int | None, listed: list[int | None], said: list[int | None]
) -> tuple[list[int], str | None]:
    if None in listed:
        return [], NOT_USABLE
    if not listed and all(count is None for count in said):
        return [], NO_NUMBERS if len(said) <= 1 else NOT_USABLE
    known = [[count for count in source if count is not None] for source in (listed, said)]
    full = [
        counts
        for counts, source in zip(known, (listed, said), strict=True)
        if 0 < len(counts) == len(source) <= REQUESTS_MAX and sum(counts) == total
    ]
    if not full:
        return [], WRONG_SUM
    agreed = all(counts == full[0] for counts in full) and fits(listed, full[0])
    return (full[0], None) if agreed and fits(said, full[0]) else ([], CONFLICT)


class Watch:
    def __init__(self, model: str) -> None:
        assert model
        self.model = model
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
        self.unnamed = 0
        self.problem: str | None = None
        self.refused_name: str | None = None
        self.recovered = False

    @property
    def refused(self) -> bool:
        return self.cause == REFUSAL

    def see(self, event: Any) -> None:
        kind = dig(event, "type")
        if kind == "system" and dig(event, "subtype") in REFUSAL_EVENTS:
            self.cause, self.recovered = REFUSAL, False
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
        name = dig(message, "id")
        if dig(message, "stop_reason") == REFUSAL:
            self.cause, self.recovered, self.refused_name = REFUSAL, False, name
        elif error or not own:
            self.cause, self.recovered = SERVICE, False
        elif isinstance(name, str) and name != self.refused_name:
            asked = dig(message, "model") == self.model
            self.recovered = self.recovered or (asked and not self.switched)
        if own:
            self.see_usage(name, dig(message, "usage"))

    def see_usage(self, name: Any, usage: Any) -> None:
        count, named = input_of(usage), isinstance(name, str)
        self.unnamed += not named
        key = name if named else f"unnamed {self.unnamed}"
        before = self.inputs.get(key)
        if bad_numbers(usage):
            self.problem = BAD_NUMBER
        elif None not in (before, count) and before != count:
            self.problem = self.problem or CONFLICT
        if key in self.inputs or len(self.inputs) <= REQUESTS_MAX:
            self.inputs[key] = before if count is None else count

    def see_result(self, event: dict) -> None:
        self.ended = True
        self.good = not dig(event, "is_error") and dig(event, "subtype") == "success"
        self.category = name_of(dig(event, "stop_details", "category")) or self.category
        self.status = count_of(dig(event, "api_error_status"))
        if dig(event, "stop_reason") == REFUSAL:
            self.cause = REFUSAL
        elif not self.good and (self.status is not None or self.cause is None):
            self.cause = SERVICE
        elif self.good and self.recovered:
            self.cause = None
        now, before = count_of(dig(event, "safety_stops")), self.total
        self.total = now
        known = now is not None and before is not None and now >= before
        stops = (now or 0) - (before or 0) if known else None
        usage = dig(event, "usage")
        found = self.requests(usage, stops)
        self.signs = Signs(stops, self.refused, self.category, *found, bad_numbers(usage))

    def requests(self, usage: Any, stops: int | None) -> tuple[int | None, int | None, str | None]:
        rows, said = rows_in(usage), [*self.inputs.values()]
        if self.problem == BAD_NUMBER or any(bad_numbers(part) for part in (usage, *rows)):
            return None, None, BAD_NUMBER
        if self.problem or (self.unnamed and sum(count is not None for count in said) > 1):
            return None, None, CONFLICT
        listed = [input_of(row) if dig(row, "type") == "message" else None for row in rows]
        inputs, reason = agreed_inputs(input_of(usage), listed, said)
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
    if dig(signs, "version") != SIGNS_VERSION:
        return None, OLD_SIGNS
    count = valid_request(dig(signs, "first_input_tokens"))
    return (count, "") if count else (None, str(dig(signs, "requests_unknown") or NO_NUMBERS))


def token_check(total: int | None, signs: Signs, wanted: int, first_request: bool) -> dict:
    first = valid_request(signs.first_input_tokens)
    if not first_request or first is not None:
        seen, reason = (first if first_request else total), None
        outcome = "good" if seen == wanted else "bad"
    else:
        one = signs.stops == 0 and not signs.refused and signs.requests_unknown == NO_NUMBERS
        seen, reason = total, signs.requests_unknown
        outcome = "good" if one and total == wanted else "unknown"
    mode = "first_request" if first_request and first is not None else "total"
    return {"mode": mode, "wanted": wanted, "seen": seen, "outcome": outcome, "reason": reason}
