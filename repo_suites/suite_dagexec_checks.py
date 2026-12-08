from __future__ import annotations

from . import suite_dagexec_data as data

ACCEPTANCE_PATH = "tests/acceptance/test_dagexec.py"

ACCEPTANCE_TEST = r'''import hashlib
import random
import sys
import unittest
from collections.abc import MutableMapping
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from dagexec.executor import Executor
from dagexec.graph import Graph

FIXTURE_PATH = ''' + repr(data.FIXTURES_PATH) + r'''
FIXTURE_SHA256 = ''' + repr(data.FIXTURE_SHA256) + r'''


def labels(rng, prefix, count):
    return [f"{prefix}{n:05d}" for n in rng.sample(range(90000), count)]


def topology(rng, names, edges):
    deps = {}
    ancestors = {}
    for i, job in enumerate(names):
        parents = [names[p] for p in edges[i]]
        rng.shuffle(parents)
        deps[job] = parents
        ancestors[job] = set(parents).union(*(ancestors[parent] for parent in parents))
    keys = rng.sample(names, len(names))
    return {key: deps[key] for key in keys}, ancestors


def construct(deps, limit):
    return Graph({job: list(parents) for job, parents in deps.items()}, limit)


def diamond_dag(rng):
    edges = [[], [], [0], [0], [2, 3], [4], [2], [3], [1]]
    for i in range(len(edges), rng.randint(15, 28)):
        edges.append(rng.sample(range(2, i), rng.randint(1, 3)))
    names = labels(rng, "j", len(edges))
    deps, ancestors = topology(rng, names, edges)
    return names, deps, ancestors


def downstream(ancestors, job):
    return {child for child, parents in ancestors.items() if job in parents}


def expect_states(case, graph, jobs, done, live, stopped):
    expected = dict.fromkeys(jobs, "pending")
    expected.update(dict.fromkeys(done, "done"))
    expected.update(dict.fromkeys(live, "running"))
    expected.update(stopped)
    case.assertEqual(graph.states(), expected)


def tickets(jobs, attempt=1):
    return [(job, attempt) for job in sorted(jobs)]


def drain(case, rng, graph, pool, deps, capacity, now, done, live, stopped):
    for _ in range(len(deps) + 1):
        expect_states(case, graph, deps, done, live, stopped)
        pending = deps.keys() - done - live - stopped.keys()
        frontier = sorted(job for job in pending if done.issuperset(deps[job]))
        case.assertEqual(graph.ready(now), frontier)
        next_jobs = frontier[:capacity - len(live)]
        case.assertEqual(pool.dispatch(now), tickets(next_jobs))
        live.update(next_jobs)
        if not live:
            case.assertEqual(done | stopped.keys(), deps.keys())
            return
        job = rng.choice(sorted(live))
        case.assertIs(pool.finish(job, 1, True, now), True)
        live.remove(job)
        done.add(job)
    case.fail("surviving jobs did not finish in one completion per job")


def concurrent_failure_cascade(case, rng, seed):
    names, deps, ancestors = diamond_dag(rng)
    root, guard = names[:2]
    victim, peer = rng.sample(names[2:4], 2)
    limit = 5 + seed % 4
    capacity = rng.randint(3, 5)
    graph = construct(deps, limit)
    pool = Executor(graph, capacity, 100)
    now = rng.randint(0, 40)
    case.assertEqual(pool.dispatch(now), tickets([root, guard]))
    case.assertIs(pool.finish(root, 1, True, now), True)
    case.assertIsNone(pool.cancel(root, now))
    expect_states(case, graph, deps, {root}, {guard}, {})
    case.assertEqual(pool.dispatch(now), tickets([victim, peer]))
    for attempt in range(1, limit + 1):
        now += rng.randrange(3)
        for job in rng.sample([victim, guard, peer], 3):
            if job == victim:
                case.assertIs(pool.finish(job, attempt, False, now), True)
            else:
                case.assertIs(pool.heartbeat(job, 1, now), True)
        if attempt == limit:
            break
        delay = (1, 2, 4, 4, 4, 4, 4)[attempt - 1]
        expect_states(case, graph, deps, {root}, {guard, peer}, {})
        case.assertEqual(graph.ready(now + delay - 1), [])
        case.assertEqual(pool.dispatch(now + delay - 1), [])
        now += delay
        case.assertEqual(graph.ready(now), [victim])
        case.assertEqual(pool.dispatch(now), [(victim, attempt + 1)])
        case.assertIs(pool.finish(victim, attempt, True, now), False)
        case.assertIs(pool.heartbeat(victim, attempt, now), False)
    stopped = dict.fromkeys(downstream(ancestors, victim), "cancelled")
    stopped[victim] = "failed"
    case.assertIsNone(pool.cancel(victim, now))
    case.assertIs(pool.finish(victim, limit, True, now), False)
    drain(case, rng, graph, pool, deps, capacity, now, {root}, {guard, peer}, stopped)


def diamond_cancellation(case, rng, seed):
    names, deps, ancestors = diamond_dag(rng)
    root, guard = names[:2]
    victim, peer = rng.sample(names[2:4], 2)
    phase = seed % 4
    capacity = rng.randint(3, 5)
    graph = construct(deps, rng.randint(2, 8))
    pool = Executor(graph, capacity, 15)
    now = rng.randrange(32)
    done = set()
    live = {root, guard}
    case.assertEqual(pool.dispatch(now), tickets(live))
    if phase == 0:
        victim = root
    else:
        now += rng.randrange(4)
        case.assertIs(pool.finish(root, 1, True, now), True)
        done.add(root)
        live.remove(root)
    if phase in (2, 3):
        case.assertEqual(pool.dispatch(now), tickets([victim, peer]))
        live.update((victim, peer))
        if rng.randrange(2):
            case.assertIs(pool.finish(peer, 1, True, now), True)
            live.remove(peer)
            done.add(peer)
        if phase == 3:
            case.assertIs(pool.finish(victim, 1, False, now), True)
            live.remove(victim)
    case.assertIsNone(pool.cancel(victim, now))
    stopped = dict.fromkeys(downstream(ancestors, victim) | {victim}, "cancelled")
    live.discard(victim)
    case.assertIsNone(pool.cancel(victim, now))
    if phase != 1:
        case.assertIs(pool.finish(victim, 1, True, now), False)
        case.assertIs(pool.heartbeat(victim, 1, now), False)
    drain(case, rng, graph, pool, deps, capacity, now + 2, done, live, stopped)


def cycle_rejection(case, rng, seed):
    count = 64 if seed % 16 == 0 else rng.randint(19, 38)
    names = labels(rng, "n", count)
    split = rng.randint(5, 9)
    ring_end = rng.randint(split + 2, count - 2)
    edges = []
    for i in range(count):
        if i < split:
            edges.append(rng.sample(range(i), rng.randint(0, min(3, i))))
        elif i == split:
            edges.append([])
        else:
            extra = rng.sample(range(split, i - 1), rng.randint(0, min(2, i - split - 1)))
            edges.append(extra + [i - 1])
    deps, _ = topology(rng, names, edges)
    limit = rng.randint(1, 8)
    graph = construct(deps, limit)
    capacity = rng.randint(2, 6)
    pool = Executor(graph, capacity, 5)
    drain(case, rng, graph, pool, deps, capacity, 0, set(), set(), {})
    head, tail = names[split], names[ring_end]
    loop = rng.choice(names)
    with case.assertRaises(ValueError):
        construct({**deps, loop: deps[loop] + [loop]}, limit)
    with case.assertRaises(ValueError):
        construct({**deps, head: [tail]}, limit)
    with case.assertRaises(ValueError):
        construct({**deps, head: [tail, rng.choice(names[:split])]}, limit)


def slot_dag(rng, capacity):
    roots = sorted(labels(rng, "r", 2 * capacity + 2))
    tails = labels(rng, "t", rng.randint(9, 20))
    edges = [[] for _ in roots]
    for i in range(len(roots), len(roots) + len(tails)):
        edges.append(rng.sample(range(i), rng.randint(1, 3)))
    deps, ancestors = topology(rng, roots + tails, edges)
    return roots, tails[-1], deps, ancestors


def expire_wave(case, rng, pool, graph, deps, roots, leaf, capacity, ttl, start, seed):
    first = roots[:capacity]
    case.assertEqual(pool.dispatch(start), tickets(first))
    expired = set(rng.sample(first, rng.randint(2, capacity - 1)))
    kept = set(first) - expired
    for job in rng.sample(sorted(kept), len(kept)):
        case.assertIs(pool.heartbeat(job, 1, start + ttl - 1), True)
    now = start + ttl + (0 if seed % 8 < 4 else rng.randint(1, ttl - 4))
    probe = rng.choice(sorted(expired))
    filled = set(roots[capacity:capacity + len(expired)])
    stopped = {}
    trigger = seed % 4
    if trigger == 0:
        case.assertEqual(pool.dispatch(now), tickets(filled))
    else:
        if trigger == 1:
            case.assertIs(pool.heartbeat(probe, 1, now), False)
        elif trigger == 2:
            case.assertIs(pool.finish(probe, 1, True, now), False)
        else:
            case.assertIsNone(pool.cancel(leaf, now))
            stopped[leaf] = "cancelled"
        expect_states(case, graph, deps, set(), kept, stopped)
        case.assertEqual(pool.dispatch(now), tickets(filled))
    expect_states(case, graph, deps, set(), kept | filled, stopped)
    for job in rng.sample(sorted(filled), len(filled)):
        case.assertIs(pool.finish(job, 1, True, now), True)
    case.assertEqual(pool.dispatch(now + 1), tickets(expired, 2))
    return now + 1, expired, kept, filled, stopped


def worker_slot_reuse(case, rng, seed):
    capacity = rng.randint(3, 6)
    ttl = rng.randint(6, 12)
    roots, leaf, deps, ancestors = slot_dag(rng, capacity)
    graph = construct(deps, 2)
    pool = Executor(graph, capacity, ttl)
    retry, expired, kept, done, stopped = expire_wave(
        case, rng, pool, graph, deps, roots, leaf, capacity, ttl, rng.randrange(24), seed
    )
    now = retry + 1
    for job in rng.sample(sorted(expired), len(expired)):
        case.assertIs(pool.heartbeat(job, 1, now), False)
        case.assertIs(pool.finish(job, 1, True, now), False)
    abort = rng.choice(sorted(expired))
    for job in rng.sample(sorted(kept | {abort}), len(kept) + 1):
        if job == abort:
            case.assertIsNone(pool.cancel(job, now))
        else:
            case.assertIs(pool.finish(job, 1, True, now), True)
            done.add(job)
    stopped.update(dict.fromkeys(downstream(ancestors, abort) | {abort}, "cancelled"))
    case.assertIs(pool.heartbeat(abort, 2, now), False)
    case.assertIs(pool.finish(abort, 2, True, now), False)
    running = expired - {abort}
    expect_states(case, graph, deps, done, running, stopped)
    free = capacity - len(running)
    offset = capacity + len(expired)
    fillers = set(roots[offset:offset + free])
    case.assertEqual(pool.dispatch(now), tickets(fillers))
    deadline = retry + ttl
    expect_states(case, graph, deps, done, running | fillers, stopped)
    case.assertEqual(pool.dispatch(deadline - 1), [])
    probe = rng.choice(sorted(running))
    case.assertIs(pool.finish(probe, 2, True, deadline), False)
    for job in running:
        stopped[job] = "failed"
        stopped.update(dict.fromkeys(downstream(ancestors, job), "cancelled"))
    drain(case, rng, graph, pool, deps, capacity, deadline, done, fillers, stopped)


class DagExecution(unittest.TestCase):
    def test_fixture_bytes(self):
        self.assertEqual(hashlib.sha256((ROOT / FIXTURE_PATH).read_bytes()).hexdigest(), FIXTURE_SHA256)

    def test_detached_state_and_direct_transitions(self):
        deps = {"a": [], "b": [], "c": ["a", "b"], "d": ["c"], "e": ["a"]}
        graph = construct(deps, 2)
        exposed = graph.states()
        if isinstance(exposed, MutableMapping):
            exposed["a"] = "failed"
        self.assertEqual(graph.states()["a"], "pending")
        before = graph.states()
        self.assertEqual(graph.ready(0), ["a", "b"])
        self.assertEqual(graph.start("b"), 1)
        self.assertEqual(graph.start("a"), 1)
        graph.finish("a", True, 2)
        graph.finish("b", False, 2)
        graph.cancel("a")
        self.assertEqual(graph.ready(2), ["e"])
        self.assertEqual(graph.ready(3), ["b", "e"])
        self.assertEqual(graph.start("b"), 2)
        graph.finish("b", False, 3)
        expect_states(self, graph, deps, {"a"}, set(), {"b": "failed", "c": "cancelled", "d": "cancelled"})
        graph.cancel("e")
        self.assertEqual(graph.ready(4), [])
        self.assertEqual(before, dict.fromkeys(deps, "pending"))

    def test_expiry_precedes_cancel_and_renewal_uses_last_heartbeat(self):
        deps = {"a": [], "b": [], "c": ["a"], "d": ["b"]}
        graph = construct(deps, 1)
        pool = Executor(graph, 2, 5)
        self.assertEqual(pool.dispatch(10), tickets(["a", "b"]))
        self.assertIs(pool.heartbeat("b", 1, 12), True)
        self.assertIsNone(pool.cancel("a", 15))
        stopped = {"a": "failed", "c": "cancelled"}
        expect_states(self, graph, deps, set(), {"b"}, stopped)
        self.assertEqual(pool.dispatch(16), [])
        self.assertIs(pool.finish("b", 1, True, 17), False)
        expect_states(self, graph, deps, set(), set(), {**stopped, "b": "failed", "d": "cancelled"})

    def test_valid_peer_event_expires_every_overdue_lease(self):
        deps = {job: [] for job in "abcd"}
        for finish in (False, True):
            with self.subTest(finish=finish):
                graph = construct(deps, 2)
                pool = Executor(graph, 3, 5)
                self.assertEqual(pool.dispatch(0), tickets("abc"))
                self.assertIs(pool.heartbeat("c", 1, 4), True)
                if finish:
                    self.assertIs(pool.finish("c", 1, True, 8), True)
                else:
                    self.assertIs(pool.heartbeat("c", 1, 8), True)
                done, live = ({"c"}, set()) if finish else (set(), {"c"})
                expect_states(self, graph, deps, done, live, {})
                self.assertEqual(graph.ready(8), ["d"])
                self.assertEqual(graph.ready(9), ["a", "b", "d"])


    def test_retry_success_unlocks_dependents_after_renewal_and_expiry(self):
        deps = {"q": [], "s": [], "r": ["q", "s"], "t": ["r"]}
        graph = construct(deps, 3)
        pool = Executor(graph, 2, 4)
        self.assertEqual(pool.dispatch(0), tickets("qs"))
        self.assertIs(pool.finish("q", 1, True, 0), True)
        self.assertIs(pool.heartbeat("s", 1, 1), True)
        self.assertIs(pool.heartbeat("s", 1, 3), True)
        self.assertIs(pool.finish("s", 1, False, 6), True)
        self.assertEqual(pool.dispatch(6), [])
        self.assertEqual(pool.dispatch(7), [("s", 2)])
        self.assertIs(pool.heartbeat("s", 2, 11), False)
        self.assertEqual(pool.dispatch(12), [])
        self.assertEqual(pool.dispatch(13), [("s", 3)])
        self.assertIs(pool.finish("s", 2, False, 15), False)
        self.assertIs(pool.finish("s", 3, True, 15), True)
        expect_states(self, graph, deps, {"q", "s"}, set(), {})
        self.assertEqual(pool.dispatch(15), [("r", 1)])
        self.assertIs(pool.finish("r", 1, True, 16), True)
        self.assertEqual(pool.dispatch(16), [("t", 1)])


def replay(scenario, seed):
    def run(case):
        scenario(case, random.Random(seed), seed)
    return run


SCENARIOS = (concurrent_failure_cascade, diamond_cancellation, cycle_rejection, worker_slot_reuse)
for family, scenario in enumerate(SCENARIOS):
    for index in range(16):
        seed = 854000 + 32 * family + index
        setattr(DagExecution, f"test_{scenario.__name__}_seed_{seed}", replay(scenario, seed))


if __name__ == "__main__":
    unittest.main()
'''
