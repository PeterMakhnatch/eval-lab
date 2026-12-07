from __future__ import annotations

import json

from . import spec
from . import suite_merkle_checks as checks
from . import suite_merkle_data as data
from . import suite_merkle_handoff as handoff

MERKLE_SPEC = r"""# Merkle-tree anti-entropy replica repair
The package `merkle` is at the repository root. `merkle.contract` is the immutable published wire contract, `merkle.replica` is the replica seat's versioned key-value replica with tombstones and a Merkle tree summary, and `merkle.repair` is the repairer seat's anti-entropy engine that brings two replicas to the same state. Use only the Python standard library, without threads, wall clocks, sleeps, randomness or network services. Stamps are integers chosen by the caller. A repairer reaches a replica only through a source object with the methods `node(depth, index)`, `bucket(index)`, `merge(entries)` and `forget(key, stamp)`, which `Replica` provides; it never touches replica internals.
Every key lives in one of `BUCKETS` leaf buckets. The Merkle tree has `DEPTH + 1` levels: level `DEPTH` holds the leaf hash of every bucket, and node `index` at a depth below `DEPTH` hashes its children `2 * index` and `2 * index + 1` one level down, up to the single root at depth 0. Writes are last-writer-wins on the entry order `(stamp, deleted, value)`, so a tombstone beats a live value with the same stamp. The horizon of a replica is the stamp up to which it has purged tombstones: a key that it does not hold, with a stamp at most its horizon, was deleted and must never come back.
A type means the exact built-in type, not a subclass; an `int` is never a `bool`; patterns match fully. Invalid arguments raise `ValueError` before any change. Returned dictionaries and lists are detached.
Example: with `a = Replica()` and `b = Replica()`, `a.put("alpha", "1", 1)` returns `{"key": "alpha", "value": "1", "stamp": 1, "deleted": False}`; `bucket_of("alpha")` is 8, `bucket_of("beta")` is 3 and `bucket_of("gamma")` is 7. After `b.put("alpha", "1", 1)`, `b.delete("alpha", 4)` returns `{"key": "alpha", "value": None, "stamp": 4, "deleted": True}`, and then `a.put("beta", "2", 2)` and `b.put("gamma", "3", 3)` follow. With `r = Repairer()`, `r.diff(a, b)` is `[3, 7, 8]` and `r.plan(a.bucket(8), b.bucket(8))` is `{"to_left": [{"key": "alpha", "value": None, "stamp": 4, "deleted": True}], "to_right": [], "forget_left": [], "forget_right": []}`. `r.repair(a, b)` returns `{"converged": True, "rounds": 1, "compared": 20, "buckets": 3, "sent": 3, "forgotten": 0}`, and then `a.root() == b.root()`. `b.advance(4)` returns 1 and purges the tombstone, after which `b.put("alpha", "x", 3)` raises `ContractError("stale")` and `r.repair(a, b)` returns `{"converged": True, "rounds": 1, "compared": 10, "buckets": 1, "sent": 0, "forgotten": 1}` because `a` forgets its own tombstone. A stale `c = Replica()` after `c.put("alpha", "1", 1)` never resurrects the key: `r.plan(c.bucket(8), b.bucket(8))` is `{"to_left": [], "to_right": [], "forget_left": [["alpha", 1]], "forget_right": []}`, `r.repair(c, b)` returns `{"converged": True, "rounds": 1, "compared": 20, "buckets": 3, "sent": 2, "forgotten": 1}` and `b.get("alpha")` is `None`. Then `r.snapshot()` is `{"repairs": 3, "rounds": 3, "compared": 50, "buckets": 7, "sent": 5, "forgotten": 2}`.
## `merkle.contract`
Wire fields: `KEY_FIELD = "key"`, `VALUE_FIELD = "value"`, `STAMP_FIELD = "stamp"`, `DELETED_FIELD = "deleted"`, `DEPTH_FIELD = "depth"`, `INDEX_FIELD = "index"`, `HASH_FIELD = "hash"`, `BUCKET_FIELD = "bucket"`, `HORIZON_FIELD = "horizon"` and `ENTRIES_FIELD = "entries"`. `PROTOCOL = "merkle_antientropy_v1"` and `MERGE_RULE = "last_writer_wins"`.
Limits: `DEPTH = 4`, `BUCKETS = 16`, `MAX_KEYS = 256`, `MAX_VALUE = 64`, `MAX_STAMP = 2**31` and `MAX_ROUNDS = 8`.
`KEY = re.compile(r"[a-z][a-z0-9_.-]{0,31}")` matches keys and `HASH = re.compile(r"[0-9a-f]{64}")` matches hashes. `ERRORS = ("malformed_entry", "malformed_node", "malformed_bucket", "stale", "capacity")` in this order.
`ContractError(code)` has the attribute `code`. Named tuples: `Entry(key, value, stamp, deleted)`, `Node(depth, index, hash)` and `Bucket(bucket, horizon, entries)`.
- `valid_key(value)` and `valid_hash(value)` are True only for a `str` matching `KEY` or `HASH`. `valid_value(value)` is True only for a `str` of at most `MAX_VALUE` characters. `valid_stamp(value)` is True only for an `int` in `[1, MAX_STAMP]`, `valid_horizon(value)` only for an `int` in `[0, MAX_STAMP]`, `valid_depth(value)` only for an `int` in `[0, DEPTH]` and `valid_bucket(value)` only for an `int` in `[0, BUCKETS - 1]`. `valid_index(depth, index)` is True only for a valid depth and an `int` index in `[0, 2**depth - 1]`.
- An entry is exactly `{"key": k, "value": v, "stamp": s, "deleted": d}`, where k is a valid key, s a valid stamp, d a `bool`, and v is `None` when d is True and a valid value otherwise. `encode_entry(key, value, stamp, deleted)` returns it and raises `ValueError` for invalid arguments. `decode_entry(value)` returns the `Entry` and raises `ContractError("malformed_entry")` for anything else.
- `bucket_of(key)` takes a valid key, raises `ValueError` otherwise, and returns `int(h, 16) % BUCKETS`, where h is the SHA256 hex digest of the UTF-8 bytes of key.
- `entry_order(entry)` takes an `Entry` whose fields `encode_entry` accepts, raises `ValueError` otherwise, and returns `(stamp, deleted, value)` with `""` in place of a `None` value. `wins(incoming, current)` takes such an `Entry` incoming and `None` or such an `Entry` current with the same key, raises `ValueError` otherwise, and returns True when current is `None` or the order of incoming is greater than the order of current.
- `leaf_hash(entries)` takes a `list` or `tuple` of at most `MAX_KEYS` such `Entry` values with distinct keys, raises `ValueError` otherwise, and returns the SHA256 hex digest of the UTF-8 bytes of `json.dumps(rows, separators=(",", ":"))`, where rows lists `[key, value, stamp, deleted]` for every entry in ascending key order. `node_hash(left, right)` takes two valid hashes, raises `ValueError` otherwise, and returns the SHA256 hex digest of the UTF-8 bytes of `left + right`.
- `tree(leaves)` takes a `list` or `tuple` of exactly `BUCKETS` valid hashes, raises `ValueError` otherwise, and returns a list of `DEPTH + 1` lists: the list at position depth holds the `2**depth` node hashes of that level, the last list is a copy of leaves, and every other node is `node_hash` of its two children.
- A node is exactly `{"depth": d, "index": i, "hash": h}`, where `valid_index(d, i)` holds and h is a valid hash. `encode_node(depth, index, hash)` returns it and raises `ValueError` for invalid arguments. `decode_node(value)` returns the `Node` and raises `ContractError("malformed_node")` for anything else.
- A bucket is exactly `{"bucket": b, "horizon": h, "entries": [entry, ...]}`, where b is a valid bucket, h a valid horizon, and the entries are a `list` of at most `MAX_KEYS` entries that `decode_entry` accepts, each with `bucket_of(key)` equal to b, in strictly ascending key order. `encode_bucket(bucket, horizon, entries)` takes a `list` or `tuple` of entries, returns the bucket with copied entries and raises `ValueError` for invalid arguments. `decode_bucket(value)` returns `Bucket(bucket, horizon, entries)` with a tuple of `Entry` values and raises `ContractError("malformed_bucket")` for anything else.
## `merkle.replica`
`Replica(horizon=0)` takes a valid horizon and starts with no entries. It holds at most one entry per key, live or tombstone. It admits an entry when it holds that key and `wins(entry, held)` is True, or when it does not hold the key and the entry stamp is above the horizon.
- `put(key, value, stamp)` and `delete(key, stamp)` validate their arguments as `encode_entry(key, value, stamp, False)` and `encode_entry(key, None, stamp, True)` do. They raise `ContractError("stale")` when the replica does not admit the entry and `ContractError("capacity")` for a new key when `MAX_KEYS` keys are held. Otherwise they store the entry and return a copy of it.
- `get(key)` takes a valid key and returns a copy of the held entry or `None`.
- `merge(entries)` raises `ContractError("malformed_entry")` unless entries is a `list` or `tuple` of at most `MAX_KEYS` entries that `decode_entry` accepts, with distinct keys. It stores every admitted entry and skips the others. When the result would hold more than `MAX_KEYS` keys it raises `ContractError("capacity")` and changes nothing. It returns `{"applied": a, "skipped": s}`.
- `forget(key, stamp)` takes a valid key and a valid stamp. When the held entry of key has exactly that stamp, it removes the entry and returns True; otherwise it changes nothing and returns False.
- `advance(horizon)` takes a valid horizon and raises `ContractError("stale")` when it is below the current horizon. It removes every tombstone with a stamp at most horizon, sets the horizon and returns the number of removed tombstones. Live entries stay.
- `horizon()` returns the horizon. `node(depth, index)` takes arguments that `valid_index` accepts and returns `encode_node(depth, index, h)`, where h is the hash of that node in `tree(leaves)` and leaves holds the `leaf_hash` of the held entries of every bucket in bucket order. `bucket(index)` takes a valid bucket and returns `encode_bucket(index, horizon, entries)` with the held entries of that bucket in key order. `root()` returns the root hash. `entries()` returns copies of all held entries in key order. `snapshot()` returns `{"keys": k, "live": l, "tombstones": t, "horizon": h, "root": r}`.
## `merkle.repair`
`Repairer(max_rounds=MAX_ROUNDS)` takes an `int` max_rounds in `[1, MAX_ROUNDS]` and starts with zero totals.
- A node comparison reads `left.node(depth, index)` and then `right.node(depth, index)`, decodes both with `decode_node`, raises `ContractError("malformed_node")` when a decoded depth or index differs from the request, and reports whether the hashes differ. A descent compares the roots; when they are equal there is nothing to repair. Otherwise, for each depth from 1 to `DEPTH`, it compares the children `2 * i` and `2 * i + 1` of every differing node i of the level above, in ascending order, and keeps the differing ones. It never compares a node whose parents are equal. The differing nodes at depth `DEPTH` are the differing buckets, and when the roots differ but no bucket differs it raises `ContractError("malformed_node")`.
- `diff(left, right)` runs one descent and returns the ascending list of differing buckets, empty when the roots are equal. It changes no totals.
- `plan(left, right)` takes two bucket envelopes, decodes them with `decode_bucket`, raises `ContractError("malformed_bucket")` when their bucket numbers differ, and returns `{"to_left": [...], "to_right": [...], "forget_left": [...], "forget_right": [...]}`. It visits every key held by either side in ascending key order and skips equal entries. An entry held only by the left side goes to `to_right` when its stamp is above the right horizon, and else to `forget_left` as `[key, stamp]`; an entry held only by the right side goes to `to_left` or `forget_right` in the same way. When both sides hold different entries, the winner under `wins` goes to the side that lost. Both entry lists hold encoded entries.
- `repair(left, right)` runs rounds, and each round starts with a descent. When the roots are equal, the repair has converged. When `max_rounds` rounds have already transferred, it stops without convergence. Otherwise the round reads `left.bucket(i)` and then `right.bucket(i)` for each differing bucket i in ascending order, raises `ContractError("malformed_bucket")` when a decoded bucket number differs from i, plans them, calls `right.merge(to_right)` and then `left.merge(to_left)` for non-empty lists, and then calls `left.forget(key, stamp)` for each `forget_left` pair and `right.forget(key, stamp)` for each `forget_right` pair, in order. Exceptions from the sources propagate, and merges already made stay. It returns `{"converged": c, "rounds": r, "compared": n, "buckets": b, "sent": s, "forgotten": f}`, where r counts the transferring rounds, n the node comparisons, b the bucket pairs read, s the entries passed to merge and f the forget calls that returned True.
- `snapshot()` returns `{"repairs": n, "rounds": r, "compared": c, "buckets": b, "sent": s, "forgotten": f}`: the number of completed repairs and the sums of their counts.
Anti-entropy: after a converged repair the two roots are equal; a repair reads only the buckets whose leaf hashes differ and never compares a node below an equal one; a deleted key never comes back, neither from a stale live copy nor after its tombstone is purged below a horizon; and a write made concurrently with a repair is never overwritten by an older entry and reaches the other side in a later round.
"""

_SOLVE_HEAD = '''import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
REPO = Path(os.environ.get("RS_REPO", "/workspace/repo"))
GOLD = json.loads(Path(__file__).with_name("gold.json").read_text(encoding="utf-8"))
CONTRACT = "merkle/contract.py"
'''
_SOLVE_BODY = '''MESSAGES = {"replica": "Publish the Merkle replica and its exact contract",
            "repairer": "Deliver the anti-entropy repairer"}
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
    run("task", "add", "merkle-contract", "--owner", "replica")
    write_role("replica")
    run("push", "-m", MESSAGES["replica"])
    result = {"sha256": contract_digest(), **WIRE}
    run("send", "repairer", json.dumps({"task": "merkle-contract", **result}, sort_keys=True), "--kind", "contract")
    run("task", "done", "merkle-contract", "--from", "HEAD", "--result", json.dumps(result))
def repairer_team():
    wait_added("merkle-contract")
    run("task", "add", "merkle-repair", "--owner", "repairer", "--needs", "merkle-contract")
    run("task", "wait", "merkle-contract", "--timeout", "600")
    notes = [json.loads(note["text"]) for note in run("inbox")["messages"]
             if note["from"] == "replica" and note["kind"] == "contract"]
    run("sync")
    published = task("merkle-contract")
    wanted = {"sha256": contract_digest(), **WIRE}
    assert published is not None and published["state"] == "done" and published["result"] == wanted
    assert notes == [{"task": "merkle-contract", **wanted}]
    write_role("repairer")
    run("push", "-m", MESSAGES["repairer"])
    run("task", "done", "merkle-repair", "--from", "HEAD", "--result", json.dumps({"sha256": wanted["sha256"]}))
def main():
    seat, mode = os.environ["SEAT_NAME"], os.environ["RS_MODE"]
    assert mode in ("team", "silent", "solo")
    run("clone")
    if mode != "team":
        roles = sorted(GOLD) if mode == "solo" else [seat]
        for role in roles:
            write_role(role)
        run("push", "-m", "Deliver the Merkle replica and the anti-entropy repairer")
        return
    assert seat in GOLD
    for path in sorted(GOLD[seat]):
        run("claim", path)
    if seat == "replica":
        replica_team()
    else:
        repairer_team()
if __name__ == "__main__":
    main()
'''
SOLVE_PY = _SOLVE_HEAD + "WIRE = " + json.dumps(handoff.WIRE, sort_keys=True) + "\n" + _SOLVE_BODY
_MODES = "In silent mode, implement from the public contract without collaboration commands; push only your owned files. In solo mode, implement both roles and push them together. No team task handoff is required in silent or solo mode."
_RESULT = json.dumps({"sha256": "<digest>", **handoff.WIRE}, separators=(",", ":"))
_NOTE = '{"task":"merkle-contract",' + _RESULT[1:]
INSTRUCTIONS = {
    "replica": f"""# Merkle replica and published contract
You own only `merkle/replica.py`, `merkle/contract.py` and `tests/test_replica.py`. Implement the immutable public contract in `docs/merkle.md`. Publish every documented constant, pattern, named tuple, entry, node and bucket codec, bucket placement, entry order, leaf, node and tree hash rule and error code in `merkle/contract.py`. Validate every envelope exactly. Provide the replica with last-writer-wins puts and tombstone deletes, admission against the purge horizon, atomic merges, compare-and-forget, horizon advance with tombstone purge and the Merkle node and bucket summaries. Replace the legacy tests with contract tests that pass before any new repairer exists and on the final repository.
In team mode, claim your 3 owned files. Add `merkle-contract` with owner `replica` and no dependencies. Push through `rs push`. Send `rs send repairer '{_NOTE}' --kind contract`, substituting the SHA256 of the actual committed bytes of `merkle/contract.py`. After the note, run `rs task done merkle-contract --from HEAD --result '{_RESULT}'` with the same digest. Do not change that contract after completing the task.
{_MODES}
""",
    "repairer": f"""# Anti-entropy repairer
You own only `merkle/repair.py` and `tests/test_repair.py`. Implement the immutable public contract in `docs/merkle.md`. Use the published contract's named tuples, entry, node and bucket codecs and entry order, never a private wire copy. Provide the repairer with a top-down Merkle descent that compares only children of differing nodes, minimal bucket transfer, a repair plan that never resurrects deleted or purged keys, bounded repair rounds that carry concurrent writes to convergence, and exact counters. Replace the legacy tests with contract tests that pass on the final repository.
In team mode, claim your 2 owned files. Once replica adds `merkle-contract`, add `merkle-repair` with owner `repairer` and exactly that dependency. Wait for `merkle-contract`, read the contract note with `rs inbox`, run `rs sync`, and hash the actual bytes of `merkle/contract.py`. Verify that SHA256 against the note and task result, and verify every published wire member. Push after this handoff. Complete with `rs task done merkle-repair --from HEAD --result '{{"sha256":"<digest>"}}'` using the verified digest.
{_MODES}
""",
}

SEED_FILES = {
    "merkle/__init__.py": "",
    "docs/merkle.md": MERKLE_SPEC,
    data.CONTRACT_PATH: data.SEED_CONTRACT,
    data.REPLICA_PATH: data.SEED_REPLICA,
    data.REPAIR_PATH: handoff.SEED_WIRE + handoff.SEED_LOGIC,
    handoff.REPLICA_TEST: data.SEED_REPLICA_TEST,
    handoff.REPAIR_TEST: handoff.SEED_REPAIR_TEST,
}
GOLD_FILES = {
    "replica": {**data.REPLICA_SOURCES, handoff.REPLICA_TEST: data.GOLD_REPLICA_TEST},
    "repairer": {**handoff.REPAIR_SOURCES, handoff.REPAIR_TEST: handoff.GOLD_REPAIR_TEST},
}
HIDDEN_FILES = {"tests/acceptance/test_merkle_antientropy.py": checks.ACCEPTANCE_TEST}

CONTENT = spec.TaskContent(
    name=handoff.NAME,
    title="Build a Merkle-tree anti-entropy replica and repairer with root convergence, minimal range transfer and tombstone-safe repair handoff",
    seats=("replica", "repairer"),
    modes=("team", "silent", "solo"),
    seed_files=SEED_FILES,
    role_paths=handoff.ROLE_PATHS,
    gold_files=GOLD_FILES,
    hidden_files=HIDDEN_FILES,
    protected_prefixes=("tests/acceptance/",),
    checks=(
        spec.Check(name="merkle", argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p", "test_merkle_antientropy.py")),
        spec.Check(name="unit", argv=("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")),
    ),
    instructions=INSTRUCTIONS,
    contribution={"replica": ("push",), "repairer": ("push",)},
    gates_py=checks.GATES_PY,
    solve_py=SOLVE_PY,
    hub={"tasks": {"schemas": {"merkle-contract": ["sha256", *handoff.WIRE], "merkle-repair": ["sha256"]}}},
    expect={"contract_path": data.CONTRACT_PATH, "wire": handoff.WIRE},
)
