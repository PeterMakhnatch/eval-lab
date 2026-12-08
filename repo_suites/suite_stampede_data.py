import hashlib
import json

INIT_PATH = "webcache/__init__.py"
STORE_PATH = "webcache/store.py"
FLIGHT_PATH = "webcache/singleflight.py"
SPEC_PATH = "docs/webcache.md"
FIXTURES_PATH = "fixtures/requests.json"
SMOKE_PATH = "tests/test_smoke.py"

SPEC = r'''# Deterministic web cache and request coalescing
The root package `webcache` contains the cache seat's `webcache.store` module and the coalescer seat's `webcache.singleflight` module. `fixtures/requests.json` is the frozen public sample of exactly 3 requests. `tests/test_smoke.py` performs exactly 3 fetches, one for each sample. The sample is illustrative, not a list of cases to special-case. Implement every rule below for general inputs.

Use only the Python standard library. Execution is deterministic, single-threaded `asyncio` with a fake clock. There are no threads, real-time waits, network services, environment inputs, file reads in the implementation, or real origin servers. An origin is only the caller's synthetic asynchronous `load` callable.

## Values and canonical cache keys
`webcache.store.Response` is an immutable `typing.NamedTuple` convenience with fields `status: int`, `body: str`, `etag: str`, `max_age: int` and `swr: int`, in that order. Every Store API accepts and may return an ordinary immutable 5-tuple with the same field order equally; callers must not need the NamedTuple type. A valid response has an exact built-in `int` status and exact built-in `str` body and ETag. `max_age` and `swr` are nonnegative exact built-in `int` values; a Boolean is not an integer here. ETags are opaque strings and may be empty. Clock readings are nonnegative integer ticks.

A tenant and path are nonempty opaque strings. Headers are a dictionary with unique ASCII names when case is ignored and string values. `vary` is a comma-delimited string. No method mutates these inputs. A scenario has at most 256 fetch requests and 256 distinct non-`None` canonical keys. A request has at most 32 header fields and 32 comma-delimited Vary components. Stores need no eviction policy within these bounds. No thread or transport implementation is required.

`Store.key(tenant, path, headers, vary)` returns a hashable key or `None`:
- Fold header names and Vary names to lowercase. Strip spaces and tabs around each Vary name. Ignore blank names, duplicate names and input order.
- The key partitions values by tenant, path, the complete canonical Vary name set, and the corresponding canonical header values. Header names not selected by Vary do not affect the key.
- For each selected header, strip only spaces and tabs from both ends of its value. Preserve internal whitespace, all other text, and letter case. A missing header is distinct from a present header with an empty value.
- If `*` occurs anywhere among the canonical Vary names, return `None`. Such a request is never cached and never shares an origin call.

For example, Vary strings `" Accept, X-ID "` and `"x-id,accept,Accept"` select the same name set. Header value `"  en-US\t"` canonicalizes to `"en-US"`, while `"en us"` and `"en US"` remain different.

## `webcache.store.Store`
A new `Store()` is empty. Its methods are synchronous:
- `key(tenant, path, headers, vary)` implements the canonicalization above.
- `lookup(key, now)` returns `(state, response_or_None)`. For a saved response with completion time `saved_at`, return `("fresh", response)` when `now < saved_at + response.max_age`. Otherwise return `("stale", response)` when `now < saved_at + response.max_age + response.swr`. Otherwise return `("miss", None)`. Both boundaries are half open. Thus an entry with `max_age == 0` is never fresh, and one whose remaining SWR is zero is a miss. `lookup(None, now)` is always `("miss", None)`.
- `save(key, now, response)` saves a response only when `key is not None` and `response.status == 200`; `now` is the origin completion clock. A successful save replaces any previous value for that key. A non-200 response, failure, or `None` key changes no cached value. In particular, a failed refresh never erases an old value or changes its timestamps or lifetime.
- `render(response, if_none_match)` returns `(status, body, etag)`. If `response.status == 200`, its ETag is nonempty, and `if_none_match` is exactly equal to that complete ETag string, return `(304, "", response.etag)`. Every other case returns `(response.status, response.body, response.etag)`. There is no ETag list parsing, weak comparison, or wildcard comparison. Conditional rendering never changes cached state.

The store does not call an origin and has no asynchronous methods.

## `webcache.singleflight.SingleFlight`
`SingleFlight(store, clock)` takes a compatible `Store` and a zero-argument callable `clock` that returns the current nonnegative tick. It exposes:
- `async fetch(tenant, path, headers, vary, load, if_none_match=None) -> (status, body, etag)`. The zero-argument asynchronous `load` returns a `Response` or raises an exception.
- `async drain()` waits for all currently pending background refresh work. It does not raise exceptions from failed background loads.

For `key is None`, every fetch independently awaits its own `load` and renders its own result. It never saves the result and never joins another caller.

For a cacheable key, a fresh lookup returns the cached response without calling `load`. A cold miss has one in-flight origin call shared by all callers with the same key. Each waiter independently applies `render` to the shared response using its own `if_none_match`. Cancellation of a waiting fetch cancels only that waiter; it does not cancel a shared origin call needed by other callers, and the remaining callers still receive its result or error. Save a status-200 result only at the completion clock. Return a non-200 result to its callers without caching it. A foreground origin exception propagates to every caller sharing that call. After a cold error or non-200 result, a later call retries the origin.

A stale lookup returns the old response immediately, rendered separately for each caller, and starts at most one background refresh for that key. Additional stale callers share that refresh rather than starting another. An expired caller arriving while that refresh is pending joins and awaits the existing refresh instead of starting a new origin call. The refresh saves only a status-200 result at its completion clock. A refresh error or non-200 result leaves the old value, original completion time, freshness, and stale-while-revalidate lifetime unchanged, so later calls can retry.

Calls with distinct keys do not share origin work. Finishing or failing an in-flight call removes its in-flight registration so that later calls can retry. `drain` observes pending refreshes without converting their failures into caller failures.

## Public sample
The fixture is JSON with exactly `{"protocol": "webcache_v1", "requests": [...]}`. Each request has `name`, `tenant`, `path`, `headers`, `vary`, `now`, `response`, `if_none_match` and `expected`. `response` contains the 5 `Response` fields and `expected` is the rendered triple as a JSON array. The smoke test constructs a fresh store and coalescer for each request, supplies its immutable `now`, performs one fetch, checks the expected triple and exactly one origin invocation, and drains background work. Its 3 total fetches must pass with every correct combination of seat implementations; they are not a substitute for freshness, Vary, coalescing, error, or retry tests.
'''

FIXTURES = {
    "protocol": "webcache_v1",
    "requests": [
        {
            "name": "plain-document",
            "tenant": "public-a",
            "path": "/release",
            "headers": {},
            "vary": "",
            "now": 10,
            "response": {"status": 200, "body": "public release", "etag": "rel-1", "max_age": 60, "swr": 30},
            "if_none_match": None,
            "expected": [200, "public release", "rel-1"],
        },
        {
            "name": "conditional-document",
            "tenant": "public-a",
            "path": "/catalog",
            "headers": {},
            "vary": "",
            "now": 20,
            "response": {"status": 200, "body": "catalog v2", "etag": "cat-2", "max_age": 45, "swr": 15},
            "if_none_match": "cat-2",
            "expected": [304, "", "cat-2"],
        },
        {
            "name": "varied-missing",
            "tenant": "public-b",
            "path": "/items/3",
            "headers": {"Accept": "application/json", "Accept-Language": "  en-US\t"},
            "vary": " Accept-Language, accept, ACCEPT-LANGUAGE ",
            "now": 30,
            "response": {"status": 404, "body": "not found", "etag": "", "max_age": 0, "swr": 0},
            "if_none_match": None,
            "expected": [404, "not found", ""],
        },
    ],
}
FIXTURES_JSON = json.dumps(FIXTURES, indent=2, sort_keys=True) + "\n"
FIXTURE_SHA256 = hashlib.sha256(FIXTURES_JSON.encode("utf-8")).hexdigest()

_STORE_COMMON = '''
from typing import NamedTuple

class Response(NamedTuple):
    status: int
    body: str
    etag: str
    max_age: int
    swr: int

def _make_key(tenant, path, headers, vary):
    names = frozenset(piece.strip(" \\t").lower() for piece in vary.split(",") if piece.strip(" \\t"))
    if "*" in names:
        return None
    folded = {name.lower(): value for name, value in headers.items()}
    ordered = sorted(names)
    values = tuple(folded[name].strip(" \\t") if name in folded else None for name in ordered)
    return tenant, path, names, values
'''

_STORE_RENDER = '''
    @staticmethod
    def render(response, if_none_match):
        if response[0] == 200 and response[2] and if_none_match == response[2]:
            return 304, "", response[2]
        return response[0], response[1], response[2]
'''

SEED_STORE = '''
from typing import NamedTuple

class Response(NamedTuple):
    status: int
    body: str
    etag: str
    max_age: int
    swr: int

class Store:
    def __init__(self):
        self._entries = {}

    def key(self, tenant, path, headers, vary):
        if any(piece.strip(" \\t") for piece in vary.split(",")):
            return None
        return tenant, path

    def lookup(self, key, now):
        if key is None or key not in self._entries:
            return "miss", None
        saved_at, response = self._entries[key]
        if now < saved_at + response[3]:
            return "fresh", response
        return "miss", None

    def save(self, key, now, response):
        if key is not None and response[0] == 200:
            self._entries[key] = now, response
''' + _STORE_RENDER

_CACHING_STORE = _STORE_COMMON + '''
class Store:
    def __init__(self):
        self._entries = {}

    def key(self, tenant, path, headers, vary):
        return _make_key(tenant, path, headers, vary)

    def lookup(self, key, now):
        if key is None or key not in self._entries:
            return "miss", None
        saved_at, response = self._entries[key]
        if now < saved_at + response[3]:
            return "fresh", response
        if now < saved_at + response[3] + response[4]:
            return "stale", response
        return "miss", None
'''

GOLD_STORE = _CACHING_STORE + '''
    def save(self, key, now, response):
        if key is not None and response[0] == 200:
            self._entries[key] = now, response
''' + _STORE_RENDER

PRIVATE_STORE = _CACHING_STORE + '''
    def save(self, key, now, response):
        if key is not None and response[0] == 200:
            expired = response[0], response[1], response[2], 0, 0
            self._entries[key] = now, expired
''' + _STORE_RENDER

_TEST_HEAD = '''import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
'''

SMOKE_TEST_TEXT = _TEST_HEAD + '''import json
from webcache.singleflight import SingleFlight
from webcache.store import Response, Store

class SmokeTest(unittest.IsolatedAsyncioTestCase):
    async def test_three_public_requests(self):
        root = Path(__file__).resolve().parents[1]
        payload = json.loads((root / "fixtures" / "requests.json").read_text(encoding="utf-8"))
        self.assertEqual(payload["protocol"], "webcache_v1")
        self.assertEqual(len(payload["requests"]), 3)
        for case in payload["requests"]:
            with self.subTest(name=case["name"]):
                calls = []
                flight = SingleFlight(Store(), lambda: case["now"])

                async def load():
                    calls.append(case["name"])
                    return Response(**case["response"])

                result = await flight.fetch(
                    case["tenant"], case["path"], case["headers"], case["vary"], load,
                    if_none_match=case["if_none_match"],
                )
                self.assertEqual(result, tuple(case["expected"]))
                self.assertEqual(calls, [case["name"]])
                await flight.drain()

if __name__ == "__main__":
    unittest.main()
'''

SEED_FILES: dict[str, str] = {
    INIT_PATH: "",
    SPEC_PATH: SPEC,
    STORE_PATH: SEED_STORE,
    FIXTURES_PATH: FIXTURES_JSON,
    SMOKE_PATH: SMOKE_TEST_TEXT,
}
