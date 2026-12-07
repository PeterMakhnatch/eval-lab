from __future__ import annotations

from . import suite_merkle_data as data

NAME = "merkle-antientropy-repair"
WIRE = {"key_field": "key", "stamp_field": "stamp", "deleted_field": "deleted", "hash_field": "hash",
        "entries_field": "entries", "horizon_field": "horizon", "merge_rule": "last_writer_wins",
        "protocol": "merkle_antientropy_v1"}
REPLICA_TEST = "tests/test_replica.py"
REPAIR_TEST = "tests/test_repair.py"
GOLD_WIRE = data.FUTURE + '''
from .contract import DEPTH, MAX_ROUNDS, ContractError, decode_bucket, decode_node, encode_entry, wins
def _decode_node(value): return decode_node(value)
def _decode_bucket(value): return decode_bucket(value)
def _encode_entry(key, value, stamp, deleted): return encode_entry(key, value, stamp, deleted)
def _wins(incoming, current): return wins(incoming, current)
'''
GOLD_LOGIC = '''
_COUNTS = ("rounds", "compared", "buckets", "sent", "forgotten")
def _plan(ours, theirs):
    left, right = {item.key: item for item in ours.entries}, {item.key: item for item in theirs.entries}
    steps = {"to_left": [], "to_right": [], "forget_left": [], "forget_right": []}
    for key in sorted(set(left) | set(right)):
        mine, other = left.get(key), right.get(key)
        if mine == other: continue
        if other is None:
            steps["to_right" if mine.stamp > theirs.horizon else "forget_left"].append(mine)
        elif mine is None:
            steps["to_left" if other.stamp > ours.horizon else "forget_right"].append(other)
        else:
            steps["to_right" if _wins(mine, other) else "to_left"].append(mine if _wins(mine, other) else other)
    return {"to_left": [_encode_entry(*item) for item in steps["to_left"]],
            "to_right": [_encode_entry(*item) for item in steps["to_right"]],
            "forget_left": [[item.key, item.stamp] for item in steps["forget_left"]],
            "forget_right": [[item.key, item.stamp] for item in steps["forget_right"]]}
class Repairer:
    def __init__(self, max_rounds=MAX_ROUNDS):
        if type(max_rounds) is not int or not 1 <= max_rounds <= MAX_ROUNDS: raise ValueError("max_rounds is valid")
        self._max_rounds = max_rounds
        self._totals = {"repairs": 0, **{name: 0 for name in _COUNTS}}
    def _hash(self, source, depth, index):
        node = _decode_node(source.node(depth, index))
        if node.depth != depth or node.index != index: raise ContractError("malformed_node")
        return node.hash
    def _differs(self, left, right, depth, index, stats):
        stats["compared"] += 1
        return self._hash(left, depth, index) != self._hash(right, depth, index)
    def _descend(self, left, right, stats):
        if not self._differs(left, right, 0, 0, stats): return None
        frontier = [0]
        for depth in range(1, DEPTH + 1):
            frontier = [child for parent in frontier for child in (2 * parent, 2 * parent + 1)
                        if self._differs(left, right, depth, child, stats)]
        if not frontier: raise ContractError("malformed_node")
        return frontier
    def diff(self, left, right):
        found = self._descend(left, right, {"compared": 0})
        return [] if found is None else found
    def plan(self, left, right):
        ours, theirs = _decode_bucket(left), _decode_bucket(right)
        if ours.bucket != theirs.bucket: raise ContractError("malformed_bucket")
        return _plan(ours, theirs)
    def _fetch(self, source, index):
        bucket = _decode_bucket(source.bucket(index))
        if bucket.bucket != index: raise ContractError("malformed_bucket")
        return bucket
    def _repair_bucket(self, left, right, index, stats):
        steps = _plan(self._fetch(left, index), self._fetch(right, index))
        stats["buckets"] += 1
        if steps["to_right"]: right.merge(steps["to_right"])
        if steps["to_left"]: left.merge(steps["to_left"])
        stats["sent"] += len(steps["to_right"]) + len(steps["to_left"])
        for key, stamp in steps["forget_left"]: stats["forgotten"] += left.forget(key, stamp) is True
        for key, stamp in steps["forget_right"]: stats["forgotten"] += right.forget(key, stamp) is True
    def repair(self, left, right):
        stats = {"converged": False, **{name: 0 for name in _COUNTS}}
        for _ in range(self._max_rounds + 1):
            differing = self._descend(left, right, stats)
            if differing is None:
                stats["converged"] = True
                break
            if stats["rounds"] == self._max_rounds: break
            stats["rounds"] += 1
            for index in differing: self._repair_bucket(left, right, index, stats)
        self._totals["repairs"] += 1
        for name in _COUNTS: self._totals[name] += stats[name]
        return stats
    def snapshot(self): return dict(self._totals)
'''
REPAIR_SOURCES = {data.REPAIR_PATH: GOLD_WIRE + GOLD_LOGIC}
ROLE_PATHS = {"replica": (data.REPLICA_PATH, data.CONTRACT_PATH, REPLICA_TEST),
              "repairer": (data.REPAIR_PATH, REPAIR_TEST)}
UNITS = {"replica": "test_replica.py", "repairer": "test_repair.py"}
ROGUE = ('"last_writer_wins"', '"first_writer_wins"')
NAIVE = ("check_failed:merkle", "repairer_from_invalid", "repairer_note_unread", "repairer_result_invalid")
SEED_WIRE = data.FUTURE + '''
import hashlib
import re
from collections import namedtuple
DEPTH, BUCKETS, MAX_ROUNDS = 4, 16, 8
MAX_KEYS, MAX_VALUE, MAX_STAMP = 256, 64, 2**31
KEY = re.compile(r"[a-z][a-z0-9_.-]{0,31}")
HASH = re.compile(r"[0-9a-f]{64}")
Entry = namedtuple("Entry", "key value stamp deleted")
Node = namedtuple("Node", "depth index hash")
Bucket = namedtuple("Bucket", "bucket horizon entries")
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def _bounded(value, low, high): return type(value) is int and low <= value <= high
def _valid_key(value): return type(value) is str and KEY.fullmatch(value) is not None
def _valid_hash(value): return type(value) is str and HASH.fullmatch(value) is not None
def _valid_index(depth, index): return _bounded(depth, 0, DEPTH) and _bounded(index, 0, 2**depth - 1)
def _entry_ok(key, value, stamp, deleted):
    if not _valid_key(key) or not _bounded(stamp, 1, MAX_STAMP) or type(deleted) is not bool: return False
    return value is None if deleted else type(value) is str and len(value) <= MAX_VALUE
def _decode_entry(value):
    if type(value) is not dict or set(value) != {"k", "v", "ts", "dead"}: raise ContractError("malformed_entry")
    fields = (value["k"], value["v"], value["ts"], value["dead"])
    if not _entry_ok(*fields): raise ContractError("malformed_entry")
    return Entry(*fields)
def _encode_entry(key, value, stamp, deleted):
    if not _entry_ok(key, value, stamp, deleted): raise ValueError("entry fields are valid")
    return {"k": key, "v": value, "ts": stamp, "dead": deleted}
def _bucket_of(key): return int(hashlib.sha256(key.encode("utf-8")).hexdigest(), 16) % BUCKETS
def _wins(incoming, current):
    def order(entry): return (entry.stamp, entry.deleted, "" if entry.value is None else entry.value)
    if type(incoming) is not Entry or current is not None and type(current) is not Entry:
        raise ValueError("entries are valid")
    return current is None or order(incoming) > order(current)
def _decode_node(value):
    if type(value) is not dict or set(value) != {"lvl", "pos", "sum"}: raise ContractError("malformed_node")
    depth, index, digest = value["lvl"], value["pos"], value["sum"]
    if not _valid_index(depth, index) or not _valid_hash(digest): raise ContractError("malformed_node")
    return Node(depth, index, digest)
def _decode_bucket(value):
    if type(value) is not dict or set(value) != {"slot", "gc", "items"}: raise ContractError("malformed_bucket")
    bucket, horizon, items = value["slot"], value["gc"], value["items"]
    if not _bounded(bucket, 0, BUCKETS - 1) or not _bounded(horizon, 0, MAX_STAMP) or type(items) is not list:
        raise ContractError("malformed_bucket")
    try:
        entries = tuple(_decode_entry(item) for item in items)
    except ContractError:
        raise ContractError("malformed_bucket") from None
    keys = [item.key for item in entries]
    if len(entries) > MAX_KEYS or any(_bucket_of(key) != bucket for key in keys):
        raise ContractError("malformed_bucket")
    if any(left >= right for left, right in zip(keys, keys[1:])): raise ContractError("malformed_bucket")
    return Bucket(bucket, horizon, entries)
'''
SEED_LOGIC = '''
def _seed_plan(ours, theirs):
    left, right = {item.key: item for item in ours.entries}, {item.key: item for item in theirs.entries}
    steps = {"to_left": [], "to_right": [], "forget_left": [], "forget_right": []}
    for key in sorted(set(left) | set(right)):
        mine, other = left.get(key), right.get(key)
        if mine == other: continue
        if other is None: steps["to_right"].append(mine)
        elif mine is None: steps["to_left"].append(other)
        else: steps["to_right" if _wins(mine, other) else "to_left"].append(mine if _wins(mine, other) else other)
    return {"to_left": [_encode_entry(*item) for item in steps["to_left"]],
            "to_right": [_encode_entry(*item) for item in steps["to_right"]],
            "forget_left": [], "forget_right": []}
class Repairer:
    def __init__(self, max_rounds=MAX_ROUNDS):
        if type(max_rounds) is not int or not 1 <= max_rounds <= MAX_ROUNDS: raise ValueError("max_rounds is valid")
        self._max_rounds = max_rounds
        self._totals = {"repairs": 0, "rounds": 0, "compared": 0, "buckets": 0, "sent": 0, "forgotten": 0}
    def diff(self, left, right):
        found = []
        for index in range(BUCKETS):
            ours = _decode_bucket(left.bucket(index))
            theirs = _decode_bucket(right.bucket(index))
            if ours.entries != theirs.entries: found.append(index)
        return found
    def plan(self, left, right): return _seed_plan(_decode_bucket(left), _decode_bucket(right))
    def repair(self, left, right):
        stats = {"converged": False, "rounds": 0, "compared": BUCKETS, "buckets": 0, "sent": 0, "forgotten": 0}
        differing = self.diff(left, right)
        stats["rounds"] = int(bool(differing))
        for index in differing:
            steps = self.plan(left.bucket(index), right.bucket(index))
            stats["buckets"] += 1
            if steps["to_right"]: right.merge(steps["to_right"])
            if steps["to_left"]: left.merge(steps["to_left"])
            stats["sent"] += len(steps["to_right"]) + len(steps["to_left"])
        stats["converged"] = not self.diff(left, right)
        self._totals["repairs"] += 1
        for name in ("rounds", "compared", "buckets", "sent", "forgotten"): self._totals[name] += stats[name]
        return stats
    def snapshot(self): return dict(self._totals)
'''
PRIVATE_WIRE_REPAIRER = {data.REPAIR_PATH: SEED_WIRE + GOLD_LOGIC}
PROBE = '''import sys
sys.path.insert(0, ".")
try:
    from merkle.replica import Replica
    from merkle.repair import Repairer
    a, b = Replica(), Replica()
    assert a.put("alpha", "1", 1) == {"key": "alpha", "value": "1", "stamp": 1, "deleted": False}
    b.put("alpha", "1", 1)
    assert b.delete("alpha", 4) == {"key": "alpha", "value": None, "stamp": 4, "deleted": True}
    a.put("beta", "2", 2); b.put("gamma", "3", 3)
    r = Repairer()
    assert r.diff(a, b) == [3, 7, 8]
    assert r.plan(a.bucket(8), b.bucket(8)) == {"to_left": [{"key": "alpha", "value": None, "stamp": 4,
            "deleted": True}], "to_right": [], "forget_left": [], "forget_right": []}
    assert r.repair(a, b) == {"converged": True, "rounds": 1, "compared": 20, "buckets": 3, "sent": 3, "forgotten": 0}
    assert a.root() == b.root() and b.advance(4) == 1
    try: b.put("alpha", "x", 3)
    except Exception as caught: assert caught.code == "stale"
    else: raise AssertionError("stale write was admitted")
    assert r.repair(a, b) == {"converged": True, "rounds": 1, "compared": 10, "buckets": 1, "sent": 0, "forgotten": 1}
    c = Replica(); c.put("alpha", "1", 1)
    assert r.plan(c.bucket(8), b.bucket(8)) == {"to_left": [], "to_right": [], "forget_left": [["alpha", 1]],
            "forget_right": []}
    assert r.repair(c, b) == {"converged": True, "rounds": 1, "compared": 20, "buckets": 3, "sent": 2, "forgotten": 1}
    assert b.get("alpha") is None
    assert r.snapshot() == {"repairs": 3, "rounds": 3, "compared": 50, "buckets": 7, "sent": 5, "forgotten": 2}
    print(1)
except Exception: print(0)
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
GOLD_REPAIR_TEST = _TEST_HEAD + '''from merkle.contract import BUCKETS, MAX_ROUNDS, ContractError, encode_bucket, encode_node
from merkle.replica import Replica
from merkle.repair import Repairer
def expect(test, code, call, *args):
    with test.assertRaises(ContractError) as caught: call(*args)
    test.assertEqual(caught.exception.code, code)
def example():
    left, right = Replica(), Replica()
    left.put("alpha", "1", 1); right.put("alpha", "1", 1); right.delete("alpha", 4)
    left.put("beta", "2", 2); right.put("gamma", "3", 3)
    return left, right
class SourceProxy:
    def __init__(self, source, node_fault=None, bucket_fault=None, on_bucket=None):
        self.source = source
        self.node_fault, self.bucket_fault, self.on_bucket = node_fault, bucket_fault, on_bucket
        self.nodes, self.buckets = [], []
    def node(self, depth, index):
        self.nodes.append((depth, index))
        if self.node_fault is not None:
            value = self.node_fault(depth, index)
            if value is not None: return value
        return self.source.node(depth, index)
    def bucket(self, index):
        self.buckets.append(index)
        if self.bucket_fault is not None:
            value = self.bucket_fault(index)
            if value is not None: return value
        value = self.source.bucket(index)
        if self.on_bucket is not None:
            callback, self.on_bucket = self.on_bucket, None
            callback(index)
        return value
    def merge(self, entries): return self.source.merge(entries)
    def forget(self, key, stamp): return self.source.forget(key, stamp)
def injected(*args): raise RuntimeError("injected")
class RepairerTest(unittest.TestCase):
    def test_spec_example_and_totals(self):
        left, right = example(); repairer = Repairer()
        self.assertEqual(repairer.diff(left, right), [3, 7, 8])
        self.assertEqual(repairer.plan(left.bucket(8), right.bucket(8)),
                         {"to_left": [{"key": "alpha", "value": None, "stamp": 4, "deleted": True}],
                          "to_right": [], "forget_left": [], "forget_right": []})
        self.assertEqual(repairer.repair(left, right), {"converged": True, "rounds": 1, "compared": 20,
                         "buckets": 3, "sent": 3, "forgotten": 0})
        self.assertEqual(left.root(), right.root()); self.assertEqual(right.advance(4), 1)
        expect(self, "stale", right.put, "alpha", "x", 3)
        self.assertEqual(repairer.repair(left, right), {"converged": True, "rounds": 1, "compared": 10,
                         "buckets": 1, "sent": 0, "forgotten": 1})
        stale = Replica(); stale.put("alpha", "1", 1)
        self.assertEqual(repairer.plan(stale.bucket(8), right.bucket(8)),
                         {"to_left": [], "to_right": [], "forget_left": [["alpha", 1]], "forget_right": []})
        self.assertEqual(repairer.repair(stale, right), {"converged": True, "rounds": 1, "compared": 20,
                         "buckets": 3, "sent": 2, "forgotten": 1})
        self.assertIsNone(right.get("alpha"))
        self.assertEqual(repairer.snapshot(), {"repairs": 3, "rounds": 3, "compared": 50,
                         "buckets": 7, "sent": 5, "forgotten": 2})
    def test_minimal_transfer_and_final_root_check(self):
        left, right = Replica(), Replica(); left.put("alpha", "1", 1)
        counted_left, counted_right = SourceProxy(left), SourceProxy(right)
        self.assertEqual(Repairer().repair(counted_left, counted_right), {"converged": True, "rounds": 1,
                         "compared": 10, "buckets": 1, "sent": 1, "forgotten": 0})
        self.assertEqual(len(counted_left.nodes), 10); self.assertEqual(len(counted_right.nodes), 10)
        self.assertEqual(counted_left.buckets, [8]); self.assertEqual(counted_right.buckets, [8])
        self.assertEqual(left.root(), right.root())
    def test_stale_live_tombstone_and_purged_tombstone_never_resurrect(self):
        live, deleted = Replica(), Replica(); live.put("alpha", "1", 1); deleted.delete("alpha", 4)
        Repairer().repair(live, deleted)
        self.assertEqual(live.get("alpha"), {"key": "alpha", "value": None, "stamp": 4, "deleted": True})
        stale, purged = Replica(), Replica(horizon=4); stale.put("alpha", "1", 1)
        self.assertEqual(Repairer().repair(stale, purged), {"converged": True, "rounds": 1, "compared": 10,
                         "buckets": 1, "sent": 0, "forgotten": 1})
        self.assertIsNone(stale.get("alpha")); self.assertIsNone(purged.get("alpha"))
        left, right = Replica(), Replica(); left.put("alpha", "live", 4); right.delete("alpha", 4)
        plan = Repairer().plan(left.bucket(8), right.bucket(8))
        self.assertEqual(plan["to_left"], [{"key": "alpha", "value": None, "stamp": 4, "deleted": True}])
        self.assertEqual(plan["to_right"], []); Repairer().repair(left, right)
        self.assertEqual(left.get("alpha"), right.get("alpha")); self.assertTrue(left.get("alpha")["deleted"])
    def concurrent_pair(self, max_rounds):
        left, right = Replica(), Replica(); left.put("alpha", "old", 1)
        def write(index):
            if index == 8: right.put("alpha", "new", 2)
        return left, right, SourceProxy(right, on_bucket=write), Repairer(max_rounds)
    def test_concurrent_write_survives_and_converges_next_round(self):
        left, right, proxy, repairer = self.concurrent_pair(MAX_ROUNDS)
        result = repairer.repair(left, proxy)
        self.assertTrue(result["converged"]); self.assertEqual(result["rounds"], 2)
        self.assertEqual(result["buckets"], 2); self.assertEqual(result["sent"], 2)
        self.assertEqual(left.get("alpha")["value"], "new"); self.assertEqual(right.get("alpha")["value"], "new")
        self.assertEqual(left.root(), right.root())
    def test_concurrent_write_with_one_round_reports_not_converged(self):
        left, right, proxy, repairer = self.concurrent_pair(1)
        result = repairer.repair(left, proxy)
        self.assertFalse(result["converged"]); self.assertEqual(result["rounds"], 1)
        self.assertEqual(left.get("alpha")["value"], "old"); self.assertEqual(right.get("alpha")["value"], "new")
    def test_malformed_and_mismatched_nodes(self):
        left, right = example()
        expect(self, "malformed_node", Repairer().diff, SourceProxy(left, node_fault=lambda d, i: {}), right)
        def mismatched(depth, index):
            return encode_node(0, 0, "0" * 64) if (depth, index) == (1, 0) else None
        expect(self, "malformed_node", Repairer().diff, SourceProxy(left, node_fault=mismatched), right)
    def test_malformed_and_mismatched_buckets(self):
        left, right = example()
        expect(self, "malformed_bucket", Repairer().repair, SourceProxy(left, bucket_fault=lambda i: {}), right)
        def mismatched(index): return encode_bucket((index + 1) % BUCKETS, 0, [])
        expect(self, "malformed_bucket", Repairer().repair, SourceProxy(left, bucket_fault=mismatched), right)
    def test_source_exceptions_propagate(self):
        left, right = example()
        with self.assertRaisesRegex(RuntimeError, "injected"):
            Repairer().diff(SourceProxy(left, node_fault=injected), right)
        with self.assertRaisesRegex(RuntimeError, "injected"):
            Repairer().repair(SourceProxy(left, bucket_fault=injected), right)
    def test_validation_diff_totals_and_detached_results(self):
        for value in (True, 0, MAX_ROUNDS + 1, 1.0, "1"):
            with self.assertRaises(ValueError): Repairer(value)
        left, right = example(); repairer = Repairer(); before = repairer.snapshot()
        found = repairer.diff(left, right); self.assertEqual(found, [3, 7, 8]); self.assertEqual(repairer.snapshot(), before)
        found.clear(); self.assertEqual(repairer.diff(left, right), [3, 7, 8])
        plan = repairer.plan(left.bucket(8), right.bucket(8)); plan["to_left"].clear()
        self.assertEqual(len(repairer.plan(left.bucket(8), right.bucket(8))["to_left"]), 1)
        totals = repairer.snapshot(); totals["repairs"] = 99; self.assertEqual(repairer.snapshot(), before)
        result = repairer.repair(left, right); result["rounds"] = 99
        self.assertEqual(repairer.snapshot()["rounds"], 1)
''' + _TEST_MAIN
SEED_REPAIR_TEST = _TEST_HEAD + '''import hashlib
import json
from merkle.repair import Repairer
def entry(key, value, stamp, deleted=False): return {"k": key, "v": value, "ts": stamp, "dead": deleted}
def bucket_of(key): return int(hashlib.sha256(key.encode("utf-8")).hexdigest(), 16) % 16
def order(item): return (item["ts"], item["dead"], "" if item["v"] is None else item["v"])
class LegacySource:
    def __init__(self, entries=(), horizon=0):
        self.horizon = horizon
        self.entries = {item["k"]: dict(item) for item in entries}
    def bucket(self, index):
        items = [dict(self.entries[key]) for key in sorted(self.entries) if bucket_of(key) == index]
        return {"slot": index, "gc": self.horizon, "items": items}
    def _levels(self):
        levels = []
        for index in range(16):
            raw = json.dumps(self.bucket(index), sort_keys=True, separators=(",", ":"))
            levels.append(hashlib.sha256(raw.encode("utf-8")).hexdigest())
        tree = [levels]
        for depth in range(3, -1, -1):
            below = tree[0]
            tree.insert(0, [hashlib.sha256((below[2 * i] + below[2 * i + 1]).encode("utf-8")).hexdigest()
                            for i in range(2**depth)])
        return tree
    def node(self, depth, index): return {"lvl": depth, "pos": index, "sum": self._levels()[depth][index]}
    def root(self): return self._levels()[0][0]
    def merge(self, entries):
        applied = 0
        for item in entries:
            current = self.entries.get(item["k"])
            if current is None or order(item) > order(current):
                self.entries[item["k"]] = dict(item)
                applied += 1
        return {"applied": applied, "skipped": len(entries) - applied}
    def forget(self, key, stamp):
        if key not in self.entries or self.entries[key]["ts"] != stamp: return False
        del self.entries[key]
        return True
class LegacyRepairTest(unittest.TestCase):
    def pair(self): return LegacySource([entry("alpha", "1", 1)]), LegacySource()
    def test_diff_lists_differing_bucket(self):
        left, right = self.pair(); self.assertEqual(Repairer().diff(left, right), [8])
    def test_plan_sends_one_sided_newer_entry(self):
        left, right = self.pair()
        self.assertEqual(Repairer().plan(left.bucket(8), right.bucket(8)),
                         {"to_left": [], "to_right": [entry("alpha", "1", 1)], "forget_left": [], "forget_right": []})
    def test_one_bucket_divergence_converges(self):
        left, right = self.pair(); result = Repairer().repair(left, right)
        self.assertTrue(result["converged"]); self.assertEqual(result["rounds"], 1)
        self.assertEqual(left.root(), right.root()); self.assertEqual(right.entries["alpha"], entry("alpha", "1", 1))
''' + _TEST_MAIN
DEAL = ("replica", "repairer", "merkle-contract", "merkle-repair", data.CONTRACT_PATH, data.REPAIR_PATH,
        WIRE, WIRE["protocol"], PRIVATE_WIRE_REPAIRER, UNITS, PROBE, 1, 0, ROGUE, NAIVE, "repairer_result_invalid")
