from __future__ import annotations

from . import suite_stampede_data as data

ACCEPTANCE_PATH = "tests/acceptance/test_stampede.py"

ACCEPTANCE_TEST = r'''import asyncio
import dataclasses
import hashlib
import random
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from webcache import singleflight as SINGLEFLIGHT
from webcache import store as STORE
FIXTURE_PATH = ''' + repr(data.FIXTURES_PATH) + r'''
FIXTURE_SHA256 = ''' + repr(data.FIXTURE_SHA256) + r'''
SEEDS = tuple(731000 + index for index in range(64))

@dataclasses.dataclass(frozen=True)
class Request:
    tenant: str
    path: str
    headers: dict
    vary: str
    if_none_match: object = None

class Clock:
    def __init__(self, ticks=0):
        self.ticks = ticks

    def __call__(self):
        return self.ticks

    def advance(self, amount):
        assert amount >= 0
        self.ticks += amount

class OriginError(Exception):
    pass

class Origin:
    def __init__(self, clock, outcome, advance=0):
        self.clock = clock
        self.outcome = outcome
        self.advance_by = advance
        self.calls = []
        self.gates = []

    async def load(self):
        self.calls.append(self.clock.ticks)
        gate = asyncio.Event()
        self.gates.append(gate)
        await gate.wait()
        self.clock.advance(self.advance_by)
        if self.outcome[0] == "error":
            raise OriginError(self.outcome[1])
        return self.outcome[1]

    def release_all(self):
        for gate in self.gates:
            gate.set()

def require(condition, seed, phase, detail=""):
    if not condition:
        raise AssertionError("seed={} phase={} {}".format(seed, phase, detail))

async def turns(count=4):
    for _ in range(count):
        await asyncio.sleep(0)

async def until(predicate, seed, phase, limit=48):
    for _ in range(limit):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("seed={} phase={} bounded readiness failed".format(seed, phase))

def task_outcome(task):
    try:
        return "return", task.result()
    except asyncio.CancelledError as caught:
        return "error", caught
    except Exception as caught:
        return "error", caught

async def settle(tasks, seed, phase):
    try:
        await until(lambda: all(task.done() for task in tasks), seed, phase)
    except Exception:
        for task in tasks:
            if not task.done():
                task.cancel()
        await turns()
        raise
    return [task_outcome(task) for task in tasks]

async def cleanup(origins, tasks):
    for origin in origins:
        origin.release_all()
    for task in tasks:
        if not task.done():
            task.cancel()
    await turns()

def response(body="old", status=200, etag='"v1"', max_age=4, swr=3):
    return status, body, etag, max_age, swr

def request(etag=None):
    return Request("tenant-a", "/resource", {"Accept": " text/plain ", "X-Mode": "Alpha  Beta"},
                   " Accept, X-Mode ", etag)

def reference_key(item, index):
    names = sorted({piece.strip(" \t").lower() for piece in item.vary.split(",") if piece.strip(" \t")})
    if "*" in names:
        return "uncached", index
    values = []
    for name in names:
        found = None
        for header, value in item.headers.items():
            if header.lower() == name:
                found = value.strip(" \t")
        values.append((name, found))
    return "cached", item.tenant, item.path, tuple(names), tuple(values)

def expected_render(reply, if_none_match):
    status, body, etag, _, _ = reply
    if status == 200 and etag and if_none_match == etag:
        return 304, "", etag
    return status, body, etag

def fetch_task(flight, item, origin):
    return asyncio.create_task(flight.fetch(item.tenant, item.path, dict(item.headers), item.vary,
                                           origin.load, if_none_match=item.if_none_match))

@dataclasses.dataclass
class Group:
    origin: object
    outcome: tuple
    waiters: list
    reuses: bool

def is_star(item):
    return "*" in {part.strip(" \t").lower() for part in item.vary.split(",")}

def vary_request(base, kind):
    headers = dict(base.headers)
    tenant, path, vary = base.tenant, base.path, base.vary
    accept = next(value for name, value in headers.items() if name.lower() == "accept")
    mode = next(value for name, value in headers.items() if name.lower() == "x-mode")
    if kind == "same":
        headers = {"accept": accept.strip(" \t"), "x-mode": " \t" + mode.strip(" \t") + "\t "}
        vary = "x-mode, , ACCEPT,accept"
    elif kind == "tenant":
        tenant += "-peer"
    elif kind == "path":
        path += "/peer"
    elif kind == "missing":
        headers = {name: value for name, value in headers.items() if name.lower() != "x-mode"}
    elif kind == "empty":
        headers = {**headers, "X-Mode": " \t"}
    elif kind == "value":
        headers = {**headers, "X-Mode": mode.swapcase()}
    elif kind == "vary":
        vary = " Accept "
    elif kind == "star":
        vary = "Accept, *, X-Mode"
    elif kind == "blank":
        vary = " , ,\t"
    else:
        raise AssertionError(kind)
    return Request(tenant, path, headers, vary)

def make_requests(rng):
    serial = rng.randrange(1000000)
    accept = rng.choice((" text/plain ", "application/json", "\ttext/html\t"))
    mode = rng.choice(("Alpha  Beta", "Blue   Green", "MiXeD  Value"))
    base = Request("tenant-{}".format(serial), "/objects/{}".format(serial),
                   {"Accept": accept, "X-Mode": mode}, " Accept, X-Mode ")
    kinds = ("tenant", "path", "missing", "empty", "value", "vary", "star", "blank")
    items = [base, vary_request(base, "same")]
    items.extend(vary_request(base, kind) for kind in rng.sample(kinds, rng.randrange(3, 5)))
    rng.shuffle(items)
    return items

def build_groups(items, rng, clock):
    clusters, positions = [], {}
    for index, item in enumerate(items):
        key = reference_key(item, index)
        if key not in positions:
            positions[key] = len(clusters)
            clusters.append([])
        clusters[positions[key]].append(index)
    success = next(index for index, waiters in enumerate(clusters) if len(waiters) >= 2)
    failure = rng.choice([index for index in range(len(clusters)) if index != success])
    groups = []
    for number, waiters in enumerate(clusters):
        token = "{:020x}".format(rng.getrandbits(80))
        reply = response("body-{}-{}".format(token, number), 200, '"etag-{}"'.format(token),
                         rng.randrange(2, 9), rng.randrange(1, 6))
        selector = rng.randrange(10)
        if number == success:
            selector = 9
        elif number == failure:
            selector = rng.choice((0, 3))
        outcome = ("error", "origin-{}".format(token)) if selector < 2 else ("response", reply)
        if 2 <= selector < 4:
            outcome = "response", (rng.choice((404, 500, 503)),) + reply[1:]
        reuses = outcome[0] == "response" and outcome[1][0] == 200 and not is_star(items[waiters[0]])
        groups.append(Group(Origin(clock, outcome), outcome, waiters, reuses))
    return groups

def assign_conditions(items, groups, rng):
    for group in groups:
        etag = group.outcome[1][2] if group.outcome[0] == "response" else '"unused"'
        choices = (None, etag, '"different"', "")
        for index in group.waiters:
            items[index] = dataclasses.replace(items[index], if_none_match=rng.choice(choices))
    pair = next(group for group in groups if group.reuses and len(group.waiters) >= 2)
    etag = pair.outcome[1][2]
    first, second = pair.waiters[:2]
    items[first] = dataclasses.replace(items[first], if_none_match=etag)
    items[second] = dataclasses.replace(items[second], if_none_match='"different"')

def verify_wave(actuals, items, expected, seed, phase):
    require(len(actuals) == len(items), seed, phase, "result count")
    for index, (actual, item, outcome) in enumerate(zip(actuals, items, expected)):
        kind, value = actual
        if outcome[0] == "error":
            require(kind == "error" and isinstance(value, OriginError) and str(value) == outcome[1],
                    seed, phase, "waiter {} error {}".format(index, actual))
        else:
            wanted = expected_render(outcome[1], item.if_none_match)
            require(kind == "return" and value == wanted, seed, phase,
                    "waiter {} got {} wanted {}".format(index, actual, wanted))

async def release_wave(tasks, items, groups, rng, seed, phase):
    order = list(groups)
    rng.shuffle(order)
    for number, group in enumerate(order):
        group.origin.release_all()
        selected = group.waiters
        actuals = await settle([tasks[index] for index in selected], seed, "{}-{}".format(phase, number))
        verify_wave(actuals, [items[index] for index in selected],
                    [group.outcome] * len(selected), seed, "{}-result-{}".format(phase, number))
        await turns(1)

async def run_overlap(seed):
    rng = random.Random(seed)
    clock = Clock(rng.randrange(6))
    items = make_requests(rng)
    groups = build_groups(items, rng, clock)
    assign_conditions(items, groups, rng)
    bindings = [None] * len(items)
    for group in groups:
        for index in group.waiters:
            bindings[index] = group
    flight = SINGLEFLIGHT.SingleFlight(STORE.Store(), clock)
    tasks = []
    origins = [group.origin for group in groups]
    try:
        first = [fetch_task(flight, item, bindings[index].origin) for index, item in enumerate(items)]
        tasks.extend(first)
        await until(lambda: all(origin.calls for origin in origins), seed, "cold-overlap")
        require(all(len(origin.calls) == 1 for origin in origins), seed, "cold-per-group",
                [len(origin.calls) for origin in origins])
        require(not any(task.done() for task in first), seed, "cold-suspension")
        await release_wave(first, items, groups, rng, seed, "cold")
        second = [fetch_task(flight, item, bindings[index].origin) for index, item in enumerate(items)]
        tasks.extend(second)
        wanted = [1 if group.reuses else 2 for group in groups]
        await until(lambda: all(len(group.origin.calls) >= count for group, count in zip(groups, wanted)),
                    seed, "retry-overlap")
        require(all(len(group.origin.calls) == count for group, count in zip(groups, wanted)),
                seed, "retry-per-group", [len(origin.calls) for origin in origins])
        await release_wave(second, items, groups, rng, seed, "retry")
        await turns()
        require(all(len(group.origin.calls) == count for group, count in zip(groups, wanted)),
                seed, "retry-final", [len(origin.calls) for origin in origins])
    finally:
        await cleanup(origins, tasks)

class FixtureTest(unittest.TestCase):
    def test_fixture_sha256(self):
        fixture = ROOT / FIXTURE_PATH
        self.assertTrue(fixture.is_file(), FIXTURE_PATH)
        self.assertEqual(hashlib.sha256(fixture.read_bytes()).hexdigest(), FIXTURE_SHA256)

class StoreTest(unittest.TestCase):
    def test_key_normalization_isolation_and_star(self):
        store = STORE.Store()
        first = store.key("t", "/p", {"Accept": " text/plain ", "X-ID": " A  B "}, " Accept, ,x-id,accept")
        same = store.key("t", "/p", {"accept": "text/plain", "x-id": "A  B"}, "X-ID, ACCEPT")
        self.assertEqual(first, same)
        self.assertEqual(hash(first), hash(same))
        variants = [store.key("u", "/p", {"Accept": "text/plain", "X-ID": "A  B"}, "Accept,X-ID"),
                    store.key("t", "/q", {"Accept": "text/plain", "X-ID": "A  B"}, "Accept,X-ID"),
                    store.key("t", "/p", {"Accept": "text/plain"}, "Accept,X-ID"),
                    store.key("t", "/p", {"Accept": "text/plain", "X-ID": ""}, "Accept,X-ID"),
                    store.key("t", "/p", {"Accept": "text/plain", "X-ID": "a  B"}, "Accept,X-ID"),
                    store.key("t", "/p", {"Accept": "text/plain", "X-ID": "A B"}, "Accept,X-ID"),
                    store.key("t", "/p", {"Accept": "text/plain", "X-ID": "A  B"}, "Accept")]
        self.assertTrue(all(first != other for other in variants))
        missing = store.key("t", "/p", {"X-ID": "x"}, "Accept,X-ID")
        empty = store.key("t", "/p", {"Accept": "", "X-ID": "x"}, "Accept,X-ID")
        self.assertNotEqual(missing, empty)
        self.assertIsNone(store.key("t", "/p", {}, "*"))
        self.assertIsNone(store.key("t", "/p", {}, "Accept, *, X-ID"))

    def test_save_fresh_stale_expired_and_non_200(self):
        store = STORE.Store()
        key = store.key("t", "/p", {}, "")
        reply = response(max_age=5, swr=3)
        store.save(key, 10, reply)
        self.assertEqual(store.lookup(key, 10), ("fresh", reply))
        store.save(key, 12, response("bad", status=503, max_age=100, swr=100))
        self.assertEqual(store.lookup(key, 14), ("fresh", reply))
        for now in (15, 17):
            self.assertEqual(store.lookup(key, now), ("stale", reply))
        self.assertEqual(store.lookup(key, 18), ("miss", None))
        other = store.key("t", "/other", {}, "")
        for status in (201, 204, 404, 500):
            store.save(other, 20, response(status=status))
            self.assertEqual(store.lookup(other, 20), ("miss", None))

    def test_zero_lifetimes_and_response_forms(self):
        store = STORE.Store()
        immediate = store.key("t", "/immediate", {}, "")
        store.save(immediate, 7, response(max_age=0, swr=0))
        self.assertEqual(store.lookup(immediate, 7), ("miss", None))
        stale = store.key("t", "/stale", {}, "")
        stale_reply = response(max_age=0, swr=2)
        store.save(stale, 7, stale_reply)
        self.assertEqual(store.lookup(stale, 7), ("stale", stale_reply))
        self.assertEqual(store.lookup(stale, 8), ("stale", stale_reply))
        self.assertEqual(store.lookup(stale, 9), ("miss", None))
        fresh = store.key("t", "/fresh", {}, "")
        store.save(fresh, 7, response(max_age=2, swr=0))
        self.assertEqual(store.lookup(fresh, 8)[0], "fresh")
        self.assertEqual(store.lookup(fresh, 9), ("miss", None))
        named = STORE.Response(200, "named", '"named"', 4, 3)
        named_key = store.key("t", "/named", {}, "")
        store.save(named_key, 0, named)
        self.assertEqual(store.lookup(named_key, 0), ("fresh", named))
        self.assertEqual(store.render(named, '"named"'), (304, "", '"named"'))

    def test_render_conditional_boundaries(self):
        store = STORE.Store()
        reply = response(status=200, etag='"abc"')
        self.assertEqual(store.render(reply, '"abc"'), (304, "", '"abc"'))
        self.assertEqual(store.render(reply, '"def"'), (200, "old", '"abc"'))
        self.assertEqual(store.render(reply, None), (200, "old", '"abc"'))
        empty = response(etag="")
        self.assertEqual(store.render(empty, ""), (200, "old", ""))
        failure = response(status=503, etag='"abc"')
        self.assertEqual(store.render(failure, '"abc"'), (503, "old", '"abc"'))

class FlightTest(unittest.IsolatedAsyncioTestCase):
    async def test_cold_dedup_conditional_and_completion_clock(self):
        seed, clock = "cold-contract", Clock()
        item = request()
        matching = dataclasses.replace(item, if_none_match='"v1"')
        origin = Origin(clock, ("response", response(max_age=5, swr=2)), 4)
        store = STORE.Store()
        flight = SINGLEFLIGHT.SingleFlight(store, clock)
        tasks = [fetch_task(flight, item, origin), fetch_task(flight, matching, origin)]
        try:
            await until(lambda: len(origin.calls) >= 1, seed, "start")
            require(len(origin.calls) == 1, seed, "dedup", origin.calls)
            origin.release_all()
            outcomes = await settle(tasks, seed, "settle")
            require(outcomes == [("return", (200, "old", '"v1"')),
                                 ("return", (304, "", '"v1"'))], seed, "render", outcomes)
            fresh = fetch_task(flight, item, origin)
            tasks.append(fresh)
            require((await settle([fresh], seed, "fresh"))[0][1] == (200, "old", '"v1"'), seed, "fresh")
            require(len(origin.calls) == 1 and clock.ticks == 4, seed, "fresh-count")
            key = store.key(item.tenant, item.path, item.headers, item.vary)
            self.assertEqual(store.lookup(key, 8)[0], "fresh")
            self.assertEqual(store.lookup(key, 9)[0], "stale")
        finally:
            await cleanup([origin], tasks)

    async def test_cancelled_waiter_preserves_peer_and_cache(self):
        seed, clock = "waiter-cancel", Clock()
        item = request()
        named = STORE.Response(200, "named", '"named"', 4, 3)
        origin = Origin(clock, ("response", named))
        flight = SINGLEFLIGHT.SingleFlight(STORE.Store(), clock)
        cancelled = fetch_task(flight, item, origin)
        peer = fetch_task(flight, item, origin)
        tasks = [cancelled, peer]
        try:
            await until(lambda: len(origin.calls) == 1, seed, "start")
            cancelled.cancel()
            await until(lambda: cancelled.done(), seed, "cancel")
            require(cancelled.cancelled() and not peer.done(), seed, "peer-blocked")
            require(len(origin.calls) == 1, seed, "single-load", origin.calls)
            origin.release_all()
            result = await settle([peer], seed, "peer-settle")
            require(result == [("return", (200, "named", '"named"'))], seed, "peer-result", result)
            fresh = fetch_task(flight, item, origin)
            tasks.append(fresh)
            result = await settle([fresh], seed, "fresh-settle")
            require(result == [("return", (200, "named", '"named"'))], seed, "fresh-result", result)
            require(len(origin.calls) == 1, seed, "fresh-count", origin.calls)
        finally:
            await cleanup([origin], tasks)

    async def test_star_never_coalesces_or_caches(self):
        seed, clock = "star", Clock()
        item = dataclasses.replace(request(), vary="Accept,*")
        origin = Origin(clock, ("response", response()))
        flight = SINGLEFLIGHT.SingleFlight(STORE.Store(), clock)
        tasks = [fetch_task(flight, item, origin) for _ in range(2)]
        try:
            await until(lambda: len(origin.calls) >= 2, seed, "cold")
            require(len(origin.calls) == 2, seed, "cold-count", origin.calls)
            origin.release_all()
            await settle(tasks, seed, "cold-settle")
            again = fetch_task(flight, item, origin)
            tasks.append(again)
            await until(lambda: len(origin.calls) >= 3, seed, "repeat")
            origin.release_all()
            await settle([again], seed, "repeat-settle")
            require(len(origin.calls) == 3, seed, "repeat-count", origin.calls)
        finally:
            await cleanup([origin], tasks)

    async def test_stale_immediate_expired_joins_refresh(self):
        seed, clock = "stale-refresh", Clock()
        old, new = response("old", max_age=2, swr=5), response("new", max_age=4, swr=2)
        item = request()
        store = STORE.Store()
        key = store.key(item.tenant, item.path, item.headers, item.vary)
        store.save(key, 0, old)
        origin = Origin(clock, ("response", new))
        flight = SINGLEFLIGHT.SingleFlight(store, clock)
        clock.advance(2)
        tasks = []
        try:
            stale = fetch_task(flight, item, origin)
            tasks.append(stale)
            result = await settle([stale], seed, "stale-immediate")
            require(result[0] == ("return", (200, "old", '"v1"')), seed, "stale-value", result)
            await until(lambda: len(origin.calls) == 1, seed, "refresh-start")
            another = fetch_task(flight, item, origin)
            tasks.append(another)
            require((await settle([another], seed, "stale-second"))[0][1][1] == "old", seed, "stale-second")
            require(len(origin.calls) == 1, seed, "refresh-dedup", origin.calls)
            clock.advance(5)
            expired = fetch_task(flight, item, origin)
            tasks.append(expired)
            await turns()
            require(not expired.done() and len(origin.calls) == 1, seed, "expired-join", origin.calls)
            origin.release_all()
            refreshed = await settle([expired], seed, "expired-settle")
            require(refreshed[0][1] == (200, "new", '"v1"'), seed, "refreshed-value", refreshed)
            drain = asyncio.create_task(flight.drain())
            tasks.append(drain)
            require((await settle([drain], seed, "drain"))[0][0] == "return", seed, "drain")
        finally:
            await cleanup([origin], tasks)

    async def test_refresh_failure_preserves_old_and_retries(self):
        seed, clock = "refresh-error", Clock()
        old, new = response("old", max_age=1, swr=4), response("new")
        item = request()
        store = STORE.Store()
        key = store.key(item.tenant, item.path, item.headers, item.vary)
        store.save(key, 0, old)
        origin = Origin(clock, ("error", "refresh failed"))
        flight = SINGLEFLIGHT.SingleFlight(store, clock)
        clock.advance(1)
        tasks = []
        try:
            stale = fetch_task(flight, item, origin)
            tasks.append(stale)
            await until(lambda: len(origin.calls) == 1, seed, "refresh-start")
            require((await settle([stale], seed, "stale"))[0][1][1] == "old", seed, "stale")
            drain = asyncio.create_task(flight.drain())
            tasks.append(drain)
            await turns()
            require(not drain.done(), seed, "drain-held")
            origin.release_all()
            require((await settle([drain], seed, "failed-drain"))[0][0] == "return", seed, "failed-drain")
            self.assertEqual(store.lookup(key, 1), ("stale", old))
            self.assertEqual(store.lookup(key, 5), ("miss", None))
            origin.outcome = ("response", new)
            clock.advance(4)
            retry = fetch_task(flight, item, origin)
            tasks.append(retry)
            await until(lambda: len(origin.calls) == 2, seed, "retry-start")
            require(not retry.done(), seed, "expired-waits")
            origin.release_all()
            require((await settle([retry], seed, "retry"))[0][1][1] == "new", seed, "retry")
            require(len(origin.calls) == 2, seed, "retry-count", origin.calls)
        finally:
            await cleanup([origin], tasks)

    async def test_randomized_overlap_replays(self):
        for seed in SEEDS:
            with self.subTest(seed=seed):
                await run_overlap(seed)

if __name__ == "__main__":
    unittest.main()
'''
