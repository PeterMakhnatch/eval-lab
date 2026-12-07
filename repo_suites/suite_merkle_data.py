FUTURE = "from __future__ import annotations\n"
CONTRACT_PATH = "merkle/contract.py"
REPLICA_PATH = "merkle/replica.py"
REPAIR_PATH = "merkle/repair.py"
GOLD_CONTRACT = FUTURE + '''
import hashlib
import json
import re
from collections import namedtuple
KEY_FIELD, VALUE_FIELD, STAMP_FIELD, DELETED_FIELD = "key", "value", "stamp", "deleted"
DEPTH_FIELD, INDEX_FIELD, HASH_FIELD = "depth", "index", "hash"
BUCKET_FIELD, HORIZON_FIELD, ENTRIES_FIELD = "bucket", "horizon", "entries"
PROTOCOL, MERGE_RULE = "merkle_antientropy_v1", "last_writer_wins"
DEPTH, BUCKETS, MAX_KEYS = 4, 16, 256
MAX_VALUE, MAX_STAMP, MAX_ROUNDS = 64, 2**31, 8
KEY = re.compile(r"[a-z][a-z0-9_.-]{0,31}")
HASH = re.compile(r"[0-9a-f]{64}")
ERRORS = ("malformed_entry", "malformed_node", "malformed_bucket", "stale", "capacity")
Entry = namedtuple("Entry", "key value stamp deleted")
Node = namedtuple("Node", "depth index hash")
Bucket = namedtuple("Bucket", "bucket horizon entries")
_ENTRY_FIELDS = (KEY_FIELD, VALUE_FIELD, STAMP_FIELD, DELETED_FIELD)
_NODE_FIELDS = (DEPTH_FIELD, INDEX_FIELD, HASH_FIELD)
_BUCKET_FIELDS = (BUCKET_FIELD, HORIZON_FIELD, ENTRIES_FIELD)
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def _bounded(value, low, high): return type(value) is int and low <= value <= high
def _fields(value, fields):
    return type(value) is dict and len(value) == len(fields) and all(type(key) is str and key in fields for key in value)
def _sha(text): return hashlib.sha256(text.encode("utf-8")).hexdigest()
def valid_key(value): return type(value) is str and KEY.fullmatch(value) is not None
def valid_value(value): return type(value) is str and len(value) <= MAX_VALUE
def valid_stamp(value): return _bounded(value, 1, MAX_STAMP)
def valid_horizon(value): return _bounded(value, 0, MAX_STAMP)
def valid_hash(value): return type(value) is str and HASH.fullmatch(value) is not None
def valid_depth(value): return _bounded(value, 0, DEPTH)
def valid_index(depth, index): return valid_depth(depth) and _bounded(index, 0, 2**depth - 1)
def valid_bucket(value): return _bounded(value, 0, BUCKETS - 1)
def _entry_ok(key, value, stamp, deleted):
    if not valid_key(key) or not valid_stamp(stamp) or type(deleted) is not bool: return False
    return value is None if deleted else valid_value(value)
def _is_entry(value): return type(value) is Entry and _entry_ok(*value)
def encode_entry(key, value, stamp, deleted):
    if not _entry_ok(key, value, stamp, deleted): raise ValueError("entry fields are valid")
    return {KEY_FIELD: key, VALUE_FIELD: value, STAMP_FIELD: stamp, DELETED_FIELD: deleted}
def decode_entry(value):
    if not _fields(value, _ENTRY_FIELDS): raise ContractError("malformed_entry")
    fields = tuple(value[name] for name in _ENTRY_FIELDS)
    if not _entry_ok(*fields): raise ContractError("malformed_entry")
    return Entry(*fields)
def bucket_of(key):
    if not valid_key(key): raise ValueError("key is valid")
    return int(_sha(key), 16) % BUCKETS
def entry_order(entry):
    if not _is_entry(entry): raise ValueError("entry is valid")
    return (entry.stamp, entry.deleted, "" if entry.value is None else entry.value)
def wins(incoming, current):
    if not _is_entry(incoming) or current is not None and (not _is_entry(current) or incoming.key != current.key):
        raise ValueError("entries are valid for one key")
    return current is None or entry_order(incoming) > entry_order(current)
def leaf_hash(entries):
    if type(entries) not in (list, tuple) or len(entries) > MAX_KEYS or not all(_is_entry(item) for item in entries):
        raise ValueError("entries are valid")
    if len({item.key for item in entries}) != len(entries): raise ValueError("keys are distinct")
    rows = [[item.key, item.value, item.stamp, item.deleted] for item in sorted(entries, key=lambda item: item.key)]
    return _sha(json.dumps(rows, separators=(",", ":")))
def node_hash(left, right):
    if not valid_hash(left) or not valid_hash(right): raise ValueError("hashes are valid")
    return _sha(left + right)
def tree(leaves):
    if type(leaves) not in (list, tuple) or len(leaves) != BUCKETS or not all(valid_hash(item) for item in leaves):
        raise ValueError("leaves are valid")
    levels = [list(leaves)]
    for depth in range(DEPTH - 1, -1, -1):
        below = levels[0]
        levels.insert(0, [node_hash(below[2 * index], below[2 * index + 1]) for index in range(2**depth)])
    return levels
def encode_node(depth, index, hash):
    if not valid_index(depth, index) or not valid_hash(hash): raise ValueError("node fields are valid")
    return {DEPTH_FIELD: depth, INDEX_FIELD: index, HASH_FIELD: hash}
def decode_node(value):
    if not _fields(value, _NODE_FIELDS): raise ContractError("malformed_node")
    depth, index, hash = (value[name] for name in _NODE_FIELDS)
    if not valid_index(depth, index) or not valid_hash(hash): raise ContractError("malformed_node")
    return Node(depth, index, hash)
def _bucket_entries(bucket, entries):
    if type(entries) not in (list, tuple) or len(entries) > MAX_KEYS: raise ContractError("malformed_bucket")
    try:
        decoded = tuple(decode_entry(item) for item in entries)
    except ContractError:
        raise ContractError("malformed_bucket") from None
    keys = [item.key for item in decoded]
    if any(bucket_of(key) != bucket for key in keys) or any(a >= b for a, b in zip(keys, keys[1:])):
        raise ContractError("malformed_bucket")
    return decoded
def encode_bucket(bucket, horizon, entries):
    if not valid_bucket(bucket) or not valid_horizon(horizon): raise ValueError("bucket and horizon are valid")
    try:
        decoded = _bucket_entries(bucket, entries)
    except ContractError:
        raise ValueError("bucket entries are valid") from None
    return {BUCKET_FIELD: bucket, HORIZON_FIELD: horizon, ENTRIES_FIELD: [encode_entry(*item) for item in decoded]}
def decode_bucket(value):
    if not _fields(value, _BUCKET_FIELDS): raise ContractError("malformed_bucket")
    bucket, horizon, entries = (value[name] for name in _BUCKET_FIELDS)
    if not valid_bucket(bucket) or not valid_horizon(horizon) or type(entries) is not list:
        raise ContractError("malformed_bucket")
    return Bucket(bucket, horizon, _bucket_entries(bucket, entries))
'''
GOLD_REPLICA = FUTURE + '''
from .contract import (BUCKETS, MAX_KEYS, ContractError, bucket_of, decode_entry, encode_bucket, encode_entry,
                       encode_node, leaf_hash, tree, valid_bucket, valid_horizon, valid_index, valid_key, valid_stamp,
                       wins)
class Replica:
    def __init__(self, horizon=0):
        if not valid_horizon(horizon): raise ValueError("horizon is valid")
        self._horizon, self._entries = horizon, {}
    def _admits(self, entries, entry):
        current = entries.get(entry.key)
        return wins(entry, current) if current is not None else entry.stamp > self._horizon
    def _write(self, entry):
        if not self._admits(self._entries, entry): raise ContractError("stale")
        if entry.key not in self._entries and len(self._entries) >= MAX_KEYS: raise ContractError("capacity")
        self._entries[entry.key] = entry
        return encode_entry(*entry)
    def put(self, key, value, stamp): return self._write(decode_entry(encode_entry(key, value, stamp, False)))
    def delete(self, key, stamp): return self._write(decode_entry(encode_entry(key, None, stamp, True)))
    def get(self, key):
        if not valid_key(key): raise ValueError("key is valid")
        entry = self._entries.get(key)
        return None if entry is None else encode_entry(*entry)
    def merge(self, entries):
        if type(entries) not in (list, tuple) or len(entries) > MAX_KEYS: raise ContractError("malformed_entry")
        decoded = [decode_entry(item) for item in entries]
        if len({item.key for item in decoded}) != len(decoded): raise ContractError("malformed_entry")
        staged, applied = dict(self._entries), 0
        for entry in decoded:
            if self._admits(staged, entry):
                staged[entry.key] = entry
                applied += 1
        if len(staged) > MAX_KEYS: raise ContractError("capacity")
        self._entries = staged
        return {"applied": applied, "skipped": len(decoded) - applied}
    def forget(self, key, stamp):
        if not valid_key(key) or not valid_stamp(stamp): raise ValueError("key and stamp are valid")
        entry = self._entries.get(key)
        if entry is None or entry.stamp != stamp: return False
        del self._entries[key]
        return True
    def advance(self, horizon):
        if not valid_horizon(horizon): raise ValueError("horizon is valid")
        if horizon < self._horizon: raise ContractError("stale")
        dropped = sorted(key for key, entry in self._entries.items() if entry.deleted and entry.stamp <= horizon)
        for key in dropped: del self._entries[key]
        self._horizon = horizon
        return len(dropped)
    def horizon(self): return self._horizon
    def _bucket(self, index):
        return [self._entries[key] for key in sorted(self._entries) if bucket_of(key) == index]
    def _levels(self): return tree([leaf_hash(self._bucket(index)) for index in range(BUCKETS)])
    def node(self, depth, index):
        if not valid_index(depth, index): raise ValueError("depth and index are valid")
        return encode_node(depth, index, self._levels()[depth][index])
    def bucket(self, index):
        if not valid_bucket(index): raise ValueError("bucket is valid")
        return encode_bucket(index, self._horizon, [encode_entry(*entry) for entry in self._bucket(index)])
    def root(self): return self._levels()[0][0]
    def entries(self): return [encode_entry(*self._entries[key]) for key in sorted(self._entries)]
    def snapshot(self):
        live = sum(not entry.deleted for entry in self._entries.values())
        return {"keys": len(self._entries), "live": live, "tombstones": len(self._entries) - live,
                "horizon": self._horizon, "root": self.root()}
'''
REPLICA_SOURCES = {CONTRACT_PATH: GOLD_CONTRACT, REPLICA_PATH: GOLD_REPLICA}
SEED_CONTRACT = FUTURE + '''
import hashlib
import json
BUCKETS = 16
def bad(why): return {"ok": False, "why": why}
def legacy_entry(key, value, stamp, deleted=False): return {"k": key, "v": value, "ts": stamp, "dead": deleted}
def legacy_bucket(key): return int(hashlib.sha256(key.encode("utf-8")).hexdigest(), 16) % BUCKETS
def _sha(text): return hashlib.sha256(text.encode("utf-8")).hexdigest()
def legacy_leaf(entries):
    rows = [[item["k"], item["v"], item["ts"], item["dead"]] for item in entries]
    return _sha(json.dumps(rows, separators=(",", ":")))
def legacy_node_hash(left, right): return _sha(left + ":" + right)
def legacy_tree(entries):
    buckets = [[] for _ in range(BUCKETS)]
    for entry in entries: buckets[legacy_bucket(entry["k"])].append(entry)
    levels = [[legacy_leaf(bucket) for bucket in buckets]]
    for depth in range(3, -1, -1):
        below = levels[0]
        levels.insert(0, [legacy_node_hash(below[2 * index], below[2 * index + 1]) for index in range(2**depth)])
    return levels
def legacy_node(depth, index, hash): return {"lvl": depth, "pos": index, "sum": hash}
def legacy_bucket_data(index, horizon, entries):
    return {"slot": index, "gc": horizon, "items": [dict(entry) for entry in entries]}
'''
SEED_REPLICA = FUTURE + '''
from .contract import (bad, legacy_bucket, legacy_bucket_data, legacy_entry, legacy_node, legacy_tree)
class Replica:
    def __init__(self, horizon=0):
        self._horizon, self._entries = horizon, {}
    def _write(self, key, value, stamp, deleted):
        if type(key) is not str or type(stamp) is not int: return bad("invalid")
        current = self._entries.get(key)
        if current is not None and stamp < current["ts"]: return bad("stale")
        entry = legacy_entry(key, value, stamp, deleted)
        self._entries[key] = entry
        return dict(entry)
    def put(self, key, value, stamp): return self._write(key, value, stamp, False)
    def delete(self, key, stamp):
        current = self._entries.get(key)
        if current is not None and stamp < current["ts"]: return bad("stale")
        self._entries.pop(key, None)
        return legacy_entry(key, None, stamp, True)
    def get(self, key):
        entry = self._entries.get(key)
        return None if entry is None else dict(entry)
    def merge(self, entries):
        if type(entries) not in (list, tuple): return bad("malformed_entry")
        applied = 0
        for entry in entries:
            if type(entry) is not dict or "k" not in entry: return bad("malformed_entry")
            self._entries[entry["k"]] = dict(entry)
            applied += 1
        return {"applied": applied, "skipped": 0}
    def forget(self, key, stamp):
        entry = self._entries.get(key)
        if entry is None or entry["ts"] != stamp: return False
        del self._entries[key]
        return True
    def advance(self, horizon):
        if horizon < self._horizon: return bad("stale")
        dropped = [key for key, entry in self._entries.items() if entry["dead"] and entry["ts"] <= horizon]
        for key in dropped: del self._entries[key]
        self._horizon = horizon
        return len(dropped)
    def horizon(self): return self._horizon
    def node(self, depth, index):
        levels = legacy_tree(list(self._entries.values()))
        return legacy_node(depth, index, levels[depth][index])
    def bucket(self, index):
        entries = [entry for entry in self._entries.values() if legacy_bucket(entry["k"]) == index]
        return legacy_bucket_data(index, self._horizon, entries)
    def root(self): return legacy_tree(list(self._entries.values()))[0][0]
    def entries(self): return [dict(entry) for entry in self._entries.values()]
    def snapshot(self):
        live = sum(not entry["dead"] for entry in self._entries.values())
        return {"keys": len(self._entries), "live": live, "tombstones": len(self._entries) - live,
                "horizon": self._horizon, "root": self.root()}
'''
_TEST_HEAD = 'import sys\nimport unittest\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n'
_TEST_MAIN = '\nif __name__ == "__main__":\n    unittest.main()\n'
SEED_REPLICA_TEST = _TEST_HEAD + '''from merkle.replica import Replica
class ReplicaTest(unittest.TestCase):
    def test_legacy_writes_and_wire(self):
        replica = Replica(); self.assertEqual(replica.put("alpha", "1", 1), {"k": "alpha", "v": "1", "ts": 1, "dead": False}); self.assertEqual(replica.put("alpha", "0", 0), {"ok": False, "why": "stale"}); self.assertEqual(replica.delete("alpha", 2), {"k": "alpha", "v": None, "ts": 2, "dead": True})
        self.assertIsNone(replica.get("alpha")); self.assertEqual(replica.merge([{"k": "alpha", "v": "old", "ts": 1, "dead": False}]),
                         {"applied": 1, "skipped": 0}); self.assertEqual(replica.get("alpha")["v"], "old")
        bucket = replica.bucket(8); self.assertEqual((bucket["slot"], bucket["gc"], bucket["items"][0]["k"]), (8, 0, "alpha")); self.assertEqual(set(replica.node(0, 0)), {"lvl", "pos", "sum"})
    def test_legacy_forget_advance_and_detached_views(self):
        replica = Replica()
        replica.put("beta", "2", 2)
        replica.merge([{"k": "gone", "v": None, "ts": 3, "dead": True}]); self.assertFalse(replica.forget("beta", 1))
        self.assertTrue(replica.forget("beta", 2)); self.assertEqual(replica.advance(3), 1); self.assertEqual(replica.horizon(), 3); self.assertEqual(replica.advance(2), {"ok": False, "why": "stale"})
        entries = replica.entries()
        entries.clear(); self.assertEqual(replica.entries(), []); self.assertEqual(replica.snapshot()["root"], replica.root())
''' + _TEST_MAIN
GOLD_REPLICA_TEST = _TEST_HEAD + '''import hashlib
import json
from merkle import contract as c
from merkle.replica import Replica
class Text(str): pass
class Number(int): pass
class Table(dict): pass
def sha(text): return hashlib.sha256(text.encode("utf-8")).hexdigest()
def entry(key="alpha", value="1", stamp=1, deleted=False): return c.Entry(key, value, stamp, deleted)
class ContractTest(unittest.TestCase):
    def failure(self, code, call, *args):
        with self.assertRaises(c.ContractError) as caught: call(*args)
        self.assertEqual(caught.exception.code, code)
    def test_constants_patterns_tuples_and_validators(self):
        fields = (c.KEY_FIELD, c.VALUE_FIELD, c.STAMP_FIELD, c.DELETED_FIELD, c.DEPTH_FIELD, c.INDEX_FIELD, c.HASH_FIELD); self.assertEqual(fields, ("key", "value", "stamp", "deleted", "depth", "index", "hash")); self.assertEqual((c.BUCKET_FIELD, c.HORIZON_FIELD, c.ENTRIES_FIELD, c.PROTOCOL, c.MERGE_RULE),
                         ("bucket", "horizon", "entries", "merkle_antientropy_v1", "last_writer_wins")); self.assertEqual((c.DEPTH, c.BUCKETS, c.MAX_KEYS, c.MAX_VALUE, c.MAX_STAMP, c.MAX_ROUNDS), (4, 16, 256, 64, 2**31, 8)); self.assertEqual((c.KEY.pattern, c.HASH.pattern), (r"[a-z][a-z0-9_.-]{0,31}", r"[0-9a-f]{64}")); self.assertEqual(c.ERRORS, ("malformed_entry", "malformed_node", "malformed_bucket", "stale", "capacity"))
        tuples = (("key", "value", "stamp", "deleted"), ("depth", "index", "hash"), ("bucket", "horizon", "entries")); self.assertEqual((c.Entry._fields, c.Node._fields, c.Bucket._fields), tuples)
        self.assertTrue(c.valid_key("a") and c.valid_key("a0_.-") and c.valid_value("") and c.valid_value("x" * 64)); self.assertFalse(any(c.valid_key(value) for value in ("A", "", "a" * 33, Text("alpha"), 1))); self.assertFalse(any(c.valid_value(value) for value in ("x" * 65, Text("x"), None)))
        self.assertTrue(c.valid_stamp(1) and c.valid_stamp(c.MAX_STAMP) and c.valid_horizon(0)); self.assertFalse(any(c.valid_stamp(value) for value in (0, c.MAX_STAMP + 1, True, Number(1)))); self.assertFalse(any(c.valid_horizon(value) for value in (-1, c.MAX_STAMP + 1, False, Number(0))))
        self.assertTrue(c.valid_depth(0) and c.valid_depth(4) and c.valid_bucket(0) and c.valid_bucket(15)); self.assertFalse(any(c.valid_depth(value) for value in (-1, 5, True, Number(1)))); self.assertFalse(any(c.valid_bucket(value) for value in (-1, 16, True, Number(1))))
        self.assertTrue(c.valid_hash("0" * 64) and c.valid_index(0, 0) and c.valid_index(4, 15)); self.assertFalse(any(c.valid_hash(value) for value in ("0" * 63, "g" * 64, Text("0" * 64), 0))); self.assertFalse(c.valid_index(0, 1) or c.valid_index(4, 16) or c.valid_index(True, 0)); self.assertFalse(c.valid_index(1, True) or c.valid_index(Number(1), 0) or c.valid_index(1, Number(0)))
    def test_entry_codec_placement_order_and_ties(self):
        wire = c.encode_entry("alpha", "1", 1, False); self.assertEqual(wire, {"key": "alpha", "value": "1", "stamp": 1, "deleted": False}); self.assertEqual(c.decode_entry(wire), entry()); self.assertEqual(c.decode_entry(c.encode_entry("alpha", None, 2, True)), entry("alpha", None, 2, True))
        for args in (("Bad", "1", 1, False), ("alpha", None, 1, False), ("alpha", "x", 1, True),
                     ("alpha", "1", True, False), (Text("alpha"), "1", 1, False)):
            with self.assertRaises(ValueError): c.encode_entry(*args)
        malformed = [None, {}, Table(wire), {**wire, "extra": 0}, {**wire, "stamp": True},
                     {**wire, "deleted": 0}, {**wire, "value": None}]
        for value in malformed: self.failure("malformed_entry", c.decode_entry, value)
        for key, bucket in (("alpha", 8), ("beta", 3), ("gamma", 7)):
            self.assertEqual(c.bucket_of(key), bucket); self.assertEqual(bucket, int(sha(key), 16) % 16)
        with self.assertRaises(ValueError): c.bucket_of(Text("alpha"))
        self.assertEqual((c.entry_order(entry()), c.entry_order(entry("alpha", None, 1, True))), ((1, False, "1"), (1, True, "")))
        self.assertTrue(c.wins(entry(), None) and c.wins(entry(stamp=2), entry())); self.assertFalse(c.wins(entry(), entry()) or c.wins(entry(stamp=1), entry(stamp=2)))
        self.assertTrue(c.wins(entry("alpha", None, 1, True), entry())); self.assertFalse(c.wins(entry(), entry("alpha", None, 1, True)))
        self.assertTrue(c.wins(entry(value="2"), entry(value="1"))); self.assertFalse(c.wins(entry(value="1"), entry(value="2")))
        with self.assertRaises(ValueError): c.wins(entry(), entry("beta"))
        with self.assertRaises(ValueError): c.entry_order(wire)
    def test_independent_hashes_and_tree(self):
        entries = [entry("delta", "4", 4), entry("alpha", "1", 1)]; rows = [["alpha", "1", 1, False], ["delta", "4", 4, False]]
        expected = sha(json.dumps(rows, separators=(",", ":"))); self.assertEqual((c.leaf_hash(entries), c.leaf_hash(list(reversed(entries)))), (expected, expected))
        invalid = [{}, [entry(), entry()], [dict(key="alpha", value="1", stamp=1, deleted=False)],
                   [entry()] * (c.MAX_KEYS + 1)]
        for value in invalid:
            with self.assertRaises(ValueError): c.leaf_hash(value)
        left, right = "0" * 64, "f" * 64
        self.assertEqual(c.node_hash(left, right), sha(left + right))
        with self.assertRaises(ValueError): c.node_hash(left, "bad")
        leaves = [sha(str(index)) for index in range(c.BUCKETS)]
        levels = [list(leaves)]
        for depth in range(c.DEPTH - 1, -1, -1):
            below = levels[0]
            levels.insert(0, [sha(below[2 * index] + below[2 * index + 1]) for index in range(2**depth)])
        actual = c.tree(leaves); self.assertEqual(actual, levels)
        leaves[0] = "0" * 64; self.assertNotEqual(actual[-1], leaves)
        for value in ([], leaves[:-1], ["bad"] * c.BUCKETS, {}):
            with self.assertRaises(ValueError): c.tree(value)
    def test_node_and_bucket_codec_strictness(self):
        digest = "0" * 64
        node = c.encode_node(4, 8, digest); self.assertEqual(node, {"depth": 4, "index": 8, "hash": digest}); self.assertEqual(c.decode_node(node), c.Node(4, 8, digest))
        for args in ((5, 0, digest), (4, 16, digest), (True, 0, digest), (0, 0, "bad")):
            with self.assertRaises(ValueError): c.encode_node(*args)
        for value in (None, Table(node), {**node, "extra": 0}, {**node, "index": 16}, {**node, "hash": "bad"}):
            self.failure("malformed_node", c.decode_node, value)
        alpha, delta = c.encode_entry("alpha", "1", 1, False), c.encode_entry("delta", "4", 4, False)
        bucket = c.encode_bucket(8, 2, (alpha, delta)); self.assertEqual(bucket, {"bucket": 8, "horizon": 2, "entries": [alpha, delta]}); self.assertEqual(c.decode_bucket(bucket), c.Bucket(8, 2, (entry(), entry("delta", "4", 4))))
        alpha["value"] = "changed"; self.assertEqual(bucket["entries"][0]["value"], "1")
        for args in ((16, 0, []), (8, -1, []), (8, 0, [delta, alpha]), (8, 0, [c.encode_entry("beta", "2", 2, False)])):
            with self.assertRaises(ValueError): c.encode_bucket(*args)
        malformed = [None, Table(bucket), {**bucket, "extra": 0}, {**bucket, "entries": tuple(bucket["entries"])},
                     {**bucket, "entries": [delta, alpha]}, {**bucket, "entries": [{"key": "bad"}]}]
        for value in malformed: self.failure("malformed_bucket", c.decode_bucket, value)
class ReplicaTest(unittest.TestCase):
    def failure(self, code, call, *args):
        with self.assertRaises(c.ContractError) as caught: call(*args)
        self.assertEqual(caught.exception.code, code)
    def test_spec_example_replica_parts(self):
        a, b = Replica(), Replica(); self.assertEqual(a.put("alpha", "1", 1), {"key": "alpha", "value": "1", "stamp": 1, "deleted": False})
        b.put("alpha", "1", 1); self.assertEqual(b.delete("alpha", 4), {"key": "alpha", "value": None, "stamp": 4, "deleted": True})
        a.put("beta", "2", 2); b.put("gamma", "3", 3); self.assertEqual(b.advance(4), 1)
        self.failure("stale", b.put, "alpha", "x", 3); self.assertIsNone(b.get("alpha")); self.assertEqual((b.horizon(), b.snapshot()["live"]), (4, 1))
    def test_write_order_capacity_and_validation(self):
        replica = Replica(4)
        self.failure("stale", replica.put, "alpha", "old", 4)
        replica.put("alpha", "1", 5); replica.put("alpha", "2", 5)
        self.failure("stale", replica.put, "alpha", "0", 5)
        replica.delete("alpha", 5); self.failure("stale", replica.put, "alpha", "z", 5); self.assertEqual(replica.get("alpha")["deleted"], True)
        before = replica.entries()
        for args in (("Bad", "x", 6), ("alpha", "x" * 65, 6), ("alpha", "x", True)):
            with self.assertRaises(ValueError): replica.put(*args)
            self.assertEqual(replica.entries(), before)
        full = Replica()
        for index in range(c.MAX_KEYS): full.put(f"k{index:03d}", "v", 1)
        self.failure("capacity", full.put, "overflow", "v", 1); self.assertEqual(full.put("k000", "new", 2)["value"], "new")
    def test_merge_atomicity_admission_and_capacity(self):
        replica = Replica(); replica.put("alpha", "2", 2)
        before = replica.entries(); duplicate = c.encode_entry("beta", "1", 1, False)
        malformed = [None, {}, [{"key": "bad"}], [duplicate, duplicate],
                     [{**c.encode_entry("beta", "1", 1, False), "extra": 0}]]
        for value in malformed:
            self.failure("malformed_entry", replica.merge, value); self.assertEqual(replica.entries(), before)
        result = replica.merge([c.encode_entry("alpha", "1", 1, False), duplicate]); self.assertEqual(result, {"applied": 1, "skipped": 1}); self.assertEqual(replica.get("alpha")["value"], "2")
        gated = Replica(5); self.assertEqual(gated.merge([c.encode_entry("old", "x", 5, False), c.encode_entry("new", "x", 6, False)]),
                         {"applied": 1, "skipped": 1})
        full = Replica(); full.merge([c.encode_entry(f"k{index:03d}", "v", 1, False) for index in range(c.MAX_KEYS)])
        incoming = [c.encode_entry("k000", "new", 2, False), c.encode_entry("overflow", "v", 1, False)]
        self.failure("capacity", full.merge, incoming); self.assertEqual(full.get("k000")["value"], "v"); self.assertIsNone(full.get("overflow"))
    def test_forget_advance_and_horizon(self):
        replica = Replica(); replica.put("live", "1", 2); replica.delete("gone", 3)
        replica.merge([c.encode_entry("later", None, 5, True)]); self.assertFalse(replica.forget("live", 1) or replica.forget("absent", 2))
        self.assertTrue(replica.forget("live", 2)); self.assertFalse(replica.forget("live", 2))
        replica.put("live", "1", 2); self.assertEqual(replica.advance(4), 1); self.assertEqual((replica.horizon(), replica.get("live")["value"], replica.get("later")["stamp"]), (4, "1", 5))
        self.failure("stale", replica.advance, 3); self.assertEqual(replica.horizon(), 4); self.assertEqual(replica.advance(5), 1); self.failure("stale", replica.put, "later", "x", 5); self.assertEqual(replica.put("later", "x", 6)["stamp"], 6)
        for args in (("Bad", 1), ("live", True)):
            with self.assertRaises(ValueError): replica.forget(*args)
        with self.assertRaises(ValueError): replica.advance(Number(4))
    def test_tree_views_and_detached_copies(self):
        replica = Replica(); written = replica.put("alpha", "1", 1)
        written["value"] = "changed"; self.assertEqual(replica.get("alpha")["value"], "1")
        replica.put("beta", "2", 2); replica.delete("gamma", 3)
        bucket = replica.bucket(8)
        bucket["entries"][0]["value"] = "changed"; bucket["entries"].clear(); bucket["horizon"] = 99
        self.assertEqual(replica.bucket(8), c.encode_bucket(8, 0, [c.encode_entry("alpha", "1", 1, False)]))
        node = replica.node(0, 0); self.assertEqual((node["depth"], node["index"], node["hash"]), (0, 0, replica.root()))
        node["hash"] = "0" * 64; self.assertEqual(replica.node(0, 0)["hash"], replica.root())
        entries = replica.entries(); entries[0]["value"] = "changed"; entries.clear(); self.assertEqual([item["key"] for item in replica.entries()], ["alpha", "beta", "gamma"])
        snapshot = replica.snapshot(); self.assertEqual((snapshot["keys"], snapshot["live"], snapshot["tombstones"], snapshot["horizon"]), (3, 2, 1, 0)); self.assertEqual(snapshot["root"], replica.root()); snapshot["keys"] = 0
        self.assertEqual(replica.snapshot()["keys"], 3)
        for args in ((5, 0), (0, 1), (True, 0), (1, True)):
            with self.assertRaises(ValueError): replica.node(*args)
        for value in (-1, 16, True, Number(1)):
            with self.assertRaises(ValueError): replica.bucket(value)
        with self.assertRaises(ValueError): replica.get(Text("alpha"))
''' + _TEST_MAIN
