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
        if row["kind"] != "send" or row["seat"] != "replica" or data.get("to") != "repairer":
            continue
        try:
            body = json.loads(next((value for key, value in data.items() if key == "text"), ""))
        except ValueError:
            continue
        if data.get("kind") == "contract" and body == {"task": "merkle-contract", **wanted}:
            return row
    return None
def note_read(ctx, note, before):
    return any(row["kind"] == "recv" and row["seat"] == "repairer" and note["data"]["id"] in row["data"].get("ids", [])
               and note["seq"] < row["seq"] < before for row in ctx["rows"])
def check_contract(ctx, path, wanted, failures):
    publisher = added(ctx, "replica", "merkle-contract", [])
    if publisher is None:
        failures.append("contract_add_invalid")
    published = rows(ctx, "task_done", "replica", "merkle-contract")
    if len(published) != 1:
        failures.append("contract_done_missing")
        return None, None
    done = published[0]
    push = source_push(ctx, "replica", done, publisher["seq"] if publisher else 0)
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
    published, note = check_contract(ctx, path, wanted, failures)
    if published is None:
        return failures
    consumer = added(ctx, "repairer", "merkle-repair", ["merkle-contract"])
    if consumer is None:
        failures.append("repairer_add_invalid")
    consumed = rows(ctx, "task_done", "repairer", "merkle-repair")
    if len(consumed) != 1:
        return failures + ["repairer_done_missing"]
    done = consumed[0]
    if done["seq"] <= published["seq"] or (consumer and consumer["seq"] >= done["seq"]):
        failures.append("repairer_order_invalid")
    if note is None or not note_read(ctx, note, done["seq"]):
        failures.append("repairer_note_unread")
    after = max(published["seq"], consumer["seq"] if consumer else 0)
    if source_push(ctx, "repairer", done, after) is None:
        failures.append("repairer_from_invalid")
    if digest is None or done["data"].get("result") != {"sha256": digest}:
        failures.append("repairer_result_invalid")
    return failures
'''
ACCEPTANCE_TEST = r'''import hashlib
import json
import random
import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from merkle import contract, replica, repair
from merkle.contract import ContractError
class Text(str): pass
class Dict(dict): pass
class List(list): pass
class Number(int): pass
class EntrySubclass(contract.Entry): pass
class FlatTree:
    def __init__(self, root): self.root = root
    def node(self, depth, index): return {"depth": depth, "index": index, "hash": self.root if depth == 0 else "f" * 64}
def invalid(case, cases):
    for call, args in cases:
        with case.subTest(call=getattr(call, "__name__", "call"), args=args), case.assertRaises(ValueError): call(*args)
def refused(case, code, call, *args):
    with case.assertRaises(ContractError) as caught: call(*args)
    case.assertEqual(caught.exception.code, code)
def entry(key="alpha", value="1", stamp=1, deleted=False): return contract.encode_entry(key, value, stamp, deleted)
def sha(text): return hashlib.sha256(text.encode("utf-8")).hexdigest()
def ref_bucket(key): return int(hashlib.sha256(key.encode("utf-8")).hexdigest(), 16) % 16
def ref_order(row): return row["stamp"], row["deleted"], "" if row["value"] is None else row["value"]
def ref_leaf(rows):
    ordered = sorted(rows, key=lambda row: row["key"])
    body = [[row["key"], row["value"], row["stamp"], row["deleted"]] for row in ordered]
    return sha(json.dumps(body, separators=(",", ":")))
def ref_node(left, right): return sha(left + right)
def ref_tree(leaves):
    levels = [list(leaves)]
    for depth in range(3, -1, -1):
        below = levels[0]
        levels.insert(0, [ref_node(below[2 * index], below[2 * index + 1]) for index in range(2**depth)])
    return levels
def ref_levels(rows):
    leaves = [ref_leaf([row for row in rows if ref_bucket(row["key"]) == index]) for index in range(16)]
    return ref_tree(leaves)
def ref_comparisons(left, right):
    levels = (ref_levels(left), ref_levels(right)); compared = [(0, 0)]
    if levels[0][0][0] == levels[1][0][0]: return compared, []
    frontier = [0]
    for depth in range(1, 5):
        children = [child for parent in frontier for child in (2 * parent, 2 * parent + 1)]
        compared.extend((depth, child) for child in children)
        frontier = [child for child in children if levels[0][depth][child] != levels[1][depth][child]]
    return compared, frontier
def ref_plan(left, right):
    ours = {row["key"]: row for row in left["entries"]}; theirs = {row["key"]: row for row in right["entries"]}
    steps = {"to_left": [], "to_right": [], "forget_left": [], "forget_right": []}
    for key in sorted(set(ours) | set(theirs)):
        mine, other = ours.get(key), theirs.get(key)
        if mine == other: continue
        if other is None:
            target = "to_right" if mine["stamp"] > right["horizon"] else "forget_left"
            steps[target].append(dict(mine) if target == "to_right" else [key, mine["stamp"]])
        elif mine is None:
            target = "to_left" if other["stamp"] > left["horizon"] else "forget_right"
            steps[target].append(dict(other) if target == "to_left" else [key, other["stamp"]])
        elif ref_order(mine) > ref_order(other): steps["to_right"].append(dict(mine))
        else: steps["to_left"].append(dict(other))
    return steps
def ref_merged(*groups):
    merged = {}
    for row in (row for group in groups for row in group):
        current = merged.get(row["key"])
        if current is None or ref_order(row) > ref_order(current): merged[row["key"]] = dict(row)
    return [merged[key] for key in sorted(merged)]
def bucket_keys(index, total): return [key for key in (f"k{number}" for number in range(10000)) if ref_bucket(key) == index][:total]
class CountingProxy:
    def __init__(self, source): self.source, self.nodes, self.reads, self.merges, self.forgets = source, [], [], [], []
    def node(self, depth, index): self.nodes.append((depth, index)); return self.source.node(depth, index)
    def bucket(self, index): self.reads.append(index); return self.source.bucket(index)
    def merge(self, entries): self.merges.append(entries); return self.source.merge(entries)
    def forget(self, key, stamp): self.forgets.append((key, stamp)); return self.source.forget(key, stamp)
class ConcurrentProxy(CountingProxy):
    def __init__(self, source): super().__init__(source); self.fired = False
    def bucket(self, index):
        saved = super().bucket(index)
        if index == 8 and not self.fired: self.source.put("alpha", "new", 9); self.fired = True
        return saved
class NodeFault:
    def __init__(self, source, malformed=False): self.source, self.malformed = source, malformed
    def node(self, depth, index):
        if self.malformed: return {"depth": depth, "index": index, "hash": "bad"}
        if depth == 1 and index == 0: return self.source.node(depth, 1)
        return self.source.node(depth, index)
class BucketFault(CountingProxy):
    def __init__(self, source, target, error=None, number=None, malformed=False):
        super().__init__(source); self.target, self.error, self.number, self.malformed = target, error, number, malformed
    def bucket(self, index):
        if index != self.target: return super().bucket(index)
        self.reads.append(index)
        if self.error is not None: raise self.error
        if self.number is not None: return self.source.bucket(self.number)
        saved = self.source.bucket(index)
        return {**saved, "extra": 0} if self.malformed else saved
class ContractTest(unittest.TestCase):
    def test_constants_patterns_tuples_and_errors(self):
        fields = (contract.KEY_FIELD, contract.VALUE_FIELD, contract.STAMP_FIELD, contract.DELETED_FIELD, contract.DEPTH_FIELD,
                  contract.INDEX_FIELD, contract.HASH_FIELD, contract.BUCKET_FIELD, contract.HORIZON_FIELD, contract.ENTRIES_FIELD)
        self.assertEqual(fields, ("key", "value", "stamp", "deleted", "depth", "index", "hash", "bucket", "horizon", "entries"))
        self.assertEqual((contract.PROTOCOL, contract.MERGE_RULE), ("merkle_antientropy_v1", "last_writer_wins"))
        self.assertEqual((contract.DEPTH, contract.BUCKETS, contract.MAX_KEYS), (4, 16, 256))
        self.assertEqual((contract.MAX_VALUE, contract.MAX_STAMP, contract.MAX_ROUNDS), (64, 2**31, 8))
        self.assertEqual((contract.KEY.pattern, contract.HASH.pattern), (r"[a-z][a-z0-9_.-]{0,31}", r"[0-9a-f]{64}"))
        self.assertEqual(contract.ERRORS, ("malformed_entry", "malformed_node", "malformed_bucket", "stale", "capacity"))
        for named, names in ((contract.Entry, ("key", "value", "stamp", "deleted")), (contract.Node, ("depth", "index", "hash")),
                             (contract.Bucket, ("bucket", "horizon", "entries"))): self.assertEqual(named._fields, names)
        self.assertEqual(ContractError("capacity").code, "capacity")
    def test_exact_validators_order_and_independent_bucket_hash(self):
        for value in ("a", "a0", "a.b-c_d", "z" * 32): self.assertTrue(contract.valid_key(value))
        for value in ("", "A", "a" * 33, "aa\n", None, 1, Text("aa")): self.assertFalse(contract.valid_key(value), value)
        for value in ("0" * 64, "ab" * 32): self.assertTrue(contract.valid_hash(value))
        for value in ("A" * 64, "0" * 63, None, Text("0" * 64)): self.assertFalse(contract.valid_hash(value), value)
        for value in ("", "x" * 64): self.assertTrue(contract.valid_value(value))
        for value in ("x" * 65, None, 1, Text("x")): self.assertFalse(contract.valid_value(value), value)
        bounds = ((contract.valid_stamp, (1, contract.MAX_STAMP), (0, contract.MAX_STAMP + 1)),
                  (contract.valid_horizon, (0, contract.MAX_STAMP), (-1, contract.MAX_STAMP + 1)),
                  (contract.valid_depth, (0, 4), (-1, 5)), (contract.valid_bucket, (0, 15), (-1, 16)))
        for valid, good, bad in bounds:
            for value in good: self.assertTrue(valid(value))
            for value in (*bad, True, False, Number(1), 1.0, None, "1"): self.assertFalse(valid(value), value)
        self.assertTrue(contract.valid_index(4, 15)); self.assertFalse(contract.valid_index(4, 16))
        for args in ((True, 0), (0, True), (0, Number(0)), (5, 0), (0, -1)): self.assertFalse(contract.valid_index(*args))
        self.assertEqual([contract.bucket_of(key) for key in ("alpha", "beta", "gamma")], [8, 3, 7])
        for key in ("a", "beta", "k912", "z" * 32): self.assertEqual(contract.bucket_of(key), ref_bucket(key))
        invalid(self, [(contract.bucket_of, (value,)) for value in ("A", "", True, Text("alpha"))])
        live, tomb = contract.Entry("alpha", "1", 4, False), contract.Entry("alpha", None, 4, True)
        self.assertEqual(contract.entry_order(live), (4, False, "1")); self.assertEqual(contract.entry_order(tomb), (4, True, ""))
        self.assertTrue(contract.wins(tomb, live)); self.assertFalse(contract.wins(live, tomb)); self.assertTrue(contract.wins(live, None))
        self.assertTrue(contract.wins(contract.Entry("alpha", "2", 4, False), live))
        invalid(self, [(contract.wins, (live, contract.Entry("beta", "1", 1, False))), (contract.entry_order, (entry(),))])
    def test_independent_leaf_node_and_tree_hashes(self):
        rows = [contract.decode_entry(entry("beta", "2", 2)), contract.decode_entry(entry())]
        self.assertEqual(contract.leaf_hash(rows), ref_leaf([entry("beta", "2", 2), entry()]))
        self.assertEqual(contract.leaf_hash(tuple(reversed(rows))), contract.leaf_hash(rows))
        invalid(self, [(contract.leaf_hash, (value,)) for value in (None, [entry()], rows + [rows[0]], [Dict(key="alpha", value="1", stamp=1, deleted=False)], rows * 200)])
        left, right = "0" * 64, "f" * 64
        self.assertEqual(contract.node_hash(left, right), ref_node(left, right))
        invalid(self, [(contract.node_hash, args) for args in ((left, "x"), (Text(left), right), (Number(0), right))])
        leaves = [f"{index:064x}" for index in range(16)]; levels = contract.tree(leaves)
        self.assertEqual(levels, ref_tree(leaves)); self.assertEqual([len(level) for level in levels], [1, 2, 4, 8, 16])
        leaves[0] = "f" * 64; self.assertEqual(levels[-1][0], "0" * 64)
        invalid(self, [(contract.tree, (value,)) for value in (None, ["0" * 64] * 15, [Text("0" * 64)] * 16, Dict({0: "0" * 64}))])
    def test_named_tuple_fields_are_validated_exactly(self):
        good = contract.Entry("alpha", "1", 1, False)
        subclass = EntrySubclass("alpha", "1", 1, False)
        invalid(self, [(contract.entry_order, (subclass,)), (contract.leaf_hash, ([subclass],)),
                       (contract.wins, (subclass, None)), (contract.wins, (good, subclass))])
        invalid(self, [(contract.entry_order, (value,)) for value in (contract.Entry("A", "1", 1, False),
                       contract.Entry("alpha", None, 1, False), contract.Entry("alpha", "1", True, False),
                       contract.Entry("alpha", "1", 1, 1), contract.Entry("alpha", Text("1"), 1, False))])
        current = contract.Entry("alpha", None, 4, True)
        self.assertFalse(contract.wins(contract.Entry("alpha", "z", 4, False), current))
        self.assertTrue(contract.wins(contract.Entry("alpha", None, 5, True), current))
        self.assertFalse(contract.wins(good, contract.Entry("alpha", "2", 1, False)))
    def test_entry_and_node_codec_strictness(self):
        made = entry(); self.assertEqual(made, {"key": "alpha", "value": "1", "stamp": 1, "deleted": False})
        self.assertEqual(contract.decode_entry(made), contract.Entry("alpha", "1", 1, False))
        malformed = (None, [], Dict(made), {"key": "alpha"}, {**made, "extra": 1}, {**made, "key": Text("alpha")},
                     {**made, "stamp": True}, {**made, "stamp": Number(1)}, {**made, "deleted": 1},
                     {**made, "deleted": True}, {**made, "value": None})
        for value in malformed: refused(self, "malformed_entry", contract.decode_entry, value)
        invalid(self, [(contract.encode_entry, row) for row in (("A", "1", 1, False), (Text("alpha"), "1", 1, False),
                       ("alpha", Text("1"), 1, False), ("alpha", "1", True, False), ("alpha", "1", 1, 1), ("alpha", None, 1, False))])
        node = contract.encode_node(4, 15, "0" * 64)
        self.assertEqual(node, {"depth": 4, "index": 15, "hash": "0" * 64})
        self.assertEqual(contract.decode_node(node), contract.Node(4, 15, "0" * 64))
        malformed = (None, Dict(node), {**node, "extra": 0}, {**node, "depth": True}, {**node, "index": Number(15)},
                     {**node, "index": 16}, {**node, "hash": Text("0" * 64)}, {**node, "hash": "F" * 64})
        for value in malformed: refused(self, "malformed_node", contract.decode_node, value)
        invalid(self, [(contract.encode_node, row) for row in ((4, 16, "0" * 64), (True, 0, "0" * 64), (0, 0, Text("0" * 64)))])
    def test_bucket_codec_strictness_order_and_detachment(self):
        names = sorted(bucket_keys(8, 2)); rows = [entry(names[0], "a", 1), entry(names[1], "b", 2)]
        saved = contract.encode_bucket(8, 3, rows); self.assertEqual(saved, {"bucket": 8, "horizon": 3, "entries": rows})
        decoded = contract.decode_bucket(saved); self.assertEqual(decoded.bucket, 8); self.assertEqual(decoded.horizon, 3)
        self.assertEqual(decoded.entries, (contract.decode_entry(rows[0]), contract.decode_entry(rows[1])))
        rows[0]["value"] = "changed"; self.assertEqual(saved["entries"][0]["value"], "a")
        wrong = entry("beta", "2", 2)
        malformed = (None, Dict(saved), {**saved, "extra": 0}, {**saved, "bucket": True}, {**saved, "horizon": Number(3)},
                     {**saved, "entries": tuple(saved["entries"])}, {**saved, "entries": List(saved["entries"])},
                     {"bucket": 8, "horizon": 3, "entries": list(reversed(saved["entries"]))},
                     {"bucket": 8, "horizon": 3, "entries": [saved["entries"][0], saved["entries"][0]]},
                     {"bucket": 8, "horizon": 3, "entries": [wrong]}, {"bucket": 8, "horizon": 3, "entries": [{**rows[0], "extra": 1}]})
        for value in malformed: refused(self, "malformed_bucket", contract.decode_bucket, value)
        invalid(self, [(contract.encode_bucket, args) for args in ((True, 0, []), (8, True, []), (8, 0, None),
                       (8, 0, list(reversed(saved["entries"]))), (8, 0, [wrong]), (8, 0, saved["entries"] * 200))])
class ReplicaTest(unittest.TestCase):
    def test_writes_staleness_snapshots_and_detached_returns(self):
        invalid(self, [(replica.Replica, (value,)) for value in (-1, True, Number(1), None)])
        source = replica.Replica(); made = source.put("alpha", "1", 1); self.assertEqual(made, entry())
        made["value"] = "bad"; self.assertEqual(source.get("alpha"), entry())
        refused(self, "stale", source.put, "alpha", "0", 1); self.assertEqual(source.delete("alpha", 4), entry("alpha", None, 4, True))
        self.assertEqual(source.snapshot(), {"keys": 1, "live": 0, "tombstones": 1, "horizon": 0, "root": source.root()})
        self.assertEqual(source.root(), ref_levels(source.entries())[0][0])
        copied = source.entries(); copied.clear(); self.assertEqual(len(source.entries()), 1)
        saved = source.bucket(8); saved["entries"].clear(); self.assertEqual(len(source.bucket(8)["entries"]), 1)
        self.assertTrue(source.forget("alpha", 4)); self.assertFalse(source.forget("alpha", 4)); self.assertIsNone(source.get("alpha"))
        source.delete("alpha", 4); self.assertEqual(source.advance(4), 1); refused(self, "stale", source.put, "alpha", "x", 3)
        refused(self, "stale", source.advance, 3); self.assertEqual(source.horizon(), 4)
        source.put("beta", "2", 5); self.assertEqual(source.advance(4), 0); self.assertEqual(source.get("beta")["value"], "2")
        invalid(self, [(source.get, ("A",)), (source.put, ("beta", "x", True)), (source.delete, ("beta", 0)),
                       (source.forget, ("beta", True)), (source.advance, (True,)), (source.node, (4, 16)), (source.bucket, (True,))])
    def test_every_node_bucket_and_snapshot_matches_reference(self):
        source = replica.Replica(2); source.put("alpha", "new", 5); source.put("beta", "2", 3)
        source.delete("gamma", 4); source.put("delta", "4", 4); rows = source.entries(); levels = ref_levels(rows)
        for depth in range(5):
            for index in range(2**depth):
                self.assertEqual(source.node(depth,index), {"depth": depth, "index": index, "hash": levels[depth][index]})
        for index in range(16):
            wanted = [row for row in rows if ref_bucket(row["key"]) == index]
            self.assertEqual(source.bucket(index), {"bucket": index, "horizon": 2, "entries": wanted})
        snapshot = source.snapshot(); self.assertEqual(snapshot["root"], levels[0][0]); self.assertEqual(snapshot["keys"], 4)
        self.assertEqual((snapshot["live"], snapshot["tombstones"], snapshot["horizon"]), (3, 1, 2))
        snapshot["root"] = "bad"; self.assertEqual(source.snapshot()["root"], levels[0][0])
        self.assertEqual(source.root(), contract.node_hash(levels[1][0], levels[1][1]))
    def test_merge_counts_validation_and_compare_delete(self):
        source = replica.Replica(); source.put("alpha", "old", 2); source.put("beta", "old", 2)
        result = source.merge((entry("alpha", "new", 3), entry("beta", "older", 1), entry("gamma", "3", 2)))
        self.assertEqual(result, {"applied": 2, "skipped": 1}); self.assertEqual(source.get("alpha")["value"], "new")
        before = source.entries()
        for value in (None, {}, List(before), [entry(), entry()], [{**entry(), "extra": 1}]): refused(self, "malformed_entry", source.merge, value)
        self.assertEqual(source.entries(), before)
        source.put("gamma", "3", 5); self.assertFalse(source.forget("gamma", 4)); self.assertEqual(source.get("gamma")["stamp"], 5)
        self.assertTrue(source.forget("gamma", 5)); self.assertIsNone(source.get("gamma"))
    def test_advance_purges_only_old_tombstones_and_preserves_live(self):
        source = replica.Replica(); source.delete("alpha", 2); source.delete("beta", 5); source.put("gamma", "3", 3)
        self.assertEqual(source.advance(4), 1); self.assertEqual(source.horizon(), 4)
        self.assertIsNone(source.get("alpha")); self.assertEqual(source.get("beta"), entry("beta", None, 5, True))
        self.assertEqual(source.get("gamma"), entry("gamma", "3", 3))
        self.assertEqual(source.snapshot()["keys"], 2); self.assertEqual(source.snapshot()["live"], 1)
        self.assertEqual(source.snapshot()["tombstones"], 1); self.assertEqual(source.advance(4), 0)
        refused(self, "stale", source.put, "alpha", "late", 4); self.assertEqual(source.put("alpha", "late", 5)["stamp"], 5)
        self.assertEqual(source.advance(5), 1); self.assertIsNone(source.get("beta")); self.assertEqual(source.get("alpha")["value"], "late")
        before = source.entries(); self.assertFalse(source.forget("alpha", 4)); self.assertEqual(source.entries(), before)
        self.assertTrue(source.forget("alpha", 5)); refused(self, "stale", source.put, "alpha", "old", 5)
    def test_merge_and_put_capacity_are_atomic(self):
        source = replica.Replica()
        for index in range(contract.MAX_KEYS): source.put(f"k{index}", "v", 1)
        before = source.entries()
        refused(self, "capacity", source.merge, [entry("k0", "new", 2), entry("overflow", "v", 1)])
        self.assertEqual(source.entries(), before); refused(self, "capacity", source.put, "overflow", "v", 1)
        self.assertEqual(source.put("k0", "new", 2)["value"], "new")
        refused(self, "malformed_entry", source.merge, [entry()] * (contract.MAX_KEYS + 1))
class RepairTest(unittest.TestCase):
    def test_complete_spec_example_and_snapshot_totals(self):
        a, b, r = replica.Replica(), replica.Replica(), repair.Repairer()
        self.assertEqual(a.put("alpha", "1", 1), entry()); b.put("alpha", "1", 1)
        self.assertEqual(b.delete("alpha", 4), entry("alpha", None, 4, True)); a.put("beta", "2", 2); b.put("gamma", "3", 3)
        self.assertEqual(r.diff(a, b), [3, 7, 8]); self.assertEqual(r.snapshot(), {"repairs": 0, "rounds": 0, "compared": 0, "buckets": 0, "sent": 0, "forgotten": 0})
        planned = {"to_left": [entry("alpha", None, 4, True)], "to_right": [], "forget_left": [], "forget_right": []}
        self.assertEqual(r.plan(a.bucket(8), b.bucket(8)), planned)
        self.assertEqual(r.repair(a, b), {"converged": True, "rounds": 1, "compared": 20, "buckets": 3, "sent": 3, "forgotten": 0})
        self.assertEqual(a.root(), b.root()); self.assertEqual(b.advance(4), 1); refused(self, "stale", b.put, "alpha", "x", 3)
        self.assertEqual(r.repair(a, b), {"converged": True, "rounds": 1, "compared": 10, "buckets": 1, "sent": 0, "forgotten": 1})
        c = replica.Replica(); c.put("alpha", "1", 1)
        planned = {"to_left": [], "to_right": [], "forget_left": [["alpha", 1]], "forget_right": []}
        self.assertEqual(r.plan(c.bucket(8), b.bucket(8)), planned)
        self.assertEqual(r.repair(c, b), {"converged": True, "rounds": 1, "compared": 20, "buckets": 3, "sent": 2, "forgotten": 1})
        self.assertIsNone(b.get("alpha"))
        self.assertEqual(r.snapshot(), {"repairs": 3, "rounds": 3, "compared": 50, "buckets": 7, "sent": 5, "forgotten": 2})
        totals = r.snapshot(); totals.clear(); self.assertEqual(r.snapshot()["repairs"], 3)
    def test_repairer_validation_plan_reference_and_diff_totals(self):
        invalid(self, [(repair.Repairer, (value,)) for value in (-1, 0, 9, True, Number(1), 1.0, None)])
        left, right = replica.Replica(), replica.Replica(2); left.put("alpha", "1", 1); right.put("beta", "2", 3)
        r = repair.Repairer(); wanted = ref_plan(left.bucket(8), right.bucket(8))
        self.assertEqual(r.plan(left.bucket(8), right.bucket(8)), wanted)
        refused(self, "malformed_bucket", r.plan, left.bucket(8), right.bucket(3))
        refused(self, "malformed_bucket", r.plan, {**left.bucket(8), "extra": 1}, right.bucket(8))
        before = r.snapshot(); self.assertEqual(r.diff(left, right), [3, 8]); self.assertEqual(r.snapshot(), before)
        self.assertEqual(r.diff(left, left), []); self.assertEqual(r.snapshot(), before)
    def test_reference_plan_covers_every_direction_and_detaches(self):
        names = sorted(bucket_keys(8, 6)); r = repair.Repairer()
        left_rows = [entry(names[0], "left", 5), entry(names[1], "old", 1), entry(names[2], "a", 4),
                     entry(names[4], "same", 2), entry(names[5], None, 5, True)]
        right_rows = [entry(names[2], None, 4, True), entry(names[3], "right", 3),
                      entry(names[4], "same", 2), entry(names[5], "live", 5)]
        left, right = contract.encode_bucket(8, 0, left_rows), contract.encode_bucket(8, 2, right_rows)
        wanted = ref_plan(left, right); planned = r.plan(left, right); self.assertEqual(planned, wanted)
        self.assertEqual([row["key"] for row in planned["to_right"]], [names[0], names[5]])
        self.assertEqual([row["key"] for row in planned["to_left"]], [names[2], names[3]])
        self.assertEqual(planned["forget_left"], [[names[1], 1]]); self.assertEqual(planned["forget_right"], [])
        left["entries"][0]["value"] = "changed"; self.assertEqual(planned["to_right"][0]["value"], "left")
        empty = contract.encode_bucket(8, 4, []); old = contract.encode_bucket(8, 0, [entry(names[0], "old", 2)])
        self.assertEqual(r.plan(empty, old), {"to_left": [], "to_right": [], "forget_left": [], "forget_right": [[names[0], 2]]})
        same = r.plan(right, right); self.assertEqual(same, {"to_left": [], "to_right": [], "forget_left": [], "forget_right": []})
        unordered = {**right, "entries": list(reversed(right["entries"]))}
        refused(self, "malformed_bucket", r.plan, unordered, right)
    def test_minimal_descent_and_only_different_bucket_reads(self):
        left, right = replica.Replica(), replica.Replica()
        left.put("alpha", "1", 1); right.put("alpha", "1", 1); right.delete("alpha", 4)
        left.put("beta", "2", 2); right.put("gamma", "3", 3); left.put("delta", "same", 2); right.put("delta", "same", 2)
        comparisons, buckets = ref_comparisons(left.entries(), right.entries()); self.assertEqual(buckets, [3, 7, 8])
        pl, pr = CountingProxy(left), CountingProxy(right); r = repair.Repairer()
        self.assertEqual(r.diff(pl, pr), buckets); self.assertEqual(pl.nodes, comparisons); self.assertEqual(pr.nodes, comparisons)
        self.assertEqual((pl.reads, pr.reads), ([], [])); pl, pr = CountingProxy(left), CountingProxy(right)
        stats = r.repair(pl, pr); self.assertTrue(stats["converged"]); self.assertEqual(stats["rounds"], 1)
        self.assertEqual(stats["compared"], len(comparisons) + 1); self.assertEqual(pl.nodes, comparisons + [(0, 0)])
        self.assertEqual(pr.nodes, comparisons + [(0, 0)]); self.assertEqual(pl.reads, buckets); self.assertEqual(pr.reads, buckets)
    def test_tombstones_purges_and_stale_live_never_resurrect(self):
        stale, purged = replica.Replica(), replica.Replica(); stale.put("alpha", "1", 1)
        purged.put("alpha", "1", 1); purged.delete("alpha", 4); purged.advance(4)
        r = repair.Repairer(); stats = r.repair(stale, purged)
        self.assertTrue(stats["converged"]); self.assertEqual(stats["forgotten"], 1)
        self.assertIsNone(stale.get("alpha")); self.assertIsNone(purged.get("alpha")); self.assertEqual(stale.entries(), [])
        live = replica.Replica(4); live.put("alpha", "new", 5); r.repair(stale, live)
        self.assertEqual(stale.get("alpha")["value"], "new"); self.assertEqual(live.get("alpha")["stamp"], 5)
        self.assertFalse(purged.forget("alpha", 4)); self.assertEqual(purged.horizon(), 4)
    def test_concurrent_bucket_write_handoff_and_round_bound(self):
        left, right = replica.Replica(), replica.Replica(); left.put("alpha", "old", 1); proxy = ConcurrentProxy(right)
        stats = repair.Repairer().repair(left, proxy)
        self.assertTrue(stats["converged"]); self.assertEqual(stats["rounds"], 2); self.assertTrue(proxy.fired)
        self.assertEqual(left.get("alpha"), entry("alpha", "new", 9)); self.assertEqual(right.get("alpha"), left.get("alpha"))
        left, right = replica.Replica(), replica.Replica(); left.put("alpha", "old", 1); proxy = ConcurrentProxy(right)
        bounded = repair.Repairer(1); stats = bounded.repair(left, proxy)
        self.assertEqual(stats, {"converged": False, "rounds": 1, "compared": 18, "buckets": 1, "sent": 1, "forgotten": 0})
        self.assertEqual(left.get("alpha")["value"], "old"); self.assertEqual(right.get("alpha")["value"], "new")
        self.assertTrue(repair.Repairer().repair(left, right)["converged"]); self.assertEqual(left.root(), right.root())
    def test_fault_injection_and_earlier_merges_stay(self):
        left, right = replica.Replica(), replica.Replica(); left.put("alpha", "1", 1)
        refused(self, "malformed_node", repair.Repairer().diff, NodeFault(left, True), right)
        refused(self, "malformed_node", repair.Repairer().diff, NodeFault(left), right)
        refused(self, "malformed_node", repair.Repairer().diff, FlatTree("0" * 64), FlatTree("f" * 64))
        refused(self, "malformed_bucket", repair.Repairer().repair, BucketFault(left, 8, number=3), right)
        refused(self, "malformed_bucket", repair.Repairer().repair, BucketFault(left, 8, malformed=True), right)
        left.put("beta", "2", 2); faulty = BucketFault(right, 8, error=LookupError("bucket")); r = repair.Repairer(); before = r.snapshot()
        with self.assertRaisesRegex(LookupError, "bucket"): r.repair(left, faulty)
        self.assertEqual(right.get("beta"), entry("beta", "2", 2)); self.assertIsNone(right.get("alpha")); self.assertEqual(r.snapshot(), before)
    def test_seeded_multi_replica_convergence_and_advance(self):
        rng = random.Random(20261207); sources = [replica.Replica() for _ in range(3)]; expected = {}; stamp = 0
        keys = [f"k{index}" for index in range(24)]
        for cycle in range(5):
            for _ in range(18):
                stamp += 1; target = rng.choice(sources); key = rng.choice(keys)
                if rng.randrange(4) == 0:
                    target.delete(key, stamp); made = entry(key, None, stamp, True)
                else:
                    value = f"v{cycle}-{stamp}"; target.put(key, value, stamp); made = entry(key, value, stamp)
                current = expected.get(key)
                if current is None or ref_order(made) > ref_order(current): expected[key] = made
            engine = repair.Repairer()
            for left, right in ((0, 1), (1, 2), (0, 1)): self.assertTrue(engine.repair(sources[left], sources[right])["converged"])
            wanted = [expected[key] for key in sorted(expected)]; root = ref_levels(wanted)[0][0]
            for source in sources: self.assertEqual(source.entries(), wanted); self.assertEqual(source.root(), root)
            removed = sum(row["deleted"] and row["stamp"] <= stamp for row in expected.values())
            for source in sources: self.assertEqual(source.advance(stamp), removed)
            expected = {key: row for key, row in expected.items() if not row["deleted"] or row["stamp"] > stamp}
        wanted = ref_merged(*(source.entries() for source in sources)); self.assertEqual(wanted, [expected[key] for key in sorted(expected)])
if __name__ == "__main__":
    unittest.main()
'''
