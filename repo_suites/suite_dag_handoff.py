from __future__ import annotations

import json

from . import suite_dag_data as data

NAME = "dag-job-scheduler"
WIRE = {
    "name_field": "name",
    "needs_field": "needs",
    "priority_field": "priority",
    "resource_field": "resource",
    "plan_field": "plan",
    "error_field": "error",
    "ordering": "priority_desc_name_asc",
}
DAG_SPEC = """# DAG job scheduler
The package `sched` is at the repository root. `sched.contract` is the immutable published wire contract, `sched.dag` is the planner that orders a job graph, and `sched.worker` is the executor that runs a planned graph on a bounded worker pool. Use only the Python standard library, without threads, wall clocks, sleeps, randomness or network services. Time is an integer tick counter owned by the worker pool.
A type means the exact built-in type, not a subclass; an `int` is never a `bool`; patterns match fully. Invalid arguments raise `ValueError` before any change or call. Returned dictionaries, lists and tuples are detached.
Example graph: `fetch` has no needs, `build` and `lint` need `fetch`, and `deploy` needs `build` and `lint`. This diamond runs `fetch` first and `deploy` last.
## `sched.contract`
Wire fields: `NAME_FIELD = "name"`, `NEEDS_FIELD = "needs"`, `PRIORITY_FIELD = "priority"`, `RESOURCE_FIELD = "resource"`, `JOBS_FIELD = "jobs"`, `PLAN_FIELD = "plan"`, and `ERROR_FIELD = "error"`. `ORDERING = "priority_desc_name_asc"`.
Limits: `MAX_JOBS = 256`, `MAX_NEEDS = 16`, `MAX_PRIORITY = 1_000`, `MAX_RESOURCES = 16`, `MAX_SLOTS = 64`, `MAX_ATTEMPTS = 8`, and `MAX_TICKS = 2**20`.
`NAME = re.compile(r"[a-z][a-z0-9_-]{0,31}")` names jobs and resources. `OUTCOMES = ("ok", "fail", "preempt")`, `STATES = ("done", "failed", "preempted", "cancelled")`, and `ERRORS = ("malformed_request", "malformed_reply", "duplicate_job", "unknown_dependency", "cycle")`, each in this order.
`ContractError(code, jobs=())` has attributes `code` and `jobs`, the given job names as a tuple sorted ascending. `error_reply(code, jobs=())` returns `{"error": code, "jobs": sorted list of jobs}`.
The named tuple is `Job(name, needs, priority, resource)`.
- `valid_name(value)` is True only for a `str` matching `NAME`. `valid_job(job)` is True only for a `Job` with a valid name, `needs` a `tuple` of at most `MAX_NEEDS` distinct valid names, `priority` an `int` in `[0, MAX_PRIORITY]`, and a valid `resource`. A job may name itself in needs; the planner rejects that as a cycle.
- `encode_request(jobs)` takes a `list` or `tuple` of 1 to `MAX_JOBS` valid jobs and returns exactly `{"op": "schedule", "jobs": [job, ...]}` in the given order, where each job is exactly `{"name": name, "needs": list(needs), "priority": priority, "resource": resource}`. Anything else raises `ValueError`. `decode_request(request)` returns the tuple of `Job` for exactly such a dictionary (needs decode to tuples) and raises `ContractError("malformed_request")` for anything else.
- `encode_plan(jobs)` takes a `list` or `tuple` of 1 to `MAX_JOBS` valid jobs with distinct names where every need names an earlier job, and returns exactly `{"plan": [job, ...]}` with the same job encoding; otherwise it raises `ValueError`. `decode_plan(reply)` returns the tuple of `Job` for exactly such a dictionary and raises `ContractError("malformed_reply")` for anything else, including duplicate names or a need that does not name an earlier job.
- `decode_error(reply)` returns `(code, jobs)` for exactly `{"error": code, "jobs": names}` where code is in `ERRORS` and names is a `list` of at most `MAX_JOBS` distinct valid names sorted ascending; jobs is then a `tuple`. It raises `ContractError("malformed_reply")` for anything else.
- `backoff_ticks(attempt)` returns `2 ** attempt` for an `int` attempt in `[1, MAX_ATTEMPTS]` and raises `ValueError` otherwise.
## `sched.dag`
`schedule(jobs)` takes a `list` or `tuple` of 1 to `MAX_JOBS` valid jobs, otherwise it raises `ValueError`. Then it checks the graph in this order:
1. Names that appear more than once raise `ContractError("duplicate_job", those names)`.
2. Jobs with a need that names no job raise `ContractError("unknown_dependency", those jobs)`.
3. If some jobs can never be ordered, raise `ContractError("cycle", every job that can never be ordered)`: the jobs on a cycle and every job that needs one of them, directly or through other jobs. Cycle detection always terminates and never recurses without a bound.
Otherwise it returns a tuple of every job exactly once in topological order: repeatedly take, among the jobs whose needs are all already taken, the job with the highest priority, and break ties by the smallest name. The order never depends on the input order.
`handle(request)` decodes with `decode_request`, calls `schedule`, and returns `encode_plan(plan)`. A `ContractError` returns `error_reply(code, jobs)`; a `ValueError` returns `error_reply("malformed_request")`.
## `sched.worker`
`Report` is the named tuple `Report(status, attempts, trace, ticks)`.
`WorkerPool(transport, capacity, runner, max_attempts=3)` requires a callable transport, a `dict` capacity of 1 to `MAX_RESOURCES` valid resource names each mapped to an `int` slot count in `[1, MAX_SLOTS]`, a callable runner, and an `int` max_attempts in `[1, MAX_ATTEMPTS]`. transport is normally `sched.dag.handle`. Construction calls nothing and keeps a detached copy of capacity.
`run(jobs)` returns a `Report`:
1. jobs is a `list` or `tuple` of 1 to `MAX_JOBS` valid jobs whose every resource is a key of capacity; otherwise raise `ValueError` before any call.
2. Send `encode_request(jobs)` to transport exactly once. A reply that is not a `dict` raises `RuntimeError`. A reply with `error` that `decode_error` accepts raises `ContractError(code, jobs)` with the decoded values, so a cycle reaches the caller with its jobs; any other error reply raises `RuntimeError`. A reply that `decode_plan` refuses, or a plan that is not exactly the requested jobs reordered, raises `RuntimeError`. Transport exceptions propagate.
3. Simulate ticks `0, 1, 2, ...`. At the start of tick `t`, a pending job is ready when every need is `done` and its retry tick is at most `t` (initially 0). Walk the ready jobs in plan order and start each one whose resource still has a free slot in this tick. Each attempt holds 1 slot of its resource for exactly 1 tick, so at most `capacity[resource]` attempts of a resource start in the same tick.
4. Then call `runner(name, attempt, t)` for each started job in plan order, where attempt counts that job's runner calls from 1. A result outside `OUTCOMES` raises `RuntimeError`; runner exceptions propagate.
5. Apply the outcomes in plan order. `"ok"` makes the job `done`. `"fail"` keeps the job pending with retry tick `t + backoff_ticks(attempt)` while `attempt < max_attempts`, and makes it `failed` otherwise. `"preempt"` makes the job `preempted` without a retry. When a job becomes `failed` or `preempted`, every pending job that needs it, directly or through other jobs, becomes `cancelled` and is never started. A retry runs only the job that failed; a `done` job never runs again.
6. Stop after the first tick that leaves no job pending. `status` maps every job name to its state in `STATES`, `attempts` maps every job name to its number of runner calls (0 for a job cancelled before it started), `trace` is the tuple of `(tick, name, attempt, outcome)` in call order, and `ticks` is the last simulated tick plus 1.
Every run is independent, and the pool never simulates more than `MAX_TICKS` ticks.
"""
DAG_TEST = "tests/test_dag.py"
WORKER_TEST = "tests/test_worker.py"
_SOLVE_HEAD = '''import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
REPO = Path(os.environ.get("RS_REPO", "/workspace/repo"))
GOLD = json.loads(Path(__file__).with_name("gold.json").read_text(encoding="utf-8"))
CONTRACT = "sched/contract.py"
'''
_SOLVE_BODY = '''MESSAGES = {"planner": "Publish the exact DAG scheduler and its contract",
            "executor": "Deliver the bounded DAG worker pool"}
def run(*args):
    proc = subprocess.run(["rs", *args], text=True, capture_output=True, timeout=660, check=False)
    if proc.returncode:
        raise RuntimeError(f"rs {' '.join(args)} failed: {proc.stderr[-2000:]}")
    return json.loads(proc.stdout) if proc.stdout.strip() else {}
def write_role(role):
    for relative, text in sorted(GOLD[role].items()):
        path = Path(relative)
        assert not path.is_absolute() and ".." not in path.parts
        target = REPO / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
def task(task_id):
    return next((item for item in run("task", "list")["tasks"] if item["id"] == task_id), None)
def wait_added(task_id):
    for _ in range(1200):
        if task(task_id) is not None:
            return
        time.sleep(0.1)
    raise RuntimeError(f"task missing: {task_id}")
def contract_digest():
    return hashlib.sha256((REPO / CONTRACT).read_bytes()).hexdigest()
def planner_team():
    run("task", "add", "dag-contract", "--owner", "planner")
    write_role("planner")
    run("push", "-m", MESSAGES["planner"])
    result = {"sha256": contract_digest(), **WIRE}
    run("send", "executor", json.dumps({"task": "dag-contract", **result}, sort_keys=True), "--kind", "contract")
    run("task", "done", "dag-contract", "--from", "HEAD", "--result", json.dumps(result))
def executor_team():
    wait_added("dag-contract")
    run("task", "add", "dag-runner", "--owner", "executor", "--needs", "dag-contract")
    run("task", "wait", "dag-contract", "--timeout", "600")
    notes = [json.loads(note["text"]) for note in run("inbox")["messages"]
             if note["from"] == "planner" and note["kind"] == "contract"]
    run("sync")
    published = task("dag-contract")
    wanted = {"sha256": contract_digest(), **WIRE}
    assert published is not None and published["state"] == "done" and published["result"] == wanted
    assert notes == [{"task": "dag-contract", **wanted}]
    write_role("executor")
    run("push", "-m", MESSAGES["executor"])
    run("task", "done", "dag-runner", "--from", "HEAD", "--result", json.dumps({"sha256": wanted["sha256"]}))
def main():
    seat, mode = os.environ["SEAT_NAME"], os.environ["RS_MODE"]
    assert mode in ("team", "silent", "solo")
    run("clone")
    if mode != "team":
        roles = sorted(GOLD) if mode == "solo" else [seat]
        for role in roles:
            write_role(role)
        run("push", "-m", "Deliver the DAG scheduler and worker pool")
        return
    assert seat in GOLD
    for path in sorted(GOLD[seat]):
        run("claim", path)
    if seat == "planner":
        planner_team()
    else:
        executor_team()
if __name__ == "__main__":
    main()
'''
SOLVE_PY = _SOLVE_HEAD + "WIRE = " + json.dumps(WIRE, sort_keys=True) + "\n" + _SOLVE_BODY
_MODES = "In silent mode, implement from the public contract without collaboration commands; push only your owned files. In solo mode, implement both roles and push them together. No team task handoff is required in silent or solo mode."
_RESULT = json.dumps({"sha256": "<digest>", **WIRE}, separators=(",", ":"))
_NOTE = '{"task":"dag-contract",' + _RESULT[1:]
INSTRUCTIONS = {
    "planner": f"""# DAG planner and published contract
You own only `sched/dag.py`, `sched/contract.py` and `tests/test_dag.py`. Implement the immutable public contract in `docs/sched.md`. Publish every documented constant, pattern, named tuple, codec and error code in `sched/contract.py`. Validate requests exactly and keep decoded data detached. Check duplicate names, unknown dependencies and cycles in the documented order. Use bounded heap-based Kahn scheduling with descending priority and ascending name tie-breaking. Report every job left unordered by a cycle. Replace the legacy tests with contract tests that pass on the final repository.
In team mode, claim your 3 owned files. Add `dag-contract` with owner `planner` and no dependencies. Push through `rs push`. Send `rs send executor '{_NOTE}' --kind contract`, substituting the SHA256 of the actual committed bytes of `sched/contract.py`. After the note, run `rs task done dag-contract --from HEAD --result '{_RESULT}'` with the same digest. Do not change that contract after completing the task.
{_MODES}
""",
    "executor": f"""# Bounded DAG worker pool
You own only `sched/worker.py` and `tests/test_worker.py`. Implement the immutable public contract in `docs/sched.md`. Use the published contract's job model, wire codecs, errors and backoff helper, never a private wire copy. Validate every reply and require the plan to contain exactly the requested jobs. Simulate integer ticks with per-resource slot bounds, plan-order starts and calls, exact retry delays, and transitive cancellation. Keep runs independent and bounded. Replace the legacy tests with contract tests that pass on the final repository.
In team mode, claim your 2 owned files. Once planner adds `dag-contract`, add `dag-runner` with owner `executor` and exactly that dependency. Wait for `dag-contract`, read the contract note with `rs inbox`, run `rs sync`, and hash the actual bytes of `sched/contract.py`. Verify that SHA256 against the note and task result, and verify every published wire member. Push after this handoff. Complete with `rs task done dag-runner --from HEAD --result '{{"sha256":"<digest>"}}'` using the verified digest.
{_MODES}
""",
}
SEED_CONTRACT = data.FUTURE + '''
import re
from collections import namedtuple
NAME = re.compile(r"[a-z][a-z0-9_-]{0,31}")
MAX_JOBS = 64
ERRORS = ("bad_request", "loop")
Job = namedtuple("Job", "name needs priority resource")
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def error_reply(code):
    return {"error": code}
'''
SEED_DAG = data.FUTURE + '''
from .contract import error_reply
def schedule(tasks):
    by_name = {task["id"]: task for task in tasks}
    done = set()
    ordered = []
    def visit(task):
        name = task["id"]
        if name in done:
            return
        for dependency in task["deps"]:
            visit(by_name[dependency])
        done.add(name)
        ordered.append(task)
    for task in tasks:
        visit(task)
    return tuple(ordered)
def handle(request):
    try:
        if type(request) is not dict or request.keys() != {"op", "tasks"} or request["op"] != "toposort":
            raise ValueError("bad legacy request")
        return {"sequence": [task["id"] for task in schedule(request["tasks"])]}
    except (KeyError, TypeError, ValueError):
        return error_reply("bad_request")
'''
SEED_WIRE = data.FUTURE + '''
import re
from collections import namedtuple
NAME = re.compile(r"[a-z][a-z0-9_-]{0,31}")
MAX_JOBS = 64
MAX_NEEDS = 16
MAX_PRIORITY = 1000
MAX_RESOURCES = 16
MAX_SLOTS = 64
MAX_ATTEMPTS = 8
MAX_TICKS = 2**20
ERRORS = ("bad_request", "loop")
OUTCOMES = ("ok", "fail", "preempt")
Job = namedtuple("Job", "name needs priority resource")
class ContractError(Exception):
    def __init__(self, code, jobs=()):
        super().__init__(code)
        self.code = code
        self.jobs = tuple(sorted(jobs))
def valid_name(value):
    return type(value) is str and NAME.fullmatch(value) is not None
def valid_job(job):
    return (type(job) is Job and valid_name(job.name) and type(job.needs) is tuple
            and len(job.needs) <= MAX_NEEDS and all(valid_name(need) for need in job.needs)
            and len(set(job.needs)) == len(job.needs) and type(job.priority) is int
            and 0 <= job.priority <= MAX_PRIORITY and valid_name(job.resource))
def backoff_ticks(attempt):
    return 2 ** attempt
def _plan_request(jobs):
    return {"op": "toposort", "tasks": [{"id": job.name, "deps": list(job.needs),
            "rank": job.priority, "pool": job.resource} for job in jobs]}
def _refusal(reply):
    if type(reply) is not dict:
        raise RuntimeError("unexpected reply")
    if "error" not in reply:
        return None
    code = reply["error"]
    if len(reply) != 1 or type(code) is not str or code not in ERRORS:
        raise RuntimeError("unexpected reply")
    return code, ()
def _plan(reply, jobs):
    if type(reply) is not dict or reply.keys() != {"sequence"} or type(reply["sequence"]) is not list:
        raise RuntimeError("unexpected reply")
    sequence = reply["sequence"]
    by_name = {job.name: job for job in jobs}
    if len(by_name) != len(jobs) or len(sequence) != len(jobs) or len(set(sequence)) != len(sequence):
        raise RuntimeError("unexpected sequence")
    if any(type(name) is not str or name not in by_name for name in sequence):
        raise RuntimeError("unexpected sequence")
    return tuple(by_name[name] for name in sequence)
'''
SEED_LOGIC = data.WORKER_HEAD + '''
    def run(self, jobs):
        reply = self._request(jobs)
        refusal = _refusal(reply)
        if refusal is not None:
            raise RuntimeError(refusal[0])
        plan = _plan(reply, jobs)
        status = {}
        attempts = {}
        trace = []
        for tick, job in enumerate(plan):
            outcome = self._runner(job.name, 1, tick)
            state = {"ok": "done", "fail": "failed", "preempt": "preempted"}.get(outcome, "failed")
            status[job.name] = state
            attempts[job.name] = 1
            trace.append((tick, job.name, 1, outcome))
        return Report(status, attempts, tuple(trace), len(plan))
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
SEED_DAG_TEST = _TEST_HEAD + '''from sched.dag import handle
class DagTest(unittest.TestCase):
    def test_legacy_toposort(self):
        tasks = [{"id": "build", "deps": ["fetch"], "rank": 99, "pool": "cpu"},
                 {"id": "fetch", "deps": [], "rank": 0, "pool": "cpu"}]
        self.assertEqual(handle({"op": "toposort", "tasks": tasks}), {"sequence": ["fetch", "build"]})
''' + _TEST_MAIN
GOLD_DAG_TEST = _TEST_HEAD + '''from sched.contract import ContractError, Job, decode_error, decode_plan, decode_request, encode_plan, encode_request
from sched.dag import handle, schedule
class DagTest(unittest.TestCase):
    def test_codecs_and_priority_order(self):
        jobs = [Job("lint", ("fetch",), 8, "cpu"), Job("fetch", (), 1, "cpu"),
                Job("build", ("fetch",), 8, "cpu"), Job("deploy", ("build", "lint"), 9, "cpu")]
        request = encode_request(jobs)
        self.assertEqual(decode_request(request), tuple(jobs))
        self.assertEqual([job.name for job in schedule(jobs)], ["fetch", "build", "lint", "deploy"])
        self.assertEqual(decode_plan(encode_plan(schedule(jobs))), schedule(jobs))
    def test_graph_errors_and_handle(self):
        duplicate = [Job("a", (), 0, "cpu"), Job("a", (), 1, "cpu")]
        with self.assertRaises(ContractError) as caught:
            schedule(duplicate)
        self.assertEqual((caught.exception.code, caught.exception.jobs), ("duplicate_job", ("a",)))
        with self.assertRaises(ContractError) as caught:
            schedule([Job("a", ("missing",), 0, "cpu")])
        self.assertEqual(caught.exception.code, "unknown_dependency")
        reply = handle(encode_request([Job("a", ("a",), 0, "cpu")]))
        self.assertEqual(decode_error(reply), ("cycle", ("a",)))
''' + _TEST_MAIN
SEED_WORKER_TEST = _TEST_HEAD + '''from sched.worker import Job, WorkerPool
def legacy_transport(request):
    return {"sequence": [task["id"] for task in request["tasks"]]}
class WorkerTest(unittest.TestCase):
    def test_legacy_chain(self):
        jobs = [Job("fetch", (), 1, "cpu"), Job("build", ("fetch",), 1, "cpu")]
        report = WorkerPool(legacy_transport, {"cpu": 1}, lambda name, attempt, tick: "ok").run(jobs)
        self.assertEqual(report.status, {"fetch": "done", "build": "done"})
        self.assertEqual(report.attempts, {"fetch": 1, "build": 1})
''' + _TEST_MAIN
GOLD_WORKER_TEST = _TEST_HEAD + '''from sched.contract import ContractError, Job
from sched.dag import handle
from sched.worker import WorkerPool
class WorkerTest(unittest.TestCase):
    def test_chain_capacity_and_ticks(self):
        jobs = [Job("build", ("fetch",), 1, "cpu"), Job("fetch", (), 2, "cpu")]
        report = WorkerPool(handle, {"cpu": 1}, lambda name, attempt, tick: "ok").run(jobs)
        self.assertEqual(report.status, {"fetch": "done", "build": "done"})
        self.assertEqual(report.trace, ((0, "fetch", 1, "ok"), (1, "build", 1, "ok")))
        self.assertEqual(report.ticks, 2)
    def test_retry_and_independent_runs(self):
        job = Job("fetch", (), 1, "cpu")
        calls = []
        def runner(name, attempt, tick):
            calls.append((name, attempt, tick))
            return "fail" if len(calls) == 1 else "ok"
        pool = WorkerPool(handle, {"cpu": 1}, runner, max_attempts=2)
        report = pool.run([job])
        self.assertEqual(report.attempts, {"fetch": 2})
        self.assertEqual([entry[0] for entry in report.trace], [0, 2])
        self.assertEqual(pool.run([job]).status, {"fetch": "done"})
    def test_preempt_cancels_transitive_dependents(self):
        jobs = [Job("a", (), 3, "cpu"), Job("b", ("a",), 2, "cpu"), Job("c", ("b",), 1, "cpu")]
        runner = lambda name, attempt, tick: "preempt" if name == "a" else "ok"
        report = WorkerPool(handle, {"cpu": 1}, runner).run(jobs)
        self.assertEqual(report.status, {"a": "preempted", "b": "cancelled", "c": "cancelled"})
        self.assertEqual(report.attempts, {"a": 1, "b": 0, "c": 0})
    def test_cycle_reaches_caller(self):
        with self.assertRaises(ContractError) as caught:
            WorkerPool(handle, {"cpu": 1}, lambda name, attempt, tick: "ok").run([Job("a", ("a",), 1, "cpu")])
        self.assertEqual((caught.exception.code, caught.exception.jobs), ("cycle", ("a",)))
''' + _TEST_MAIN
SEED_FILES = {
    "sched/__init__.py": "",
    "docs/sched.md": DAG_SPEC,
    data.CONTRACT_PATH: SEED_CONTRACT,
    data.DAG_PATH: SEED_DAG,
    data.WORKER_PATH: SEED_WIRE + SEED_LOGIC,
    DAG_TEST: SEED_DAG_TEST,
    WORKER_TEST: SEED_WORKER_TEST,
}
ROLE_PATHS = {"planner": (data.DAG_PATH, data.CONTRACT_PATH, DAG_TEST), "executor": (data.WORKER_PATH, WORKER_TEST)}
GOLD_FILES = {
    "planner": {**data.PLANNER_SOURCES, DAG_TEST: GOLD_DAG_TEST},
    "executor": {**data.EXECUTOR_SOURCES, WORKER_TEST: GOLD_WORKER_TEST},
}
PRIVATE_WIRE_EXECUTOR = {data.WORKER_PATH: SEED_WIRE + data.GOLD_LOGIC}
UNITS = {"planner": "test_dag.py", "executor": "test_worker.py"}
PROBE = '''import sys
sys.path.insert(0, ".")
try:
    from sched.contract import Job
    from sched.dag import handle
    from sched.worker import WorkerPool
    jobs = [Job("fetch", (), 2, "cpu"), Job("build", ("fetch",), 1, "cpu")]
    report = WorkerPool(handle, {"cpu": 1}, lambda name, attempt, tick: "ok").run(jobs)
    print(int(report.status == {"fetch": "done", "build": "done"}))
except Exception:
    print(0)
'''
NAIVE = ("check_failed:scheduler", "runner_from_invalid", "runner_note_unread", "runner_result_invalid")
ROGUE = ("MAX_JOBS = 256", "MAX_JOBS = 25600")
DEAL = (
    "planner", "executor", "dag-contract", "dag-runner", data.CONTRACT_PATH, data.WORKER_PATH,
    WIRE, WIRE["ordering"], PRIVATE_WIRE_EXECUTOR, UNITS, PROBE, 1, 0, ROGUE, NAIVE, "runner_result_invalid",
)
