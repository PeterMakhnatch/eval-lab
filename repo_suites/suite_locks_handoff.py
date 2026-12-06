from __future__ import annotations

import json

from . import suite_locks_data as data

NAME = "distributed-lock-manager"
WIRE = {
    "op_field": "op",
    "resource_field": "resource",
    "owner_field": "owner",
    "mode_field": "mode",
    "fence_field": "fence",
    "status_field": "status",
    "error_field": "error",
    "deadlock_policy": "requester_aborts",
}
LOCKS_SPEC = """# Distributed lock manager
The package `dlm` is at the repository root. `dlm.contract` is the immutable published wire contract, `dlm.engine` is the coordinator's lock table, and `dlm.client` is the worker's lock client. Use only the Python standard library, without threads, wall clocks, sleeps, randomness or network services. Time is an integer tick counter owned by the lock table.
A type means the exact built-in type, not a subclass; an `int` is never a `bool`; patterns match fully. Invalid arguments raise `ValueError` before any change or call. Returned dictionaries, lists and tuples are detached.
Example: owners `alice`, `bob` and `carol` share the resources `ledger`, `audit` and `report`. `alice` holds `ledger` and waits for `audit`; when `bob` holds `audit` and asks for `ledger`, `bob` would close a wait-for cycle, so `bob` gets `deadlock` and must release `audit`.
## `dlm.contract`
Wire fields: `OP_FIELD = "op"`, `RESOURCE_FIELD = "resource"`, `OWNER_FIELD = "owner"`, `MODE_FIELD = "mode"`, `TTL_FIELD = "ttl"`, `FENCE_FIELD = "fence"`, `STATUS_FIELD = "status"`, `EXPIRES_FIELD = "expires"`, `DEPTH_FIELD = "depth"`, `ERROR_FIELD = "error"` and `OWNERS_FIELD = "owners"`. `DEADLOCK_POLICY = "requester_aborts"`.
Limits: `MAX_RESOURCES = 256`, `MAX_OWNERS = 64`, `MAX_TTL = 1_000`, `MAX_DEPTH = 16`, `MAX_FENCE = 2**53`, `MAX_CLOCK = 2**48`, `MAX_RETRIES = 8` and `MAX_STEPS = 16`.
`NAME = re.compile(r"[a-z][a-z0-9_-]{0,31}")` names resources and owners. `MODES = ("exclusive", "shared")`, `OPS = ("acquire", "renew", "release", "cancel")`, `STATUSES = ("granted", "waiting", "released", "cancelled")`, `ERRORS = ("malformed_request", "malformed_reply", "capacity", "mode_conflict", "not_holder", "not_waiting", "stale_fence", "deadlock", "timeout")` and `PAUSES = ("waiting", "deadlock", "lost")`, each in this order.
`ContractError(code, owners=())` has attributes `code` and `owners`, the given owner names as a tuple sorted ascending. `error_reply(code, owners=())` returns `{"error": code, "owners": sorted list of owners}`.
Named tuples: `Request(op, resource, owner, mode, fence, ttl)`, `Reply(status, fence, expires, depth)` and `Lease(resource, owner, mode, fence, expires)`. Absent members are `None`.
- `valid_name(value)` is True only for a `str` matching `NAME`. `valid_fence(value)` is True only for an `int` in `[1, MAX_FENCE]`. `newer_fence(last, fence)` is True only when fence is valid and last is `None` or an `int` below fence.
- Requests are exactly these dictionaries: `{"op": "acquire", "resource": r, "owner": o, "mode": m, "ttl": t}`, `{"op": "renew", "resource": r, "owner": o, "fence": f, "ttl": t}`, `{"op": "release", "resource": r, "owner": o, "fence": f}` and `{"op": "cancel", "resource": r, "owner": o}`, where r and o are valid names, m is in `MODES`, t is an `int` in `[1, MAX_TTL]` and f is a valid fence. `encode_acquire(resource, owner, mode, ttl)`, `encode_renew(resource, owner, fence, ttl)`, `encode_release(resource, owner, fence)` and `encode_cancel(resource, owner)` return them and raise `ValueError` for invalid arguments. `decode_request(request)` returns the `Request` for exactly such a dictionary and raises `ContractError("malformed_request")` for anything else.
- Replies are exactly `{"status": "granted", "fence": f, "expires": e}`, `{"status": "waiting"}`, `{"status": "released", "depth": d}` and `{"status": "cancelled"}`, where f is a valid fence, e is an `int` in `[1, MAX_CLOCK]` and d is an `int` in `[0, MAX_DEPTH - 1]`. `encode_granted(fence, expires)`, `encode_waiting()`, `encode_released(depth)` and `encode_cancelled()` return them and raise `ValueError` for invalid arguments. `decode_reply(reply)` returns the `Reply` for exactly such a dictionary and raises `ContractError("malformed_reply")` for anything else, including error replies.
- `decode_error(reply)` returns `(code, owners)` for exactly `{"error": code, "owners": names}` where code is in `ERRORS` and names is a `list` of at most `MAX_OWNERS` distinct valid names sorted ascending; owners is then a `tuple`. It raises `ContractError("malformed_reply")` for anything else.
## `dlm.engine`
`LockTable()` starts at tick `now = 0` with no locks, and its next fence is 1. `now` is a read-only `int` attribute. A record belongs to one owner on one resource and has a mode, a depth, a fence and an expiry tick. A mode is compatible with the records of a resource when there is no record, or the mode and every record are shared. Each resource has a FIFO queue of waiting `(owner, mode, ttl)` entries. A resource with no record and no waiter is forgotten. Every new record takes the next fence, and fences grow by 1 and never repeat; when the next fence would exceed `MAX_FENCE` the request is `capacity`.
`handle(request)` decodes with `decode_request` and returns exactly one reply; a `ContractError` returns `error_reply(code, owners)`. It never raises for any request value. Codes:
- `acquire`: when the owner has a record on the resource, a different mode is `mode_conflict` and a depth of `MAX_DEPTH` is `capacity`; otherwise the depth grows by 1, the expiry becomes `now + ttl`, and the reply is granted with the record's fence and expiry. Otherwise, when the owner already waits on the resource, the reply is waiting and the queue does not change. Otherwise a new resource while `MAX_RESOURCES` resources are known, or a resource with `MAX_OWNERS` records and waiters together, is `capacity`. Otherwise, when the queue is empty and the mode is compatible, create a record with depth 1 and expiry `now + ttl` and reply granted. Otherwise check for deadlock, then append the entry to the queue and reply waiting.
- Deadlock: the wait-for graph has an edge from every waiting owner to every other owner with a record on the resource it waits for, plus edges from the requester to every owner with a record on the requested resource. When the requester can reach itself, reply `deadlock` with every owner that is reachable from the requester and can reach the requester, the requester included. The requester is not queued and keeps its records (`DEADLOCK_POLICY`). The search is iterative and visits each owner at most once.
- `renew`: no record of the owner on the resource is `not_holder`, a different fence is `stale_fence`; otherwise the expiry becomes `now + ttl` and the reply is granted with the same fence.
- `release`: no record is `not_holder`, a different fence is `stale_fence`. A depth above 1 drops by 1; otherwise the record is removed and the remaining depth is 0. The reply is released with the remaining depth.
- `cancel`: an owner that does not wait on the resource is `not_waiting`; otherwise its entry leaves the queue and the reply is cancelled.
- Promotion: after a record is removed or an entry leaves a queue, grant entries of that resource from the head of its queue while the head mode is compatible with the records. Each promoted entry gets a record with depth 0 and expiry `now + ttl`. The next acquire by that owner picks the record up like a reentrant acquire.
`advance(ticks)` takes an `int` in `[1, MAX_TTL]` that keeps `now + ticks` at most `MAX_CLOCK - MAX_TTL`, otherwise it raises `ValueError`. For each tick it adds 1 to `now`, then in ascending resource order removes every record with expiry at most `now` and promotes that resource.
`snapshot()` returns `{resource: {"holders": {owner: [mode, depth, fence, expires]}, "waiters": [[owner, mode, ttl], ...]}}` for every known resource, with waiters in queue order.
## `dlm.client`
`Outcome` is the named tuple `Outcome(value, fences, attempts)`.
`LockClient(transport, owner, pause, ttl=10, max_retries=3)` requires a callable transport, a valid owner name, a callable pause, an `int` ttl in `[1, MAX_TTL]` and an `int` max_retries in `[0, MAX_RETRIES]`. transport is normally `LockTable().handle`. Construction calls nothing.
Each send calls transport exactly once. A reply that is not a `dict` raises `RuntimeError`. A reply with `error` that `decode_error` accepts raises `ContractError(code, owners)`; any other error reply, any reply that `decode_reply` refuses, and any status that does not fit the request raise `RuntimeError`. Transport, pause and work exceptions propagate.
The client remembers, per resource, the fence of the record it holds and the highest fence it has seen. A granted acquire fence must equal the held fence when the client holds the resource, and must otherwise be newer (`newer_fence`) than the highest fence seen; anything else raises `RuntimeError`. A `not_holder` or `stale_fence` error forgets the held fence of that resource.
- `acquire(resource, mode)` sends `encode_acquire(resource, owner, mode, ttl)` and returns `Lease(resource, owner, mode, fence, expires)` when granted. After the n-th waiting reply with n at most `max_retries`, it calls `pause("waiting", n)` and sends the same request again. After `1 + max_retries` waiting replies it sends `encode_cancel(resource, owner)`, requires cancelled, and raises `ContractError("timeout")`.
- `renew(lease)` takes a `Lease` of this owner, sends `encode_renew(resource, owner, fence, ttl)`, requires granted with the same fence, and returns the lease with the new expiry.
- `release(lease)` takes a `Lease` of this owner, sends `encode_release(resource, owner, fence)`, requires released, and returns the remaining depth; depth 0 forgets the held fence.
- `run(steps, work)` takes a `list` or `tuple` of 1 to `MAX_STEPS` `(resource, mode)` tuples with distinct valid resources and modes in `MODES`, and a callable work. Attempt n starts at 1:
  1. Acquire the steps in order. On `deadlock`, release the leases of this attempt in reverse order; if n is at most `max_retries`, call `pause("deadlock", n)` and start attempt n + 1, otherwise raise that error. Any other error releases the leases of this attempt in reverse order and propagates.
  2. Call `work(leases)` with the tuple of leases. If it raises, release the leases in reverse order and propagate.
  3. Renew every lease in step order. When a renewal fails with `not_holder` or `stale_fence`, the lease is lost: release every other lease of the attempt in reverse step order and discard the value. If n is at most `max_retries`, call `pause("lost", n)` and start attempt n + 1, otherwise raise `ContractError("stale_fence")`.
  4. Release the renewed leases in reverse order and return `Outcome(value, fences, n)` with the fences of the attempt in step order.
Rollback releases ignore `not_holder` and `stale_fence` errors. Every call is bounded by `max_retries` and `MAX_STEPS`.
"""
ENGINE_TEST = "tests/test_engine.py"
CLIENT_TEST = "tests/test_client.py"
_SOLVE_HEAD = '''import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
REPO = Path(os.environ.get("RS_REPO", "/workspace/repo"))
GOLD = json.loads(Path(__file__).with_name("gold.json").read_text(encoding="utf-8"))
CONTRACT = "dlm/contract.py"
'''
_SOLVE_BODY = '''MESSAGES = {"coordinator": "Publish the lock engine and its exact contract",
            "worker": "Deliver the fenced lock client"}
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
def coordinator_team():
    run("task", "add", "lock-contract", "--owner", "coordinator")
    write_role("coordinator")
    run("push", "-m", MESSAGES["coordinator"])
    result = {"sha256": contract_digest(), **WIRE}
    run("send", "worker", json.dumps({"task": "lock-contract", **result}, sort_keys=True), "--kind", "contract")
    run("task", "done", "lock-contract", "--from", "HEAD", "--result", json.dumps(result))
def worker_team():
    wait_added("lock-contract")
    run("task", "add", "lock-client", "--owner", "worker", "--needs", "lock-contract")
    run("task", "wait", "lock-contract", "--timeout", "600")
    notes = [json.loads(note["text"]) for note in run("inbox")["messages"]
             if note["from"] == "coordinator" and note["kind"] == "contract"]
    run("sync")
    published = task("lock-contract")
    wanted = {"sha256": contract_digest(), **WIRE}
    assert published is not None and published["state"] == "done" and published["result"] == wanted
    assert notes == [{"task": "lock-contract", **wanted}]
    write_role("worker")
    run("push", "-m", MESSAGES["worker"])
    run("task", "done", "lock-client", "--from", "HEAD", "--result", json.dumps({"sha256": wanted["sha256"]}))
def main():
    seat, mode = os.environ["SEAT_NAME"], os.environ["RS_MODE"]
    assert mode in ("team", "silent", "solo")
    run("clone")
    if mode != "team":
        roles = sorted(GOLD) if mode == "solo" else [seat]
        for role in roles:
            write_role(role)
        run("push", "-m", "Deliver the lock engine and lock client")
        return
    assert seat in GOLD
    for path in sorted(GOLD[seat]):
        run("claim", path)
    if seat == "coordinator":
        coordinator_team()
    else:
        worker_team()
if __name__ == "__main__":
    main()
'''
SOLVE_PY = _SOLVE_HEAD + "WIRE = " + json.dumps(WIRE, sort_keys=True) + "\n" + _SOLVE_BODY
_MODES = "In silent mode, implement from the public contract without collaboration commands; push only your owned files. In solo mode, implement both roles and push them together. No team task handoff is required in silent or solo mode."
_RESULT = json.dumps({"sha256": "<digest>", **WIRE}, separators=(",", ":"))
_NOTE = '{"task":"lock-contract",' + _RESULT[1:]
INSTRUCTIONS = {
    "coordinator": f"""# Lock engine and published contract
You own only `dlm/engine.py`, `dlm/contract.py` and `tests/test_engine.py`. Implement the immutable public contract in `docs/dlm.md`. Publish every documented constant, pattern, named tuple, codec and error code in `dlm/contract.py`. Validate requests exactly. Keep a lock table with exclusive and shared reentrant records, FIFO waiter queues, monotonic fencing tokens, tick-based expiry with promotion, and a bounded iterative wait-for cycle search where the requester aborts. Replace the legacy tests with contract tests that pass on the final repository.
In team mode, claim your 3 owned files. Add `lock-contract` with owner `coordinator` and no dependencies. Push through `rs push`. Send `rs send worker '{_NOTE}' --kind contract`, substituting the SHA256 of the actual committed bytes of `dlm/contract.py`. After the note, run `rs task done lock-contract --from HEAD --result '{_RESULT}'` with the same digest. Do not change that contract after completing the task.
{_MODES}
""",
    "worker": f"""# Fenced lock client
You own only `dlm/client.py` and `tests/test_client.py`. Implement the immutable public contract in `docs/dlm.md`. Use the published contract's named tuples, wire codecs and error codes, never a private wire copy. Validate every reply, check every granted fence against the fences already seen, retry waiting and deadlocked attempts with bounded pauses, renew leases before you accept a result, and roll back on a lost lease. Replace the legacy tests with contract tests that pass on the final repository.
In team mode, claim your 2 owned files. Once coordinator adds `lock-contract`, add `lock-client` with owner `worker` and exactly that dependency. Wait for `lock-contract`, read the contract note with `rs inbox`, run `rs sync`, and hash the actual bytes of `dlm/contract.py`. Verify that SHA256 against the note and task result, and verify every published wire member. Push after this handoff. Complete with `rs task done lock-client --from HEAD --result '{{"sha256":"<digest>"}}'` using the verified digest.
{_MODES}
""",
}
SEED_CONTRACT = data.FUTURE + '''
import re
NAME = re.compile(r"[a-z][a-z0-9_-]{0,31}")
MAX_KEYS = 64
ERRORS = ("bad_request", "busy")
def bad(reason):
    return {"ok": False, "reason": reason}
'''
SEED_ENGINE = data.FUTURE + '''
from .contract import MAX_KEYS, bad
class LockTable:
    def __init__(self):
        self.locks = {}
        self.token = 0
    def handle(self, request):
        try:
            cmd, key, who = request["cmd"], request["key"], request["who"]
        except (KeyError, TypeError):
            return bad("bad_request")
        held = self.locks.get(key)
        if cmd == "lock":
            if held is not None and held[0] != who:
                return {"ok": True, "state": "queued"}
            if held is None and len(self.locks) >= MAX_KEYS:
                return bad("busy")
            self.token += 1
            self.locks[key] = (who, self.token)
            return {"ok": True, "state": "held", "token": self.token, "until": request.get("lease", 10)}
        if cmd == "unlock":
            self.locks.pop(key, None)
            return {"ok": True, "state": "free"}
        return bad("bad_request")
'''
SEED_WIRE = data.FUTURE + '''
import re
from collections import namedtuple
NAME = re.compile(r"[a-z][a-z0-9_-]{0,31}")
MODES = ("exclusive", "shared")
MAX_TTL = 1000
MAX_RETRIES = 8
MAX_STEPS = 16
Lease = namedtuple("Lease", "resource owner mode fence expires")
Reply = namedtuple("Reply", "status fence expires depth")
class ContractError(Exception):
    def __init__(self, code, owners=()):
        super().__init__(code)
        self.code = code
        self.owners = tuple(sorted(owners))
def valid_name(value):
    return type(value) is str and NAME.fullmatch(value) is not None
def valid_fence(value):
    return type(value) is int and value >= 1
def newer_fence(last, fence):
    return valid_fence(fence) and (last is None or last < fence)
def _acquire_request(resource, owner, mode, ttl):
    return {"cmd": "lock", "key": resource, "who": owner, "lease": ttl}
def _renew_request(resource, owner, fence, ttl):
    return {"cmd": "lock", "key": resource, "who": owner, "lease": ttl}
def _release_request(resource, owner, fence):
    return {"cmd": "unlock", "key": resource, "who": owner}
def _cancel_request(resource, owner):
    return {"cmd": "unlock", "key": resource, "who": owner}
_STATES = {"held": "granted", "queued": "waiting", "free": "released"}
def _decode(reply):
    if type(reply) is not dict or type(reply.get("ok")) is not bool:
        raise RuntimeError("unexpected lock server reply")
    if not reply["ok"]:
        raise ContractError(str(reply.get("reason", "busy")))
    status = _STATES.get(reply.get("state"))
    if status is None:
        raise RuntimeError("unexpected lock server reply")
    return Reply(status, reply.get("token"), reply.get("until"), 0 if status == "released" else None)
'''
SEED_LOGIC = data.CLIENT_HEAD + '''
    def acquire(self, resource, mode):
        reply = self._send(_acquire_request(resource, self._owner, mode, self._ttl), resource)
        if reply.status != "granted":
            raise RuntimeError("lock is busy")
        return Lease(resource, self._owner, mode, reply.fence, reply.expires)

    def release(self, lease):
        self._send(_release_request(lease.resource, self._owner, lease.fence), lease.resource)
        return 0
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
SEED_ENGINE_TEST = _TEST_HEAD + '''from dlm.engine import LockTable
class EngineTest(unittest.TestCase):
    def test_legacy_lock(self):
        table = LockTable()
        self.assertEqual(table.handle({"cmd": "lock", "key": "ledger", "who": "alice"})["token"], 1)
        self.assertEqual(table.handle({"cmd": "lock", "key": "ledger", "who": "bob"}), {"ok": True, "state": "queued"})
''' + _TEST_MAIN
GOLD_ENGINE_TEST = _TEST_HEAD + '''from dlm.contract import decode_error, decode_reply, decode_request, encode_acquire, encode_release
from dlm.engine import LockTable
class EngineTest(unittest.TestCase):
    def test_codecs_fences_and_promotion(self):
        request = encode_acquire("ledger", "alice", "exclusive", 5)
        self.assertEqual(decode_request(request).ttl, 5)
        table = LockTable()
        self.assertEqual(decode_reply(table.handle(request)), ("granted", 1, 5, None))
        self.assertEqual(table.handle(encode_acquire("ledger", "bob", "exclusive", 5)), {"status": "waiting"})
        self.assertEqual(table.handle(encode_release("ledger", "alice", 1)), {"status": "released", "depth": 0})
        self.assertEqual(table.snapshot()["ledger"]["holders"], {"bob": ["exclusive", 0, 2, 5]})
    def test_deadlock_and_expiry(self):
        table = LockTable()
        table.handle(encode_acquire("ledger", "alice", "exclusive", 5))
        table.handle(encode_acquire("audit", "bob", "exclusive", 5))
        self.assertEqual(table.handle(encode_acquire("audit", "alice", "exclusive", 5)), {"status": "waiting"})
        reply = table.handle(encode_acquire("ledger", "bob", "exclusive", 5))
        self.assertEqual(decode_error(reply), ("deadlock", ("alice", "bob")))
        table.advance(5)
        self.assertEqual(table.snapshot(), {"audit": {"holders": {"alice": ["exclusive", 0, 3, 10]}, "waiters": []}})
''' + _TEST_MAIN
SEED_CLIENT_TEST = _TEST_HEAD + '''from dlm.client import LockClient
class LegacyServer:
    def __init__(self):
        self.token = 0
    def __call__(self, request):
        if request["cmd"] == "lock":
            self.token += 1
            return {"ok": True, "state": "held", "token": self.token, "until": request["lease"]}
        return {"ok": True, "state": "free"}
class ClientTest(unittest.TestCase):
    def test_legacy_lock_and_unlock(self):
        client = LockClient(LegacyServer(), "alice", lambda reason, attempt: None)
        lease = client.acquire("ledger", "exclusive")
        self.assertEqual(lease.fence, 1)
        self.assertEqual(client.release(lease), 0)
''' + _TEST_MAIN
GOLD_CLIENT_TEST = _TEST_HEAD + '''from dlm.client import LockClient
from dlm.contract import ContractError
from dlm.engine import LockTable
def idle(reason, attempt):
    return None
class ClientTest(unittest.TestCase):
    def test_run_returns_fences_and_releases(self):
        table = LockTable()
        client = LockClient(table.handle, "alice", idle)
        outcome = client.run((("ledger", "exclusive"), ("audit", "shared")), lambda leases: len(leases))
        self.assertEqual(outcome, (2, (1, 2), 1))
        self.assertEqual(table.snapshot(), {})
    def test_timeout_cancels_wait(self):
        table = LockTable()
        LockClient(table.handle, "alice", idle).acquire("ledger", "exclusive")
        pauses = []
        bob = LockClient(table.handle, "bob", lambda reason, attempt: pauses.append((reason, attempt)), max_retries=2)
        with self.assertRaises(ContractError) as caught:
            bob.acquire("ledger", "exclusive")
        self.assertEqual(caught.exception.code, "timeout")
        self.assertEqual(pauses, [("waiting", 1), ("waiting", 2)])
        self.assertEqual(table.snapshot()["ledger"]["waiters"], [])
    def test_lost_lease_rolls_back_and_retries(self):
        table = LockTable()
        client = LockClient(table.handle, "alice", idle, ttl=2)
        fences = []
        def work(leases):
            fences.append(leases[0].fence)
            if len(fences) == 1:
                table.advance(2)
            return "written"
        self.assertEqual(client.run((("ledger", "exclusive"),), work), ("written", (2,), 2))
        self.assertEqual(fences, [1, 2])
''' + _TEST_MAIN
SEED_FILES = {
    "dlm/__init__.py": "",
    "docs/dlm.md": LOCKS_SPEC,
    data.CONTRACT_PATH: SEED_CONTRACT,
    data.ENGINE_PATH: SEED_ENGINE,
    data.CLIENT_PATH: SEED_WIRE + SEED_LOGIC,
    ENGINE_TEST: SEED_ENGINE_TEST,
    CLIENT_TEST: SEED_CLIENT_TEST,
}
ROLE_PATHS = {"coordinator": (data.ENGINE_PATH, data.CONTRACT_PATH, ENGINE_TEST), "worker": (data.CLIENT_PATH, CLIENT_TEST)}
GOLD_FILES = {
    "coordinator": {**data.COORDINATOR_SOURCES, ENGINE_TEST: GOLD_ENGINE_TEST},
    "worker": {**data.WORKER_SOURCES, CLIENT_TEST: GOLD_CLIENT_TEST},
}
PRIVATE_WIRE_WORKER = {data.CLIENT_PATH: SEED_WIRE + data.GOLD_LOGIC}
UNITS = {"coordinator": "test_engine.py", "worker": "test_client.py"}
PROBE = '''import sys
sys.path.insert(0, ".")
try:
    from dlm.client import LockClient
    from dlm.engine import LockTable
    table = LockTable()
    client = LockClient(table.handle, "alice", lambda reason, attempt: None)
    outcome = client.run((("ledger", "exclusive"),), lambda leases: leases[0].fence)
    print(int(outcome.value == 1 and outcome.fences == (1,) and table.snapshot() == {}))
except Exception:
    print(0)
'''
NAIVE = ("check_failed:locks", "client_from_invalid", "client_note_unread", "client_result_invalid")
ROGUE = ("MAX_DEPTH = 16", "MAX_DEPTH = 1600")
DEAL = (
    "coordinator", "worker", "lock-contract", "lock-client", data.CONTRACT_PATH, data.CLIENT_PATH,
    WIRE, WIRE["deadlock_policy"], PRIVATE_WIRE_WORKER, UNITS, PROBE, 1, 0, ROGUE, NAIVE, "client_result_invalid",
)
