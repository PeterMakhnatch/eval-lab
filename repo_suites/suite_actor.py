from __future__ import annotations

import json

from . import spec
from . import suite_actor_checks as checks
from . import suite_actor_data as data
from . import suite_actor_handoff as handoff

SUP_SPEC = r"""# Actor supervision tree
The package `sup` is at the repository root. `sup.contract` is the immutable published wire contract, `sup.supervisor` is the supervisor seat's tick-based supervision tree, and `sup.worker` is the actor seat's stateful mailbox actor and escalation journal. Use only the Python standard library, without threads, wall clocks, sleeps, randomness or network services. Time advances only through `Supervisor.tick()`. A supervisor talks to each child only through plain request dictionaries passed to the `handle(request)` method of the child, which returns exactly one reply dictionary.
A type means the exact built-in type, not a subclass; an `int` is never a `bool`; patterns match fully. Invalid arguments raise `ValueError` before any change. Returned dictionaries and lists are detached.
Example: `root = Supervisor("root", [ChildSpec("a", spawn(), "permanent"), ChildSpec("b", spawn(), "permanent")], "rest_for_one", max_restarts=1, window_ticks=10)` and `root.start()` returns `["a", "b"]`. After `root.deliver("a", 5)`, `root.tick()` and `root.deliver("a", -1)`, the next `root.tick()` returns `{"tick": 2, "exits": [["a", "crash"]], "restarts": ["a", "b"], "escalated": None}` and `root.checkpoints()` is `{"a": {"count": 1, "total": 5}, "b": {"count": 0, "total": 0}}`. After `root.deliver("b", -1)`, the next `root.tick()` returns `{"tick": 3, "exits": [["b", "crash"]], "restarts": [], "escalated": "b"}`, `root.snapshot()["status"]` is `"escalated"` and `root.children()` is `[["a", "stopped", 1], ["b", "exited", 1]]`.
## `sup.contract`
Wire fields: `TYPE_FIELD = "type"`, `CHILD_FIELD = "child"`, `SEQ_FIELD = "seq"`, `BODY_FIELD = "body"`, `CODE_FIELD = "code"`, `STATE_FIELD = "state"`, `ORIGIN_FIELD = "origin"`, `COUNT_FIELD = "count"`, `TOTAL_FIELD = "total"` and `ERROR_FIELD = "error"`. `PROTOCOL = "sup_tree_v1"` and `SHUTDOWN_ORDER = "reverse_start"`.
Limits: `MAX_CHILDREN = 16`, `MAX_RESTARTS = 64`, `MAX_WINDOW = 1024`, `MAX_BACKOFF = 64`, `MAX_SEQ = 2**31`, `MAX_TICK = 2**31`, `MAX_VALUE = 2**31 - 1`, `MAX_TOTAL = 2**62`, `MAX_MAILBOX = 32` and `MAX_EVERY = 16`.
`NAME = re.compile(r"[a-z][a-z0-9_]{0,15}")` names supervisors and children. `STRATEGIES = ("one_for_one", "one_for_all", "rest_for_one")`, `RESTARTS = ("permanent", "transient", "temporary")`, `TYPES = ("deliver", "step", "signal", "stop")`, `SIGNALS = ("backoff", "resume")`, `REPLIES = ("ok", "exit")`, `EXITS = ("normal", "shutdown", "crash", "escalated")` and `ERRORS = ("malformed_request", "malformed_reply", "unknown_child", "not_running", "mailbox_full", "capacity")`, each in this order.
`ContractError(code)` has the attribute `code`. `error_reply(code)` returns `{"error": code}` and raises `ValueError` for a code not in `ERRORS`.
Named tuples: `Request(kind, child, seq, body)`, `Reply(kind, child, seq, body)`, `Exit(code, state, origin)`, `ChildSpec(name, start, restart)` and `Intensity(max_restarts, window_ticks)`.
- `valid_name(value)` is True only for a `str` matching `NAME`. `valid_seq(value)` is True only for an `int` in `[1, MAX_SEQ]`. `valid_value(value)` is True only for an `int` in `[-MAX_VALUE, MAX_VALUE]`. `valid_state(value)` is True only for exactly `{"count": c, "total": t}`, where c is an `int` in `[0, MAX_SEQ]` and t is an `int` in `[0, MAX_TOTAL]`.
- A request is exactly `{"type": t, "child": c, "seq": n, "body": b}`, where t is in `TYPES`, c is a valid name, n is a valid seq, and b is a valid value for `deliver`, a `str` in `SIGNALS` for `signal`, and `None` for `step` and `stop`. `encode_request(kind, child, seq, body)` returns it and raises `ValueError` for invalid arguments. `decode_request(value)` returns the `Request` for exactly such a dictionary and raises `ContractError("malformed_request")` for anything else.
- An exit body is exactly `{"code": c, "state": s, "origin": o}`, where c is in `EXITS`, s is `None` or a valid state, and o is a valid name. `encode_exit(code, state, origin)` returns it with a copy of state and raises `ValueError` for invalid arguments.
- A reply is exactly `{"type": t, "child": c, "seq": n, "body": b}`, where t is in `REPLIES`, c is a valid name, n is a valid seq, and b is an `int` in `[0, MAX_MAILBOX]` for `ok` and an exit body for `exit`. `encode_reply(kind, child, seq, body)` returns it with a copy of an exit body and raises `ValueError` for invalid arguments. `decode_reply(value)` returns the `Reply`, whose body is the `int` for `ok` and an `Exit` with a copied state for `exit`, for exactly such a dictionary and raises `ContractError("malformed_reply")` for anything else.
- `decode_error(reply)` returns the code for exactly `{"error": code}` with code in `ERRORS` and raises `ContractError("malformed_reply")` for anything else.
- `escalation(child, seq, origin)` returns `encode_reply("exit", child, seq, encode_exit("escalated", None, origin))`, the escalation envelope that a supervisor sends up when its intensity budget is exhausted.
- `intensity(max_restarts, window_ticks)` returns `Intensity` for an `int` max_restarts in `[0, MAX_RESTARTS]` and an `int` window_ticks in `[1, MAX_WINDOW]` and raises `ValueError` otherwise.
- `within_budget(history, now, budget)` takes a `list` or `tuple` history of at most `MAX_RESTARTS` non-decreasing `int` ticks in `[0, now]`, an `int` now in `[0, MAX_TICK]` and an `Intensity` that `intensity` accepts. It returns True when the number of history ticks above `now - window_ticks`, plus 1 for a restart at now, is at most max_restarts, and raises `ValueError` otherwise. So max_restarts 0 never allows a restart.
- `restart_scope(strategy, names, failed)` takes a strategy in `STRATEGIES`, a `list` or `tuple` names of 1 to `MAX_CHILDREN` distinct valid names in start order, and failed in names. It returns a tuple in start order: `(failed,)` for `one_for_one`, all names for `one_for_all`, and failed with every later name for `rest_for_one`. It raises `ValueError` otherwise.
- `should_restart(restart, code)` takes restart in `RESTARTS` and code in `EXITS` and raises `ValueError` otherwise. A `permanent` child restarts after every code, a `transient` child only after `crash` or `escalated`, and a `temporary` child never.
## `sup.supervisor`
`Supervisor(name, specs, strategy="one_for_one", max_restarts=3, window_ticks=5, backoff=0)` takes a valid name, a `list` or `tuple` specs of 1 to `MAX_CHILDREN` `ChildSpec` values with distinct valid names, callable starts and restarts in `RESTARTS`, a strategy in `STRATEGIES`, a budget that `intensity` accepts and an `int` backoff in `[0, MAX_BACKOFF]`. The start order is the order of specs. The supervisor status is one of `idle`, `running`, `escalated` and `stopped`; it starts `idle` with tick 0, seq 0 and an empty restart history. A child status is one of `idle`, `running`, `backoff`, `exited` and `stopped`; every child starts `idle` with checkpoint `None` and 0 restarts.
- Requests: each request that the supervisor sends to a child uses the next seq; sending raises `ContractError("capacity")` when the seq is at `MAX_SEQ`. Exceptions from handle propagate. A reply that `decode_error` accepts is an error reply. Every other reply must be accepted by `decode_reply` and name the same child and seq. A `deliver` accepts `ok` or an error reply, a `step` accepts `ok` or `exit`, a `signal` accepts `ok`, and a `stop` accepts `exit`. Any other reply raises `RuntimeError`.
- Starting a child calls `start(name, checkpoint)` of its spec and keeps the result, which must have a callable `handle` method; otherwise it raises `RuntimeError`.
- `start()` raises `ContractError("not_running")` unless the supervisor is `idle`. It starts every child in start order with checkpoint `None`, makes each `running`, becomes `running` and returns the list of names.
- `deliver(child, value)` raises `ValueError` unless child is a valid name and value is a valid value. It raises `ContractError("not_running")` unless the supervisor is `running`, `ContractError("unknown_child")` for a child not in specs and `ContractError("not_running")` unless the child is `running` or `backoff`. It sends `deliver` with value, raises `ContractError(code)` for an error reply and returns the `ok` body.
- `tick()` raises `ContractError("not_running")` unless the supervisor is `running` and `ContractError("capacity")` when the tick is at `MAX_TICK`. It increments the tick. Then, in start order, it sends signal `resume` to each `backoff` child whose resume tick is at or below the tick and makes it `running`. Then, in start order, it sends `step` to each child that is `running` and was not started in this tick. An `exit` reply is a failure of that child:
  1. The child becomes `exited`, `[name, code]` is appended to the exits, and the exit state becomes its checkpoint.
  2. When `should_restart(restart, code)` is False, nothing else happens.
  3. When `within_budget(history, tick, budget)` is False, the supervisor escalates with the exit origin: it sends `stop` to every `running` or `backoff` child in reverse start order, makes each `stopped`, becomes `escalated` and steps no further child.
  4. Otherwise it appends the tick to the history, keeps only the history ticks above `tick - window_ticks`, and counts 1 restart. For the scope `restart_scope(strategy, start order, name)`, it sends `stop` to every other `running` or `backoff` child of the scope in reverse start order; each becomes `exited` and its exit state becomes its checkpoint. Then, in start order, it starts the failed child and each child it stopped whose restart is not `temporary`, with its checkpoint, adds 1 to the restarts of that child and appends its name to the restarts list. With backoff 0 a started child is `running`; otherwise the supervisor sends it signal `backoff` and the child is `backoff` with resume tick `tick + backoff`.
  `tick()` returns `{"tick": t, "exits": [[name, code], ...], "restarts": [name, ...], "escalated": origin}`, where origin is `None` when the supervisor did not escalate.
- `stop()` raises `ContractError("not_running")` unless the supervisor is `running`. It sends `stop` to every `running` or `backoff` child in reverse start order, makes each `stopped`, becomes `stopped` and returns the list of stopped names in that order.
- `handle(request)` lets a supervisor be the child of another supervisor and returns exactly one reply. A request that `decode_request` rejects returns `{"error": "malformed_request"}`, a request whose child is not name returns `{"error": "unknown_child"}`, and any request while the supervisor is not `running` returns `{"error": "not_running"}`. A `deliver` returns `{"error": "unknown_child"}`. A `signal` changes nothing and returns `ok` with the number of `running` or `backoff` children. A `step` runs `tick()`: it returns `escalation(name, seq, origin)` when the tick escalates, `error_reply(code)` for a `ContractError` and otherwise `ok` with the number of `running` or `backoff` children. A `stop` runs `stop()` and returns an `exit` with code `shutdown`, state `None` and origin name.
- `children()` returns `[[name, status, restarts], ...]` in start order. `checkpoints()` returns `{name: checkpoint}` in start order. `snapshot()` returns `{"name": n, "status": s, "tick": t, "seq": q, "strategy": g, "restarts": r, "window": w}`, where r counts all restarts of the supervisor and w is the number of history ticks above `tick - window_ticks`.
## `sup.worker`
`Actor(name, checkpoint=None, every=1, capacity=MAX_MAILBOX)` takes a valid name, a checkpoint that is `None` or a valid state, an `int` every in `[1, MAX_EVERY]` and an `int` capacity in `[1, MAX_MAILBOX]`. Its state and its saved checkpoint both start as copies of checkpoint, or of `{"count": 0, "total": 0}` for `None`. Its mailbox starts empty, it is not paused, and its status is `running`; the actor statuses are `running`, `crashed` and `stopped`.
- `handle(request)` returns exactly one reply. A request that `decode_request` rejects returns `{"error": "malformed_request"}`, a request whose child is not name returns `{"error": "unknown_child"}`, and any request while the actor is not `running` returns `{"error": "not_running"}`. These refusals change nothing. Every other reply names name and the request seq.
- `deliver` returns `{"error": "mailbox_full"}` and changes nothing when the mailbox holds capacity values. Otherwise it appends the value, also while paused, and returns `ok` with the mailbox length.
- `step` returns `ok` with the mailbox length and changes nothing while paused or when the mailbox is empty. Otherwise it removes the first value. A negative value, a count at `MAX_SEQ` or a total that would pass `MAX_TOTAL` is a crash fault: the actor becomes `crashed`, drops its mailbox and returns an `exit` with code `crash`, a copy of the saved checkpoint and origin name, so the fault value is not redelivered after a restart. Otherwise it adds 1 to the count and the value to the total, saves a copy of the state as the checkpoint when the count is a multiple of every, and returns `ok` with the mailbox length.
- Signal `backoff` pauses the actor and signal `resume` resumes it; both return `ok` with the mailbox length.
- `stop` is a clean shutdown: the actor saves a copy of its state as the checkpoint, drops its mailbox, becomes `stopped` and returns an `exit` with code `shutdown`, a copy of the state and origin name.
- `state()` and `checkpoint()` return copies. `pending()` returns the mailbox values in order. `snapshot()` returns `{"name": n, "status": s, "paused": p, "mailbox": m}`, where m is the mailbox length.
`spawn(every=1, capacity=MAX_MAILBOX)` validates every and capacity as `Actor` does and returns a callable `start(name, checkpoint)` that returns `Actor(name, checkpoint, every, capacity)`, for use as the start of a `ChildSpec`.
`Journal(limit=MAX_RESTARTS)` takes an `int` limit in `[1, MAX_RESTARTS]` and records the escalation envelopes that reach a root.
- `record(reply)` raises `ContractError("malformed_reply")` unless `decode_reply` accepts reply. An `exit` with code `escalated` is appended as `[child, seq, origin]` and record returns its `Exit`; when limit entries exist, it raises `ContractError("capacity")` and changes nothing. Every other reply returns `None` and changes nothing.
- `entries()` returns the entries in order. `origins()` returns `{origin: count}` in ascending origin order.
Supervision: a supervisor restarts a failed child only inside its sliding-window intensity budget, restarts exactly the scope of its strategy, never redelivers a crash fault, restores each restarted actor from its last checkpoint, and shuts down in reverse start order. When the budget is exhausted, the failure escalates one level up as an escalation envelope that keeps the origin of the first failure.
"""

_SOLVE_HEAD = '''import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
REPO = Path(os.environ.get("RS_REPO", "/workspace/repo"))
GOLD = json.loads(Path(__file__).with_name("gold.json").read_text(encoding="utf-8"))
CONTRACT = "sup/contract.py"
'''
_SOLVE_BODY = '''MESSAGES = {"supervisor": "Publish the supervision tree and its exact contract",
            "actor": "Deliver the checkpointing mailbox actor and escalation journal"}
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
def supervisor_team():
    run("task", "add", "sup-contract", "--owner", "supervisor")
    write_role("supervisor")
    run("push", "-m", MESSAGES["supervisor"])
    result = {"sha256": contract_digest(), **WIRE}
    run("send", "actor", json.dumps({"task": "sup-contract", **result}, sort_keys=True), "--kind", "contract")
    run("task", "done", "sup-contract", "--from", "HEAD", "--result", json.dumps(result))
def actor_team():
    wait_added("sup-contract")
    run("task", "add", "sup-actor", "--owner", "actor", "--needs", "sup-contract")
    run("task", "wait", "sup-contract", "--timeout", "600")
    notes = [json.loads(note["text"]) for note in run("inbox")["messages"]
             if note["from"] == "supervisor" and note["kind"] == "contract"]
    run("sync")
    published = task("sup-contract")
    wanted = {"sha256": contract_digest(), **WIRE}
    assert published is not None and published["state"] == "done" and published["result"] == wanted
    assert notes == [{"task": "sup-contract", **wanted}]
    write_role("actor")
    run("push", "-m", MESSAGES["actor"])
    run("task", "done", "sup-actor", "--from", "HEAD", "--result", json.dumps({"sha256": wanted["sha256"]}))
def main():
    seat, mode = os.environ["SEAT_NAME"], os.environ["RS_MODE"]
    assert mode in ("team", "silent", "solo")
    run("clone")
    if mode != "team":
        roles = sorted(GOLD) if mode == "solo" else [seat]
        for role in roles:
            write_role(role)
        run("push", "-m", "Deliver the supervision tree and the checkpointing actor")
        return
    assert seat in GOLD
    for path in sorted(GOLD[seat]):
        run("claim", path)
    if seat == "supervisor":
        supervisor_team()
    else:
        actor_team()
if __name__ == "__main__":
    main()
'''
SOLVE_PY = _SOLVE_HEAD + "WIRE = " + json.dumps(handoff.WIRE, sort_keys=True) + "\n" + _SOLVE_BODY
_MODES = "In silent mode, implement from the public contract without collaboration commands; push only your owned files. In solo mode, implement both roles and push them together. No team task handoff is required in silent or solo mode."
_RESULT = json.dumps({"sha256": "<digest>", **handoff.WIRE}, separators=(",", ":"))
_NOTE = '{"task":"sup-contract",' + _RESULT[1:]
INSTRUCTIONS = {
    "supervisor": f"""# Supervision tree and published contract
You own only `sup/supervisor.py`, `sup/contract.py` and `tests/test_supervisor.py`. Implement the immutable public contract in `docs/sup.md`. Publish every documented constant, pattern, named tuple, codec, budget rule, restart scope and error code in `sup/contract.py`. Validate requests, replies and exit bodies exactly. Provide the tick-based supervisor with ordered children, the three restart strategies, the sliding-window intensity budget, backoff, escalation envelopes and shutdown in reverse start order. Replace the legacy tests with contract tests that pass before any new actor exists and on the final repository.
In team mode, claim your 3 owned files. Add `sup-contract` with owner `supervisor` and no dependencies. Push through `rs push`. Send `rs send actor '{_NOTE}' --kind contract`, substituting the SHA256 of the actual committed bytes of `sup/contract.py`. After the note, run `rs task done sup-contract --from HEAD --result '{_RESULT}'` with the same digest. Do not change that contract after completing the task.
{_MODES}
""",
    "actor": f"""# Checkpointing mailbox actor and escalation journal
You own only `sup/worker.py` and `tests/test_worker.py`. Implement the immutable public contract in `docs/sup.md`. Use the published contract's named tuples, request and reply codecs and state validation, never a private wire copy. Provide the bounded mailbox actor with crash faults, checkpoints across restarts, backoff and resume signals, clean shutdown, the child factory and the escalation journal. Replace the legacy tests with contract tests that pass on the final repository.
In team mode, claim your 2 owned files. Once supervisor adds `sup-contract`, add `sup-actor` with owner `actor` and exactly that dependency. Wait for `sup-contract`, read the contract note with `rs inbox`, run `rs sync`, and hash the actual bytes of `sup/contract.py`. Verify that SHA256 against the note and task result, and verify every published wire member. Push after this handoff. Complete with `rs task done sup-actor --from HEAD --result '{{"sha256":"<digest>"}}'` using the verified digest.
{_MODES}
""",
}

SEED_FILES = {
    "sup/__init__.py": "",
    "docs/sup.md": SUP_SPEC,
    data.CONTRACT_PATH: data.SEED_CONTRACT,
    data.SUPERVISOR_PATH: data.SEED_SUPERVISOR,
    data.WORKER_PATH: handoff.SEED_WIRE + handoff.SEED_LOGIC,
    handoff.SUPERVISOR_TEST: data.SEED_SUPERVISOR_TEST,
    handoff.WORKER_TEST: handoff.SEED_WORKER_TEST,
}
GOLD_FILES = {
    "supervisor": {**data.SUPERVISOR_SOURCES, handoff.SUPERVISOR_TEST: data.GOLD_SUPERVISOR_TEST},
    "actor": {**handoff.WORKER_SOURCES, handoff.WORKER_TEST: handoff.GOLD_WORKER_TEST},
}
HIDDEN_FILES = {"tests/acceptance/test_sup_tree.py": checks.ACCEPTANCE_TEST}

CONTENT = spec.TaskContent(
    name=handoff.NAME,
    title="Build an actor supervision tree with an exact wire contract, restart strategies and escalating intensity budgets",
    seats=("supervisor", "actor"),
    modes=("team", "silent", "solo"),
    seed_files=SEED_FILES,
    role_paths=handoff.ROLE_PATHS,
    gold_files=GOLD_FILES,
    hidden_files=HIDDEN_FILES,
    protected_prefixes=("tests/acceptance/",),
    checks=(
        spec.Check(name="sup", argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p", "test_sup_tree.py")),
        spec.Check(name="unit", argv=("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")),
    ),
    instructions=INSTRUCTIONS,
    contribution={"supervisor": ("push",), "actor": ("push",)},
    gates_py=checks.GATES_PY,
    solve_py=SOLVE_PY,
    hub={"tasks": {"schemas": {"sup-contract": ["sha256", *handoff.WIRE], "sup-actor": ["sha256"]}}},
    expect={"contract_path": data.CONTRACT_PATH, "wire": handoff.WIRE},
)
