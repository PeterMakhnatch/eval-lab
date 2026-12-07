FUTURE = "from __future__ import annotations\n"

CONTRACT_PATH = "steal/contract.py"
DISPATCHER_PATH = "steal/dispatcher.py"
POOL_PATH = "steal/pool.py"
GOLD_CONTRACT = FUTURE + '''
import hashlib
import json
import re
from collections import namedtuple

ID_FIELD = "id"
TENANT_FIELD = "tenant"
PRIORITY_FIELD = "priority"
COST_FIELD = "cost"
SEQ_FIELD = "seq"
PENDING_FIELD = "pending"
JOBS_FIELD = "jobs"
PROTOCOL = "work_stealing_v1"
STEAL_POLICY = "tail_half"
MAX_TENANTS = 16
MAX_WEIGHT = 64
MAX_PRIORITY = 7
PREEMPT_GAP = 2
MAX_COST = 64
MAX_SEQ = 2**31
MAX_PENDING = 1024
MAX_JOBS = 4096
MAX_LEASE = 64
MAX_WORKERS = 16
MAX_TICKS = 2**17
STRIDE = 2**16
MAX_PASS = 2**40
TENANT = re.compile(r"[a-z][a-z0-9_]{0,15}")
JOB_ID = re.compile(r"[a-z0-9][a-z0-9-]{2,31}")
ERRORS = ("malformed_request", "malformed_job", "malformed_lease", "unknown_tenant", "id_conflict",
          "unknown_job", "capacity")
Request = namedtuple("Request", "id tenant priority cost")
Job = namedtuple("Job", "id tenant priority cost seq")
Lease = namedtuple("Lease", "pending jobs")
_REQUEST_FIELDS = (ID_FIELD, TENANT_FIELD, PRIORITY_FIELD, COST_FIELD)
_JOB_FIELDS = _REQUEST_FIELDS + (SEQ_FIELD,)
_LEASE_FIELDS = (PENDING_FIELD, JOBS_FIELD)

class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code

def _bounded(value, low, high):
    return type(value) is int and low <= value <= high

def _fields(value, fields):
    return (type(value) is dict and len(value) == len(fields)
            and all(type(key) is str and key in fields for key in value))

def valid_tenant(value):
    return type(value) is str and TENANT.fullmatch(value) is not None

def valid_job_id(value):
    return type(value) is str and JOB_ID.fullmatch(value) is not None

def valid_priority(value):
    return _bounded(value, 0, MAX_PRIORITY)

def valid_cost(value):
    return _bounded(value, 1, MAX_COST)

def valid_seq(value):
    return _bounded(value, 1, MAX_SEQ)

def valid_weight(value):
    return _bounded(value, 1, MAX_WEIGHT)

def valid_weights(value):
    return (type(value) is dict and 1 <= len(value) <= MAX_TENANTS
            and all(valid_tenant(name) and valid_weight(weight) for name, weight in value.items()))

def _request_ok(job_id, tenant, priority, cost):
    return (valid_job_id(job_id) and valid_tenant(tenant)
            and valid_priority(priority) and valid_cost(cost))

def encode_request(id, tenant, priority, cost):
    if not _request_ok(id, tenant, priority, cost):
        raise ValueError("request arguments are valid")
    return dict(zip(_REQUEST_FIELDS, (id, tenant, priority, cost)))

def decode_request(value):
    if not _fields(value, _REQUEST_FIELDS):
        raise ContractError("malformed_request")
    fields = tuple(value[name] for name in _REQUEST_FIELDS)
    if not _request_ok(*fields):
        raise ContractError("malformed_request")
    return Request(*fields)

def _job_ok(id, tenant, priority, cost, seq):
    return _request_ok(id, tenant, priority, cost) and valid_seq(seq)

def encode_job(id, tenant, priority, cost, seq):
    if not _job_ok(id, tenant, priority, cost, seq):
        raise ValueError("job arguments are valid")
    return dict(zip(_JOB_FIELDS, (id, tenant, priority, cost, seq)))

def decode_job(value):
    if not _fields(value, _JOB_FIELDS):
        raise ContractError("malformed_job")
    fields = tuple(value[name] for name in _JOB_FIELDS)
    if not _job_ok(*fields):
        raise ContractError("malformed_job")
    return Job(*fields)

def _decode_jobs(jobs):
    if type(jobs) not in (list, tuple) or len(jobs) > MAX_LEASE:
        return None
    try:
        decoded = tuple(decode_job(item) for item in jobs)
    except ContractError:
        return None
    if len({job.id for job in decoded}) != len(decoded):
        return None
    if len({job.seq for job in decoded}) != len(decoded):
        return None
    return decoded

def _lease(pending, jobs):
    if not _bounded(pending, 0, MAX_PENDING):
        return None
    decoded = _decode_jobs(jobs)
    return None if decoded is None else Lease(pending, decoded)

def encode_lease(pending, jobs):
    decoded = _lease(pending, jobs)
    if decoded is None:
        raise ValueError("lease arguments are valid")
    return dict(zip(_LEASE_FIELDS, (pending, [encode_job(*job) for job in decoded.jobs])))

def decode_lease(value):
    if not _fields(value, _LEASE_FIELDS) or type(value[JOBS_FIELD]) is not list:
        raise ContractError("malformed_lease")
    decoded = _lease(*(value[name] for name in _LEASE_FIELDS))
    if decoded is None:
        raise ContractError("malformed_lease")
    return decoded

def order_key(job):
    if type(job) is not Job:
        raise ValueError("job is a Job")
    encode_job(*job)
    return (-job.priority, job.seq)

def preempts(waiting, running):
    order_key(waiting)
    order_key(running)
    return waiting.priority >= running.priority + PREEMPT_GAP

def steal_count(depth):
    if not _bounded(depth, 0, MAX_PENDING):
        raise ValueError("depth is in bounds")
    return (depth + 1) // 2

def pick_victim(thief, depths):
    if (type(depths) not in (list, tuple) or not 1 <= len(depths) <= MAX_WORKERS
            or type(thief) is not int or not 0 <= thief < len(depths)
            or any(not _bounded(depth, 0, MAX_PENDING) for depth in depths)):
        raise ValueError("thief and depths are valid")
    best = None
    for victim in range(len(depths)):
        depth = depths[victim]
        if victim == thief or depth == 0:
            continue
        key = (-depth, (victim - thief) % len(depths))
        if best is None or key < best[0]:
            best = (key, victim)
    return None if best is None else best[1]

def charge(passed, cost, weight):
    if not _bounded(passed, 0, MAX_PASS) or not valid_cost(cost) or not valid_weight(weight):
        raise ValueError("charge arguments are valid")
    result = passed + cost * STRIDE // weight
    if result > MAX_PASS:
        raise ContractError("capacity")
    return result

def _valid_entry(entry):
    return (type(entry) is list and len(entry) == 3 and _bounded(entry[0], 1, MAX_TICKS)
            and _bounded(entry[1], 0, MAX_WORKERS - 1) and valid_job_id(entry[2]))

def schedule_digest(entries):
    if (type(entries) not in (list, tuple) or len(entries) > MAX_JOBS
            or any(not _valid_entry(entry) for entry in entries)):
        raise ValueError("trace entries are valid")
    copied = [list(entry) for entry in entries]
    text = json.dumps(copied, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
'''
GOLD_DISPATCHER = FUTURE + '''
from .contract import (MAX_JOBS, MAX_LEASE, MAX_PENDING, MAX_SEQ, ContractError, charge, decode_job, decode_request,
                       encode_job, encode_lease, order_key, valid_job_id, valid_weights)
class Dispatcher:
    def __init__(self, weights, capacity=MAX_PENDING):
        if not valid_weights(weights) or type(capacity) is not int or not 1 <= capacity <= MAX_PENDING:
            raise ValueError("weights and capacity are valid")
        self._weights = dict(weights)
        self._capacity = capacity
        self._jobs, self._states = {}, {}
        self._seq = 0
        self._passes = {name: 0 for name in self._weights}
        self._served = {name: 0 for name in self._weights}
    def submit(self, request):
        decoded = decode_request(request)
        recorded = self._jobs.get(decoded.id)
        if recorded is not None:
            fields = (decoded.tenant, decoded.priority, decoded.cost)
            if fields == (recorded.tenant, recorded.priority, recorded.cost):
                return encode_job(*recorded)
            raise ContractError("id_conflict")
        if decoded.tenant not in self._weights:
            raise ContractError("unknown_tenant")
        if self.pending() >= self._capacity or len(self._jobs) >= MAX_JOBS or self._seq >= MAX_SEQ:
            raise ContractError("capacity")
        active = {job.tenant for job in self._jobs.values() if self._states[job.id] == "pending"}
        if decoded.tenant not in active and active:
            self._passes[decoded.tenant] = max(self._passes[decoded.tenant],
                                                min(self._passes[name] for name in active))
        job = decode_job(encode_job(decoded.id, decoded.tenant, decoded.priority, decoded.cost, self._seq + 1))
        self._jobs[job.id] = job
        self._states[job.id] = "pending"
        self._seq = job.seq
        return encode_job(*job)
    def lease(self, limit):
        if type(limit) is not int or not 1 <= limit <= MAX_LEASE:
            raise ValueError("limit is in bounds")
        leased = []
        for _ in range(limit):
            pending = [job for job in self._jobs.values() if self._states[job.id] == "pending"]
            if not pending:
                break
            priority = max(job.priority for job in pending)
            tenants = {job.tenant for job in pending if job.priority == priority}
            tenant = min(tenants, key=lambda name: (self._passes[name], name))
            job = min((item for item in pending if item.tenant == tenant and item.priority == priority), key=order_key)
            passed = charge(self._passes[tenant], job.cost, self._weights[tenant])
            self._states[job.id] = "leased"
            self._served[tenant] += job.cost
            self._passes[tenant] = passed
            leased.append(encode_job(*job))
        return encode_lease(self.pending(), leased)
    def complete(self, job_id):
        if not valid_job_id(job_id):
            raise ValueError("job id is valid")
        state = self._states.get(job_id)
        if state is None or state == "pending":
            raise ContractError("unknown_job")
        if state == "done":
            return False
        self._states[job_id] = "done"
        return True
    def state(self, job_id):
        if not valid_job_id(job_id):
            raise ValueError("job id is valid")
        return self._states.get(job_id)
    def pending(self):
        return sum(state == "pending" for state in self._states.values())
    def passes(self):
        return {name: self._passes[name] for name in sorted(self._passes)}
    def served(self):
        return {name: self._served[name] for name in sorted(self._served)}
    def snapshot(self):
        counts = {"pending": 0, "leased": 0, "done": 0}
        for state in self._states.values():
            counts[state] += 1
        return {**counts, "seq": self._seq}
'''
SEED_CONTRACT = FUTURE + '''
import re
TENANT = re.compile(r"[a-z][a-z0-9_]{0,15}")
def valid_tenant(value):
    return type(value) is str and TENANT.fullmatch(value) is not None
def bad(reason):
    return {"ok": False, "why": reason}
'''
SEED_DISPATCHER = FUTURE + '''
from .contract import bad, valid_tenant
_FIELDS = {"jid", "owner", "prio", "work"}
class Dispatcher:
    def __init__(self, weights, capacity=1024):
        self._weights = dict(weights)
        self._capacity = capacity
        self._jobs, self._states = {}, {}
        self._seq = 0
        self._passes = {name: 0 for name in weights}
        self._served = {name: 0 for name in weights}
    def pending(self):
        return sum(state == "pending" for state in self._states.values())
    def submit(self, request):
        if type(request) is not dict or set(request) != _FIELDS:
            return bad("malformed_request")
        job_id, tenant = request["jid"], request["owner"]
        priority, cost = request["prio"], request["work"]
        if (type(job_id) is not str or not valid_tenant(tenant) or type(priority) is not int
                or not 0 <= priority <= 7 or type(cost) is not int or not 1 <= cost <= 64):
            return bad("malformed_request")
        if job_id in self._jobs:
            return dict(self._jobs[job_id])
        if tenant not in self._weights:
            return bad("unknown_tenant")
        if self.pending() >= self._capacity:
            return bad("capacity")
        job = dict(request, n=self._seq + 1)
        self._jobs[job_id] = job
        self._states[job_id] = "pending"
        self._seq = job["n"]
        return dict(job)
    def lease(self, limit):
        leased = []
        for _ in range(min(limit, len(self._jobs))):
            pending = [job for job in self._jobs.values() if self._states[job["jid"]] == "pending"]
            if not pending:
                break
            job = min(pending, key=lambda item: item["n"])
            tenant = job["owner"]
            self._states[job["jid"]] = "leased"
            self._passes[tenant] += job["work"]
            self._served[tenant] += job["work"]
            leased.append(dict(job))
        return {"left": self.pending(), "batch": leased}
    def complete(self, job_id):
        state = self._states.get(job_id)
        if state is None or state == "pending":
            return bad("unknown_job")
        if state == "done":
            return False
        self._states[job_id] = "done"
        return True
    def state(self, job_id):
        return self._states.get(job_id)
    def passes(self):
        return self._passes
    def served(self):
        return self._served
    def snapshot(self):
        counts = {"pending": 0, "leased": 0, "done": 0}
        for state in self._states.values():
            counts[state] += 1
        return {**counts, "seq": self._seq}
'''
_TEST_HEAD = 'import sys\nimport unittest\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n'
_TEST_MAIN = '\nif __name__ == "__main__":\n    unittest.main()\n'
GOLD_DISPATCHER_TEST = _TEST_HEAD + '''from steal.contract import (MAX_PASS, MAX_PENDING, ContractError, Job, charge, decode_job, decode_lease,
                          decode_request, encode_job, encode_lease, encode_request, order_key, pick_victim, preempts,
                          schedule_digest, steal_count)
from steal.dispatcher import Dispatcher
def request(job_id="a-1", tenant="alpha", priority=1, cost=2):
    return encode_request(job_id, tenant, priority, cost)
class DispatcherTest(unittest.TestCase):
    def failure(self, code, call, *args):
        with self.assertRaises(ContractError) as caught:
            call(*args)
        self.assertEqual(caught.exception.code, code)
    def test_codecs_are_strict_and_detached(self):
        raw = request()
        self.assertEqual(decode_request(raw).id, "a-1")
        for bad in ({}, dict(raw, extra=0), dict(raw, priority=True), dict(raw, id="A-1")):
            self.failure("malformed_request", decode_request, bad)
        with self.assertRaises(ValueError):
            encode_request("a-1", "alpha", 1, True)
        job = encode_job("a-1", "alpha", 1, 2, 1)
        self.assertEqual(decode_job(job), Job("a-1", "alpha", 1, 2, 1))
        self.failure("malformed_job", decode_job, dict(job, seq=True))
        lease = encode_lease(1, (job,))
        job["cost"] = 3
        self.assertEqual(lease["jobs"][0]["cost"], 2)
        self.assertEqual(decode_lease(lease).jobs[0].seq, 1)
        self.failure("malformed_lease", decode_lease, dict(lease, jobs=(lease["jobs"][0],)))
        duplicate = encode_job("a-1", "alpha", 1, 2, 1)
        self.failure("malformed_lease", decode_lease, {"pending": 0, "jobs": [duplicate, dict(duplicate)]})
        other = encode_job("a-2", "alpha", 1, 2, 1)
        self.failure("malformed_lease", decode_lease, {"pending": 0, "jobs": [duplicate, other]})
        with self.assertRaises(ValueError):
            encode_lease(True, [])
    def test_contract_helpers_and_digest(self):
        waiting = decode_job(encode_job("a-1", "alpha", 4, 2, 2))
        running = decode_job(encode_job("b-1", "beta", 2, 2, 1))
        self.assertEqual(order_key(waiting), (-4, 2))
        self.assertTrue(preempts(waiting, running))
        self.assertFalse(preempts(decode_job(encode_job("a-1", "alpha", 3, 2, 2)), running))
        with self.assertRaises(ValueError):
            order_key(encode_job(*waiting))
        self.assertEqual([steal_count(depth) for depth in range(6)], [0, 1, 1, 2, 2, 3])
        self.assertEqual(pick_victim(0, [0, 3, 3, 1]), 1)
        self.assertIsNone(pick_victim(1, [0, 2, 0]))
        for args in ((0, []), (True, [1]), (1, [0])):
            with self.subTest(args=args), self.assertRaises(ValueError):
                pick_victim(*args)
        self.assertEqual(charge(0, 2, 2), 65536)
        self.failure("capacity", charge, MAX_PASS, 1, 1)
        entries = [[1, 0, "a-1"], [2, 1, "b-1"]]
        self.assertEqual(schedule_digest(entries), "d15765d24f71153303eeaa7f7205b8ed9b2128f416f382620b33a9fdc7a03a9b")
        for bad in ([(1, 0, "a-1")], [[True, 0, "a-1"]], [[1, 0, "a-1", 0]]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                schedule_digest(bad)
    def test_spec_example_dispatcher(self):
        dispatcher = Dispatcher({"alpha": 2, "beta": 1})
        first = dispatcher.submit(request())
        self.assertEqual(first, {"id": "a-1", "tenant": "alpha", "priority": 1, "cost": 2, "seq": 1})
        self.assertEqual(dispatcher.submit(request("b-1", "beta"))["seq"], 2)
        self.assertEqual(dispatcher.submit(request("a-2", "alpha"))["seq"], 3)
        self.assertEqual(dispatcher.submit(request("u-1", "beta", 5, 1))["seq"], 4)
        lease = dispatcher.lease(2)
        self.assertEqual([job["id"] for job in lease["jobs"]], ["u-1", "a-1"])
        self.assertEqual(lease["pending"], 2)
        self.assertEqual(dispatcher.passes(), {"alpha": 65536, "beta": 65536})
        self.assertEqual(dispatcher.served(), {"alpha": 2, "beta": 1})
        self.assertEqual(dispatcher.snapshot(), {"pending": 2, "leased": 2, "done": 0, "seq": 4})
    def test_submit_order_replay_and_detachment(self):
        dispatcher = Dispatcher({"alpha": 1}, capacity=1)
        recorded = dispatcher.submit(request())
        replay = dispatcher.submit(request())
        replay["cost"] = 64
        self.assertEqual(dispatcher.submit(request()), recorded)
        self.failure("id_conflict", dispatcher.submit, request(tenant="ghost"))
        self.failure("unknown_tenant", dispatcher.submit, request("b-1", "ghost"))
        self.failure("capacity", dispatcher.submit, request("b-1"))
        self.failure("malformed_request", dispatcher.submit, {})
        self.assertEqual(dispatcher.snapshot()["seq"], 1)
    def test_catch_up_and_stride_fairness(self):
        catching = Dispatcher({"alpha": 1, "beta": 1})
        catching.submit(request(cost=1))
        catching.lease(1)
        catching.submit(request("a-2", cost=1))
        catching.submit(request("b-1", "beta", cost=1))
        self.assertEqual(catching.passes()["beta"], 65536)
        fair = Dispatcher({"alpha": 3, "beta": 1})
        for job_id, tenant in (("a-1", "alpha"), ("b-1", "beta"), ("a-2", "alpha"),
                               ("a-3", "alpha"), ("a-4", "alpha"), ("b-2", "beta")):
            fair.submit(request(job_id, tenant, cost=3))
        lease = fair.lease(6)
        self.assertEqual([job["id"] for job in lease["jobs"]], ["a-1", "b-1", "a-2", "a-3", "a-4", "b-2"])
        self.assertEqual(fair.served(), {"alpha": 12, "beta": 6})
    def test_complete_states_bounds_and_sorted_views(self):
        for weights, capacity in (({}, 1), ({"alpha": 0}, 1), ({"alpha": 1}, True),
                                  ({"alpha": 1}, 0), ({"alpha": 1}, MAX_PENDING + 1)):
            with self.subTest(weights=weights, capacity=capacity), self.assertRaises(ValueError):
                Dispatcher(weights, capacity)
        weights = {"zulu": 1, "alpha": 1}
        dispatcher = Dispatcher(weights)
        weights.clear()
        dispatcher.submit(request())
        self.failure("unknown_job", dispatcher.complete, "a-1")
        self.assertEqual(dispatcher.state("missing"), None)
        dispatcher.lease(1)
        self.assertTrue(dispatcher.complete("a-1"))
        self.assertFalse(dispatcher.complete("a-1"))
        self.failure("unknown_job", dispatcher.complete, "missing")
        self.assertEqual(dispatcher.state("a-1"), "done")
        self.assertEqual(list(dispatcher.passes()), ["alpha", "zulu"])
        view = dispatcher.passes()
        view["alpha"] = 99
        self.assertEqual(dispatcher.passes()["alpha"], 65536 * 2)
        with self.assertRaises(ValueError):
            dispatcher.lease(0)
''' + _TEST_MAIN
SEED_DISPATCHER_TEST = _TEST_HEAD + '''from steal.dispatcher import Dispatcher
def request(job_id="a-1", tenant="alpha", priority=1, cost=2):
    return {"jid": job_id, "owner": tenant, "prio": priority, "work": cost}
class LegacyDispatcherTest(unittest.TestCase):
    def test_legacy_wire_fifo_and_replay_without_compare(self):
        dispatcher = Dispatcher({"alpha": 3, "beta": 1})
        first = dispatcher.submit(request(priority=7))
        self.assertEqual(first, {"jid": "a-1", "owner": "alpha", "prio": 7, "work": 2, "n": 1})
        dispatcher.submit(request("b-1", "beta", 0, 1))
        dispatcher.submit(request("a-2", "alpha", 0, 1))
        lease = dispatcher.lease(2)
        self.assertEqual([job["jid"] for job in lease["batch"]], ["a-1", "b-1"])
        self.assertEqual(lease["left"], 1)
        replay = dispatcher.submit(request("b-1", "alpha", 7, 64))
        self.assertEqual(replay["n"], 2)
        self.assertEqual(replay["owner"], "beta")
        self.assertEqual(dispatcher.snapshot()["seq"], 3)
    def test_legacy_failures_are_dictionaries(self):
        dispatcher = Dispatcher({"alpha": 1}, capacity=1)
        self.assertEqual(dispatcher.submit({}), {"ok": False, "why": "malformed_request"})
        self.assertEqual(dispatcher.submit(request(tenant="ghost")), {"ok": False, "why": "unknown_tenant"})
        dispatcher.submit(request())
        self.assertEqual(dispatcher.submit(request("b-1")), {"ok": False, "why": "capacity"})
        self.assertEqual(dispatcher.complete("a-1"), {"ok": False, "why": "unknown_job"})
    def test_legacy_completion_and_shared_passes(self):
        dispatcher = Dispatcher({"alpha": 1, "beta": 1})
        dispatcher.submit(request(cost=2))
        dispatcher.submit(request("b-1", "beta", cost=3))
        dispatcher.lease(1)
        shared = dispatcher.passes()
        dispatcher.lease(1)
        self.assertEqual(shared, {"alpha": 2, "beta": 3})
        shared["alpha"] = 99
        self.assertEqual(dispatcher.passes()["alpha"], 99)
        self.assertTrue(dispatcher.complete("a-1"))
        self.assertFalse(dispatcher.complete("a-1"))
        self.assertEqual(dispatcher.complete("missing"), {"ok": False, "why": "unknown_job"})
''' + _TEST_MAIN
DISPATCHER_SOURCES = {CONTRACT_PATH: GOLD_CONTRACT, DISPATCHER_PATH: GOLD_DISPATCHER}
