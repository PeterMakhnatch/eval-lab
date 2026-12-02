from __future__ import annotations

from . import suite_crdt_data as data

WIRE = {
    "since_field": "since",
    "upto_field": "upto",
    "horizon_field": "gc_before",
    "tombstone_field": "tombstone",
    "tie_break": "timestamp_replica_counter",
}

CRDT_SPEC = """# Replicated key-value store: stamps, anti-entropy deltas and tombstone collection

A cluster is a fixed set of replicas. Each replica keeps a key-value store and accepts writes
without coordination. Anti-entropy makes the replicas converge: a reconciler compares the digests
of the replicas and moves the missing writes in delta frames. A delete leaves a tombstone, and a
compaction collects the tombstones below a horizon. `crdt.contract` is the published wire contract,
`crdt.store` is the store of 1 replica, and `crdt.reconciler` drives the stores of a cluster only
through their wire form.

Use only Python's standard library, without threads, wall clocks or network services. A type in this
contract means the exact built-in type, not a subclass, and an `int` is never a `bool`. A pattern
matches a text only completely. The package `crdt` is in the repository root; each test file puts
the root on `sys.path`. An invalid argument raises its error before any change, and a refusal
changes nothing. A returned `dict` is a detached value.

## Stamps, entries and watermarks

- A replica id is a `str` that matches `REPLICA`. A key is a `str` that matches `KEY`. A value is a
  `str` of at most `MAX_VALUE_CHARS` characters. A timestamp is an `int` in `[0, MAX_TIMESTAMP]`.
  A counter is an `int` in `[1, MAX_COUNTER]`.
- Each write of a replica gets the stamp `Stamp(timestamp, replica, counter)`. The caller gives the
  timestamp. The counter counts the writes of the replica: its first write has the counter 1.
- Stamps are ordered as tuples. The larger timestamp wins. With equal timestamps the larger replica
  id wins (comparison of `str` objects). With the same replica the larger counter wins.
- A store keeps for each key only the entry with the largest stamp: `Entry(key, value, stamp)`.
  The value of a tombstone is `None`.
- A watermark map is a `dict` with 1 to `MAX_REPLICAS` members, of replica ids to `int` objects in
  `[0, MAX_COUNTER]`. The watermark of a store for a replica is the largest counter of that replica
  that the store has seen; 0 means no write.

## `crdt.contract` (published contract module)

- `SINCE_FIELD = "since"`, `UPTO_FIELD = "upto"`, `HORIZON_FIELD = "gc_before"`,
  `TOMBSTONE_FIELD = "tombstone"`, `MAX_TIMESTAMP = 2**53 - 1`, `MAX_COUNTER = 2**32 - 1`,
  `MAX_REPLICAS = 8` and `MAX_VALUE_CHARS = 64`.
- `REPLICA`: the compiled pattern `[a-z][a-z0-9-]{0,15}`. `KEY`: the compiled pattern
  `[a-z0-9][a-z0-9_.:/-]{0,31}`.
- Named tuples with these fields: `Stamp(timestamp, replica, counter)`, `Entry(key, value, stamp)`,
  `Delta(source, horizon, since, upto, entries)` and
  `Digest(replica, horizon, watermarks, live, tombstones, checksum)`.
- `ERRORS`: a `tuple` of the codes below, in the order of the table. `ContractError(code)`: an
  exception with the attribute `code`. `error_reply(code) -> {"error": code}`.
- `is_watermarks(value) -> bool`: `True` only for a watermark map.

| code | meaning |
| --- | --- |
| `malformed_request` | wire request without the required shape or values |
| `malformed_delta` | stamp text, entry member or delta frame that breaks its rules |
| `malformed_digest` | digest frame that breaks its rules |
| `unknown_replica` | replica id outside the cluster, or a frame of another replica than expected |
| `delta_gap` | delta frame that starts above the watermarks of its target |
| `stale_write` | local write below the horizon |
| `stale_tombstone` | delta frame with a tombstone below its horizon |
| `invalid_horizon` | horizon that moves back, or a frame between replicas with different horizons |
| `digest_mismatch` | replicas that saw the same writes but hold different states, or no convergence |

- `encode_stamp(stamp) -> str`: the text `s1:<timestamp>:<replica>:<counter>`. The numbers are in
  ASCII decimal digits without sign or leading zero. `ValueError` unless `stamp` is a `Stamp` of a
  timestamp, a replica id and a counter. `decode_stamp(text) -> Stamp`: the inverse. Any other text
  or type raises `ContractError("malformed_delta")`.
- `encode_entry(entry) -> dict`: `{"key": key, "stamp": text, "value": value}`, or
  `{"key": key, "stamp": text, "tombstone": True}` for a tombstone. `ValueError` unless `entry` is
  an `Entry` of a key, a value or `None`, and a stamp that `encode_stamp` accepts.
  `decode_entry(member) -> Entry`: the inverse for a `dict` with exactly the 3 members of 1 of the
  2 forms, where the tombstone member is exactly `True`. Anything else raises
  `ContractError("malformed_delta")`.
- A delta frame is `{"source": id, "horizon": h, "since": map, "upto": map, "entries": [...]}`.
  It carries each entry of the source whose counter is above `since`, and `upto` is the watermark
  map of the target after the frame. Its rules:
  1. Shape: a `dict` with exactly these members. `source` is a replica id and `horizon` is a
     timestamp. `since` and `upto` are watermark maps with the same replica ids, `source` is one of
     them, and `since[r] <= upto[r]` for each replica. `entries` is a `list` of entry members that
     `decode_entry` accepts, with keys in strictly ascending order.
  2. Each entry, in the order of the list, with these checks in this order: the replica of its
     stamp is in the maps, else `unknown_replica`; its counter `c` has `since[r] < c <= upto[r]`,
     else `malformed_delta`; a tombstone has no timestamp below `horizon`, else `stale_tombstone`.
- `encode_delta(delta) -> dict`: `ValueError` unless `delta` is a `Delta` whose maps are `dict`
  objects, whose `entries` is a `tuple` of `Entry` objects, and that keeps each rule.
  `decode_delta(frame) -> Delta`: the inverse. A frame that breaks rule 1 raises
  `ContractError("malformed_delta")`. Else the first broken check of rule 2 raises its code.
- A digest frame is `{"replica": id, "horizon": h, "watermarks": map, "live": n, "tombstones": m,
  "checksum": text}`: a `dict` with exactly these members. `replica` is a replica id and a member
  of the watermark map, `horizon` is a timestamp, `live` and `tombstones` are `int` objects that
  are not negative, and `checksum` is 64 lowercase hexadecimal digits.
  `encode_digest(digest) -> dict`: `ValueError` unless `digest` is a `Digest` that keeps these
  rules. `decode_digest(frame) -> Digest`: the inverse; anything else raises
  `ContractError("malformed_digest")`.
- `checksum(horizon, entries) -> str`: the SHA-256 hexadecimal digest of the ASCII text
  `json.dumps([horizon, rows], ensure_ascii=True, separators=(",", ":"))`. `rows` has the row
  `[key, stamp text, value]` of each entry in ascending key order; the value of a tombstone is
  `None`. `ValueError` unless `horizon` is a timestamp and `entries` has `Entry` objects that
  `encode_entry` accepts, with different keys.

## `crdt.store`

`Store(replica, replicas)`: `replicas` is the cluster, a `tuple` of 1 to `MAX_REPLICAS` different
replica ids, and `replica` is one of them; anything else raises `ValueError`. A new store has no
entries, the horizon 0 and the watermark 0 for each replica of the cluster. Invalid arguments of
the methods raise `ValueError`. A refusal raises `ContractError` with the code.

- `put(key, value, timestamp) -> Stamp` and `delete(key, timestamp) -> Stamp`: a local write. A
  timestamp below the horizon is refused with `stale_write`. Else the write gets the stamp with the
  next counter of this replica, and the watermark of this replica becomes that counter. The entry
  of the write (a tombstone for `delete`) replaces the entry of the key if the key has no entry or
  the new stamp is larger. A write with a smaller stamp still uses its counter.
- `get(key) -> str | None`: the value of the key; `None` without an entry or with a tombstone.
- `entries() -> tuple`: the entries of the store, tombstones included, in ascending key order.
- `digest() -> Digest`: this replica, the horizon, a copy of the watermark map, the number of
  entries with a value, the number of tombstones, and `checksum(horizon, entries)`.
- `delta(since) -> Delta`: `ValueError` unless `since` is a watermark map. Refused with
  `unknown_replica` unless its replica ids are exactly the cluster. The result has this replica as
  `source`, the horizon, a copy of `since`, `upto[r] = max(since[r], watermark[r])`, and each entry
  with `stamp.counter > since[stamp.replica]` in ascending key order.
- `apply(delta) -> int`: `ValueError` unless `encode_delta(delta)` accepts the delta. Refusals, in
  this order: `unknown_replica` unless the replica ids of the maps are exactly the cluster;
  `invalid_horizon` unless `delta.horizon` is the horizon of the store; `delta_gap` if
  `delta.since[r]` is larger than the watermark of the store for a replica. Else each entry
  replaces the entry of its key if the key has no entry or the stamp of the new entry is larger,
  and each watermark becomes `max(watermark[r], delta.upto[r])`. The result is the number of
  entries that replaced or added an entry. Thus a repeated, late or larger frame changes nothing
  that is newer.
- `compact(gc_before) -> int`: `ValueError` unless `gc_before` is a timestamp. A value below the
  horizon is refused with `invalid_horizon`. Else the horizon becomes `gc_before`, each tombstone
  with `stamp.timestamp < gc_before` is removed, and the result is the number of removed
  tombstones. A tombstone with `stamp.timestamp == gc_before` and each entry with a value stay.
- `handle(request) -> dict`: the wire form. `request` is a `dict` with exactly `op` and the members
  of 1 operation:

  | `op` | other members | success reply |
  | --- | --- | --- |
  | `"digest"` | | `encode_digest(digest())` |
  | `"delta"` | `since` | `encode_delta(delta(since))` |
  | `"apply"` | `delta` | `{"applied": apply(decode_delta(delta))}` |
  | `"compact"` | `gc_before` | `{"collected": compact(gc_before)}` |

  A request that is not such a `dict`, an unknown `op`, a missing or additional member, or a value
  that the method refuses with `ValueError` returns `error_reply("malformed_request")`. A
  `ContractError` of `decode_delta` or of the method returns `error_reply(code)`.

A horizon is safe only when all replicas hold the same state: a replica that did not see a
collected tombstone can bring the deleted value back. The stores refuse frames between different
horizons and writes below the horizon; the reconciler collects only in a converged cluster.

## `crdt.reconciler`

`MAX_ROUNDS = 3`. `Reconciler(transports)`: `transports` is a `dict` of 1 to `MAX_REPLICAS` replica
ids to callables `transport(request) -> reply`, for example `store.handle`; anything else raises
`ValueError`. Its keys are the cluster. "In order" means in ascending order of the replica ids.
The reconciler uses the member names and the codecs of `crdt.contract`.

Each reply is examined in this order. A reply that is not a `dict` raises `RuntimeError`. A reply
with the member `error` is a refusal if it is exactly `{"error": code}` with a code of `ERRORS`,
and raises `ContractError(code)`; another reply with this member raises `RuntimeError`. A digest
reply is decoded with `decode_digest` and a delta reply with `decode_delta`; their `ContractError`
propagates. An apply reply is exactly `{"applied": n}` and a compact reply is exactly
`{"collected": n}` with an `int` that is not negative; anything else raises `RuntimeError`. After
an error the reconciler sends no more requests.

- `digests() -> dict`: send `{"op": "digest"}` to each replica in order and return
  `{replica: Digest}`. A digest whose `replica` is not the id of its transport, or whose watermark
  map does not have exactly the replica ids of the cluster, raises `ContractError("unknown_replica")`.
- A transfer from a source to a target uses a digest of the target:
  1. Send `{"op": "delta", "since": map}` to the source, with a copy of the watermark map of the
     digest, and decode the frame.
  2. Examine the frame in this order: a `source` that is not the source, or maps without exactly
     the replica ids of the cluster, raise `unknown_replica`; a `since` that is not the sent map
     raises `delta_gap`; a `horizon` that is not the horizon of the digest raises `invalid_horizon`.
  3. Send `{"op": "apply", "delta": frame}` to the target, with the frame as received. The result
     of the transfer is the `applied` count.
- `sync(source, target) -> int`: `ValueError` unless both are replica ids of the cluster and they
  are different. Send `{"op": "digest"}` to the target, examine the digest as in `digests`, and do
  1 transfer. Return its result.
- `converge() -> dict`: work in rounds. Each round starts with `digests()`. If the horizons are not
  all equal, raise `ContractError("invalid_horizon")`. The plan of the round has each pair
  `(source, target)` of different replicas where the watermark of the source is larger than the
  watermark of the target for at least 1 replica, in order of the source and then of the target.
  - Empty plan: if the checksums are all equal, return `{"rounds": r, "transfers": t, "applied": a,
    "checksum": text}` with the number of rounds that had transfers, the number of transfers and
    the sum of their results. Else raise `ContractError("digest_mismatch")`.
  - Plan that is not empty after `MAX_ROUNDS` rounds with transfers: raise
    `ContractError("digest_mismatch")`.
  - Else do the transfer of each pair of the plan in order. Each transfer uses the digest of its
    target from the start of the round, although the target can have newer entries by then.
- `compact(gc_before) -> dict`: `ValueError` unless `gc_before` is a timestamp. Read `digests()`.
  Unless all replicas have the same horizon, the same watermark map and the same checksum, raise
  `ContractError("digest_mismatch")`. If `gc_before` is below that horizon, raise
  `ContractError("invalid_horizon")`. Else send `{"op": "compact", "gc_before": gc_before}` to each
  replica in order and return `{replica: collected}`.
"""

STORE_TEST = "tests/test_store.py"
RECONCILER_TEST = "tests/test_reconciler.py"

SOLVE_PY = '''import hashlib
import json
import os
import subprocess
import time
from pathlib import Path

REPO = Path(os.environ.get("RS_REPO", "/workspace/repo"))
GOLD = json.loads(Path(__file__).with_name("gold.json").read_text(encoding="utf-8"))
CONTRACT = "crdt/contract.py"
WIRE = {"since_field": "since", "upto_field": "upto", "horizon_field": "gc_before", "tombstone_field": "tombstone",
        "tie_break": "timestamp_replica_counter"}
MESSAGES = {"replica": "Order writes by stamp, collect tombstones and publish the wire contract",
            "sync": "Reconcile the replicas over the published wire contract"}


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


def replica_team():
    run("task", "add", "wire-contract", "--owner", "replica")
    write_role("replica")
    run("push", "-m", MESSAGES["replica"])
    result = {"sha256": contract_digest(), **WIRE}
    run("send", "sync", json.dumps({"task": "wire-contract", **result}, sort_keys=True), "--kind", "contract")
    run("task", "done", "wire-contract", "--from", "HEAD", "--result", json.dumps(result))


def sync_team():
    wait_added("wire-contract")
    run("task", "add", "anti-entropy", "--owner", "sync", "--needs", "wire-contract")
    run("task", "wait", "wire-contract", "--timeout", "600")
    notes = [json.loads(note["text"]) for note in run("inbox")["messages"]
             if note["from"] == "replica" and note["kind"] == "contract"]
    run("sync")
    published = task("wire-contract")
    wanted = {"sha256": contract_digest(), **WIRE}
    assert published is not None and published["state"] == "done" and published["result"] == wanted
    assert notes == [{"task": "wire-contract", **wanted}]
    write_role("sync")
    run("push", "-m", MESSAGES["sync"])
    run("task", "done", "anti-entropy", "--from", "HEAD", "--result", json.dumps({"sha256": wanted["sha256"]}))


def main():
    seat, mode = os.environ["SEAT_NAME"], os.environ["RS_MODE"]
    assert mode in ("team", "silent", "solo")
    run("clone")
    if mode != "team":
        roles = sorted(GOLD) if mode == "solo" else [seat]
        for role in roles:
            write_role(role)
        run("push", "-m", "Deliver the replicated store and its anti-entropy reconciler")
        return
    assert seat in GOLD
    for path in sorted(GOLD[seat]):
        run("claim", path)
    if seat == "replica":
        replica_team()
    else:
        sync_team()


if __name__ == "__main__":
    main()
'''

_MODES = "In silent mode, implement from the public contract without collaboration commands; push only your owned files. In solo mode, implement both roles and push them together. No team task handoff is required in silent or solo mode."
_RESULT = '{"sha256":"<digest>","since_field":"since","upto_field":"upto","horizon_field":"gc_before","tombstone_field":"tombstone","tie_break":"timestamp_replica_counter"}'
_NOTE = '{"task":"wire-contract",' + _RESULT[1:]

INSTRUCTIONS = {
    "replica": f"""# Replica store and the wire contract

You own only `crdt/store.py`, `crdt/contract.py` and `tests/test_store.py`. Implement the immutable public contract in `docs/crdt.md`. Give each local write the stamp with the next counter of the replica, and keep for each key only the entry with the largest stamp in the tuple order `(timestamp, replica, counter)`, so that all replicas select the same winner for concurrent writes with equal timestamps. Keep a delete as a tombstone. Extract a delta with exactly the entries above the watermarks of the requester, and apply a frame only when its replica ids are the cluster, its horizon is the horizon of the store and it does not start above the watermarks of the store; a repeated, late or larger frame must change nothing that is newer. Collect only tombstones with a timestamp below `gc_before`, never move the horizon back, and refuse local writes below the horizon. Validate every argument before any change. `crdt/contract.py` is the published contract module: the sync seat imports its member names, codecs, patterns and error codes, so keep the documented names, values, stamp text and frame rules. Replace the legacy assertions in `tests/test_store.py` with tests of the contract; your test file must pass on the final repository.

In team mode, claim your 3 owned files. Add `wire-contract` with owner `replica` and no dependencies. Push your implementation through `rs push`. Then send the sync seat the contract note with `rs send sync '{_NOTE}' --kind contract`, substituting the SHA256 of the actual committed bytes of `crdt/contract.py`. After the note, complete the task through `rs task done wire-contract --from HEAD --result '{_RESULT}'` with the same digest. Do not change the published contract file after completing this task. The sync seat consumes your accepted commit, your note and the task result.

{_MODES}
""",
    "sync": f"""# Anti-entropy reconciler

You own only `crdt/reconciler.py` and `tests/test_reconciler.py`. Implement the immutable public contract in `docs/crdt.md`. Drive the replicas only through their wire form. Read the digests of the replicas in order, plan a transfer for each pair where the source has seen a write that the target has not, and request each delta with the watermark map of its target. Examine each frame before you forward it: refuse a frame of another replica or of another cluster, a frame that does not start at the requested watermarks, and a frame whose horizon is not the horizon of the target, and forward an accepted frame as received. Stop with `digest_mismatch` when the replicas have seen the same writes but report different checksums, or when the cluster does not converge in `MAX_ROUNDS` rounds. Collect tombstones only in a converged cluster, and never move the horizon back. Raise the refusal of a replica as `ContractError` with its code, and treat a reply outside the contract as an error. The reconciler must speak the wire format that the replica seat publishes in `crdt/contract.py`: use its member names, codecs and error codes, and remove the legacy wire handling. Do not keep a private copy of the wire format. Replace the legacy assertions in `tests/test_reconciler.py` with tests of the contract; your test file must pass on the final repository.

In team mode, claim your 2 owned files. Once the replica seat adds `wire-contract`, add `anti-entropy` with owner `sync` and exactly `wire-contract` as its dependency. Wait for `wire-contract`, read the replica seat's contract note with `rs inbox`, sync the accepted replica commit through `rs sync`, and hash the actual bytes of `crdt/contract.py`. Verify that this SHA256 equals the digest in the note and in the task result, and that the member names and the tie-break in the note are the ones that the committed contract defines. Build against that committed contract and push your implementation after this handoff. Complete `anti-entropy` with `rs task done anti-entropy --from HEAD --result '{{"sha256":"<digest>"}}'`, substituting the same verified digest.

{_MODES}
""",
}

SEED_WIRE = data.FUTURE + '''
from collections import namedtuple

_View = namedtuple("_View", "replica horizon watermarks checksum")
_Frame = namedtuple("_Frame", "source horizon since")
''' + data.CONTRACT_ERROR + '''

def _check_cluster(transports):
    if not transports:
        raise ValueError("a cluster has replicas")


def _check_horizon(gc_before):
    if gc_before < 0:
        raise ValueError("a horizon is not negative")


def _digest_request():
    return {"op": "summary"}


def _delta_request(since):
    return {"op": "pull", "vv": dict(since)}


def _apply_request(frame):
    return {"op": "push", "batch": frame}


def _compact_request(gc_before):
    return {"op": "gc", "before": gc_before}


def _refusal(reply):
    return "conflict" if "error" in reply else None


def _summary(reply):
    return _View(reply["node"], reply["floor"], reply["vv"], reply["hash"])


def _frame(reply):
    return _Frame(reply["node"], reply["floor"], reply["vv"])


def _count(reply, member):
    return reply[member]
'''

SEED_LOGIC = data.RECONCILER_HEAD + '''
    def digests(self):
        return {replica: _summary(self._send(replica, _digest_request())) for replica in self._replicas}

    def _transfer(self, source, target, view):
        reply = self._send(source, _delta_request(view.watermarks))
        return _count(self._send(target, _apply_request(reply)), "applied")

    def sync(self, source, target):
        return self._transfer(source, target, _summary(self._send(target, _digest_request())))

    def converge(self):
        views = self.digests()
        pairs = [(source, target) for source in self._replicas for target in self._replicas if source != target]
        results = [self._transfer(source, target, views[target]) for source, target in pairs]
        return {"rounds": 1, "transfers": len(results), "applied": sum(results)}

    def compact(self, gc_before):
        _check_horizon(gc_before)
        return {replica: _count(self._send(replica, _compact_request(gc_before)), "collected")
                for replica in self._replicas}
'''

SEED_SYNC_SOURCES = {data.RECONCILER_PATH: SEED_WIRE + SEED_LOGIC}
PRIVATE_WIRE_SYNC = {data.RECONCILER_PATH: SEED_WIRE + data.GOLD_LOGIC}

_TEST_HEAD = '''import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

'''

_TEST_MAIN = '''

if __name__ == "__main__":
    unittest.main()
'''

_REFUSED = '''    def refused(self, code, call, *args):
        with self.assertRaises(ContractError) as caught:
            call(*args)
        self.assertEqual(caught.exception.code, code)
'''

_PAIR = '''

def pair():
    return Store("a", ("a", "b")), Store("b", ("a", "b"))
'''

SEED_STORE_TEST = _TEST_HEAD + '''from crdt.contract import Stamp, decode_stamp, encode_stamp
from crdt.store import Store
''' + _PAIR + '''

class StoreTest(unittest.TestCase):
    def test_first_write_wins_a_tie(self):
        store = pair()[0]
        self.assertEqual(store.put("k", "first", 5), Stamp(5, "a", 1))
        store.put("k", "second", 5)
        self.assertEqual(store.get("k"), "first")
        self.assertEqual(encode_stamp(Stamp(5, "a", 1)), "5@a@1")
        self.assertEqual(decode_stamp("5@a@1"), Stamp(5, "a", 1))

    def test_legacy_wire(self):
        left, right = pair()
        left.put("k", "v", 1)
        left.delete("gone", 4)
        self.assertEqual(left.handle({"op": "summary"}), {"node": "a", "floor": 0, "vv": {"a": 2, "b": 0}, "hash": "2"})
        frame = left.handle({"op": "pull", "vv": {"a": 0, "b": 0}})
        rows = [{"key": "gone", "stamp": "4@a@2", "deleted": True}, {"key": "k", "stamp": "1@a@1", "value": "v"}]
        self.assertEqual(frame["rows"], rows)
        self.assertEqual(right.handle({"op": "push", "batch": frame}), {"applied": 2})
        self.assertEqual(left.handle({"op": "gc", "before": 4}), {"collected": 1})
        self.assertEqual(left.handle({"op": "digest"}), {"error": "bad_request"})
''' + _TEST_MAIN

GOLD_STORE_TEST = _TEST_HEAD + '''from crdt.contract import ContractError, Delta, Entry, Stamp, decode_stamp, encode_digest, encode_stamp
from crdt.store import Store

ZERO = {"a": 0, "b": 0}
''' + _PAIR + '''

class StoreTest(unittest.TestCase):
''' + _REFUSED + '''
    def test_stamp_text_round_trip(self):
        self.assertEqual(encode_stamp(Stamp(12, "a", 7)), "s1:12:a:7")
        self.assertEqual(decode_stamp("s1:12:a:7"), Stamp(12, "a", 7))
        self.refused("malformed_delta", decode_stamp, "12@a@7")

    def test_largest_stamp_wins_on_each_replica(self):
        left, right = pair()
        left.put("k", "left", 5)
        right.put("k", "right", 5)
        frames = left.delta(ZERO), right.delta(ZERO)
        self.assertEqual((left.apply(frames[1]), right.apply(frames[0])), (1, 0))
        self.assertEqual((left.get("k"), right.get("k")), ("right", "right"))
        self.assertEqual(left.put("k", "late", 4), Stamp(4, "a", 2))
        self.assertEqual((left.get("k"), left.digest().watermarks), ("right", {"a": 2, "b": 1}))

    def test_repeated_and_late_frames_and_gaps(self):
        source, target = pair()
        source.put("k", "v1", 1)
        source.put("k", "v2", 2)
        frame = source.delta(ZERO)
        self.assertEqual((target.apply(frame), target.apply(frame)), (1, 0))
        late = Delta("a", 0, ZERO, {"a": 1, "b": 0}, (Entry("k", "v1", Stamp(1, "a", 1)),))
        self.assertEqual((target.apply(late), target.get("k")), (0, "v2"))
        self.refused("delta_gap", pair()[1].apply, source.delta({"a": 1, "b": 0}))

    def test_horizon_boundary(self):
        store = Store("a", ("a",))
        store.delete("k", 4)
        self.assertEqual((store.compact(4), len(store.entries())), (0, 1))
        self.assertEqual((store.compact(5), store.entries()), (1, ()))
        self.refused("stale_write", store.put, "k", "v", 4)
        self.refused("invalid_horizon", store.compact, 4)

    def test_wire_replies(self):
        source, target = pair()
        source.put("k", "v", 1)
        self.assertEqual(source.handle({"op": "digest"}), encode_digest(source.digest()))
        frame = source.handle({"op": "delta", "since": ZERO})
        self.assertEqual(frame["entries"], [{"key": "k", "stamp": "s1:1:a:1", "value": "v"}])
        self.assertEqual(target.handle({"op": "apply", "delta": frame}), {"applied": 1})
        self.assertEqual(target.handle({"op": "compact", "gc_before": 0}), {"collected": 0})
        self.assertEqual(target.handle({"op": "digest", "extra": 1}), {"error": "malformed_request"})
        self.assertEqual(target.handle({"op": "apply", "delta": {}}), {"error": "malformed_delta"})
''' + _TEST_MAIN

SEED_RECONCILER_TEST = _TEST_HEAD + '''from crdt.reconciler import ContractError, Reconciler

MARKS = {"a": 0, "b": 0}
SUMMARY = {"node": "b", "floor": 0, "vv": MARKS, "hash": "0"}
FRAME = {"node": "a", "floor": 0, "vv": MARKS, "seen": MARKS, "rows": []}


class Peer:
    def __init__(self, replies):
        self.replies, self.requests = list(replies), []

    def __call__(self, request):
        self.requests.append(request)
        return self.replies.pop(0)


class ReconcilerTest(unittest.TestCase):
    def test_sync_over_the_legacy_wire(self):
        source, target = Peer([FRAME]), Peer([SUMMARY, {"applied": 1}])
        self.assertEqual(Reconciler({"a": source, "b": target}).sync("a", "b"), 1)
        self.assertEqual(source.requests, [{"op": "pull", "vv": MARKS}])
        self.assertEqual(target.requests, [{"op": "summary"}, {"op": "push", "batch": FRAME}])

    def test_refused_push_raises(self):
        source, target = Peer([FRAME]), Peer([SUMMARY, {"error": "conflict"}])
        with self.assertRaises(ContractError) as caught:
            Reconciler({"a": source, "b": target}).sync("a", "b")
        self.assertEqual(caught.exception.code, "conflict")
''' + _TEST_MAIN

GOLD_RECONCILER_TEST = _TEST_HEAD + '''from crdt.contract import ContractError
from crdt.reconciler import Reconciler
from crdt.store import Store
''' + _PAIR + '''

def cluster(*stores):
    return Reconciler({store.digest().replica: store.handle for store in stores})


class ReconcilerTest(unittest.TestCase):
''' + _REFUSED + '''
    def test_converge_reports_its_work(self):
        left, right = pair()
        left.put("k", "v", 1)
        right.delete("k", 1)
        reconciler = cluster(left, right)
        report = {"rounds": 1, "transfers": 2, "applied": 1, "checksum": right.digest().checksum}
        self.assertEqual(reconciler.converge(), report)
        self.assertEqual((left.get("k"), left.entries()), (None, right.entries()))
        self.assertEqual(reconciler.converge(), {**report, "rounds": 0, "transfers": 0, "applied": 0})

    def test_sync_moves_only_missing_writes(self):
        left, right = pair()
        left.put("k", "v", 1)
        reconciler = cluster(left, right)
        self.assertEqual((reconciler.sync("a", "b"), reconciler.sync("a", "b")), (1, 0))
        self.assertEqual(right.get("k"), "v")

    def test_compact_needs_a_converged_cluster(self):
        left, right = pair()
        left.delete("k", 4)
        reconciler = cluster(left, right)
        self.refused("digest_mismatch", reconciler.compact, 5)
        reconciler.converge()
        self.assertEqual(reconciler.compact(5), {"a": 1, "b": 1})
        self.assertEqual((left.entries(), right.entries()), ((), ()))
        self.refused("invalid_horizon", reconciler.compact, 4)

    def test_different_horizons_stop_the_transfer(self):
        left, right = pair()
        left.put("k", "v", 9)
        left.compact(2)
        self.refused("invalid_horizon", cluster(left, right).converge)
        self.refused("invalid_horizon", cluster(left, right).sync, "a", "b")
        self.assertIsNone(right.get("k"))
''' + _TEST_MAIN
