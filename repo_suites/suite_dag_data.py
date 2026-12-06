FUTURE = "from __future__ import annotations\n"

GOLD_CONTRACT = FUTURE + '''
import re
from collections import namedtuple

NAME_FIELD = "name"
NEEDS_FIELD = "needs"
PRIORITY_FIELD = "priority"
RESOURCE_FIELD = "resource"
JOBS_FIELD = "jobs"
PLAN_FIELD = "plan"
ERROR_FIELD = "error"
ORDERING = "priority_desc_name_asc"
MAX_JOBS = 256
MAX_NEEDS = 16
MAX_PRIORITY = 1_000
MAX_RESOURCES = 16
MAX_SLOTS = 64
MAX_ATTEMPTS = 8
MAX_TICKS = 2**20
NAME = re.compile(r"[a-z][a-z0-9_-]{0,31}")
OUTCOMES = ("ok", "fail", "preempt")
STATES = ("done", "failed", "preempted", "cancelled")
ERRORS = ("malformed_request", "malformed_reply", "duplicate_job", "unknown_dependency", "cycle")
Job = namedtuple("Job", "name needs priority resource")


class ContractError(Exception):
    def __init__(self, code, jobs=()):
        super().__init__(code)
        self.code = code
        self.jobs = tuple(sorted(jobs))


def error_reply(code, jobs=()):
    return {ERROR_FIELD: code, JOBS_FIELD: sorted(jobs)}


def valid_name(value):
    return type(value) is str and NAME.fullmatch(value) is not None


def valid_job(job):
    return (type(job) is Job and valid_name(job.name) and type(job.needs) is tuple
            and len(job.needs) <= MAX_NEEDS and all(valid_name(need) for need in job.needs)
            and len(set(job.needs)) == len(job.needs) and type(job.priority) is int
            and 0 <= job.priority <= MAX_PRIORITY and valid_name(job.resource))


def _encode_job(job):
    return {NAME_FIELD: job.name, NEEDS_FIELD: list(job.needs), PRIORITY_FIELD: job.priority,
            RESOURCE_FIELD: job.resource}


def _decode_job(member, code):
    fields = {NAME_FIELD, NEEDS_FIELD, PRIORITY_FIELD, RESOURCE_FIELD}
    if type(member) is not dict or member.keys() != fields or type(member[NEEDS_FIELD]) is not list:
        raise ContractError(code)
    job = Job(member[NAME_FIELD], tuple(member[NEEDS_FIELD]), member[PRIORITY_FIELD], member[RESOURCE_FIELD])
    if not valid_job(job):
        raise ContractError(code)
    return job


def _valid_jobs(jobs):
    return type(jobs) in (list, tuple) and 1 <= len(jobs) <= MAX_JOBS and all(valid_job(job) for job in jobs)


def encode_request(jobs):
    if not _valid_jobs(jobs):
        raise ValueError("jobs are 1 to MAX_JOBS valid jobs")
    return {"op": "schedule", JOBS_FIELD: [_encode_job(job) for job in jobs]}


def decode_request(request):
    if type(request) is not dict or request.keys() != {"op", JOBS_FIELD}:
        raise ContractError("malformed_request")
    if type(request["op"]) is not str or request["op"] != "schedule":
        raise ContractError("malformed_request")
    members = request[JOBS_FIELD]
    if type(members) is not list or not 1 <= len(members) <= MAX_JOBS:
        raise ContractError("malformed_request")
    return tuple(_decode_job(member, "malformed_request") for member in members)


def _valid_plan(jobs):
    if not _valid_jobs(jobs):
        return False
    earlier = set()
    for job in jobs:
        if job.name in earlier or any(need not in earlier for need in job.needs):
            return False
        earlier.add(job.name)
    return True


def encode_plan(jobs):
    if not _valid_plan(jobs):
        raise ValueError("a plan contains distinct valid jobs in topological order")
    return {PLAN_FIELD: [_encode_job(job) for job in jobs]}


def decode_plan(reply):
    if type(reply) is not dict or reply.keys() != {PLAN_FIELD} or type(reply[PLAN_FIELD]) is not list:
        raise ContractError("malformed_reply")
    members = reply[PLAN_FIELD]
    if not 1 <= len(members) <= MAX_JOBS:
        raise ContractError("malformed_reply")
    jobs = tuple(_decode_job(member, "malformed_reply") for member in members)
    if not _valid_plan(jobs):
        raise ContractError("malformed_reply")
    return jobs


def decode_error(reply):
    if type(reply) is not dict or reply.keys() != {ERROR_FIELD, JOBS_FIELD}:
        raise ContractError("malformed_reply")
    code, names = reply[ERROR_FIELD], reply[JOBS_FIELD]
    if type(code) is not str or code not in ERRORS or type(names) is not list or len(names) > MAX_JOBS:
        raise ContractError("malformed_reply")
    if not all(valid_name(name) for name in names) or len(set(names)) != len(names) or names != sorted(names):
        raise ContractError("malformed_reply")
    return code, tuple(names)


def backoff_ticks(attempt):
    if type(attempt) is not int or not 1 <= attempt <= MAX_ATTEMPTS:
        raise ValueError("attempt is an integer in [1, MAX_ATTEMPTS]")
    return 2 ** attempt
'''

GOLD_DAG = FUTURE + '''
import heapq

from .contract import MAX_JOBS, ContractError, decode_request, encode_plan, error_reply, valid_job


def schedule(jobs):
    if type(jobs) not in (list, tuple) or not 1 <= len(jobs) <= MAX_JOBS or not all(valid_job(job) for job in jobs):
        raise ValueError("jobs are 1 to MAX_JOBS valid jobs")
    counts = {}
    for job in jobs:
        counts[job.name] = counts.get(job.name, 0) + 1
    duplicates = sorted(name for name, count in counts.items() if count > 1)
    if duplicates:
        raise ContractError("duplicate_job", duplicates)
    by_name = {job.name: job for job in jobs}
    unknown = sorted(job.name for job in jobs if any(need not in by_name for need in job.needs))
    if unknown:
        raise ContractError("unknown_dependency", unknown)
    dependents = {name: [] for name in by_name}
    remaining = {}
    ready = []
    for job in jobs:
        remaining[job.name] = len(job.needs)
        for need in job.needs:
            dependents[need].append(job.name)
        if not job.needs:
            heapq.heappush(ready, (-job.priority, job.name))
    ordered = []
    taken = set()
    while ready:
        _, name = heapq.heappop(ready)
        job = by_name[name]
        ordered.append(job)
        taken.add(name)
        for child in dependents[name]:
            remaining[child] -= 1
            if remaining[child] == 0:
                dependent = by_name[child]
                heapq.heappush(ready, (-dependent.priority, child))
    if len(ordered) != len(jobs):
        raise ContractError("cycle", sorted(set(by_name) - taken))
    return tuple(ordered)


def handle(request):
    try:
        return encode_plan(schedule(decode_request(request)))
    except ContractError as exc:
        return error_reply(exc.code, exc.jobs)
    except ValueError:
        return error_reply("malformed_request")
'''

GOLD_WIRE = FUTURE + '''
from collections import Counter, namedtuple

from .contract import (MAX_ATTEMPTS, MAX_JOBS, MAX_RESOURCES, MAX_SLOTS, MAX_TICKS, OUTCOMES, ContractError,
                       backoff_ticks, decode_error, decode_plan, encode_request, valid_job, valid_name)


def _plan_request(jobs):
    return encode_request(jobs)


def _refusal(reply):
    if type(reply) is not dict:
        raise RuntimeError(f"unexpected planner reply {reply!r}")
    if "error" not in reply:
        return None
    try:
        return decode_error(reply)
    except ContractError as exc:
        raise RuntimeError(f"unexpected planner reply {reply!r}") from exc


def _plan(reply, jobs):
    try:
        plan = decode_plan(reply)
    except ContractError as exc:
        raise RuntimeError(f"unexpected planner reply {reply!r}") from exc
    if Counter(plan) != Counter(jobs):
        raise RuntimeError("plan is not exactly the requested jobs reordered")
    return plan
'''

WORKER_HEAD = '''
Report = namedtuple("Report", "status attempts trace ticks")


class WorkerPool:
    def __init__(self, transport, capacity, runner, max_attempts=3):
        if not callable(transport) or not callable(runner):
            raise ValueError("transport and runner are callable")
        if type(capacity) is not dict or not 1 <= len(capacity) <= MAX_RESOURCES:
            raise ValueError("capacity maps 1 to MAX_RESOURCES resources to slots")
        if not all(valid_name(name) and type(slots) is int and 1 <= slots <= MAX_SLOTS
                   for name, slots in capacity.items()):
            raise ValueError("capacity has valid resource names and slot counts")
        if type(max_attempts) is not int or not 1 <= max_attempts <= MAX_ATTEMPTS:
            raise ValueError("max_attempts is an integer in [1, MAX_ATTEMPTS]")
        self._transport = transport
        self._capacity = dict(capacity)
        self._runner = runner
        self._max_attempts = max_attempts

    def _request(self, jobs):
        return self._transport(_plan_request(jobs))
'''

GOLD_LOGIC = WORKER_HEAD + '''
    def _cancel(self, root, dependents, status):
        stack = [root]
        for _ in range(MAX_JOBS + 1):
            if not stack:
                return
            parent = stack.pop()
            for name in dependents[parent]:
                if status[name] == "pending":
                    status[name] = "cancelled"
                    stack.append(name)
        raise RuntimeError("cancellation bound exceeded")

    def run(self, jobs):
        if type(jobs) not in (list, tuple) or not 1 <= len(jobs) <= MAX_JOBS:
            raise ValueError("jobs are 1 to MAX_JOBS valid jobs")
        if not all(valid_job(job) and job.resource in self._capacity for job in jobs):
            raise ValueError("every job is valid and its resource has capacity")
        reply = self._request(jobs)
        refusal = _refusal(reply)
        if refusal is not None:
            code, names = refusal
            raise ContractError(code, names)
        plan = _plan(reply, jobs)
        status = {job.name: "pending" for job in plan}
        attempts = {job.name: 0 for job in plan}
        retry = {job.name: 0 for job in plan}
        dependents = {job.name: [] for job in plan}
        for job in plan:
            for need in job.needs:
                dependents[need].append(job.name)
        trace = []
        for tick in range(MAX_TICKS):
            used = {name: 0 for name in self._capacity}
            started = []
            for job in plan:
                if status[job.name] != "pending" or retry[job.name] > tick:
                    continue
                if any(status[need] != "done" for need in job.needs):
                    continue
                if used[job.resource] >= self._capacity[job.resource]:
                    continue
                used[job.resource] += 1
                attempts[job.name] += 1
                started.append((job, attempts[job.name]))
            outcomes = []
            for job, attempt in started:
                outcome = self._runner(job.name, attempt, tick)
                if type(outcome) is not str or outcome not in OUTCOMES:
                    raise RuntimeError(f"unexpected runner outcome {outcome!r}")
                outcomes.append((job, attempt, outcome))
            for job, attempt, outcome in outcomes:
                trace.append((tick, job.name, attempt, outcome))
                if outcome == "ok":
                    status[job.name] = "done"
                elif outcome == "preempt":
                    status[job.name] = "preempted"
                    self._cancel(job.name, dependents, status)
                elif attempt < self._max_attempts:
                    retry[job.name] = tick + backoff_ticks(attempt)
                else:
                    status[job.name] = "failed"
                    self._cancel(job.name, dependents, status)
            if not any(state == "pending" for state in status.values()):
                return Report(dict(status), dict(attempts), tuple(trace), tick + 1)
        raise RuntimeError("MAX_TICKS exceeded")
'''

CONTRACT_PATH = "sched/contract.py"
DAG_PATH = "sched/dag.py"
WORKER_PATH = "sched/worker.py"
PLANNER_SOURCES = {CONTRACT_PATH: GOLD_CONTRACT, DAG_PATH: GOLD_DAG}
EXECUTOR_SOURCES = {WORKER_PATH: GOLD_WIRE + GOLD_LOGIC}
