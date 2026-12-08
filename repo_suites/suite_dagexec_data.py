import hashlib
import json

INIT_PATH = "dagexec/__init__.py"
GRAPH_PATH = "dagexec/graph.py"
SPEC_PATH = "docs/dagexec.md"
FIXTURES_PATH = "fixtures/dags.json"
SMOKE_PATH = "tests/test_smoke.py"

SPEC = r'''# Deterministic DAG execution
The planner owns `dagexec.graph`; the worker owns `dagexec.executor`. The executor issues tickets for concurrent work and the graph owns job state. The caller drives all events with an integer clock. Use only the Python standard library; do not use real time, threads, randomness, network services, environment inputs or file reads in either implementation. No actual worker process is required.

## `dagexec.graph.Graph`
`Graph(deps, max_attempts)` takes a dictionary of 1 to 64 jobs. Each job ID is a nonempty string. Each value is a list of distinct job IDs naming that job's prerequisites. Every prerequisite must be a key in the dictionary. A graph may have multiple roots and disconnected components. Reject invalid inputs and every directed cycle (including self-dependencies and cycles in disconnected components) with `ValueError` during construction. `max_attempts` is an integer from 1 to 8 inclusive and counts the initial attempt, not just retries. A Boolean is not an integer. Do not mutate or retain mutable references to the caller's dependency lists or dictionary.

Each job starts in state `pending`, with zero attempts and an initial due tick of 0. The other states are `running`, `done`, `failed`, and `cancelled`. The last three are terminal; no operation reopens a terminal job.

- `ready(now)` returns a new list of eligible job IDs in ascending string order. A job is eligible only when its state is `pending`, every prerequisite is `done`, and its due tick is at most `now`. It makes no state changes.
- `start(job)` changes an eligible job to `running`, increments its attempt count and returns that count (the first attempt is 1). The executor calls `start` only for jobs selected from `ready(now)`.
- `finish(job, ok, now)` completes an attempt for a running job. When `ok` is true, change the state to `done`. When `ok` is false and attempts remain, change the state to `pending` and set its retry due tick to `now + min(4, 2 ** (attempt - 1))`, where `attempt` is the count returned for the failed attempt. The first retry waits 1 tick, the second waits 2 ticks, and every subsequent retry waits 4 ticks. A failed attempt that will retry does not cancel any job. When no attempts remain, change the state to `failed` and cancel all nonterminal descendants transitively, leaving other jobs unchanged.
- `cancel(job)` cancels a nonterminal job and every nonterminal descendant transitively, even if a job is running or waiting for a retry. It leaves terminal jobs unchanged. Calling `cancel` on a terminal job changes nothing. Neither cancellation nor failure propagates to ancestors or independent branches.
- `states()` returns a detached dictionary mapping every job ID to its current state. Mutating the returned dictionary does not affect the graph.

A descendant is any job directly or indirectly dependent on the given job. Cancellation follows dependency edges in that direction only. Graph state does not itself track worker leases or capacity.

## `dagexec.executor.Executor`
`Executor(graph, capacity, ttl)` takes an already constructed `Graph`; `capacity` and `ttl` are positive integers, not Booleans. The executor starts with no active leases. Capacity counts active leases, not pending jobs or jobs waiting for retry. A ticket is the tuple `(job, attempt)`; an active lease associates that ticket with a deadline tick.

The external caller supplies nonnegative, nondecreasing integer ticks to every executor operation. Several events can occur at the same tick; their call order determines their effects. Every timed operation first expires all active leases whose deadlines are at most its supplied tick, even when the operation itself will ignore a stale ticket. A lease is valid only strictly before its deadline. Expiry consumes the lease, frees its slot and calls `graph.finish(job, False, now)` with the observed tick `now`, not the original deadline. Thus retry backoff starts at the observation tick even when a caller skips ticks. Expiry never dispatches work or increments attempts on its own.

- `dispatch(now)` fills free slots with eligible jobs from `graph.ready(now)` in ascending job ID order. For each selected job, call `graph.start(job)` and create an active lease with deadline `now + ttl`. Return a list of the new tickets in dispatch order, or an empty list when nothing can start. Do not return tickets that were already active.
- `heartbeat(job, attempt, now)` returns `True` only if that exact ticket is still active after expiry. For a valid ticket renew its deadline to `now + ttl`. Otherwise return `False` without altering any remaining lease or graph state.
- `finish(job, attempt, ok, now)` returns `True` only if that exact ticket is still active after expiry. Consume its lease, free its slot and call `graph.finish(job, ok, now)` with the Boolean result. Otherwise return `False` without altering any remaining lease or graph state.
- `cancel(job, now)` calls `graph.cancel(job)` after expiry, releases every lease for a cancelled job, and returns `None`. It does not start new work. The jobs and tickets of unrelated branches remain unaffected by cancellation.

A stale ticket cannot renew or complete a newer attempt of the same job, an expired lease, a cancelled job or a completed job. New work starts only through explicit `dispatch` calls, including after successful completion, failure, cancellation or heartbeat. The caller does not mutate the graph directly during executor operation. Graph and executor callers use valid job IDs; a stale ticket may specify an attempt that is not active. Graph methods are synchronous, and no asynchronous or transport implementation is necessary.

## Public sample
`fixtures/dags.json` is a frozen JSON document with protocol `dagexec_v1` and a `graphs` list of exactly 3 entries. Each entry includes `name`, `deps`, and `order`, the expected one-slot dispatch order when all jobs succeed. `tests/test_smoke.py` executes each graph through the executor. The sample is illustrative; it does not check cycle rejection, retries, lease expiry, heartbeat or cancellation.
'''

FIXTURES = {
    "protocol": "dagexec_v1",
    "graphs": [
        {
            "name": "chain",
            "deps": {"package": ["compile"], "compile": ["lint"], "lint": []},
            "order": ["lint", "compile", "package"],
        },
        {
            "name": "diamond",
            "deps": {"plan": [], "east": ["plan"], "west": ["plan"], "merge": ["east", "west"]},
            "order": ["plan", "east", "west", "merge"],
        },
        {
            "name": "independent-branches",
            "deps": {"archive": ["fetch"], "fetch": [], "index": ["verify"], "verify": []},
            "order": ["fetch", "archive", "verify", "index"],
        },
    ],
}
FIXTURES_JSON = json.dumps(FIXTURES, indent=2, sort_keys=True) + "\n"
FIXTURE_SHA256 = hashlib.sha256(FIXTURES_JSON.encode("utf-8")).hexdigest()

_GRAPH_INIT = '''class Graph:
    def __init__(self, deps, max_attempts):
        if type(max_attempts) is not int or not 1 <= max_attempts <= 8:
            raise ValueError("max_attempts")
        if type(deps) is not dict or not 1 <= len(deps) <= 64:
            raise ValueError("deps")
        if any(type(job) is not str or not job for job in deps):
            raise ValueError("job")
        self._deps = {}
        for job, parents in deps.items():
            if type(parents) is not list or len(parents) > len(deps):
                raise ValueError("parents")
            if any(type(parent) is not str or parent not in deps for parent in parents):
                raise ValueError("parent")
            if len(set(parents)) != len(parents):
                raise ValueError("duplicate parent")
            self._deps[job] = tuple(parents)
        self._max_attempts = max_attempts
        self._states = {job: "pending" for job in self._deps}
        self._attempts = dict.fromkeys(self._deps, 0)
        self._due = dict.fromkeys(self._deps, 0)
'''

_GRAPH_ORDER = '''        self._order = tuple(TopologicalSorter(self._deps).static_order())
'''

_GRAPH_SHARED = '''
    def ready(self, now):
        return sorted(job for job, parents in self._deps.items()
                      if self._states[job] == "pending" and self._due[job] <= now
                      and all(self._states[parent] == "done" for parent in parents))

    def start(self, job):
        assert self._states[job] == "pending"
        assert all(self._states[parent] == "done" for parent in self._deps[job])
        assert self._attempts[job] < self._max_attempts
        self._states[job] = "running"
        self._attempts[job] += 1
        return self._attempts[job]

    def states(self):
        return dict(self._states)
'''

SEED_GRAPH = _GRAPH_INIT + _GRAPH_SHARED + '''
    def finish(self, job, ok, now):
        assert self._states[job] == "running"
        self._states[job] = "done" if ok else "failed"

    def cancel(self, job):
        if self._states[job] in ("pending", "running"):
            self._states[job] = "cancelled"
'''

_GRAPH_DAG = "from graphlib import TopologicalSorter\n\n\n" + _GRAPH_INIT + _GRAPH_ORDER + _GRAPH_SHARED

_GRAPH_CASCADE = '''
    def _cancel_descendants(self, job):
        affected = {job}
        for candidate in self._order:
            if any(parent in affected for parent in self._deps[candidate]):
                affected.add(candidate)
                if self._states[candidate] in ("pending", "running"):
                    self._states[candidate] = "cancelled"

    def cancel(self, job):
        if self._states[job] in ("pending", "running"):
            self._states[job] = "cancelled"
            self._cancel_descendants(job)
'''

PRIVATE_GRAPH = _GRAPH_DAG + '''
    def finish(self, job, ok, now):
        assert self._states[job] == "running"
        if ok:
            self._states[job] = "done"
        else:
            self._states[job] = "failed"
            self._cancel_descendants(job)
''' + _GRAPH_CASCADE

GOLD_GRAPH = _GRAPH_DAG + '''
    def finish(self, job, ok, now):
        assert self._states[job] == "running"
        if ok:
            self._states[job] = "done"
        elif self._attempts[job] < self._max_attempts:
            self._states[job] = "pending"
            self._due[job] = now + min(4, 2 ** (self._attempts[job] - 1))
        else:
            self._states[job] = "failed"
            self._cancel_descendants(job)
''' + _GRAPH_CASCADE

SMOKE_TEST_TEXT = '''import json
import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dagexec.executor import Executor
from dagexec.graph import Graph


class SmokeTest(unittest.TestCase):
    def test_three_public_graphs(self):
        root = Path(__file__).resolve().parents[1]
        payload = json.loads((root / "fixtures/dags.json").read_text(encoding="utf-8"))
        self.assertEqual(payload["protocol"], "dagexec_v1")
        self.assertEqual(len(payload["graphs"]), 3)
        for case in payload["graphs"]:
            with self.subTest(name=case["name"]):
                graph = Graph(case["deps"], max_attempts=3)
                executor = Executor(graph, capacity=1, ttl=2)
                expected = dict.fromkeys(case["deps"], "pending")
                self.assertEqual(graph.states(), expected)
                for index, job in enumerate(case["order"]):
                    now = index * 2
                    self.assertEqual(executor.dispatch(now), [(job, 1)])
                    expected[job] = "running"
                    self.assertEqual(graph.states(), expected)
                    self.assertIs(executor.finish(job, 1, True, now + 1), True)
                    expected[job] = "done"
                    self.assertEqual(graph.states(), expected)
                self.assertEqual(graph.states(), dict.fromkeys(case["deps"], "done"))
                self.assertEqual(executor.dispatch(2 * len(case["order"])), [])


if __name__ == "__main__":
    unittest.main()
'''

SEED_FILES: dict[str, str] = {
    INIT_PATH: "",
    SPEC_PATH: SPEC,
    GRAPH_PATH: SEED_GRAPH,
    FIXTURES_PATH: FIXTURES_JSON,
    SMOKE_PATH: SMOKE_TEST_TEXT,
}
