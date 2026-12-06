from __future__ import annotations

import json

from . import spec
from . import suite_mvcc_checks as checks
from . import suite_mvcc_data as data
from . import suite_mvcc_handoff as handoff

MVCC_SPEC = r"""# MVCC snapshot transactions
The package `mvcc` is at the repository root. `mvcc.contract` is the immutable published wire contract, `mvcc.store` is the storage seat's multi-version key-value store, and `mvcc.txn` is the coordinator seat's transaction manager. Use only the Python standard library, without threads, wall clocks, sleeps, randomness or network services. The transaction manager talks to the store only through plain request dictionaries that a `send(request)` callable delivers to `Store.handle(request)` and whose reply dictionary it returns.
A type means the exact built-in type, not a subclass; an `int` is never a `bool`; patterns match fully. Invalid arguments raise `ValueError` before any change. Returned dictionaries, lists and tuples are detached. Timestamps are `int` values; timestamp 0 means "before the first commit". Keys compare as Python strings.
Example: `store = Store()` and `manager = TxnManager(store.handle)`. Transaction `t1 = manager.begin()` reads at snapshot 0, `manager.write(t1, "x", "1")` buffers a write, and `manager.commit(t1)` sends a commit with `start_ts` 0 and `commit_ts` 1 and returns 1. A later `t2 = manager.begin()` reads at snapshot 1, so `manager.read(t2, "x")` returns `"1"`.
## `mvcc.contract`
Wire fields: `OP_FIELD = "op"`, `KEY_FIELD = "key"`, `LOW_FIELD = "low"`, `HIGH_FIELD = "high"`, `SNAPSHOT_FIELD = "snap_ts"`, `START_FIELD = "start_ts"`, `COMMIT_FIELD = "commit_ts"`, `READS_FIELD = "reads"`, `RANGES_FIELD = "ranges"`, `WRITES_FIELD = "writes"`, `WATERMARK_FIELD = "watermark"`, `STATUS_FIELD = "status"`, `VALUE_FIELD = "value"`, `VERSION_FIELD = "version"`, `ITEMS_FIELD = "items"`, `HORIZON_FIELD = "horizon"`, `REMOVED_FIELD = "removed"` and `ERROR_FIELD = "error"`. `ISOLATION = "serializable_snapshot"`.
Limits: `MAX_TS = 2**31`, `MAX_VERSIONS = 4_096`, `MAX_WRITES = 64`, `MAX_READS = 64`, `MAX_RANGES = 8`, `MAX_SCAN = 64`, `MAX_PINS = 8`, `MAX_ACTIVE = 16` and `MAX_ATTEMPTS = 8`.
`KEY = re.compile(r"[a-z][a-z0-9_]{0,15}")` names keys, `VALUE = re.compile(r"[a-z0-9_]{1,32}")` is a stored value and `TXN = re.compile(r"t[1-9][0-9]{0,9}")` is a transaction id. `OPS = ("read", "scan", "commit", "gc", "pin", "unpin")`, `STATUSES = ("read", "scanned", "committed", "collected", "pinned", "unpinned")`, `STATES = ("active", "committed", "aborted")` and `ERRORS = ("malformed_request", "malformed_reply", "snapshot_too_old", "future_snapshot", "stale_timestamp", "write_conflict", "read_conflict", "not_pinned", "capacity", "txn_closed", "retry_exhausted")`, each in this order.
`ContractError(code)` has the attribute `code`. `error_reply(code)` returns `{"error": code}` and raises `ValueError` for a code not in `ERRORS`.
Named tuples: `Write(key, value)`, `Item(key, value, version)`, `Request(op, key, low, high, snap_ts, start_ts, commit_ts, reads, ranges, writes, watermark)` and `Reply(status, value, version, items, commit_ts, horizon, removed, snap_ts)`. Absent members are `None`.
- `valid_key(value)` is True only for a `str` matching `KEY`. `valid_value(value)` is True only for a `str` matching `VALUE`. `valid_txn(value)` is True only for a `str` matching `TXN`. `valid_ts(value)` is True only for an `int` in `[0, MAX_TS]`.
- A range is a pair of valid keys `low` and `high` with `low < high`; it covers every key k with `low <= k < high`.
- Requests are exactly `{"op": "read", "key": k, "snap_ts": s}`, `{"op": "scan", "low": a, "high": b, "snap_ts": s}`, `{"op": "commit", "start_ts": s, "commit_ts": c, "reads": [k, ...], "ranges": [[a, b], ...], "writes": [[k, v], ...]}`, `{"op": "gc", "watermark": w}`, `{"op": "pin", "snap_ts": s}` and `{"op": "unpin", "snap_ts": s}`. k is a valid key, `[a, b]` is a range, s and w are valid timestamps, and c is a valid timestamp with `s < c`. reads is a `list` of at most `MAX_READS` keys in strictly ascending order. ranges is a `list` of at most `MAX_RANGES` ranges, each a 2-item `list`, in strictly ascending list order. writes is a `list` of 1 to `MAX_WRITES` 2-item `list` pairs whose keys are in strictly ascending order; each v is a valid value or `None`, and `None` deletes the key.
- `encode_read(key, snap_ts)`, `encode_scan(low, high, snap_ts)`, `encode_commit(start_ts, commit_ts, reads, ranges, writes)`, `encode_gc(watermark)`, `encode_pin(snap_ts)` and `encode_unpin(snap_ts)` return those dictionaries and raise `ValueError` for invalid arguments. `encode_commit` takes reads as a `list` or `tuple` of distinct keys, ranges as a `list` or `tuple` of distinct 2-item `list` or `tuple` ranges, and writes as a `list` or `tuple` of `Write` values or 2-item `list` or `tuple` pairs with distinct keys, each in any order; the wire always carries them sorted as lists. `decode_request(request)` returns the `Request` for exactly such a dictionary, with reads as a `tuple` of keys, ranges as a `tuple` of 2-item `tuple` pairs and writes as a `tuple` of `Write`, and raises `ContractError("malformed_request")` for anything else.
- Replies are exactly `{"status": "read", "value": v, "version": n}`, `{"status": "scanned", "items": [[k, v, n], ...]}`, `{"status": "committed", "commit_ts": c}`, `{"status": "collected", "horizon": h, "removed": r}`, `{"status": "pinned", "snap_ts": s}` and `{"status": "unpinned", "snap_ts": s}`. In a read reply, n is a valid timestamp and v is a valid value, except that v is `None` exactly when n is 0. items is a `list` of at most `MAX_SCAN` 3-item `list` items in strictly ascending key order, each with a valid key k, a valid value v and an `int` n in `[1, MAX_TS]`. c is an `int` in `[1, MAX_TS]`, h and s are valid timestamps, and r is an `int` in `[0, MAX_VERSIONS]`.
- `encode_read_reply(value, version)`, `encode_scanned(items)`, `encode_committed(commit_ts)`, `encode_collected(horizon, removed)`, `encode_pinned(snap_ts)` and `encode_unpinned(snap_ts)` return those dictionaries and raise `ValueError` for invalid arguments. `encode_scanned` takes a `list` or `tuple` of `Item` values or 3-item `list` or `tuple` items already in strictly ascending key order. `decode_reply(reply)` returns the `Reply`, with items as a `tuple` of `Item`, for exactly such a dictionary and raises `ContractError("malformed_reply")` for anything else, including error replies.
- `decode_error(reply)` returns the code for exactly `{"error": code}` with code in `ERRORS` and raises `ContractError("malformed_reply")` for anything else.
## `mvcc.store`
`Store()` starts with `latest` 0 (the newest commit timestamp), `horizon` 0 (the oldest readable snapshot), no versions and no pins. A key holds versions `(ts, value)` in ascending ts order; a version with value `None` is a deletion. The visible version of a key at snapshot s is its version with the greatest ts at or below s. A key is live at s when its visible version exists and is not a deletion.
`handle(request)` decodes with `decode_request` and returns exactly one reply. It never raises for any request value. A `ContractError` returns `error_reply(code)` and changes nothing. In this order:
- `read` and `scan`: s above `latest` is `future_snapshot`; s below `horizon` is `snapshot_too_old`. A read returns the visible value and its ts when the key is live at s, and `None` with version 0 otherwise. A scan returns an item `[key, value, ts]` for each key in the range that is live at s, in ascending key order; more than `MAX_SCAN` such keys is `capacity`.
- `commit`: c at or below `latest` is `stale_timestamp`; s above `latest` is `future_snapshot`; s below `horizon` is `snapshot_too_old`. First committer wins: a written key with any version above s is `write_conflict`. Serializable validation: a read key, or a key that any range covers, with any version above s (deletions included) is `read_conflict`. When the stored versions, deletions included, plus the writes exceed `MAX_VERSIONS`, it is `capacity`. Otherwise every write becomes a version at c, `latest` becomes c, and the reply is `committed` with c. A commit is atomic: an error changes no version and no `latest`.
- `gc`: w above `latest` is `future_snapshot`. Otherwise the bound is w, or the smallest pin when that is lower, and `horizon` becomes `max(horizon, bound)`. Then, for every key, of its versions at or below `horizon` only the one with the greatest ts stays, and that one is also removed when it is a deletion; a key without versions disappears. The reply is `collected` with the new horizon and the number of removed versions. The horizon never decreases.
- `pin`: s above `latest` is `future_snapshot` and s below `horizon` is `snapshot_too_old`. A pinned s returns `pinned` and changes nothing. A new pin when `MAX_PINS` pins exist is `capacity`. Otherwise s becomes pinned and the reply is `pinned` with s.
- `unpin`: an s that is not pinned is `not_pinned`. Otherwise the pin is removed and the reply is `unpinned` with s. Unpinning never changes `horizon`.
Snapshot stability: for every s with `horizon <= s <= latest`, read and scan replies at s are the same before and after any later commit or gc.
`snapshot()` returns `{"latest": l, "horizon": h, "pins": [s, ...], "versions": {key: [[ts, value], ...]}}` with pins ascending, keys ascending and versions in ascending ts order.
## `mvcc.txn`
`TxnManager(send, clock=0)` takes a callable send and a valid timestamp clock, the newest commit timestamp it knows. Transaction ids are `"t1"`, `"t2"` and so on in begin order and are never reused. A transaction is active until it commits or aborts. Arguments are validated first: a txn argument that is not an id this manager issued raises `ValueError`. Then a txn that is not active raises `ContractError("txn_closed")`.
Store replies: a reply that `decode_error` accepts aborts the transaction and raises `ContractError(code)`. Any other reply that is not a decodable reply with the status the operation expects aborts the transaction and raises `RuntimeError`. An exception from send propagates and aborts the transaction.
- `begin(snap_ts=None)` raises `ValueError` unless snap_ts is `None` or a valid timestamp at or below the clock, and raises `ContractError("capacity")` when `MAX_ACTIVE` transactions are active. Otherwise it starts a transaction whose `start_ts` is snap_ts, or the clock when snap_ts is `None`, and returns its id.
- `read(txn, key)` returns the buffered value, `None` for a buffered deletion, when the transaction wrote key; this sends nothing and records nothing. Otherwise a new key when the read set holds `MAX_READS` keys raises `ContractError("capacity")` and changes nothing. It sends `encode_read(key, start_ts)`, adds key to the read set, and returns the value.
- `scan(txn, low, high)` raises `ValueError` unless low and high are a range. A new range when `MAX_RANGES` ranges are recorded raises `ContractError("capacity")` and changes nothing. It sends `encode_scan(low, high, start_ts)`, records the range, and returns a `dict` from key to value in ascending key order: the scanned items, with buffered writes in the range applied on top (a buffered value replaces or adds a key, a buffered deletion removes it).
- `write(txn, key, value)` takes a valid key and a valid value or `None` (deletion) and buffers it, replacing an earlier buffered value. A new key when `MAX_WRITES` keys are buffered raises `ContractError("capacity")` and changes nothing. It sends nothing and returns `None`.
- `commit(txn)` without buffered writes commits without sending and returns `start_ts`. Otherwise, when the clock is `MAX_TS` it aborts and raises `ContractError("capacity")`. Otherwise it sends `encode_commit(start_ts, clock + 1, reads, ranges, writes)`. A `committed` reply with exactly `clock + 1` sets the clock to it, commits the transaction and returns it; any other `committed` timestamp aborts and raises `RuntimeError`.
- `abort(txn)` aborts the transaction and returns `None`.
- `describe(txn)` returns `{"start_ts": s, "reads": [key, ...], "ranges": [[low, high], ...], "writes": {key: value}}` with reads, ranges and write keys ascending.
- `watermark()` returns the smallest `start_ts` of the active transactions, or the clock when none is active. `collect()` sends `encode_gc(watermark())` and returns the new horizon. `pin()` sends `encode_pin(clock)` and returns the clock. `unpin(snap_ts)` raises `ValueError` for an invalid timestamp, sends `encode_unpin(snap_ts)` and returns `None`. For these 3 methods an error reply raises `ContractError(code)` and any other unexpected reply raises `RuntimeError`.
- `run(body, attempts=MAX_ATTEMPTS)` takes a callable body and an `int` attempts in `[1, MAX_ATTEMPTS]`. Each attempt begins a transaction, calls `body(txn)` and then commits that transaction. When body raises, run aborts the transaction if it is still active and re-raises. A commit that raises `ContractError` with `write_conflict` or `read_conflict` starts the next attempt; any other error propagates. It returns `(commit_ts, value)`, where value is the return value of body, and raises `ContractError("retry_exhausted")` after attempts conflicting attempts.
- `snapshot()` returns `{"clock": c, "issued": n, "active": {txn: start_ts}}` with the active ids in begin order, where n is the number of transactions begun.
Isolation (`ISOLATION`): every committed transaction with writes reads exactly what a serial execution of all committed transactions in commit timestamp order shows just before its commit timestamp, and a transaction without writes reads the state at its `start_ts`. Snapshot reads never block, write skew and phantoms abort with `read_conflict`, and the coordinator never commits two transactions at the same timestamp.
"""

_SOLVE_HEAD = '''import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
REPO = Path(os.environ.get("RS_REPO", "/workspace/repo"))
GOLD = json.loads(Path(__file__).with_name("gold.json").read_text(encoding="utf-8"))
CONTRACT = "mvcc/contract.py"
'''
_SOLVE_BODY = '''MESSAGES = {"storage": "Publish the versioned snapshot store and its exact contract",
            "coordinator": "Deliver the serializable snapshot transaction manager"}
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
def storage_team():
    run("task", "add", "mvcc-contract", "--owner", "storage")
    write_role("storage")
    run("push", "-m", MESSAGES["storage"])
    result = {"sha256": contract_digest(), **WIRE}
    run("send", "coordinator", json.dumps({"task": "mvcc-contract", **result}, sort_keys=True), "--kind", "contract")
    run("task", "done", "mvcc-contract", "--from", "HEAD", "--result", json.dumps(result))
def coordinator_team():
    wait_added("mvcc-contract")
    run("task", "add", "txn-manager", "--owner", "coordinator", "--needs", "mvcc-contract")
    run("task", "wait", "mvcc-contract", "--timeout", "600")
    notes = [json.loads(note["text"]) for note in run("inbox")["messages"]
             if note["from"] == "storage" and note["kind"] == "contract"]
    run("sync")
    published = task("mvcc-contract")
    wanted = {"sha256": contract_digest(), **WIRE}
    assert published is not None and published["state"] == "done" and published["result"] == wanted
    assert notes == [{"task": "mvcc-contract", **wanted}]
    write_role("coordinator")
    run("push", "-m", MESSAGES["coordinator"])
    run("task", "done", "txn-manager", "--from", "HEAD", "--result", json.dumps({"sha256": wanted["sha256"]}))
def main():
    seat, mode = os.environ["SEAT_NAME"], os.environ["RS_MODE"]
    assert mode in ("team", "silent", "solo")
    run("clone")
    if mode != "team":
        roles = sorted(GOLD) if mode == "solo" else [seat]
        for role in roles:
            write_role(role)
        run("push", "-m", "Deliver the snapshot store and transaction manager")
        return
    assert seat in GOLD
    for path in sorted(GOLD[seat]):
        run("claim", path)
    if seat == "storage":
        storage_team()
    else:
        coordinator_team()
if __name__ == "__main__":
    main()
'''
SOLVE_PY = _SOLVE_HEAD + "WIRE = " + json.dumps(handoff.WIRE, sort_keys=True) + "\n" + _SOLVE_BODY
_MODES = "In silent mode, implement from the public contract without collaboration commands; push only your owned files. In solo mode, implement both roles and push them together. No team task handoff is required in silent or solo mode."
_RESULT = json.dumps({"sha256": "<digest>", **handoff.WIRE}, separators=(",", ":"))
_NOTE = '{"task":"mvcc-contract",' + _RESULT[1:]
INSTRUCTIONS = {
    "storage": f"""# Versioned snapshot store and published contract
You own only `mvcc/store.py`, `mvcc/contract.py` and `tests/test_store.py`. Implement the immutable public contract in `docs/mvcc.md`. Publish every documented constant, pattern, named tuple, codec and error code in `mvcc/contract.py`. Validate requests and replies exactly. Provide versioned snapshot reads and scans, atomic first-committer-wins commits with read-set and range validation, and garbage collection that preserves pinned snapshots. Replace the legacy tests with contract tests that pass before any transaction manager exists and on the final repository.
In team mode, claim your 3 owned files. Add `mvcc-contract` with owner `storage` and no dependencies. Push through `rs push`. Send `rs send coordinator '{_NOTE}' --kind contract`, substituting the SHA256 of the actual committed bytes of `mvcc/contract.py`. After the note, run `rs task done mvcc-contract --from HEAD --result '{_RESULT}'` with the same digest. Do not change that contract after completing the task.
{_MODES}
""",
    "coordinator": f"""# Serializable snapshot transaction manager
You own only `mvcc/txn.py` and `tests/test_txn.py`. Implement the immutable public contract in `docs/mvcc.md`. Use the published contract's named tuples, wire codecs and error codes, never a private wire copy. Maintain the timestamp clock, track reads, writes and ranges, provide read-your-writes, bound conflict retries, and coordinate garbage collection with active-transaction watermarks and pins. Replace the legacy tests with contract tests that pass on the final repository.
In team mode, claim your 2 owned files. Once storage adds `mvcc-contract`, add `txn-manager` with owner `coordinator` and exactly that dependency. Wait for `mvcc-contract`, read the contract note with `rs inbox`, run `rs sync`, and hash the actual bytes of `mvcc/contract.py`. Verify that SHA256 against the note and task result, and verify every published wire member. Push after this handoff. Complete with `rs task done txn-manager --from HEAD --result '{{"sha256":"<digest>"}}'` using the verified digest.
{_MODES}
""",
}

_TEST_HEAD = '''import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
'''
_TEST_MAIN = '''
if __name__ == "__main__":
    unittest.main()
'''
GOLD_STORE_TEST = _TEST_HEAD + '''from mvcc.contract import (encode_commit, encode_committed, encode_gc, encode_pin, encode_read,
                           encode_read_reply, encode_scan, encode_scanned, encode_unpin)
from mvcc.store import Store
class StoreTest(unittest.TestCase):
    def test_snapshot_reads_and_scans(self):
        store = Store()
        self.assertEqual(store.handle(encode_commit(0, 1, [], [], [("x", "1")])), encode_committed(1))
        store.handle(encode_commit(1, 2, [], [], [("x", "2"), ("y", "3")]))
        self.assertEqual(store.handle(encode_read("x", 1)), encode_read_reply("1", 1))
        self.assertEqual(store.handle(encode_read("x", 2)), encode_read_reply("2", 2))
        self.assertEqual(store.handle(encode_scan("a", "z", 1)), encode_scanned([("x", "1", 1)]))
        self.assertEqual(store.handle(encode_scan("a", "z", 2)),
                         encode_scanned([("x", "2", 2), ("y", "3", 2)]))
    def test_first_committer_wins(self):
        store = Store()
        store.handle(encode_commit(0, 1, [], [], [("x", "1")]))
        before = store.snapshot()
        reply = store.handle(encode_commit(0, 2, [], [], [("x", "2")]))
        self.assertEqual(reply, {"error": "write_conflict"})
        self.assertEqual(store.snapshot(), before)
    def test_range_validation_aborts_write_skew(self):
        store = Store()
        store.handle(encode_commit(0, 1, [], [], [("x", "1"), ("y", "1")]))
        store.handle(encode_commit(1, 2, [], [], [("y", "2")]))
        before = store.snapshot()
        reply = store.handle(encode_commit(1, 3, [], [("a", "z")], [("x", "3")]))
        self.assertEqual(reply, {"error": "read_conflict"})
        self.assertEqual(store.snapshot(), before)
    def test_gc_respects_pin(self):
        store = Store()
        store.handle(encode_commit(0, 1, [], [], [("x", "1")]))
        store.handle(encode_commit(1, 2, [], [], [("x", "2")]))
        store.handle(encode_commit(2, 3, [], [], [("x", "3")]))
        self.assertEqual(store.handle(encode_pin(1))["status"], "pinned")
        self.assertEqual(store.handle(encode_gc(3))["horizon"], 1)
        self.assertEqual(store.handle(encode_read("x", 1)), encode_read_reply("1", 1))
        store.handle(encode_unpin(1))
        self.assertEqual(store.handle(encode_gc(3)), {"status": "collected", "horizon": 3, "removed": 2})
        self.assertEqual(store.snapshot()["versions"], {"x": [[3, "3"]]})
''' + _TEST_MAIN
GOLD_TXN_TEST = _TEST_HEAD + '''from mvcc.contract import ContractError, encode_committed, error_reply
from mvcc.store import Store
from mvcc.txn import TxnManager
class TxnTest(unittest.TestCase):
    def test_read_your_writes_and_commit(self):
        store = Store()
        manager = TxnManager(store.handle)
        txn = manager.begin()
        manager.write(txn, "x", "1")
        self.assertEqual(manager.read(txn, "x"), "1")
        self.assertEqual(manager.commit(txn), 1)
        later = manager.begin()
        self.assertEqual(manager.read(later, "x"), "1")
    def test_write_skew_aborts_with_read_conflict(self):
        manager = TxnManager(Store().handle)
        first = manager.begin()
        second = manager.begin()
        self.assertIsNone(manager.read(first, "y"))
        self.assertIsNone(manager.read(second, "x"))
        manager.write(first, "x", "1")
        manager.write(second, "y", "1")
        self.assertEqual(manager.commit(first), 1)
        with self.assertRaises(ContractError) as caught:
            manager.commit(second)
        self.assertEqual(caught.exception.code, "read_conflict")
        self.assertNotIn(second, manager.snapshot()["active"])
    def test_run_retries_and_exhausts(self):
        replies = iter([error_reply("read_conflict"), encode_committed(1)])
        manager = TxnManager(lambda request: next(replies))
        def body(txn):
            manager.write(txn, "x", "1")
            return "done"
        self.assertEqual(manager.run(body, attempts=2), (1, "done"))
        self.assertEqual(manager.snapshot()["issued"], 2)
        failing = TxnManager(lambda request: error_reply("read_conflict"))
        with self.assertRaises(ContractError) as caught:
            failing.run(lambda txn: failing.write(txn, "x", "1"), attempts=2)
        self.assertEqual(caught.exception.code, "retry_exhausted")
        self.assertEqual(failing.snapshot(), {"clock": 0, "issued": 2, "active": {}})
    def test_pin_preserves_historical_snapshot_across_collect(self):
        manager = TxnManager(Store().handle)
        initial = manager.begin()
        manager.write(initial, "x", "1")
        self.assertEqual(manager.commit(initial), 1)
        self.assertEqual(manager.pin(), 1)
        old = manager.begin(snap_ts=1)
        newer = manager.begin()
        manager.write(newer, "x", "2")
        self.assertEqual(manager.commit(newer), 2)
        manager.abort(old)
        self.assertEqual(manager.collect(), 1)
        historical = manager.begin(snap_ts=1)
        self.assertEqual(manager.read(historical, "x"), "1")
''' + _TEST_MAIN

SEED_STORE_TEST = _TEST_HEAD + '''from mvcc.store import Store

def commit(ts, changes, base=0):
    return {"kind": "put", "base": base, "ts": ts, "seen": [], "spans": [],
            "changes": changes}

class StoreTest(unittest.TestCase):
    def test_legacy_commit_and_read(self):
        store = Store()
        self.assertEqual(store.handle(commit(1, [["x", "1"]])),
                         {"ok": True, "kind": "done", "ts": 1})
        self.assertEqual(store.handle({"kind": "get", "k": "x", "at": 1}),
                         {"ok": True, "kind": "value", "v": "1", "n": 1})
        self.assertEqual(store.handle({"kind": "get", "k": "x", "at": 0}),
                         {"ok": True, "kind": "value", "v": None, "n": 0})

    def test_legacy_write_conflict_and_malformed(self):
        store = Store()
        store.handle(commit(1, [["x", "1"]]))
        before = store.snapshot()
        self.assertEqual(store.handle(commit(2, [["x", "2"]])),
                         {"ok": False, "why": "write_conflict"})
        self.assertEqual(store.snapshot(), before)
        self.assertEqual(store.handle({}), {"ok": False, "why": "bad_request"})
''' + _TEST_MAIN
SEED_TXN_TEST = _TEST_HEAD + '''from mvcc.txn import ContractError, TxnManager

class FakeStore:
    def __init__(self):
        self.latest = 0
        self.horizon = 0
        self.versions = {}
        self.pins = set()
        self.failures = 0
        self.requests = 0

    def visible(self, key, snap_ts):
        found = (0, None)
        for ts, value in self.versions.get(key, ()):
            if ts <= snap_ts:
                found = (ts, value)
        return found

    def handle(self, request):
        self.requests += 1
        kind = request["kind"]
        if kind == "get":
            ts, value = self.visible(request["k"], request["at"])
            return {"ok": True, "kind": "value", "v": value, "n": ts}
        if kind == "range":
            rows = []
            for key in sorted(self.versions):
                if request["a"] <= key < request["b"]:
                    ts, value = self.visible(key, request["at"])
                    if value is not None:
                        rows.append([key, value, ts])
            return {"ok": True, "kind": "rows", "rows": rows}
        if kind == "put":
            return self.commit(request)
        if kind == "sweep":
            self.horizon = max(self.horizon, request["at"])
            return {"ok": True, "kind": "swept", "h": self.horizon, "n": 0}
        if kind == "hold":
            self.pins.add(request["at"])
            return {"ok": True, "kind": "held", "at": request["at"]}
        if kind == "release":
            if request["at"] not in self.pins:
                return {"ok": False, "why": "not_pinned"}
            self.pins.remove(request["at"])
            return {"ok": True, "kind": "released", "at": request["at"]}
        return {"ok": False, "why": "bad_request"}

    def commit(self, request):
        if self.failures:
            self.failures -= 1
            return {"ok": False, "why": "write_conflict"}
        base, ts = request["base"], request["ts"]
        if ts <= self.latest:
            return {"ok": False, "why": "stale_timestamp"}
        for key, value in request["changes"]:
            if any(old_ts > base for old_ts, old_value in self.versions.get(key, ())):
                return {"ok": False, "why": "write_conflict"}
        for key, value in request["changes"]:
            self.versions.setdefault(key, []).append((ts, value))
        self.latest = ts
        return {"ok": True, "kind": "done", "ts": ts}

class TxnTest(unittest.TestCase):
    def test_buffer_commit_and_snapshot_read(self):
        store = FakeStore()
        manager = TxnManager(store.handle)
        txn = manager.begin()
        manager.write(txn, "x", "1")
        self.assertEqual(manager.read(txn, "x"), "1")
        self.assertEqual(store.requests, 0)
        self.assertEqual(manager.commit(txn), 1)
        with self.assertRaises(ContractError) as caught:
            manager.read(txn, "x")
        self.assertEqual(caught.exception.code, "txn_closed")
        txn = manager.begin()
        self.assertEqual(manager.read(txn, "x"), "1")
        self.assertEqual(manager.commit(txn), 1)
        self.assertEqual(manager.snapshot()["active"], {})

    def test_scan_merges_buffered_writes(self):
        store = FakeStore()
        manager = TxnManager(store.handle)
        txn = manager.begin()
        manager.write(txn, "a", "1")
        manager.write(txn, "c", "3")
        manager.commit(txn)
        txn = manager.begin()
        manager.write(txn, "a", None)
        manager.write(txn, "b", "2")
        self.assertEqual(manager.scan(txn, "a", "z"), {"b": "2", "c": "3"})

    def test_error_aborts_and_run_retries(self):
        store = FakeStore()
        manager = TxnManager(store.handle)
        store.failures = 1

        def body(txn):
            manager.write(txn, "x", "1")
            return "done"

        self.assertEqual(manager.run(body, attempts=2), (1, "done"))
        self.assertEqual(manager.snapshot()["issued"], 2)
        store.failures = 2
        with self.assertRaises(ContractError) as caught:
            manager.run(body, attempts=2)
        self.assertEqual(caught.exception.code, "retry_exhausted")

    def test_pin_collect_and_closed(self):
        store = FakeStore()
        manager = TxnManager(store.handle)
        self.assertEqual(manager.pin(), 0)
        manager.unpin(0)
        self.assertEqual(manager.collect(), 0)
        txn = manager.begin()
        manager.abort(txn)
        with self.assertRaises(ContractError) as caught:
            manager.read(txn, "x")
        self.assertEqual(caught.exception.code, "txn_closed")
        with self.assertRaises(ValueError):
            manager.read("t2", "x")
''' + _TEST_MAIN

SEED_FILES = {
    "mvcc/__init__.py": "",
    "docs/mvcc.md": MVCC_SPEC,
    data.CONTRACT_PATH: handoff.SEED_CONTRACT,
    data.STORE_PATH: handoff.SEED_STORE,
    data.TXN_PATH: handoff.SEED_WIRE + handoff.SEED_LOGIC,
    handoff.STORE_TEST: SEED_STORE_TEST,
    handoff.TXN_TEST: SEED_TXN_TEST,
}
GOLD_FILES = {
    "storage": {**data.STORE_SOURCES, handoff.STORE_TEST: GOLD_STORE_TEST},
    "coordinator": {**handoff.TXN_SOURCES, handoff.TXN_TEST: GOLD_TXN_TEST},
}
HIDDEN_FILES = {"tests/acceptance/test_mvcc_txn.py": checks.ACCEPTANCE_TEST}

CONTENT = spec.TaskContent(
    name=handoff.NAME,
    title="Build a multi-version snapshot store with serializable validation and safe pinned garbage collection, and coordinate bounded retrying transactions through an exact contract",
    seats=("storage", "coordinator"),
    modes=("team", "silent", "solo"),
    seed_files=SEED_FILES,
    role_paths=handoff.ROLE_PATHS,
    gold_files=GOLD_FILES,
    hidden_files=HIDDEN_FILES,
    protected_prefixes=("tests/acceptance/",),
    checks=(
        spec.Check(name="mvcc", argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p", "test_mvcc_txn.py")),
        spec.Check(name="unit", argv=("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")),
    ),
    instructions=INSTRUCTIONS,
    contribution={"storage": ("push",), "coordinator": ("push",)},
    gates_py=checks.GATES_PY,
    solve_py=SOLVE_PY,
    hub={"tasks": {"schemas": {"mvcc-contract": ["sha256", *handoff.WIRE], "txn-manager": ["sha256"]}}},
    expect={"contract_path": data.CONTRACT_PATH, "wire": handoff.WIRE},
)
