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
REFUSAL_EVENTS = ("model_refusal_no_fallback", "model_refusal_fallback")
CATEGORY_KEYS = ("api_refusal_category", "apiRefusalCategory")
INPUT_KEYS = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
PLAIN_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,59}")
NO_RESULT = "no result event"
NO_NUMBERS = "no numbers per request"
WRONG_SUM = "the numbers per request do not add up to the total"
CHECKS = ("total", "first_request")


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
    if not isinstance(rows, list) or not 0 < len(rows) <= REQUESTS_MAX:
        return []
    return [input_of(row) if dig(row, "type") == "message" else None for row in rows]


class Watch:
    def __init__(self) -> None:
        self.total: int | None = 0
        self.begin()

    def begin(self) -> None:
        self.signs = Signs()
        self.refused = self.ended = self.good = False
        self.category: str | None = None
        self.error: str | None = None
        self.status: int | None = None
        self.inputs: dict[str, int | None] = {}

    def see(self, event: Any) -> None:
        kind = dig(event, "type")
        if kind == "system" and dig(event, "subtype") in REFUSAL_EVENTS:
            self.refused = True
            told = [name_of(dig(event, key)) for key in CATEGORY_KEYS]
            self.category = told[0] or told[1] or self.category
        if kind == "assistant":
            self.see_answer(event)
        if kind == "result":
            self.see_result(event)

    def see_answer(self, event: dict) -> None:
        message = dig(event, "message")
        self.category = name_of(dig(message, "stop_details", "category")) or self.category
        self.error = name_of(dig(event, "error")) or self.error
        if dig(message, "model") == SYNTHETIC:
            self.refused = self.refused or dig(message, "stop_reason") == "refusal"
            return
        name = dig(message, "id")
        if isinstance(name, str) and len(self.inputs) < REQUESTS_MAX:
            self.inputs[name] = input_of(dig(message, "usage"))

    def see_result(self, event: dict) -> None:
        declined = dig(event, "stop_reason") == "refusal"
        self.ended = True
        self.good = not dig(event, "is_error") and dig(event, "subtype") == "success"
        self.refused = declined or (self.refused and not self.good)
        self.category = name_of(dig(event, "stop_details", "category")) or self.category
        self.status = count_of(dig(event, "api_error_status"))
        now, before = count_of(dig(event, "safety_stops")), self.total
        self.total = now
        known = now is not None and before is not None and now >= before
        stops = (now or 0) - (before or 0) if known else None
        self.signs = Signs(stops, self.refused, self.category, *self.requests(dig(event, "usage")))

    def requests(self, usage: Any) -> tuple[int | None, int | None, str | None]:
        total, reason = input_of(usage), NO_NUMBERS
        for inputs in (listed_inputs(usage), list(self.inputs.values())):
            if not inputs or None in inputs or not total:
                continue
            if sum(count or 0 for count in inputs) == total:
                return len(inputs), inputs[0], None
            reason = WRONG_SUM
        return None, None, reason

    async def rest(self, lines: asyncio.StreamReader) -> None:
        with contextlib.suppress(TimeoutError, ValueError):
            await asyncio.wait_for(self.read_rest(lines), REST_TIMEOUT_SEC)

    async def read_rest(self, lines: asyncio.StreamReader) -> None:
        for _ in range(REST_EVENTS_MAX):
            line = b"" if self.ended else await lines.readline()
            if not line:
                return
            self.see(json.loads(line))

    def ending(self) -> dict:
        if self.refused:
            kind = "refusal"
        elif not self.ended and self.error is None:
            kind = "no_result"
        else:
            kind = "bad_reply" if self.good and self.error is None else "service_error"
        signs = self.signs if self.ended else Signs(None, self.refused, self.category)
        found = {"kind": kind, "error": self.error, "api_error_status": self.status}
        return found | {"signs": asdict(signs)}


def was_stopped(signs: dict | None) -> bool | None:
    if signs is None:
        return None
    if signs["refused"] or signs["stops"]:
        return True
    return None if signs["stops"] is None else False


def token_check(total: int, signs: Signs, wanted: int, first_request: bool) -> dict:
    assert total >= 0
    first = signs.first_input_tokens if first_request else None
    seen = total if first is None else first
    return {
        "mode": CHECKS[first is not None],
        "wanted": wanted,
        "seen": seen,
        "good": seen == wanted,
        "reason": signs.requests_unknown if first_request and first is None else None,
    }
