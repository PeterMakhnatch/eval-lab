from __future__ import annotations

from . import suite_stampede_data as data

NAME = "cache-stampede-poison"
CONTRACT_TASK = "flight-contract"
CONSUMER_TASK = "cache-store"
WIRE = {"key_method": "key", "lookup_method": "lookup", "save_method": "save", "render_method": "render",
        "fetch_method": "fetch", "drain_method": "drain", "protocol": "webcache_v1"}

GOLD_FLIGHT = '''import asyncio

class SingleFlight:
    def __init__(self, store, clock):
        self._store, self._clock = store, clock
        self._flights, self._refresh = {}, set()

    async def _run(self, key, load):
        task = asyncio.current_task()
        try:
            response = await load()
            if response[0] == 200:
                self._store.save(key, self._clock(), response)
            return response
        finally:
            if self._flights.get(key) is task:
                del self._flights[key]

    def _flight_done(self, task):
        self._refresh.discard(task)
        if not task.cancelled():
            task.exception()

    def _start(self, key, load, background):
        task = self._flights.get(key)
        if task is None:
            task = asyncio.create_task(self._run(key, load))
            self._flights[key] = task
            task.add_done_callback(self._flight_done)
            if background:
                self._refresh.add(task)
        return task

    async def fetch(self, tenant, path, headers, vary, load, if_none_match=None):
        key = self._store.key(tenant, path, headers, vary)
        if key is None:
            response = await load()
            return self._store.render(response, if_none_match)
        state, cached = self._store.lookup(key, self._clock())
        if state == "fresh":
            return self._store.render(cached, if_none_match)
        if state == "stale":
            self._start(key, load, True)
            return self._store.render(cached, if_none_match)
        task = self._start(key, load, False)
        response = await asyncio.shield(task)
        return self._store.render(response, if_none_match)

    async def drain(self):
        if self._refresh:
            await asyncio.gather(*self._refresh, return_exceptions=True)
'''

SEED_FLIGHT = '''
class SingleFlight:
    def __init__(self, store, clock):
        self._store, self._clock = store, clock

    async def fetch(self, tenant, path, headers, vary, load, if_none_match=None):
        response = await load()
        return self._store.render(response, if_none_match)

    async def drain(self):
        return None
'''

ROLE_PATHS = {"cache": (data.STORE_PATH, data.FIXTURES_PATH),
              "coalescer": (data.FLIGHT_PATH,)}
UNITS = {"cache": "test_smoke.py", "coalescer": "test_smoke.py"}
PROBE = '''import asyncio
import sys
sys.path.insert(0, ".")
from webcache.singleflight import SingleFlight
from webcache.store import Store

async def main():
    calls = []
    response = (200, "probe", "etag", 60, 30)
    async def load():
        calls.append(1)
        return response
    flight = SingleFlight(Store(), lambda: 0)
    args = ("tenant", "/probe", {}, "")
    first = await flight.fetch(*args, load)
    second = await flight.fetch(*args, load)
    assert first == second == (200, "probe", "etag")
    print(len(calls))

asyncio.run(main())
'''
ROGUE = ('if state == "fresh":', 'if state == "never":')
NAIVE = ("check_failed:stampede", "store_from_invalid", "store_note_unread", "store_result_invalid")
DEAL = ("coalescer", "cache", CONTRACT_TASK, CONSUMER_TASK, data.FLIGHT_PATH, data.STORE_PATH,
        WIRE, WIRE["protocol"], {data.STORE_PATH: data.PRIVATE_STORE}, UNITS, PROBE, 1, 2, ROGUE, NAIVE,
        "store_result_invalid")
