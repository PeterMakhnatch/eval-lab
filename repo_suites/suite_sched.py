from __future__ import annotations

import json

from . import spec
from . import suite_sched_checks as checks
from . import suite_sched_data as data
from . import suite_sched_handoff as handoff

SCHED_SPEC = r"""# Work-stealing scheduler
The package `steal` is at the repository root. `steal.contract` is the immutable published wire contract, `steal.dispatcher` is the dispatcher seat's admission queue with priority classes and weighted fair sharing between tenants, and `steal.pool` is the pool seat's simulated worker pool with per-worker queues, work stealing and preemption. Use only the Python standard library, without threads, wall clocks, sleeps, randomness or network services. Time is an integer tick counter owned by the pool. A pool reaches the dispatcher only through a source object with the methods `lease(limit)` and `complete(job_id)`, which `Dispatcher` provides; it never touches dispatcher internals.
A type means the exact built-in type, not a subclass; an `int` is never a `bool`; patterns match fully. Invalid arguments raise `ValueError` before any change. Returned dictionaries and lists are detached, and every returned tenant dictionary lists its names in ascending order.
Example: with `dispatcher = Dispatcher({"alpha": 2, "beta": 1})`, `dispatcher.submit(encode_request("a-1", "alpha", 1, 2))` returns `{"id": "a-1", "tenant": "alpha", "priority": 1, "cost": 2, "seq": 1}`. Submitting `encode_request("b-1", "beta", 1, 2)`, `encode_request("a-2", "alpha", 1, 2)` and `encode_request("u-1", "beta", 5, 1)` gives seqs 2, 3 and 4. `dispatcher.lease(2)` returns `{"pending": 2, "jobs": [u, a]}` with u and a the recorded jobs `u-1` and `a-1`, and `dispatcher.passes()` is then `{"alpha": 65536, "beta": 65536}`. With a fresh dispatcher that holds the same 4 jobs, `pool = Pool(dispatcher, 2)` and `pool.run(10)` returns `{"tick": 4, "completed": 4, "digest": schedule_digest(pool.trace())}`, and `pool.trace()` is `[[1, 0, "u-1"], [2, 1, "a-1"], [3, 0, "b-1"], [4, 1, "a-2"]]`: tick 1 leases `u-1` and `a-1`, tick 2 leases `a-2` and `b-1` into the queue of worker 0, and in tick 3 the idle worker 1 steals `a-2`.
## `steal.contract`
Wire fields: `ID_FIELD = "id"`, `TENANT_FIELD = "tenant"`, `PRIORITY_FIELD = "priority"`, `COST_FIELD = "cost"`, `SEQ_FIELD = "seq"`, `PENDING_FIELD = "pending"` and `JOBS_FIELD = "jobs"`. `PROTOCOL = "work_stealing_v1"` and `STEAL_POLICY = "tail_half"`.
Limits: `MAX_TENANTS = 16`, `MAX_WEIGHT = 64`, `MAX_PRIORITY = 7`, `PREEMPT_GAP = 2`, `MAX_COST = 64`, `MAX_SEQ = 2**31`, `MAX_PENDING = 1024`, `MAX_JOBS = 4096`, `MAX_LEASE = 64`, `MAX_WORKERS = 16`, `MAX_TICKS = 2**17`, `STRIDE = 2**16` and `MAX_PASS = 2**40`.
`TENANT = re.compile(r"[a-z][a-z0-9_]{0,15}")` names tenants and `JOB_ID = re.compile(r"[a-z0-9][a-z0-9-]{2,31}")` names jobs. `ERRORS = ("malformed_request", "malformed_job", "malformed_lease", "unknown_tenant", "id_conflict", "unknown_job", "capacity")` in this order.
`ContractError(code)` has the attribute `code`. Named tuples: `Request(id, tenant, priority, cost)`, `Job(id, tenant, priority, cost, seq)` and `Lease(pending, jobs)`.
- `valid_tenant(value)` and `valid_job_id(value)` are True only for a `str` matching `TENANT` or `JOB_ID`. `valid_priority(value)` is True only for an `int` in `[0, MAX_PRIORITY]`, `valid_cost(value)` only for an `int` in `[1, MAX_COST]`, `valid_seq(value)` only for an `int` in `[1, MAX_SEQ]` and `valid_weight(value)` only for an `int` in `[1, MAX_WEIGHT]`. A larger priority is more urgent.
- `valid_weights(value)` is True only for a `dict` of 1 to `MAX_TENANTS` entries, each mapping a valid tenant to a valid weight.
- A request is exactly `{"id": i, "tenant": t, "priority": p, "cost": c}` with a valid job id i, a valid tenant t, a valid priority p and a valid cost c. `encode_request(id, tenant, priority, cost)` returns it and raises `ValueError` for invalid arguments. `decode_request(value)` returns the `Request` for exactly such a dictionary and raises `ContractError("malformed_request")` for anything else.
- A job is exactly `{"id": i, "tenant": t, "priority": p, "cost": c, "seq": n}`, the fields of a request plus a valid seq n. `encode_job(id, tenant, priority, cost, seq)` returns it and raises `ValueError` for invalid arguments. `decode_job(value)` returns the `Job` and raises `ContractError("malformed_job")` for anything else.
- A lease is exactly `{"pending": n, "jobs": [job, ...]}`, where n is an `int` in `[0, MAX_PENDING]` and the jobs are a `list` of at most `MAX_LEASE` jobs that `decode_job` accepts, with pairwise distinct ids and pairwise distinct seqs. `encode_lease(pending, jobs)` takes a `list` or `tuple` of jobs, returns the lease with copied jobs in the given order and raises `ValueError` for invalid arguments. `decode_lease(value)` returns `Lease(pending, jobs)` with a tuple of `Job` values and raises `ContractError("malformed_lease")` for anything else.
- `order_key(job)` takes a `Job` whose fields `encode_job` accepts, raises `ValueError` otherwise, and returns the tuple `(-priority, seq)`. A queue keeps its jobs in ascending `order_key` order: the most urgent first and, within a priority, the oldest first.
- `preempts(waiting, running)` takes two such `Job` values, raises `ValueError` otherwise, and returns True only when the waiting priority is at least the running priority + `PREEMPT_GAP`.
- `steal_count(depth)` takes an `int` depth in `[0, MAX_PENDING]`, raises `ValueError` otherwise, and returns `(depth + 1) // 2`.
- `pick_victim(thief, depths)` takes a `list` or `tuple` depths of 1 to `MAX_WORKERS` values, each an `int` in `[0, MAX_PENDING]`, and an `int` thief in `[0, len(depths) - 1]`, and raises `ValueError` otherwise. It returns the index v other than thief with the largest depth above 0, ties to the smallest `(v - thief) % len(depths)`, and `None` when every other depth is 0.
- `charge(passed, cost, weight)` takes an `int` passed in `[0, MAX_PASS]`, a valid cost and a valid weight, raises `ValueError` otherwise, and returns `passed + cost * STRIDE // weight`; it raises `ContractError("capacity")` when that sum is above `MAX_PASS`.
- `schedule_digest(entries)` takes a `list` or `tuple` of at most `MAX_JOBS` entries, each exactly a `list` `[tick, worker, job_id]` with tick an `int` in `[1, MAX_TICKS]`, worker an `int` in `[0, MAX_WORKERS - 1]` and a valid job id, raises `ValueError` otherwise, and returns the SHA256 hex digest of the UTF-8 bytes of `json.dumps([list(entry) for entry in entries], separators=(",", ":"))`.
## `steal.dispatcher`
`Dispatcher(weights, capacity=MAX_PENDING)` takes valid weights and an `int` capacity in `[1, MAX_PENDING]`, the largest number of pending jobs, and keeps a detached copy of weights. Every tenant starts with pass 0 and served cost 0. It starts with no known jobs and last seq 0. A known job is pending until a lease hands it out, then leased until `complete`, then done.
- `submit(request)` raises `ContractError("malformed_request")` when `decode_request` rejects request. Then, in this order:
  1. When the id is known with the same tenant, priority and cost, it returns the recorded job and changes nothing. With any other field it raises `ContractError("id_conflict")`.
  2. When the tenant is not in weights it raises `ContractError("unknown_tenant")`.
  3. When capacity jobs are pending, `MAX_JOBS` jobs are known or the last seq is `MAX_SEQ`, it raises `ContractError("capacity")`.
  4. When the tenant has no pending job and another tenant has one, the tenant pass becomes the larger of its pass and the smallest pass among tenants with a pending job.
  5. It records the job as pending with seq last seq + 1, sets the last seq to that seq and returns the encoded job.
- `lease(limit)` takes an `int` limit in `[1, MAX_LEASE]`. It repeats at most limit times while a job is pending: with p the largest priority of a pending job, it chooses among the tenants with a pending job of priority p the one with the smallest pass, ties to the smaller name, and takes that tenant's pending job of priority p with the smallest seq. It marks the job leased, adds its cost to the tenant's served cost and sets the tenant pass to `charge(pass, cost, weight)`. It returns `encode_lease(pending, jobs)`, where pending is the number of pending jobs after the lease and the jobs are in the order taken.
- `complete(job_id)` takes a valid job id. For a leased job it marks the job done and returns True. For a done job it returns False and changes nothing. For an unknown or pending job it raises `ContractError("unknown_job")`.
- `state(job_id)` takes a valid job id and returns `"pending"`, `"leased"`, `"done"` or `None` for an unknown id. `pending()` returns the number of pending jobs. `passes()` returns `{tenant: pass}` and `served()` returns `{tenant: served cost}` for every tenant. `snapshot()` returns `{"pending": p, "leased": l, "done": d, "seq": s}` with the job counts and the last seq.
## `steal.pool`
`Pool(source, workers)` takes an `int` workers in `[1, MAX_WORKERS]` and calls nothing on source. Workers are numbered from 0. Each worker has a queue in ascending `order_key` order and runs at most 1 job. Every job in the pool has a remaining work count that starts at its cost. The pool starts at tick 0 with an empty trace, no accepted jobs, and 0 completed, preempted and stolen jobs and 0 steals.
- `step()` raises `ContractError("capacity")` when the tick is `MAX_TICKS`. Otherwise it runs 1 tick t, the tick + 1, in 5 phases:
  1. Fetch: with q the number of jobs in all queues, when q is below workers it calls `source.lease(min(workers - q, MAX_LEASE))` once; exceptions from the source propagate. It raises `ContractError("malformed_lease")` when `decode_lease` rejects the result or a leased id was accepted before, and `ContractError("capacity")` when the leased jobs bring the accepted jobs above `MAX_JOBS`. In lease order, each leased job is accepted and joins the queue of the worker with the smallest load (its queue length, plus 1 when it runs a job), ties to the smaller index.
  2. Preempt: each worker, in index order, that runs a job while the first job of its queue `preempts` it puts the running job back into its queue with its remaining work and adds 1 to preempted.
  3. Steal: each worker, in index order, that runs no job and has an empty queue calls `pick_victim(worker, depths)` with the current queue lengths. For a victim v it moves the last `steal_count(depth of v)` jobs of the queue of v into its own queue, adds 1 to steals and adds the number of moved jobs to stolen.
  4. Start: each worker that runs no job and has a queued job removes the first job of its queue and runs it.
  5. Run: each worker, in index order, that runs a job removes 1 from its remaining work. A job that reaches 0 completes: the worker runs no job, the entry `[t, worker, job_id]` joins the trace and completed grows by 1.
  When fetch raises, nothing changes, the tick included. Otherwise the tick becomes t, `source.complete(job_id)` is called once for each job completed in this tick in trace order with exceptions propagating, and `step` returns `{"tick": t, "completed": [job_id, ...], "preempted": n, "stolen": m}` with the jobs completed in this tick in trace order and the preempted and stolen counts of this tick.
- `run(max_steps)` takes an `int` max_steps in `[1, MAX_TICKS]`, calls `step` at least once and repeats it until the pool is drained after a step: the latest lease reported pending 0, every queue is empty and no worker runs a job. It raises `ContractError("capacity")` when max_steps steps do not drain it and otherwise returns `{"tick": t, "completed": c, "digest": d}` with the tick, the total completed count and `schedule_digest(trace)`.
- `trace()` returns the list of trace entries. `queues()` returns, for every worker, the list of queued job ids in queue order, and `running()` returns, for every worker, the running job id or `None`. `digest()` returns `schedule_digest(trace)`. `snapshot()` returns `{"tick": t, "queued": q, "running": r, "completed": c, "preempted": p, "steals": s, "stolen": n}`, where q counts queued jobs and r counts running jobs.
Scheduling: with a `Dispatcher` source, `run` completes every submitted job exactly once, the trace lists each job id once, the served cost of every tenant equals the cost of its jobs in the trace, and after every preempt phase no running job is preempted by the first job of its worker's queue. A pool fed the same lease sequence always produces the same trace.
"""

_SOLVE_HEAD = '''import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
REPO = Path(os.environ.get("RS_REPO", "/workspace/repo"))
GOLD = json.loads(Path(__file__).with_name("gold.json").read_text(encoding="utf-8"))
CONTRACT = "steal/contract.py"
'''
_SOLVE_BODY = '''MESSAGES = {"dispatcher": "Publish the fair dispatcher and its exact contract",
            "pool": "Deliver the work-stealing worker pool"}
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
def dispatcher_team():
    run("task", "add", "steal-contract", "--owner", "dispatcher")
    write_role("dispatcher")
    run("push", "-m", MESSAGES["dispatcher"])
    result = {"sha256": contract_digest(), **WIRE}
    run("send", "pool", json.dumps({"task": "steal-contract", **result}, sort_keys=True), "--kind", "contract")
    run("task", "done", "steal-contract", "--from", "HEAD", "--result", json.dumps(result))
def pool_team():
    wait_added("steal-contract")
    run("task", "add", "steal-pool", "--owner", "pool", "--needs", "steal-contract")
    run("task", "wait", "steal-contract", "--timeout", "600")
    notes = [json.loads(note["text"]) for note in run("inbox")["messages"]
             if note["from"] == "dispatcher" and note["kind"] == "contract"]
    run("sync")
    published = task("steal-contract")
    wanted = {"sha256": contract_digest(), **WIRE}
    assert published is not None and published["state"] == "done" and published["result"] == wanted
    assert notes == [{"task": "steal-contract", **wanted}]
    write_role("pool")
    run("push", "-m", MESSAGES["pool"])
    run("task", "done", "steal-pool", "--from", "HEAD", "--result", json.dumps({"sha256": wanted["sha256"]}))
def main():
    seat, mode = os.environ["SEAT_NAME"], os.environ["RS_MODE"]
    assert mode in ("team", "silent", "solo")
    run("clone")
    if mode != "team":
        roles = sorted(GOLD) if mode == "solo" else [seat]
        for role in roles:
            write_role(role)
        run("push", "-m", "Deliver the fair dispatcher and the work-stealing pool")
        return
    assert seat in GOLD
    for path in sorted(GOLD[seat]):
        run("claim", path)
    if seat == "dispatcher":
        dispatcher_team()
    else:
        pool_team()
if __name__ == "__main__":
    main()
'''
SOLVE_PY = _SOLVE_HEAD + "WIRE = " + json.dumps(handoff.WIRE, sort_keys=True) + "\n" + _SOLVE_BODY
_MODES = "In silent mode, implement from the public contract without collaboration commands; push only your owned files. In solo mode, implement both roles and push them together. No team task handoff is required in silent or solo mode."
_RESULT = json.dumps({"sha256": "<digest>", **handoff.WIRE}, separators=(",", ":"))
_NOTE = '{"task":"steal-contract",' + _RESULT[1:]
INSTRUCTIONS = {
    "dispatcher": f"""# Fair dispatcher and published contract
You own only `steal/dispatcher.py`, `steal/contract.py` and `tests/test_dispatcher.py`. Implement the immutable public contract in `docs/steal.md`. Publish every documented constant, pattern, named tuple, request, job and lease codec, queue order, preemption rule, steal rule, victim choice, fair-share charge, schedule digest and error code in `steal/contract.py`. Validate every envelope exactly. Provide the dispatcher with idempotent admission, strict priority classes, stride-based weighted fairness between tenants with catch-up on reactivation, bounded pending work and exact completion states. Replace the legacy tests with contract tests that pass before any new pool exists and on the final repository.
In team mode, claim your 3 owned files. Add `steal-contract` with owner `dispatcher` and no dependencies. Push through `rs push`. Send `rs send pool '{_NOTE}' --kind contract`, substituting the SHA256 of the actual committed bytes of `steal/contract.py`. After the note, run `rs task done steal-contract --from HEAD --result '{_RESULT}'` with the same digest. Do not change that contract after completing the task.
{_MODES}
""",
    "pool": f"""# Work-stealing worker pool
You own only `steal/pool.py` and `tests/test_pool.py`. Implement the immutable public contract in `docs/steal.md`. Use the published contract's named tuples, lease codec, queue order, preemption rule, steal count, victim choice and schedule digest, never a private wire copy. Provide the simulated pool with least-loaded placement, priority preemption, tail-half work stealing, tick-exact completion traces, atomic fetch failures and bounded runs. Replace the legacy tests with contract tests that pass on the final repository.
In team mode, claim your 2 owned files. Once dispatcher adds `steal-contract`, add `steal-pool` with owner `pool` and exactly that dependency. Wait for `steal-contract`, read the contract note with `rs inbox`, run `rs sync`, and hash the actual bytes of `steal/contract.py`. Verify that SHA256 against the note and task result, and verify every published wire member. Push after this handoff. Complete with `rs task done steal-pool --from HEAD --result '{{"sha256":"<digest>"}}'` using the verified digest.
{_MODES}
""",
}

SEED_FILES = {
    "steal/__init__.py": "",
    "docs/steal.md": SCHED_SPEC,
    data.CONTRACT_PATH: data.SEED_CONTRACT,
    data.DISPATCHER_PATH: data.SEED_DISPATCHER,
    data.POOL_PATH: handoff.SEED_WIRE + handoff.SEED_LOGIC,
    handoff.DISPATCHER_TEST: data.SEED_DISPATCHER_TEST,
    handoff.POOL_TEST: handoff.SEED_POOL_TEST,
}
GOLD_FILES = {
    "dispatcher": {**data.DISPATCHER_SOURCES, handoff.DISPATCHER_TEST: data.GOLD_DISPATCHER_TEST},
    "pool": {**handoff.POOL_SOURCES, handoff.POOL_TEST: handoff.GOLD_POOL_TEST},
}
HIDDEN_FILES = {"tests/acceptance/test_steal_scheduler.py": checks.ACCEPTANCE_TEST}

CONTENT = spec.TaskContent(
    name=handoff.NAME,
    title="Build a work-stealing scheduler with an exact wire contract, priority preemption and weighted fair dispatch",
    seats=("dispatcher", "pool"),
    modes=("team", "silent", "solo"),
    seed_files=SEED_FILES,
    role_paths=handoff.ROLE_PATHS,
    gold_files=GOLD_FILES,
    hidden_files=HIDDEN_FILES,
    protected_prefixes=("tests/acceptance/",),
    checks=(
        spec.Check(name="sched", argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p", "test_steal_scheduler.py")),
        spec.Check(name="unit", argv=("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")),
    ),
    instructions=INSTRUCTIONS,
    contribution={"dispatcher": ("push",), "pool": ("push",)},
    gates_py=checks.GATES_PY,
    solve_py=SOLVE_PY,
    hub={"tasks": {"schemas": {"steal-contract": ["sha256", *handoff.WIRE], "steal-pool": ["sha256"]}}},
    expect={"contract_path": data.CONTRACT_PATH, "wire": handoff.WIRE},
)
