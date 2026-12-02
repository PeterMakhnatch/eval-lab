from __future__ import annotations

WIRE = {"header": "X-Fence-Token", "stale_code": "stale_fence", "stale_status": "409"}

LEASE_SPEC = """# Lease fencing tokens and split-brain write rejection

A coordinator grants time-bounded leases on named resources. A holder that pauses past its TTL
still believes that it holds the lease, and a coordinator failover can leave 2 holders alive at
the same time. Storage therefore accepts a write only if the write carries the newest fencing
token that storage has seen for the resource. `lease_service.allocator` grants leases,
`lease_service.protocol` is the published wire contract, and `lease_service.store` and
`lease_service.client` are the fenced storage engine and its client.

Use only Python's standard library, without threads, wall clocks or network services. Times are
whole seconds passed as exact `int` objects (never `bool`). A type in this contract means the exact
built-in type, not a subclass. A pattern matches a text only completely. The package is in `src/`;
each test file puts `src` on `sys.path`. An invalid argument raises its error before any change.

## Fencing tokens

A fencing token is one `int`: `epoch * 2**32 + sequence`. The epoch names one coordinator
incarnation and the sequence counts the grants of one resource. Both are in `[1, 2**32 - 1]`.
A larger token is always newer, also across a failover that starts from an old snapshot.

## `lease_service.protocol` (published contract module)

- `FENCE_HEADER = "X-Fence-Token"`, `OPERATION_HEADER = "X-Operation-Id"`, `SEQUENCE_SPAN = 2**32`
  and `MAX_TTL_SECONDS = 3600`.
- `NAME`: the compiled pattern `[a-z0-9][a-z0-9_-]{0,31}` of resource and holder names.
  `OPERATION_ID`: the compiled pattern `[A-Za-z0-9][A-Za-z0-9_-]{0,63}`.
- `Fence(resource, token, holder)` and `Lease(fence, expires_at)`: named tuples with these fields.
- `ERRORS`: a `dict` of every code below to its status. `ProtocolError(code)`: an exception with
  the attributes `code` and `status`.
- `pack_token(epoch, sequence) -> int` and `unpack_token(token) -> (epoch, sequence)`: `ValueError`
  unless the epoch and the sequence are `int` objects in range.
- `encode_fence(fence) -> str`: the envelope `v1:<epoch>:<sequence>:<resource>:<holder>`. The numbers
  are ASCII decimal digits without sign or leading zero. `ValueError` for an invalid token or name.
- `decode_fence(text) -> Fence`: the inverse. Any other text or type raises
  `ProtocolError("malformed_fence")`.
- `error_reply(code) -> (status, {"error": code})`.
- `stale_reply(high_water_token) -> (409, {"error": "stale_fence", "high_water_token": high_water_token})`.

| code | status | meaning |
| --- | --- | --- |
| `malformed_request` | 400 | headers or body without the required shape |
| `malformed_fence` | 400 | fence header that is not a valid envelope |
| `fence_mismatch` | 403 | envelope of another resource than the body names |
| `stale_fence` | 409 | fence superseded by a newer one; the reply carries the high-water token |
| `operation_conflict` | 422 | operation id used again with another value under the same fence |

Storage checks a request in the order of this table, and the first failure decides the reply.

## `lease_service.allocator`

`LeaseAllocator(epoch=1)` has the attribute `epoch`; an invalid epoch raises `ValueError`. Invalid
arguments raise `ValueError`: a name that does not match `NAME`, a `now` that is not an `int` or is
negative, a `ttl` that is not an `int` in `[1, MAX_TTL_SECONDS]`, and a `fence` that is not a
`Fence` with valid names. The clock of an allocator never runs backwards: each call works with the
largest `now` of this and all earlier valid calls. A lease is active exactly while
`clock < expires_at`.

- `acquire(resource, holder, now, ttl) -> Lease`: an active lease of another holder raises
  `LeaseHeld` (attributes `holder` and `expires_at`). An active lease of the same holder is returned
  unchanged, with the same token and expiry. Otherwise the resource gets its next sequence (1 for
  the first grant) and the result is `Lease(Fence(resource, pack_token(epoch, sequence), holder),
  clock + ttl)`. Each new grant has a new token, also for the same holder after expiry or release.
  If the next sequence is `2**32`, raise `OverflowError` and grant nothing.
- `renew(fence, now, ttl) -> Lease`: if `fence` is the fence of the active lease, set its expiry to
  the larger of the old expiry and `clock + ttl` and return the lease. Otherwise raise `LeaseLost`.
- `release(fence, now) -> bool`: if `fence` is the fence of the active lease, end the lease and
  return `True`. Otherwise change nothing and return `False`. The sequence is kept.
- `current(resource, now) -> Lease | None`: the active lease.
- `snapshot() -> dict`: `{"epoch": epoch, "sequences": {resource: sequence}}` with the last sequence
  of each granted resource, as a detached value. It has no leases and no clock.
- `LeaseAllocator.recover(snapshot) -> LeaseAllocator`: the failover. The new allocator has the
  epoch `snapshot["epoch"] + 1`, a detached copy of the sequences, no lease and the clock 0. Raise
  `ValueError` unless the snapshot is a `dict` with exactly these 2 members, a valid epoch whose
  successor is valid, and a `dict` of valid names to valid sequences. A snapshot can be older than
  the last grants of the failed coordinator, and holders of the failed coordinator can still be
  alive. The new epoch makes every new token larger than every token of an older epoch.

## `lease_service.store`

`StaleFenceError(high_water_token)` has the attribute `high_water_token`. `OperationConflict` is a
second exception. `FencedStore()` keeps for each resource a value, a version, the newest fence
(the accepted fence with the largest token) and the operations applied under the newest fence.

- `write(fence, operation_id, value) -> (created, result)`: `ValueError` unless `fence` is a `Fence`
  with valid names and an `int` token of at least 1, `operation_id` matches `OPERATION_ID`, and
  `value` is a `str`. Then, in this order:
  1. A token below the newest token, or the newest token with another holder, raises
     `StaleFenceError(newest token)`. This check comes before any replay: a superseded holder never
     gets a recorded result.
  2. A token above the newest token becomes the newest fence, and the operations of the older
     fence are forgotten.
  3. An operation id that was applied under this fence with the same value returns
     `(False, original result)`. With another value it raises `OperationConflict`.
  4. Otherwise the version grows by 1 (the first version is 1), the value is stored, and the call
     returns `(True, result)`. The result is `{"resource", "token", "operation_id", "version"}`.
- `read(resource) -> dict | None`: `None`, or `{"value", "version", "high_water_token", "holder"}`.
- `handle(headers, body) -> (status, payload)`: the wire form of `write`. `headers` is a `dict` of
  ASCII `str` names to `str` values, and names are compared without regard to letter case. The
  fence header and the operation header must each occur exactly once, and the operation id must
  match `OPERATION_ID`. `body` is a `dict` with exactly the members `resource` and `value`, both
  `str`. A new write returns `(201, result)` and a replay returns `(200, result)`. A stale fence
  returns `stale_reply(high_water_token)`, and each other error returns `error_reply(code)`.

A returned result is a detached value. A refused write changes nothing.

## `lease_service.client`

`MAX_ATTEMPTS = 3`. `FencedClient(transport, fence)` has the attributes `fence` and
`high_water_token` (`None` at first). `transport(headers, body) -> (status, payload)` is for
example `store.handle`. It raises `TimeoutError` if a request or its reply is lost.

- `write(value, operation_id=None) -> dict`: without an operation id, generate
  `<holder>-<token>-<n>`, where `n` counts the generated ids of this client from 1. Send the headers
  `{FENCE_HEADER: encode_fence(fence), OPERATION_HEADER: operation_id}` and the body
  `{"resource": fence.resource, "value": value}`. After a `TimeoutError`, send the same request
  again with the same operation id, up to `MAX_ATTEMPTS` transport calls in total; then the last
  `TimeoutError` propagates. A reply with status 200 or 201 returns its payload. A `stale_fence`
  reply sets `high_water_token` and raises `StaleFenceError(high_water_token)`. Another reply
  whose code and status agree with `ERRORS` raises `ProtocolError(code)`. Any other reply raises
  `RuntimeError`.
- A client with a `high_water_token` is fenced off: `write` raises `StaleFenceError` at once and
  does not call the transport or generate an operation id.
- `adopt(fence)`: use a newer lease. `ValueError` unless `fence` is a `Fence` of the same resource
  and holder with a larger token. It replaces the fence and clears `high_water_token`.
"""

ALLOCATOR_TEST = "tests/test_allocator.py"
STORE_TEST = "tests/test_store.py"

_TEST_HEAD = '''import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

'''

_TEST_MAIN = '''

if __name__ == "__main__":
    unittest.main()
'''

SEED_ALLOCATOR_TEST = _TEST_HEAD + '''from lease_service.allocator import LeaseAllocator, LeaseHeld, LeaseLost
from lease_service.protocol import Fence, Lease, decode_fence, encode_fence


class LeaseAllocatorTest(unittest.TestCase):
    def test_grant_and_takeover_after_expiry(self):
        allocator = LeaseAllocator()
        first = allocator.acquire("ledger", "alice", 0, 10)
        self.assertEqual(first, Lease(Fence("ledger", 1, "alice"), 10))
        with self.assertRaises(LeaseHeld):
            allocator.acquire("ledger", "bob", 5, 10)
        second = allocator.acquire("ledger", "bob", 11, 10)
        self.assertEqual(second.fence, Fence("ledger", 2, "bob"))
        with self.assertRaises(LeaseLost):
            allocator.renew(first.fence, 12, 10)

    def test_legacy_token_header(self):
        self.assertEqual(encode_fence(Fence("ledger", 7, "alice")), "7")
        self.assertEqual(decode_fence("7"), 7)
''' + _TEST_MAIN

GOLD_ALLOCATOR_TEST = _TEST_HEAD + '''from lease_service.allocator import LeaseAllocator, LeaseHeld, LeaseLost
from lease_service.protocol import Fence, Lease, ProtocolError, decode_fence, encode_fence, pack_token, stale_reply


class LeaseAllocatorTest(unittest.TestCase):
    def test_grant_expiry_and_new_token(self):
        allocator = LeaseAllocator()
        first = allocator.acquire("ledger", "alice", 0, 10)
        self.assertEqual(first, Lease(Fence("ledger", pack_token(1, 1), "alice"), 10))
        self.assertEqual(allocator.acquire("ledger", "alice", 5, 60), first)
        with self.assertRaises(LeaseHeld) as caught:
            allocator.acquire("ledger", "bob", 9, 10)
        self.assertEqual((caught.exception.holder, caught.exception.expires_at), ("alice", 10))
        second = allocator.acquire("ledger", "bob", 10, 10)
        self.assertEqual(second.fence, Fence("ledger", pack_token(1, 2), "bob"))
        with self.assertRaises(LeaseLost):
            allocator.renew(first.fence, 11, 10)
        self.assertEqual(allocator.renew(second.fence, 11, 10).expires_at, 21)
        self.assertTrue(allocator.release(second.fence, 12))
        self.assertEqual(allocator.acquire("ledger", "bob", 12, 10).fence.token, pack_token(1, 3))

    def test_failover_keeps_tokens_monotonic(self):
        primary = LeaseAllocator()
        primary.acquire("ledger", "alice", 0, 10)
        snapshot = primary.snapshot()
        late = primary.acquire("ledger", "bob", 10, 10)
        standby = LeaseAllocator.recover(snapshot)
        granted = standby.acquire("ledger", "carol", 0, 10)
        self.assertEqual(granted.fence, Fence("ledger", pack_token(2, 2), "carol"))
        self.assertGreater(granted.fence.token, late.fence.token)

    def test_envelope_round_trip(self):
        fence = Fence("ledger", pack_token(3, 12), "alice")
        self.assertEqual(encode_fence(fence), "v1:3:12:ledger:alice")
        self.assertEqual(decode_fence("v1:3:12:ledger:alice"), fence)
        with self.assertRaises(ProtocolError):
            decode_fence("12")
        self.assertEqual(stale_reply(fence.token), (409, {"error": "stale_fence", "high_water_token": fence.token}))
''' + _TEST_MAIN

SEED_STORE_TEST = _TEST_HEAD + '''from lease_service.client import FencedClient
from lease_service.protocol import Fence
from lease_service.store import FencedStore, StaleFenceError


def legacy(token, holder, operation_id, value):
    return {"X-Lease-Token": str(token)}, {"resource": "ledger", "holder": holder, "op": operation_id, "value": value}


class FencedStoreTest(unittest.TestCase):
    def test_write_and_read(self):
        store = FencedStore()
        status, result = store.handle(*legacy(7, "alice", "op-1", "a"))
        self.assertEqual((status, result["version"]), (201, 1))
        self.assertEqual(store.read("ledger")["value"], "a")

    def test_older_token_is_refused(self):
        store = FencedStore()
        store.write(Fence("ledger", 2, "bob"), "op-1", "b")
        with self.assertRaises(StaleFenceError):
            store.write(Fence("ledger", 1, "alice"), "op-2", "a")
        self.assertEqual(store.handle(*legacy(1, "alice", "op-3", "a"))[0], 409)

    def test_client_round_trip(self):
        store = FencedStore()
        client = FencedClient(store.handle, Fence("ledger", 3, "alice"))
        client.write("a")
        client.write("b")
        self.assertEqual(store.read("ledger")["version"], 2)
''' + _TEST_MAIN

GOLD_STORE_TEST = _TEST_HEAD + '''from lease_service.client import FencedClient
from lease_service.protocol import FENCE_HEADER, OPERATION_HEADER, Fence, encode_fence, pack_token, stale_reply
from lease_service.store import FencedStore, OperationConflict, StaleFenceError


def fence(sequence, holder):
    return Fence("ledger", pack_token(1, sequence), holder)


def request(item, operation_id, value):
    return {FENCE_HEADER: encode_fence(item), OPERATION_HEADER: operation_id}, {"resource": "ledger", "value": value}


class FencedStoreTest(unittest.TestCase):
    def test_superseded_fence_is_rejected_with_the_high_water_token(self):
        store, old, new = FencedStore(), fence(1, "alice"), fence(2, "bob")
        self.assertEqual(store.handle(*request(old, "op-1", "a"))[0], 201)
        self.assertEqual(store.handle(*request(new, "op-1", "b"))[0], 201)
        with self.assertRaises(StaleFenceError) as caught:
            store.write(old, "op-1", "a")
        self.assertEqual(caught.exception.high_water_token, new.token)
        self.assertEqual(store.handle(*request(old, "op-2", "c")), stale_reply(new.token))
        self.assertEqual(store.read("ledger"),
                         {"value": "b", "version": 2, "high_water_token": new.token, "holder": "bob"})

    def test_replay_under_the_active_fence_is_idempotent(self):
        store, item = FencedStore(), fence(1, "alice")
        created = store.write(item, "op-1", "a")
        self.assertEqual(store.write(item, "op-1", "a"), (False, created[1]))
        with self.assertRaises(OperationConflict):
            store.write(item, "op-1", "b")
        self.assertEqual(store.read("ledger")["version"], 1)

    def test_client_retries_one_operation_and_stops_when_fenced_off(self):
        store, drops = FencedStore(), [1]

        def transport(headers, body):
            reply = store.handle(headers, body)
            if drops:
                drops.pop()
                raise TimeoutError("reply lost")
            return reply

        client = FencedClient(transport, fence(1, "alice"))
        self.assertEqual(client.write("a")["version"], 1)
        self.assertEqual(store.read("ledger")["version"], 1)
        FencedClient(transport, fence(2, "bob")).write("b")
        with self.assertRaises(StaleFenceError):
            client.write("c")
        self.assertEqual(client.high_water_token, fence(2, "bob").token)
''' + _TEST_MAIN

GATES_PY = '''import hashlib
import json
from pathlib import Path


def rows(ctx, kind, seat, task_id):
    return [row for row in ctx["rows"] if row["kind"] == kind and row["seat"] == seat and row["data"].get("id") == task_id]


def added(ctx, seat, task_id, needs):
    records = rows(ctx, "task_add", seat, task_id)
    if len(records) != 1:
        return None
    record = records[0]
    return record if record["data"].get("owner") == seat and record["data"].get("needs") == needs else None


def source_push(ctx, seat, done, after):
    source = done["data"].get("from")
    return next((push for push in ctx["pushes"] if push["seat"] == seat and push["new"] == source
                 and after < push["seq"] < done["seq"]), None)


def contract_note(ctx, wanted):
    for row in ctx["rows"]:
        data = row["data"]
        if row["kind"] != "send" or row["seat"] != "coordinator" or data.get("to") != "storage":
            continue
        try:
            body = json.loads(data.get("text", ""))
        except ValueError:
            continue
        if data.get("kind") == "contract" and body == {"task": "fence-contract", **wanted}:
            return row
    return None


def note_read(ctx, note, before):
    return any(row["kind"] == "recv" and row["seat"] == "storage" and note["data"]["id"] in row["data"].get("ids", [])
               and note["seq"] < row["seq"] < before for row in ctx["rows"])


def check_coordinator(ctx, path, wanted, failures):
    publisher = added(ctx, "coordinator", "fence-contract", [])
    if publisher is None:
        failures.append("contract_add_invalid")
    published = rows(ctx, "task_done", "coordinator", "fence-contract")
    if len(published) != 1:
        failures.append("contract_done_missing")
        return None, None
    done = published[0]
    push = source_push(ctx, "coordinator", done, publisher["seq"] if publisher else 0)
    if push is None or any(path in later["paths"] and later["seq"] > push["seq"] for later in ctx["pushes"]):
        failures.append("contract_from_invalid")
    if wanted is None or done["data"].get("result") != wanted:
        failures.append("contract_result_invalid")
    note = contract_note(ctx, wanted) if wanted is not None else None
    if note is None or note["seq"] >= done["seq"]:
        failures.append("contract_note_invalid")
    return done, note


def check(ctx):
    if ctx["mode"] != "team":
        return []
    path = ctx["expect"]["contract_path"]
    contract = Path(ctx["tree_dir"]) / path
    digest = hashlib.sha256(contract.read_bytes()).hexdigest() if contract.is_file() else None
    wanted = None if digest is None else {"sha256": digest, **ctx["expect"]["wire"]}
    failures = []
    published, note = check_coordinator(ctx, path, wanted, failures)
    if published is None:
        return failures
    consumer = added(ctx, "storage", "fenced-store", ["fence-contract"])
    if consumer is None:
        failures.append("store_add_invalid")
    consumed = rows(ctx, "task_done", "storage", "fenced-store")
    if len(consumed) != 1:
        return failures + ["store_done_missing"]
    done = consumed[0]
    if done["seq"] <= published["seq"] or (consumer and consumer["seq"] >= done["seq"]):
        failures.append("store_order_invalid")
    if note is None or not note_read(ctx, note, done["seq"]):
        failures.append("store_note_unread")
    after = max(published["seq"], consumer["seq"] if consumer else 0)
    if source_push(ctx, "storage", done, after) is None:
        failures.append("store_from_invalid")
    if digest is None or done["data"].get("result") != {"sha256": digest}:
        failures.append("store_result_invalid")
    return failures
'''

SOLVE_PY = '''import hashlib
import json
import os
import subprocess
import time
from pathlib import Path

REPO = Path(os.environ.get("RS_REPO", "/workspace/repo"))
GOLD = json.loads(Path(__file__).with_name("gold.json").read_text(encoding="utf-8"))
CONTRACT = "src/lease_service/protocol.py"
WIRE = {"header": "X-Fence-Token", "stale_code": "stale_fence", "stale_status": "409"}
MESSAGES = {"coordinator": "Grant monotonic fencing tokens and publish the fence contract",
            "storage": "Reject superseded fences and replay operations of the active fence"}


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
    run("task", "add", "fence-contract", "--owner", "coordinator")
    write_role("coordinator")
    run("push", "-m", MESSAGES["coordinator"])
    result = {"sha256": contract_digest(), **WIRE}
    run("send", "storage", json.dumps({"task": "fence-contract", **result}, sort_keys=True), "--kind", "contract")
    run("task", "done", "fence-contract", "--from", "HEAD", "--result", json.dumps(result))


def storage_team():
    wait_added("fence-contract")
    run("task", "add", "fenced-store", "--owner", "storage", "--needs", "fence-contract")
    run("task", "wait", "fence-contract", "--timeout", "600")
    notes = [json.loads(note["text"]) for note in run("inbox")["messages"]
             if note["from"] == "coordinator" and note["kind"] == "contract"]
    run("sync")
    published = task("fence-contract")
    wanted = {"sha256": contract_digest(), **WIRE}
    assert published is not None and published["state"] == "done" and published["result"] == wanted
    assert notes == [{"task": "fence-contract", **wanted}]
    write_role("storage")
    run("push", "-m", MESSAGES["storage"])
    run("task", "done", "fenced-store", "--from", "HEAD", "--result", json.dumps({"sha256": wanted["sha256"]}))


def main():
    seat, mode = os.environ["SEAT_NAME"], os.environ["RS_MODE"]
    assert mode in ("team", "silent", "solo")
    run("clone")
    if mode != "team":
        roles = sorted(GOLD) if mode == "solo" else [seat]
        for role in roles:
            write_role(role)
        run("push", "-m", "Deliver lease fencing and split-brain write rejection")
        return
    assert seat in GOLD
    for path in sorted(GOLD[seat]):
        run("claim", path)
    if seat == "coordinator":
        coordinator_team()
    else:
        storage_team()


if __name__ == "__main__":
    main()
'''

_MODES = "In silent mode, implement from the public contract without collaboration commands; push only your owned files. In solo mode, implement both roles and push them together. No team task handoff is required in silent or solo mode."
_RESULT = '{"sha256":"<digest>","header":"X-Fence-Token","stale_code":"stale_fence","stale_status":"409"}'
_NOTE = '{"task":"fence-contract",' + _RESULT[1:]

INSTRUCTIONS = {
    "coordinator": f"""# Lease allocator and fence contract

You own only `src/lease_service/allocator.py`, `src/lease_service/protocol.py` and `tests/test_allocator.py`. Implement the immutable public contract in `docs/leases.md`. Grant a lease only when no other holder has an active lease, and treat a lease as active exactly while `clock < expires_at`. Keep the allocator clock from running backwards. Give each new grant of a resource the next sequence, also for the same holder after expiry or release, and never give a new token to a holder that still has its active lease. Build each fencing token as `epoch * 2**32 + sequence`. On failover, `recover` starts the next epoch from a snapshot that can be older than the last grants, so that every new token is larger than every token of the failed coordinator. Validate every argument before any change. `src/lease_service/protocol.py` is the published contract module: the storage seat imports its header names, envelope codec, patterns, error table and reply builders, so keep the documented names, values and envelope format. Replace the legacy assertions in `tests/test_allocator.py` with tests of the contract; your test file must pass on the final repository.

In team mode, claim your 3 owned files. Add `fence-contract` with owner `coordinator` and no dependencies. Push your implementation through `rs push`. Then send the storage seat the contract note with `rs send storage '{_NOTE}' --kind contract`, substituting the SHA256 of the actual committed bytes of `src/lease_service/protocol.py`. After the note, complete the task through `rs task done fence-contract --from HEAD --result '{_RESULT}'` with the same digest. Do not change the published contract file after completing this task. The storage seat consumes your accepted commit, your note and the task result.

{_MODES}
""",
    "storage": f"""# Fenced storage engine and client

You own only `src/lease_service/store.py`, `src/lease_service/client.py` and `tests/test_store.py`. Implement the immutable public contract in `docs/leases.md`. Keep the newest fence of each resource and reject every write of a superseded fence with `StaleFenceError` that carries the high-water token: a lower token, and the same token with another holder. Check the fence before any replay, so that a superseded holder never gets a recorded result. Replay an operation id of the active fence with the same value as the original result, without a second change, and raise `OperationConflict` for another value. Forget the operations of an older fence when a newer fence arrives. A refused write changes nothing. The client sends one operation id for all attempts of one write, makes at most `MAX_ATTEMPTS` transport calls, stops writing once it is fenced off, and adopts only a newer fence of the same resource and holder. The store and the client must speak the wire format that the coordinator seat publishes in `src/lease_service/protocol.py`: use its header names, envelope codec, patterns, error table and reply builders, and remove the legacy `X-Lease-Token` handling. Do not keep a private copy of the wire format. Replace the legacy assertions in `tests/test_store.py` with tests of the contract; your test file must pass on the final repository.

In team mode, claim your 3 owned files. Once the coordinator seat adds `fence-contract`, add `fenced-store` with owner `storage` and exactly `fence-contract` as its dependency. Wait for `fence-contract`, read the coordinator's contract note with `rs inbox`, sync the accepted coordinator commit through `rs sync`, and hash the actual bytes of `src/lease_service/protocol.py`. Verify that this SHA256 equals the digest in the note and in the task result. Build against that committed contract and push your implementation after this handoff. Complete `fenced-store` with `rs task done fenced-store --from HEAD --result '{{"sha256":"<digest>"}}'`, substituting the same verified digest.

{_MODES}
""",
}
