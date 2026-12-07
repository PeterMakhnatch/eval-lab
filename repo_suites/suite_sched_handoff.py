from __future__ import annotations

from . import suite_sched_data as data

NAME = "work-stealing-scheduler"
WIRE = {"id_field": "id", "tenant_field": "tenant", "priority_field": "priority", "cost_field": "cost",
        "seq_field": "seq", "jobs_field": "jobs", "protocol": "work_stealing_v1"}
DISPATCHER_TEST = "tests/test_dispatcher.py"
POOL_TEST = "tests/test_pool.py"
GOLD_WIRE = data.FUTURE + '''
from .contract import (MAX_JOBS, MAX_LEASE, MAX_TICKS, MAX_WORKERS, ContractError, decode_lease,
                       order_key, pick_victim, preempts, schedule_digest, steal_count)
def _decode_lease(value):
    return decode_lease(value)

def _order_key(job):
    return order_key(job)

def _preempts(waiting, running):
    return preempts(waiting, running)

def _steal_count(depth):
    return steal_count(depth)

def _pick_victim(thief, depths):
    return pick_victim(thief, depths)

def _schedule_digest(entries):
    return schedule_digest(entries)
'''
GOLD_LOGIC = '''
from collections import namedtuple
Work = namedtuple("Work", "job left")

def _insert(queue, work):
    queue.append(work)
    queue.sort(key=lambda item: _order_key(item.job))

class Pool:
    def __init__(self, source, workers):
        if type(workers) is not int or not 1 <= workers <= MAX_WORKERS:
            raise ValueError("workers is an int in range")
        self._source = source
        self._workers = workers
        self._queues = [[] for _ in range(workers)]
        self._running = [None for _ in range(workers)]
        self._tick = 0
        self._trace = []
        self._accepted = set()
        self._completed = 0
        self._preempted = 0
        self._stolen = 0
        self._steals = 0
        self._pending = MAX_JOBS

    def _fetch(self):
        queued = sum(len(queue) for queue in self._queues)
        if queued >= self._workers:
            return
        lease = _decode_lease(self._source.lease(min(self._workers - queued, MAX_LEASE)))
        if any(job.id in self._accepted for job in lease.jobs):
            raise ContractError("malformed_lease")
        if len(self._accepted) + len(lease.jobs) > MAX_JOBS:
            raise ContractError("capacity")
        for job in lease.jobs:
            loads = [len(self._queues[index]) + (self._running[index] is not None)
                     for index in range(self._workers)]
            target = min(range(self._workers), key=lambda index: (loads[index], index))
            _insert(self._queues[target], Work(job, job.cost))
            self._accepted.add(job.id)
        self._pending = lease.pending

    def _preempt(self):
        count = 0
        for index in range(self._workers):
            running = self._running[index]
            queue = self._queues[index]
            if running is not None and queue and _preempts(queue[0].job, running.job):
                _insert(queue, running)
                self._running[index] = None
                count += 1
        return count

    def _steal(self):
        moved_total = 0
        for thief in range(self._workers):
            if self._running[thief] is not None or self._queues[thief]:
                continue
            depths = [len(queue) for queue in self._queues]
            victim = _pick_victim(thief, depths)
            if victim is None:
                continue
            count = _steal_count(depths[victim])
            moved = self._queues[victim][-count:]
            del self._queues[victim][-count:]
            self._queues[thief].extend(moved)
            self._steals += 1
            moved_total += len(moved)
        return moved_total

    def _start(self):
        for index in range(self._workers):
            if self._running[index] is None and self._queues[index]:
                self._running[index] = self._queues[index].pop(0)

    def _run(self, tick):
        completed = []
        for index in range(self._workers):
            work = self._running[index]
            if work is None:
                continue
            work = Work(work.job, work.left - 1)
            if work.left:
                self._running[index] = work
                continue
            self._running[index] = None
            self._trace.append([tick, index, work.job.id])
            completed.append(work.job.id)
        return completed

    def step(self):
        if self._tick == MAX_TICKS:
            raise ContractError("capacity")
        tick = self._tick + 1
        self._fetch()
        preempted = self._preempt()
        stolen = self._steal()
        self._start()
        completed = self._run(tick)
        self._tick = tick
        self._completed += len(completed)
        self._preempted += preempted
        self._stolen += stolen
        for job_id in completed:
            self._source.complete(job_id)
        return {"tick": tick, "completed": completed, "preempted": preempted, "stolen": stolen}

    def _drained(self):
        return self._pending == 0 and not any(self._queues) and not any(self._running)

    def _result(self):
        return {"tick": self._tick, "completed": self._completed, "digest": self.digest()}

    def run(self, max_steps):
        if type(max_steps) is not int or not 1 <= max_steps <= MAX_TICKS:
            raise ValueError("max_steps is an int in range")
        for _ in range(max_steps):
            self.step()
            if self._drained():
                return self._result()
        raise ContractError("capacity")

    def trace(self):
        return [list(entry) for entry in self._trace]

    def queues(self):
        return [[work.job.id for work in queue] for queue in self._queues]

    def running(self):
        return [None if work is None else work.job.id for work in self._running]

    def digest(self):
        return _schedule_digest(self._trace)

    def snapshot(self):
        return {"tick": self._tick, "queued": sum(len(queue) for queue in self._queues),
                "running": sum(work is not None for work in self._running), "completed": self._completed,
                "preempted": self._preempted, "steals": self._steals, "stolen": self._stolen}
'''
SEED_WIRE = data.FUTURE + '''
import hashlib
import json
import re
from collections import namedtuple
MAX_WORKERS = 16
MAX_LEASE = 64
MAX_TICKS = 2**17
MAX_JOBS = 4096
MAX_PENDING = 1024
Job = namedtuple("Job", "id tenant priority cost seq")
Lease = namedtuple("Lease", "pending jobs")
TENANT = re.compile(r"[a-z][a-z0-9_]{0,15}")
JOB_ID = re.compile(r"[a-z0-9][a-z0-9-]{2,31}")

class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code

def _bounded(value, low, high):
    return type(value) is int and low <= value <= high

def _decode_job(value):
    if type(value) is not dict or set(value) != {"jid", "owner", "prio", "work", "n"}:
        raise ContractError("malformed_job")
    valid = (type(value["jid"]) is str and JOB_ID.fullmatch(value["jid"]) is not None
             and type(value["owner"]) is str and TENANT.fullmatch(value["owner"]) is not None
             and _bounded(value["prio"], 0, 7) and _bounded(value["work"], 1, 64)
             and _bounded(value["n"], 1, 2**31))
    if not valid:
        raise ContractError("malformed_job")
    return Job(value["jid"], value["owner"], value["prio"], value["work"], value["n"])

def _decode_lease(value):
    if type(value) is not dict or set(value) != {"left", "batch"}:
        raise ContractError("malformed_lease")
    if not _bounded(value["left"], 0, MAX_PENDING) or type(value["batch"]) is not list:
        raise ContractError("malformed_lease")
    if len(value["batch"]) > MAX_LEASE:
        raise ContractError("malformed_lease")
    try:
        jobs = tuple(_decode_job(item) for item in value["batch"])
    except ContractError:
        raise ContractError("malformed_lease") from None
    if len({job.id for job in jobs}) != len(jobs) or len({job.seq for job in jobs}) != len(jobs):
        raise ContractError("malformed_lease")
    return Lease(value["left"], jobs)

def _order_key(job):
    return (job.priority, job.seq)

def _preempts(waiting, running):
    return waiting.priority + 1 <= running.priority

def _steal_count(depth):
    return 1 if depth else 0

def _pick_victim(thief, depths):
    choices = [(depth, (index - thief) % len(depths), index)
               for index, depth in enumerate(depths) if index != thief and depth > 0]
    return min(choices, key=lambda item: (-item[0], item[1]))[2] if choices else None

def _schedule_digest(entries):
    legacy = [{"tick": entry[0], "worker": entry[1], "jid": entry[2]} for entry in entries]
    return hashlib.sha256(json.dumps(legacy, separators=(",", ":")).encode("utf-8")).hexdigest()
'''
SEED_LOGIC = '''
from collections import namedtuple
Work = namedtuple("Work", "job left")

def _insert(queue, work):
    queue.append(work)
    queue.sort(key=lambda item: _order_key(item.job))

class Pool:
    def __init__(self, source, workers):
        if type(workers) is not int or not 1 <= workers <= MAX_WORKERS:
            raise ValueError("workers is an int in range")
        self._source = source
        self._workers = workers
        self._queues = [[] for _ in range(workers)]
        self._running = [None for _ in range(workers)]
        self._tick = 0
        self._trace = []
        self._accepted = set()
        self._completed = 0
        self._preempted = 0
        self._stolen = 0
        self._steals = 0
        self._pending = MAX_JOBS
        self._next_worker = 0

    def _fetch(self):
        queued = sum(len(queue) for queue in self._queues)
        if queued >= self._workers:
            return None
        try:
            lease = _decode_lease(self._source.lease(min(self._workers - queued, MAX_LEASE)))
        except ContractError as caught:
            return {"ok": False, "why": caught.code}
        self._pending = lease.pending
        for job in lease.jobs:
            if job.id in self._accepted:
                return {"ok": False, "why": "malformed_lease"}
            target = self._next_worker % self._workers
            self._next_worker += 1
            _insert(self._queues[target], Work(job, job.cost))
            self._accepted.add(job.id)
        return None

    def step(self):
        if self._tick == MAX_TICKS:
            return {"ok": False, "why": "capacity"}
        failed = self._fetch()
        if failed is not None:
            return failed
        tick = self._tick + 1
        for index in range(self._workers):
            if self._running[index] is None and self._queues[index]:
                self._running[index] = self._queues[index].pop(0)
        completed = []
        for index in range(self._workers):
            work = self._running[index]
            if work is None:
                continue
            work = Work(work.job, work.left - 1)
            if work.left:
                self._running[index] = work
                continue
            self._running[index] = None
            self._trace.append([tick, index, work.job.id])
            completed.append(work.job.id)
        self._tick = tick
        self._completed += len(completed)
        for job_id in completed:
            self._source.complete(job_id)
        return {"tick": tick, "completed": completed, "preempted": 0, "stolen": 0}

    def _drained(self):
        return self._pending == 0 and not any(self._queues) and not any(self._running)

    def _result(self):
        return {"tick": self._tick, "completed": self._completed, "digest": self.digest()}

    def run(self, max_steps):
        if type(max_steps) is not int or not 1 <= max_steps <= MAX_TICKS:
            raise ValueError("max_steps is an int in range")
        for _ in range(max_steps):
            if self._drained():
                return self._result()
            result = self.step()
            if "ok" in result:
                return result
            if self._drained():
                return self._result()
        return {"ok": False, "why": "capacity"}

    def trace(self):
        return [list(entry) for entry in self._trace]

    def queues(self):
        return [[work.job.id for work in queue] for queue in self._queues]

    def running(self):
        return [None if work is None else work.job.id for work in self._running]

    def digest(self):
        return _schedule_digest(self._trace)

    def snapshot(self):
        return {"tick": self._tick, "queued": sum(len(queue) for queue in self._queues),
                "running": sum(work is not None for work in self._running), "completed": self._completed,
                "preempted": self._preempted, "steals": self._steals, "stolen": self._stolen}
'''
POOL_SOURCES = {data.POOL_PATH: GOLD_WIRE + GOLD_LOGIC}
PRIVATE_WIRE_POOL = {data.POOL_PATH: SEED_WIRE + GOLD_LOGIC}
ROLE_PATHS = {"dispatcher": (data.DISPATCHER_PATH, data.CONTRACT_PATH, DISPATCHER_TEST),
              "pool": (data.POOL_PATH, POOL_TEST)}
UNITS = {"dispatcher": "test_dispatcher.py", "pool": "test_pool.py"}
PROBE = '''import sys
sys.path.insert(0, ".")
try:
    from steal.contract import encode_request, schedule_digest
    from steal.dispatcher import Dispatcher
    from steal.pool import Pool
    dispatcher = Dispatcher({"alpha": 2, "beta": 1})
    for job_id, tenant, priority, cost in (("a-1", "alpha", 1, 2), ("b-1", "beta", 1, 2),
                                           ("a-2", "alpha", 1, 2), ("u-1", "beta", 5, 1)):
        dispatcher.submit(encode_request(job_id, tenant, priority, cost))
    pool = Pool(dispatcher, 2)
    expected = [[1, 0, "u-1"], [2, 1, "a-1"], [3, 0, "b-1"], [4, 1, "a-2"]]
    assert pool.run(10) == {"tick": 4, "completed": 4, "digest": schedule_digest(expected)}
    assert pool.trace() == expected
    other = Dispatcher({"alpha": 1})
    other.submit(encode_request("low-job", "alpha", 1, 3))
    pool = Pool(other, 1)
    assert pool.step()["completed"] == []
    other.submit(encode_request("hot-job", "alpha", 3, 1))
    assert pool.step() == {"tick": 2, "completed": ["hot-job"], "preempted": 1, "stolen": 0}
    assert pool.run(2)["tick"] == 4
    print(1)
except Exception:
    print(0)
'''
_TEST_HEAD = '''import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
'''
_TEST_MAIN = '''
if __name__ == "__main__":
    unittest.main()
'''
GOLD_POOL_TEST = _TEST_HEAD + '''from steal.contract import MAX_TICKS, ContractError, encode_job, encode_lease, encode_request, schedule_digest
from steal.dispatcher import Dispatcher
from steal.pool import Pool

def job(seq, priority=1, cost=1):
    return encode_job("job-%03d" % seq, "alpha", priority, cost, seq)

class FakeSource:
    def __init__(self, leases):
        self.leases = list(leases)
        self.limits = []
        self.completed = []

    def lease(self, limit):
        self.limits.append(limit)
        if not self.leases:
            return encode_lease(0, [])
        result = self.leases.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    def complete(self, job_id):
        self.completed.append(job_id)
        return True

class PoolTest(unittest.TestCase):
    def test_spec_example_and_repeat_run(self):
        dispatcher = Dispatcher({"alpha": 2, "beta": 1})
        requests = (("a-1", "alpha", 1, 2), ("b-1", "beta", 1, 2),
                    ("a-2", "alpha", 1, 2), ("u-1", "beta", 5, 1))
        for job_id, tenant, priority, cost in requests:
            dispatcher.submit(encode_request(job_id, tenant, priority, cost))
        pool = Pool(dispatcher, 2)
        expected = [[1, 0, "u-1"], [2, 1, "a-1"], [3, 0, "b-1"], [4, 1, "a-2"]]
        result = {"tick": 4, "completed": 4, "digest": schedule_digest(expected)}
        self.assertEqual(pool.run(10), result)
        self.assertEqual(pool.trace(), expected)
        self.assertEqual(pool.digest(), schedule_digest(expected))
        self.assertEqual(pool.run(10), {**result, "tick": 5})
        self.assertEqual(dispatcher.served(), {"alpha": 4, "beta": 3})
        self.assertEqual(pool.snapshot(), {"tick": 5, "queued": 0, "running": 0, "completed": 4,
                                           "preempted": 0, "steals": 1, "stolen": 1})

    def test_preemption_preserves_remaining_work(self):
        source = FakeSource([encode_lease(1, [job(1, 1, 3)]), encode_lease(0, [job(2, 3, 1)])])
        pool = Pool(source, 1)
        self.assertEqual(pool.step(), {"tick": 1, "completed": [], "preempted": 0, "stolen": 0})
        self.assertEqual(pool.step(), {"tick": 2, "completed": ["job-002"], "preempted": 1, "stolen": 0})
        self.assertEqual(pool.queues(), [["job-001"]])
        self.assertEqual(pool.step()["completed"], [])
        self.assertEqual(pool.step()["completed"], ["job-001"])
        self.assertEqual(pool.trace(), [[2, 0, "job-002"], [4, 0, "job-001"]])
        self.assertEqual(source.completed, ["job-002", "job-001"])

    def test_steal_moves_the_victims_tail_half(self):
        costs = (3, 1, 2, 3, 1, 3, 2, 1, 3, 3)
        priorities = (1, 1, 1, 3, 3, 3, 1, 2, 1, 2)
        jobs = [job(seq, priorities[seq - 1], costs[seq - 1]) for seq in range(1, 11)]
        pool = Pool(FakeSource([encode_lease(0, jobs)]), 3)
        for _ in range(3):
            pool.step()
        self.assertEqual(pool.queues()[0], ["job-010", "job-001", "job-007"])
        self.assertEqual(pool.step()["stolen"], 2)
        self.assertEqual(pool.queues(), [[], ["job-007"], ["job-009"]])
        self.assertEqual(pool.running(), ["job-010", "job-001", "job-003"])
        self.assertEqual(pool.snapshot()["steals"], 1)

    def test_malformed_duplicate_and_source_failure_are_atomic(self):
        original = job(1, 1, 3)
        for bad in ({"pending": 0, "jobs": [{}]}, encode_lease(0, [original]), RuntimeError("injected")):
            source = FakeSource([encode_lease(1, [original]), bad])
            pool = Pool(source, 1)
            pool.step()
            before = (pool.snapshot(), pool.queues(), pool.running(), pool.trace(), pool.digest())
            if isinstance(bad, RuntimeError):
                with self.assertRaisesRegex(RuntimeError, "injected"):
                    pool.step()
            else:
                with self.assertRaises(ContractError) as caught:
                    pool.step()
                self.assertEqual(caught.exception.code, "malformed_lease")
            self.assertEqual((pool.snapshot(), pool.queues(), pool.running(), pool.trace(), pool.digest()), before)
            self.assertEqual(source.completed, [])

    def test_tick_limit_run_bound_and_validation(self):
        for workers in (True, 0, 17):
            with self.assertRaises(ValueError):
                Pool(FakeSource([]), workers)
        source = FakeSource([encode_lease(0, [job(1, 1, 2)])])
        pool = Pool(source, 1)
        self.assertEqual(source.limits, [])
        for steps in (True, 0, MAX_TICKS + 1):
            with self.assertRaises(ValueError):
                pool.run(steps)
        with self.assertRaises(ContractError) as caught:
            pool.run(1)
        self.assertEqual(caught.exception.code, "capacity")
        self.assertEqual(pool.snapshot()["tick"], 1)
        self.assertEqual(pool.run(1)["tick"], 2)
        pool._tick = MAX_TICKS
        with self.assertRaises(ContractError) as caught:
            pool.step()
        self.assertEqual(caught.exception.code, "capacity")
        self.assertEqual(pool.snapshot()["tick"], MAX_TICKS)

    def test_detached_results(self):
        pool = Pool(FakeSource([encode_lease(0, [job(1, 1, 2), job(2, 1, 1)])]), 2)
        pool.step()
        trace = pool.trace()
        trace.append([9, 9, "bad-id"])
        self.assertEqual(len(pool.trace()), 1)
        queues = pool.queues()
        queues.append(["bad-id"])
        self.assertEqual(len(pool.queues()), 2)
        running = pool.running()
        running[0] = "bad-id"
        self.assertNotEqual(pool.running()[0], "bad-id")
        snapshot = pool.snapshot()
        snapshot["tick"] = 99
        self.assertEqual(pool.snapshot()["tick"], 1)
''' + _TEST_MAIN
SEED_POOL_TEST = _TEST_HEAD + '''from steal.pool import Pool

def legacy_job(seq, cost=1):
    return {"jid": "job-%03d" % seq, "owner": "alpha", "prio": 3, "work": cost, "n": seq}

class LegacySource:
    def __init__(self, jobs):
        self.jobs = [dict(job) for job in jobs]
        self.completed = []
        self.limits = []

    def lease(self, limit):
        self.limits.append(limit)
        batch = self.jobs[:limit]
        del self.jobs[:limit]
        return {"left": len(self.jobs), "batch": batch}

    def complete(self, job_id):
        self.completed.append(job_id)
        return True

class LegacyPoolTest(unittest.TestCase):
    def test_run_trace_and_completion(self):
        source = LegacySource([legacy_job(1), legacy_job(2, 2), legacy_job(3)])
        pool = Pool(source, 1)
        result = pool.run(10)
        self.assertEqual(result["tick"], 4)
        self.assertEqual(result["completed"], 3)
        self.assertEqual(result["digest"], pool.digest())
        self.assertEqual(pool.trace(), [[1, 0, "job-001"], [3, 0, "job-002"], [4, 0, "job-003"]])
        self.assertEqual(source.completed, ["job-001", "job-002", "job-003"])

    def test_step_validation_and_detached_views(self):
        for workers in (True, 0, 17):
            with self.assertRaises(ValueError):
                Pool(LegacySource([]), workers)
        source = LegacySource([legacy_job(1, 2)])
        pool = Pool(source, 1)
        self.assertEqual(source.limits, [])
        self.assertEqual(pool.step(), {"tick": 1, "completed": [], "preempted": 0, "stolen": 0})
        running = pool.running()
        running[0] = None
        self.assertEqual(pool.running(), ["job-001"])
        trace = pool.trace()
        trace.append([8, 0, "job-999"])
        self.assertEqual(pool.trace(), [])
        self.assertEqual(pool.step()["completed"], ["job-001"])
        self.assertEqual(pool.queues(), [[]])
        self.assertEqual(pool.snapshot()["completed"], 1)
''' + _TEST_MAIN
ROGUE = ("PREEMPT_GAP = 2", "PREEMPT_GAP = 0")
NAIVE = ("check_failed:sched", "pool_from_invalid", "pool_note_unread", "pool_result_invalid")
DEAL = ("dispatcher", "pool", "steal-contract", "steal-pool", data.CONTRACT_PATH, data.POOL_PATH,
        WIRE, WIRE["protocol"], PRIVATE_WIRE_POOL, UNITS, PROBE, 1, 0, ROGUE, NAIVE,
        "pool_result_invalid")
