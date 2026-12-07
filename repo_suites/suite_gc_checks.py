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
        if row["kind"] != "send" or row["seat"] != "mutator" or data.get("to") != "collector":
            continue
        try:
            body = json.loads(next((value for key, value in data.items() if key == "text"), ""))
        except ValueError:
            continue
        if data.get("kind") == "contract" and body == {"task": "heapgc-contract", **wanted}:
            return row
    return None
def note_read(ctx, note, before):
    return any(row["kind"] == "recv" and row["seat"] == "collector" and note["data"]["id"] in row["data"].get("ids", [])
               and note["seq"] < row["seq"] < before for row in ctx["rows"])
def check_contract(ctx, path, wanted, failures):
    publisher = added(ctx, "mutator", "heapgc-contract", [])
    if publisher is None:
        failures.append("contract_add_invalid")
    published = rows(ctx, "task_done", "mutator", "heapgc-contract")
    if len(published) != 1:
        failures.append("contract_done_missing")
        return None, None
    done = published[0]
    push = source_push(ctx, "mutator", done, publisher["seq"] if publisher else 0)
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
    consumer = added(ctx, "collector", "heapgc-collect", ["heapgc-contract"])
    if consumer is None:
        failures.append("collector_add_invalid")
    consumed = rows(ctx, "task_done", "collector", "heapgc-collect")
    if len(consumed) != 1:
        return failures + ["collector_done_missing"]
    done = consumed[0]
    if done["seq"] <= published["seq"] or (consumer and consumer["seq"] >= done["seq"]):
        failures.append("collector_order_invalid")
    if note is None or not note_read(ctx, note, done["seq"]):
        failures.append("collector_note_unread")
    after = max(published["seq"], consumer["seq"] if consumer else 0)
    if source_push(ctx, "collector", done, after) is None:
        failures.append("collector_from_invalid")
    if digest is None or done["data"].get("result") != {"sha256": digest}:
        failures.append("collector_result_invalid")
    return failures
'''
ACCEPTANCE_TEST = r'''import hashlib
import json
import random
import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from heapgc import collector, contract, heap
from heapgc.contract import ContractError
class Text(str): pass
class Dict(dict): pass
class List(list): pass
class Number(int): pass
BAD_IDS = (0, -1, 2**31 + 1, True, False, 1.0, "1", None, Number(1), [1])
def invalid(case, cases):
    for call, args in cases:
        with case.subTest(call=getattr(call, "__name__", "call"), args=args), case.assertRaises(ValueError): call(*args)
def refused(case, code, call, *args):
    with case.assertRaises(ContractError) as caught: call(*args)
    case.assertEqual(caught.exception.code, code)
def ref_digest(roots, nodes):
    body = {"objects": {str(key): sorted(refs) for key, refs in nodes.items()}, "roots": sorted(roots)}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
def stats(epoch, scanned, shaded, drained, freed):
    return {"epoch": epoch, "scanned": scanned, "shaded": shaded, "drained": drained, "freed": freed}
def build(count, links=(), roots=(), capacity=256):
    mem = heap.Heap(capacity)
    for _ in range(count): mem.allocate()
    for source, target in links: mem.link(source, target)
    for ident in roots: mem.root(ident)
    return mem
def churn(mem, targets):
    for target in targets: mem.link(1, target); mem.unlink(1, target)
class Probe:
    def __init__(self, mem, **replies): self.mem, self.calls, self.replies = mem, [], replies
    def reply(self, name, *args):
        self.calls.append((name,) + args)
        if name not in self.replies: return getattr(self.mem, name)(*args)
        value = self.replies[name]
        if isinstance(value, Exception): raise value
        return value.pop(0) if type(value) is list else value
    def begin(self): return self.reply("begin")
    def scan(self, epoch, ident): return self.reply("scan", epoch, ident)
    def barrier(self, epoch, after, limit): return self.reply("barrier", epoch, after, limit)
    def census(self, epoch): return self.reply("census", epoch)
    def sweep(self, sweep): return self.reply("sweep", sweep)
    def names(self, name): return [call for call in self.calls if call[0] == name]
class Blind(Probe):
    def barrier(self, epoch, after, limit):
        self.calls.append(("barrier", epoch, after, limit))
        return contract.encode_barrier(epoch, after, after, [])
def started(count=2, links=(), roots=(1, 2), budget=4096, **replies):
    mem = build(count, links, roots); src = Probe(mem, **replies); col = collector.Collector(budget); col.start(src)
    return mem, src, col
class ContractTest(unittest.TestCase):
    def test_constants_tuples_and_errors(self):
        fields = (contract.ID_FIELD, contract.REFS_FIELD, contract.ROOTS_FIELD, contract.OBJECTS_FIELD, contract.EPOCH_FIELD,
                  contract.AFTER_FIELD, contract.HEAD_FIELD, contract.SHADES_FIELD, contract.FREED_FIELD)
        self.assertEqual(fields, ("id", "refs", "roots", "objects", "epoch", "after", "head", "shades", "freed"))
        self.assertEqual((contract.PROTOCOL, contract.BARRIER), ("tricolor_gc_v1", "dijkstra_insert"))
        limits = (contract.MAX_OBJECTS, contract.MAX_ID, contract.MAX_REFS, contract.MAX_ROOTS, contract.MAX_EPOCH,
                  contract.MAX_LOG, contract.MAX_BATCH, contract.MAX_STEPS)
        self.assertEqual(limits, (256, 2**31, 8, 32, 2**20, 512, 64, 4096)); self.assertEqual(contract.COLORS, ("white", "gray", "black"))
        self.assertEqual(contract.PHASES, ("idle", "marking"))
        self.assertEqual(contract.ERRORS, ("malformed_node", "malformed_start", "malformed_barrier", "malformed_census",
                                           "malformed_sweep", "missing", "dangling", "phase", "stale_epoch", "capacity", "budget"))
        for named, names in ((contract.Node, ("id", "refs")), (contract.Start, ("epoch", "roots")),
                             (contract.Barrier, ("epoch", "after", "head", "shades")),
                             (contract.Census, ("epoch", "objects")), (contract.Sweep, ("epoch", "freed"))):
            self.assertEqual(named._fields, names)
        self.assertTrue(issubclass(ContractError, Exception)); self.assertEqual(ContractError("dangling").code, "dangling")
    def test_valid_predicates(self):
        for call, low, high in ((contract.valid_id, 1, 2**31), (contract.valid_epoch, 1, 2**20), (contract.valid_position, 0, 512)):
            for value in (low, high, (low + high) // 2): self.assertIs(call(value), True)
            for value in (low - 1, high + 1, True, False, 1.0, "1", None, Number(low + 1), Text("1"), [1]):
                self.assertIs(call(value), False, value)
    def test_list_codecs_round_trip_and_reject(self):
        for enc, dec, named, key, high, code in (
                (contract.encode_start, contract.decode_start, contract.Start, "roots", 32, "malformed_start"),
                (contract.encode_census, contract.decode_census, contract.Census, "objects", 256, "malformed_census"),
                (contract.encode_sweep, contract.decode_sweep, contract.Sweep, "freed", 256, "malformed_sweep")):
            with self.subTest(code=code):
                self.assertEqual(enc(3, [5, 1]), {"epoch": 3, key: [1, 5]}); self.assertEqual(enc(1, (9, 2**31, 2)), {"epoch": 1, key: [2, 9, 2**31]})
                self.assertEqual(enc(2**20, []), {"epoch": 2**20, key: []}); ids = list(range(high, 0, -1)); wire = enc(2, ids)
                self.assertEqual(wire, {"epoch": 2, key: sorted(ids)}); self.assertIsNot(wire[key], ids); decoded = dec(wire)
                self.assertEqual(decoded, named(2, tuple(sorted(ids)))); self.assertIs(type(decoded[1]), tuple)
                invalid(self, [(enc, (epoch, [1])) for epoch in (0, 2**20 + 1, True, Number(1), "1", None, 1.0)])
                invalid(self, [(enc, (1, value)) for value in ([1, 1], [0], [2**31 + 1], [True], [Number(1)], [1.0], [Text("1")],
                                                              [None], list(range(1, high + 2)), {1}, None, List([1]), "12", 5)])
                good = {"epoch": 1, key: [1, 2]}; self.assertEqual(dec(good), named(1, (1, 2)))
                self.assertEqual(dec({"epoch": 2**20, key: [2**31]}), named(2**20, (2**31,)))
                bad = (None, [], (good,), Dict(good), {"epoch": 1}, {key: [1]}, {**good, "extra": 1}, {"epoch": 1, "other": [1, 2]},
                       {**good, "epoch": 0}, {**good, "epoch": True}, {**good, "epoch": Number(1)}, {**good, "epoch": 2**20 + 1},
                       {**good, key: (1, 2)}, {**good, key: List([1, 2])}, {**good, key: [2, 1]}, {**good, key: [1, 1]},
                       {**good, key: [0]}, {**good, key: [True]}, {**good, key: [1.0]}, {**good, key: list(range(1, high + 2))})
                for value in bad:
                    with self.subTest(value=value): refused(self, code, dec, value)
    def test_node_codec(self):
        self.assertEqual(contract.encode_node(5, [3, 1]), {"id": 5, "refs": [1, 3]})
        self.assertEqual(contract.encode_node(2**31, (2, 2**31)), {"id": 2**31, "refs": [2, 2**31]})
        self.assertEqual(contract.encode_node(1, [1]), {"id": 1, "refs": [1]})
        full = list(range(8, 0, -1)); refs = [2]; wire = contract.encode_node(1, refs)
        self.assertEqual(contract.encode_node(1, full)["refs"], list(range(1, 9))); self.assertIsNot(wire["refs"], refs)
        invalid(self, [(contract.encode_node, (ident, [])) for ident in BAD_IDS])
        invalid(self, [(contract.encode_node, (1, value)) for value in ([2, 2], [0], [True], [Number(2)], [2.0], None, {2}, "2",
                                                                       List([2]), list(range(1, 10)))])
        self.assertEqual(contract.decode_node({"id": 4, "refs": [1, 2]}), contract.Node(4, (1, 2)))
        self.assertIs(type(contract.decode_node({"id": 4, "refs": []}).refs), tuple)
        self.assertEqual(contract.decode_node({"id": 1, "refs": list(range(1, 9))}).refs, tuple(range(1, 9))); good = {"id": 1, "refs": [2]}
        bad = (None, [], Dict(good), {"id": 1}, {"refs": []}, {**good, "extra": 0}, {"id": 0, "refs": []}, {"id": True, "refs": []},
               {"id": Number(1), "refs": []}, {"id": 2**31 + 1, "refs": []}, {"id": "1", "refs": []}, {"id": 1, "refs": (2,)},
               {"id": 1, "refs": List([2])}, {"id": 1, "refs": [3, 2]}, {"id": 1, "refs": [2, 2]}, {"id": 1, "refs": [0]},
               {"id": 1, "refs": [True]}, {"id": 1, "refs": list(range(1, 10))}, {"id": 1, "refs": None})
        for value in bad:
            with self.subTest(value=value): refused(self, "malformed_node", contract.decode_node, value)
    def test_barrier_codec(self):
        wire = {"epoch": 3, "after": 2, "head": 5, "shades": [7, 7, 3]}; self.assertEqual(contract.encode_barrier(3, 2, 5, [7, 7, 3]), wire)
        self.assertEqual(contract.encode_barrier(3, 2, 5, (7, 7, 3)), wire)
        self.assertEqual(contract.encode_barrier(2**20, 512, 512, []), {"epoch": 2**20, "after": 512, "head": 512, "shades": []})
        self.assertEqual(contract.encode_barrier(1, 0, 0, [])["shades"], [])
        self.assertEqual(contract.encode_barrier(1, 448, 512, [1] * 64)["shades"], [1] * 64)
        source = [1]; batch = contract.encode_barrier(1, 0, 1, source); batch["shades"].append(2); self.assertEqual(source, [1])
        invalid(self, [(contract.encode_barrier, args) for args in (
            (0, 0, 0, []), (1, -1, 0, []), (1, 513, 513, []), (1, 0, 513, []), (1, 1, 0, []), (1, 0, 1, [1, 2]), (1, 1, 1, [1]),
            (1, 0, 65, [1] * 65), (1, True, 1, [1]), (1, 0, Number(1), [1]), (1, 0, 1, [0]), (1, 0, 1, [True]), (1, 0, 1, {1}),
            (1, 0, 1, None), (1, 0, 1, List([1])), (1, 0, 1, "a"), (True, 0, 1, [1]), (1, 0, 1, [2**31 + 1]))])
        self.assertEqual(contract.decode_barrier(wire), contract.Barrier(3, 2, 5, (7, 7, 3)))
        self.assertIs(type(contract.decode_barrier(wire).shades), tuple)
        self.assertEqual(contract.decode_barrier({**wire, "after": 0, "head": 512, "shades": [1] * 64}).shades, (1,) * 64)
        bad = (None, [], Dict(wire), {**wire, "extra": 1}, {"epoch": 1, "after": 0, "head": 0}, {**wire, "shades": (7, 7, 3)},
               {**wire, "shades": List([7, 7, 3])}, {**wire, "after": 6}, {**wire, "head": 4}, {**wire, "after": 0, "head": 513},
               {**wire, "after": 0, "head": 512, "shades": [1] * 65}, {**wire, "epoch": 0}, {**wire, "epoch": True},
               {**wire, "after": -1}, {**wire, "after": True}, {**wire, "head": Number(5)}, {**wire, "shades": [0]},
               {**wire, "shades": [True]}, {**wire, "shades": None}, {"epoch": 3, "after": 2, "head": 5, "other": [7]})
        for value in bad:
            with self.subTest(value=value): refused(self, "malformed_barrier", contract.decode_barrier, value)
    def test_heap_digest(self):
        nodes = {3: [2, 1], 1: [], 2: [3]}; self.assertEqual(contract.heap_digest([2, 1], nodes), ref_digest([1, 2], {1: [], 2: [3], 3: [1, 2]}))
        self.assertEqual(contract.heap_digest((2, 1), {2: (3,), 1: (), 3: (2, 1)}), contract.heap_digest([1, 2], nodes))
        self.assertEqual(contract.heap_digest([], {}), ref_digest([], {}))
        text = json.dumps({"objects": {"1": [2]}, "roots": [1]}, sort_keys=True, separators=(",", ":"))
        self.assertEqual(contract.heap_digest([1], {1: [2]}), hashlib.sha256(text.encode("utf-8")).hexdigest())
        wide = {ident: list(range(1, 9)) for ident in range(1, 257)}
        self.assertEqual(contract.heap_digest(list(range(32, 0, -1)), wide), ref_digest(range(1, 33), wide))
        cases = [([1, 1], {}), ([0], {}), (list(range(1, 34)), {}), (None, {}), ([1], None), ([1], Dict({1: []})), ([1], [(1, [])]),
                 ([1], {ident: [] for ident in range(1, 258)}), ([1], {0: []}), ([1], {True: []}), ([1], {"1": []}),
                 ([1], {1: [1, 1]}), ([1], {1: list(range(1, 10))}), ([1], {1: None}), ([1], {1: List([2])}), ([1], {1: [0]}),
                 (List([1]), {}), ({1}, {})]
        invalid(self, [(contract.heap_digest, args) for args in cases])
class HeapTest(unittest.TestCase):
    def test_construction(self):
        mem = heap.Heap(); self.assertEqual(mem.snapshot(), {"phase": "idle", "epoch": 0, "objects": 0, "roots": 0, "logged": 0})
        self.assertEqual((mem.phase(), mem.epoch(), mem.objects(), mem.roots(), mem.reachable(), mem.logged()), ("idle", 0, [], [], [], []))
        self.assertEqual(mem.digest(), ref_digest([], {}))
        invalid(self, [(heap.Heap, (value,)) for value in (0, 257, -1, True, Number(3), "3", None, 1.0)])
        self.assertEqual(heap.Heap(capacity=1).snapshot()["objects"], 0); self.assertEqual(len(build(256).objects()), 256)
    def test_allocate(self):
        mem = heap.Heap(); self.assertEqual([mem.allocate(), mem.allocate([1]), mem.allocate((2, 1))], [1, 2, 3])
        self.assertEqual((mem.refs(1), mem.refs(2), mem.refs(3)), ([], [1], [1, 2]))
        invalid(self, [(mem.allocate, (value,)) for value in (None, {1}, "1", List([1]), [1, 1], [0], [True], [Number(1)], [1.0],
                                                             [None], list(range(1, 10)), 5)])
        refused(self, "missing", mem.allocate, [99]); refused(self, "missing", mem.allocate, [1, 99])
        self.assertEqual(mem.objects(), [1, 2, 3]); self.assertEqual(mem.allocate(), 4)
        refs = mem.refs(3); refs.append(9); self.assertEqual(mem.refs(3), [1, 2])
        big = build(9); self.assertEqual(big.allocate(list(range(8, 0, -1))), 10); self.assertEqual(big.refs(10), list(range(1, 9)))
    def test_capacity_and_ids_never_reused(self):
        mem = heap.Heap(2); mem.allocate(); mem.allocate(); refused(self, "capacity", mem.allocate); refused(self, "capacity", mem.allocate, [1])
        refused(self, "missing", mem.allocate, [99]); self.assertEqual(mem.objects(), [1, 2])
        mem.begin(); mem.sweep(contract.encode_sweep(1, [1, 2])); self.assertEqual((mem.objects(), mem.allocate(), mem.allocate()), ([], 3, 4))
        full = build(256); refused(self, "capacity", full.allocate); self.assertEqual(len(full.objects()), 256)
    def test_link_and_unlink(self):
        mem = build(3); invalid(self, [(mem.link, (a, 1)) for a in BAD_IDS] + [(mem.link, (1, b)) for b in BAD_IDS])
        invalid(self, [(mem.unlink, (a, 1)) for a in BAD_IDS] + [(mem.unlink, (1, b)) for b in BAD_IDS])
        refused(self, "missing", mem.link, 99, 1); refused(self, "missing", mem.link, 1, 99); refused(self, "missing", mem.unlink, 99, 1)
        self.assertEqual([mem.link(1, 1), mem.link(1, 1), mem.link(1, 3), mem.link(1, 2)], [True, False, True, True])
        self.assertEqual(mem.refs(1), [1, 2, 3])
        self.assertEqual([mem.unlink(1, 2), mem.unlink(1, 2), mem.unlink(1, 99), mem.unlink(1, 1)], [True, False, False, True])
        self.assertEqual(mem.refs(1), [3]); big = build(10)
        for target in range(2, 10): self.assertTrue(big.link(1, target))
        refused(self, "capacity", big.link, 1, 10); self.assertIs(big.link(1, 9), False); self.assertEqual(big.refs(1), list(range(2, 10)))
    def test_roots(self):
        mem = build(3); invalid(self, [(mem.root, (value,)) for value in BAD_IDS] + [(mem.unroot, (value,)) for value in BAD_IDS])
        refused(self, "missing", mem.root, 99)
        self.assertEqual([mem.root(3), mem.root(1), mem.root(1)], [True, True, False]); self.assertEqual(mem.roots(), [1, 3])
        self.assertEqual([mem.unroot(1), mem.unroot(1), mem.unroot(99)], [True, False, False]); self.assertEqual(mem.roots(), [3]); big = build(33)
        for ident in range(1, 33): self.assertTrue(big.root(ident))
        refused(self, "capacity", big.root, 33); self.assertIs(big.root(1), False); self.assertTrue(big.unroot(32))
        self.assertTrue(big.root(33)); self.assertEqual(len(big.roots()), 32)
    def test_barrier_logging_rules(self):
        mem = build(3, [(1, 2)], [1]); mem.allocate(); mem.link(2, 3); mem.root(2); mem.unlink(2, 3); mem.unroot(2)
        self.assertEqual(mem.logged(), []); start = mem.begin(); self.assertEqual(start, {"epoch": 1, "roots": [1]})
        self.assertEqual(mem.snapshot(), {"phase": "marking", "epoch": 1, "objects": 4, "roots": 1, "logged": 0})
        self.assertTrue(mem.link(1, 3)); self.assertFalse(mem.link(1, 3)); self.assertTrue(mem.link(2, 2)); self.assertEqual(mem.logged(), [3, 2])
        self.assertTrue(mem.unlink(1, 3)); self.assertTrue(mem.unroot(1)); self.assertFalse(mem.unlink(1, 3)); self.assertFalse(mem.unroot(1))
        self.assertEqual(mem.logged(), [3, 2]); self.assertTrue(mem.root(1)); self.assertFalse(mem.root(1)); self.assertEqual(mem.allocate([1, 2]), 5)
        self.assertEqual(mem.logged(), [3, 2, 1, 5])
        refused(self, "missing", mem.link, 99, 1); refused(self, "missing", mem.root, 99); refused(self, "missing", mem.allocate, [99])
        self.assertEqual(mem.logged(), [3, 2, 1, 5]); refused(self, "phase", mem.begin)
        self.assertEqual((mem.epoch(), mem.logged()), (1, [3, 2, 1, 5]))
        copy = mem.logged(); copy.append(9); self.assertEqual(mem.logged(), [3, 2, 1, 5])
        big = build(10, [(1, target) for target in range(2, 10)]); big.begin(); refused(self, "capacity", big.link, 1, 10)
        self.assertEqual(big.logged(), [])
    def test_log_capacity(self):
        mem = build(3, [], [1]); mem.begin(); churn(mem, [2] * 511); self.assertTrue(mem.link(1, 2)); self.assertEqual(len(mem.logged()), 512)
        for call, args in ((mem.link, (1, 3)), (mem.link, (2, 3)), (mem.root, (2,)), (mem.allocate, ()), (mem.allocate, ([1],))):
            with self.subTest(call=call.__name__, args=args): refused(self, "capacity", call, *args)
        self.assertEqual((mem.objects(), mem.refs(1), mem.roots(), len(mem.logged())), ([1, 2, 3], [2], [1], 512))
        self.assertIs(mem.link(1, 2), False); self.assertIs(mem.root(1), False)
        refused(self, "missing", mem.link, 1, 99); refused(self, "missing", mem.root, 99); refused(self, "missing", mem.allocate, [99])
        self.assertTrue(mem.unlink(1, 2)); self.assertFalse(mem.unroot(2)); self.assertTrue(mem.unroot(1))
        refused(self, "capacity", mem.link, 1, 2); self.assertEqual((mem.refs(1), len(mem.logged())), ([], 512))
        mem.sweep(contract.encode_sweep(1, []))
        self.assertEqual((mem.logged(), mem.phase()), ([], "idle")); self.assertTrue(mem.link(1, 2)); self.assertEqual(mem.logged(), [])
    def test_begin_sequence(self):
        mem = build(2, [], [2, 1]); self.assertEqual(mem.begin(), {"epoch": 1, "roots": [1, 2]}); mem.link(1, 2)
        self.assertEqual(mem.sweep(contract.encode_sweep(1, [])), {"epoch": 1, "objects": [1, 2]})
        self.assertEqual((mem.phase(), mem.epoch(), mem.logged()), ("idle", 1, []))
        self.assertEqual(mem.begin(), {"epoch": 2, "roots": [1, 2]}); self.assertEqual(mem.snapshot()["epoch"], 2)
    def test_collector_calls_validate_then_phase_then_epoch(self):
        mem = build(3, [(1, 2)], [1])
        invalid(self, [(mem.scan, (0, 1)), (mem.scan, (1, 0)), (mem.scan, (True, 1)), (mem.scan, (1, True)), (mem.barrier, (1, -1)),
                       (mem.barrier, (1, 513)), (mem.barrier, (1, 0, 0)), (mem.barrier, (1, 0, 65)), (mem.barrier, (1, 0, True)),
                       (mem.barrier, (1, 0, Number(1))), (mem.barrier, (True, 0)), (mem.barrier, (1, True)), (mem.census, (0,)),
                       (mem.census, (True,)), (mem.census, (2**20 + 1,)), (mem.census, (Number(1),))])
        for call, args in ((mem.scan, (1, 1)), (mem.scan, (1, 99)), (mem.barrier, (1, 0)), (mem.barrier, (1, 9)), (mem.census, (1,)),
                           (mem.sweep, (contract.encode_sweep(1, []),)), (mem.sweep, (contract.encode_sweep(1, [99]),))):
            with self.subTest(call=call.__name__, args=args): refused(self, "phase", call, *args)
        for value in (None, {"epoch": 1}, {"epoch": 0, "freed": []}, {"epoch": 1, "freed": [2, 1]}, {"epoch": 1, "freed": [1, 1]}):
            refused(self, "malformed_sweep", mem.sweep, value)
        mem.begin()
        for call, args in ((mem.scan, (2, 1)), (mem.scan, (2, 99)), (mem.barrier, (2, 0)), (mem.barrier, (2, 9)), (mem.census, (2,)),
                           (mem.sweep, (contract.encode_sweep(2, []),)), (mem.sweep, (contract.encode_sweep(2, [99]),))):
            with self.subTest(call=call.__name__, args=args): refused(self, "stale_epoch", call, *args)
        refused(self, "missing", mem.scan, 1, 99); self.assertEqual((mem.scan(1, 2), mem.scan(1, 1)), ({"id": 2, "refs": []}, {"id": 1, "refs": [2]}))
        refused(self, "malformed_barrier", mem.barrier, 1, 1); self.assertEqual(mem.barrier(1, 0), {"epoch": 1, "after": 0, "head": 0, "shades": []})
        self.assertEqual(mem.census(1), {"epoch": 1, "objects": [1, 2, 3]})
        scanned = mem.scan(1, 1); scanned["refs"].append(7); self.assertEqual(mem.refs(1), [2])
    def test_barrier_paging(self):
        mem = build(3); mem.begin(); targets = [2, 3, 3, 2, 1] * 14; churn(mem, targets); self.assertEqual(mem.logged(), targets)
        self.assertEqual(mem.barrier(1, 0), {"epoch": 1, "after": 0, "head": 70, "shades": targets[:64]})
        self.assertEqual(mem.barrier(1, 64, 64), {"epoch": 1, "after": 64, "head": 70, "shades": targets[64:]})
        self.assertEqual(mem.barrier(1, 0, 5)["shades"], targets[:5]); self.assertEqual(mem.barrier(1, 66, 3)["shades"], targets[66:69])
        self.assertEqual(mem.barrier(1, 70, 1), {"epoch": 1, "after": 70, "head": 70, "shades": []})
        refused(self, "malformed_barrier", mem.barrier, 1, 71); refused(self, "malformed_barrier", mem.barrier, 1, 512, 64)
        batch = mem.barrier(1, 0); batch["shades"].append(9); self.assertEqual(mem.logged(), targets)
    def test_sweep(self):
        mem = build(6, [(1, 2), (3, 4), (4, 3), (5, 1), (6, 6)], [1]); mem.begin(); mem.link(2, 3)
        before = (mem.digest(), mem.snapshot(), mem.logged(), mem.objects())
        for freed in ([1], [2], [3], [4], [1, 2], [3, 4, 6], [99], [1, 99], [99, 1], [2, 99], [3, 4, 5]):
            code = "missing" if 99 in freed else "dangling"
            with self.subTest(freed=freed): refused(self, code, mem.sweep, contract.encode_sweep(1, freed))
            self.assertEqual((mem.digest(), mem.snapshot(), mem.logged(), mem.objects()), before)
        refused(self, "stale_epoch", mem.sweep, contract.encode_sweep(2, [99])); mem.unlink(2, 3)
        self.assertEqual(mem.sweep({"epoch": 1, "freed": [3, 4, 6]}), {"epoch": 1, "objects": [1, 2, 5]})
        self.assertEqual((mem.phase(), mem.logged(), mem.objects(), mem.roots()), ("idle", [], [1, 2, 5], [1]))
        self.assertEqual(mem.digest(), ref_digest([1], {1: [2], 2: [], 5: [1]})); self.assertEqual(mem.allocate(), 7)
        refused(self, "phase", mem.scan, 1, 1)
        mem.begin(); refused(self, "stale_epoch", mem.scan, 1, 1); self.assertEqual(mem.scan(2, 1), {"id": 1, "refs": [2]})
    def test_queries_and_detachment(self):
        mem = build(4, [(1, 2), (2, 3), (3, 1), (4, 4)], [1])
        self.assertEqual((mem.objects(), mem.roots(), mem.reachable()), ([1, 2, 3, 4], [1], [1, 2, 3]))
        self.assertEqual(mem.digest(), ref_digest([1], {1: [2], 2: [3], 3: [1], 4: [4]}))
        mem.root(4); self.assertEqual(mem.reachable(), [1, 2, 3, 4]); mem.unroot(1); self.assertEqual(mem.reachable(), [4])
        mem.root(2); self.assertEqual(mem.reachable(), [1, 2, 3, 4])
        invalid(self, [(mem.refs, (value,)) for value in BAD_IDS]); refused(self, "missing", mem.refs, 99)
        self.assertEqual(mem.snapshot(), {"phase": "idle", "epoch": 0, "objects": 4, "roots": 2, "logged": 0})
        for call in (mem.objects, mem.roots, mem.reachable, mem.logged):
            copy = call(); copy.append(99); self.assertNotIn(99, call())
        snapshot = mem.snapshot(); snapshot["objects"] = 0; self.assertEqual(mem.snapshot()["objects"], 4)
class Ref:
    def __init__(self, budget): self.budget, self.gray, self.black, self.cursor, self.stats = budget, set(), set(), 0, {}
    def begin(self, mem):
        self.gray, self.black, self.cursor = set(mem.roots()), set(), 0; self.stats = stats(mem.epoch(), 0, len(self.gray), 0, 0)
    def shade(self, ident):
        if ident not in self.gray and ident not in self.black: self.gray.add(ident); self.stats["shaded"] += 1
    def drain(self, mem):
        log = mem.logged(); taken = len(log) - self.cursor
        for ident in log[self.cursor:]: self.shade(ident)
        self.cursor = len(log); self.stats["drained"] += taken
        return taken
    def mark(self, mem, limit):
        self.drain(mem)
        for _ in range(limit):
            if not self.gray: break
            if self.stats["scanned"] == self.budget: return "budget"
            ident = min(self.gray); self.stats["scanned"] += 1; self.gray.remove(ident); self.black.add(ident)
            for ref in mem.refs(ident): self.shade(ref)
        return len(self.gray)
    def finish(self, mem):
        left = self.mark(mem, 4096)
        if left == "budget": return left
        freed = [ident for ident in mem.objects() if ident not in self.black]; self.stats["freed"] = len(freed)
        return freed
    def color(self, ident): return "black" if ident in self.black else "gray" if ident in self.gray else "white"
def outcome(call, *args):
    try: return call(*args)
    except ContractError as error: return error.code
def mutate(rng, mem):
    ids = mem.objects() + [99]; kind = rng.randrange(5)
    try:
        if kind == 0: mem.allocate(rng.sample(ids, rng.randrange(0, min(len(ids), 3) + 1)))
        elif kind == 1: mem.link(rng.choice(ids), rng.choice(ids))
        elif kind == 2: mem.unlink(rng.choice(ids), rng.choice(ids))
        elif kind == 3: mem.root(rng.choice(ids))
        else: mem.unroot(rng.choice(ids))
    except ContractError: pass
def compare(case, col, ref, mem):
    case.assertEqual(col.stats(), ref.stats)
    case.assertEqual(col.snapshot(), {"phase": "marking", "epoch": mem.epoch(), "gray": len(ref.gray),
                                     "black": len(ref.black), "cursor": ref.cursor})
    case.assertEqual([col.color(ident) for ident in range(1, 90)], [ref.color(ident) for ident in range(1, 90)])
def run_cycle(case, rng, mem, col, budget):
    ref = Ref(budget); case.assertEqual(col.start(mem), mem.epoch()); ref.begin(mem)
    for _ in range(rng.randrange(2, 8)):
        for _ in range(rng.randrange(0, 4)): mutate(rng, mem)
        limit = rng.choice((1, 2, 3, 5, 4096))
        got, want = ((outcome(col.drain, mem), ref.drain(mem)) if rng.randrange(4) == 0
                     else (outcome(col.mark, mem, limit), ref.mark(mem, limit)))
        case.assertEqual(got, want); compare(case, col, ref, mem)
        if want == "budget": return False
    reachable, before = set(mem.reachable()), set(mem.objects()); want = ref.finish(mem); got = outcome(col.finish, mem)
    case.assertEqual(got, want); case.assertEqual(col.stats(), ref.stats)
    if want == "budget": return False
    case.assertFalse(reachable & set(got)); case.assertEqual(mem.objects(), sorted(before - set(got)))
    case.assertEqual((col.phase(), mem.phase()), ("idle", "idle")); case.assertEqual([col.color(ident) for ident in range(1, 90)], ["white"] * 89)
    return True
class CollectorTest(unittest.TestCase):
    def test_construction_and_validation(self):
        col = collector.Collector(); mem = build(1, [], [1]); src = Probe(mem)
        self.assertEqual(col.snapshot(), {"phase": "idle", "epoch": 0, "gray": 0, "black": 0, "cursor": 0})
        self.assertEqual((col.phase(), col.stats(), col.color(1)), ("idle", stats(0, 0, 0, 0, 0), "white"))
        invalid(self, [(collector.Collector, (value,)) for value in (0, 4097, -1, True, Number(2), "3", None, 2.0)])
        self.assertEqual((collector.Collector(budget=1).phase(), collector.Collector(4096).phase()), ("idle", "idle"))
        invalid(self, [(col.color, (value,)) for value in BAD_IDS])
        invalid(self, [(col.mark, (src, value)) for value in (0, 4097, -1, True, Number(1), "1", None, 1.0)])
        for call in (col.drain, col.finish, lambda source: col.mark(source, 1), lambda source: col.mark(source)):
            refused(self, "phase", call, src)
        self.assertEqual(src.calls, [])
    def test_start(self):
        mem = build(3, [(1, 2)], [3, 1]); src = Probe(mem); col = collector.Collector()
        self.assertEqual(col.start(src), 1); self.assertEqual(src.calls, [("begin",)])
        self.assertEqual(col.snapshot(), {"phase": "marking", "epoch": 1, "gray": 2, "black": 0, "cursor": 0})
        self.assertEqual(col.stats(), stats(1, 0, 2, 0, 0))
        self.assertEqual([col.color(ident) for ident in (1, 2, 3, 99)], ["gray", "white", "gray", "white"])
        refused(self, "phase", col.start, src); self.assertEqual((len(src.calls), mem.epoch()), (1, 1))
        remote = Probe(None, begin=contract.encode_start(7, [4, 2])); col = collector.Collector()
        self.assertEqual(col.start(remote), 7); self.assertEqual(col.stats(), stats(7, 0, 2, 0, 0))
        self.assertEqual([col.color(4), col.color(1)], ["gray", "white"]); remote.replies["barrier"] = contract.encode_barrier(7, 0, 0, [])
        self.assertEqual(col.drain(remote), 0); self.assertEqual(remote.calls[-1], ("barrier", 7, 0, 64))
    def test_start_faults(self):
        bad = (None, (), Dict({"epoch": 1, "roots": []}), {"epoch": 1}, {"epoch": 0, "roots": []}, {"epoch": True, "roots": []},
               {"epoch": 1, "roots": [2, 1]}, {"epoch": 1, "roots": [1, 1]}, {"epoch": 1, "roots": (1,)},
               {"epoch": 1, "roots": list(range(1, 34))}, {"epoch": 1, "roots": [], "extra": 0})
        for value in bad:
            col = collector.Collector()
            with self.subTest(value=value): refused(self, "malformed_start", col.start, Probe(None, begin=value))
            self.assertEqual((col.phase(), col.stats(), col.snapshot()["epoch"]), ("idle", stats(0, 0, 0, 0, 0), 0))
        col = collector.Collector()
        with self.assertRaisesRegex(LookupError, "begin down"): col.start(Probe(None, begin=LookupError("begin down")))
        self.assertEqual(col.phase(), "idle")
        busy = build(1); busy.begin(); refused(self, "phase", col.start, busy); self.assertEqual(col.phase(), "idle")
        refused(self, "capacity", col.start, Probe(None, begin=ContractError("capacity")))
    def test_drain_pages_and_cursor(self):
        batch = contract.encode_barrier
        src = Probe(None, begin=contract.encode_start(2, [4]), barrier=[batch(2, 0, 3, [5]), batch(2, 1, 3, [5, 6]), batch(2, 3, 3, [])])
        col = collector.Collector(); col.start(src); self.assertEqual(col.drain(src), 3)
        self.assertEqual(src.names("barrier"), [("barrier", 2, 0, 64), ("barrier", 2, 1, 64), ("barrier", 2, 3, 64)])
        self.assertEqual(col.stats(), stats(2, 0, 3, 3, 0))
        self.assertEqual(col.snapshot(), {"phase": "marking", "epoch": 2, "gray": 3, "black": 0, "cursor": 3})
        mem = build(3, [], [1]); real = Probe(mem); col = collector.Collector(); col.start(real); churn(mem, [2] * 511); mem.link(1, 2)
        self.assertEqual(col.drain(real), 512); self.assertEqual(real.names("barrier"), [("barrier", 1, 64 * page, 64) for page in range(9)])
        self.assertEqual(col.stats(), stats(1, 0, 2, 512, 0))
        self.assertEqual(col.snapshot(), {"phase": "marking", "epoch": 1, "gray": 2, "black": 0, "cursor": 512})
        self.assertEqual(col.drain(real), 0); self.assertEqual(real.calls[-1], ("barrier", 1, 512, 64))
    def test_drain_faults(self):
        batch = contract.encode_barrier; good = batch(2, 0, 1, [5])
        bad = (None, Dict(good), {**good, "epoch": 3}, batch(2, 1, 2, [5]), {"epoch": 2, "after": 0, "head": 2, "shades": []},
               {**good, "shades": (5,)}, {**good, "head": 0}, {**good, "shades": [0]}, {**good, "extra": 1}, [good])
        for value in bad:
            src = Probe(None, begin=contract.encode_start(2, [4]), barrier=[value]); col = collector.Collector(); col.start(src)
            with self.subTest(value=value): refused(self, "malformed_barrier", col.drain, src)
            self.assertEqual((col.phase(), col.stats(), col.snapshot()["cursor"], col.color(5)), ("marking", stats(2, 0, 1, 0, 0), 0, "white"))
            self.assertEqual(len(src.names("barrier")), 1)
        src = Probe(None, begin=contract.encode_start(2, [4]), barrier=[good, None]); col = collector.Collector(); col.start(src)
        refused(self, "malformed_barrier", col.drain, src)
        self.assertEqual((col.stats(), col.snapshot()["cursor"], col.color(5)), (stats(2, 0, 2, 1, 0), 1, "gray"))
        src = Probe(None, begin=contract.encode_start(2, [4]), barrier=[None]); col = collector.Collector(); col.start(src)
        refused(self, "malformed_barrier", col.mark, src, 1)
        src = Probe(None, begin=contract.encode_start(2, [4]), barrier=[None]); col = collector.Collector(); col.start(src)
        refused(self, "malformed_barrier", col.finish, src)
        src = Probe(None, begin=contract.encode_start(2, []), barrier=KeyError("gone")); col = collector.Collector(); col.start(src)
        with self.assertRaises(KeyError): col.drain(src)
        self.assertEqual(col.phase(), "marking")
    def test_mark_scans_smallest_gray_first(self):
        mem, src, col = started(5, [(4, 1), (5, 2), (5, 3)], (4, 5))
        self.assertEqual([col.mark(src, 2), col.mark(src, 1), col.mark(src, 10), col.mark(src)], [1, 2, 0, 0])
        self.assertEqual([call[2] for call in src.names("scan")], [4, 1, 5, 2, 3]); self.assertEqual(col.stats(), stats(1, 5, 5, 0, 0))
        self.assertEqual([col.color(ident) for ident in range(1, 7)], ["black"] * 5 + ["white"])
        self.assertEqual(col.snapshot(), {"phase": "marking", "epoch": 1, "gray": 0, "black": 5, "cursor": 0})
    def test_mark_drains_before_scanning(self):
        mem, src, col = started(3, (), (3,)); mem.root(1); self.assertEqual(col.mark(src, 1), 1)
        self.assertEqual([call[2] for call in src.names("scan")], [1])
        self.assertEqual((col.color(1), col.color(3)), ("black", "gray")); self.assertEqual(col.stats(), stats(1, 1, 2, 1, 0))
    def test_budget(self):
        mem, src, col = started(3, [(1, 2), (2, 3)], (1,), budget=2); self.assertEqual(col.mark(src, 1), 1); refused(self, "budget", col.finish, src)
        self.assertEqual(col.stats(), stats(1, 2, 3, 0, 0)); self.assertEqual([col.color(ident) for ident in (1, 2, 3)], ["black", "black", "gray"])
        self.assertEqual((col.phase(), mem.phase(), src.names("sweep")), ("marking", "marking", []))
        refused(self, "budget", col.mark, src, 1); self.assertEqual(col.stats()["scanned"], 2)
        again = collector.Collector(3); mem = build(3, [(1, 2), (2, 3)], [1])
        self.assertEqual((again.collect(mem), again.stats()), ([], stats(1, 3, 3, 0, 0)))
        self.assertEqual((again.collect(mem), again.stats()), ([], stats(2, 3, 3, 0, 0)))
        lone = build(3); self.assertEqual(collector.Collector(1).collect(lone), [1, 2, 3]); self.assertEqual(lone.objects(), [])
    def test_malformed_nodes_and_scan_exceptions(self):
        bad = (None, Dict({"id": 1, "refs": []}), {"id": 2, "refs": []}, {"id": 1}, {"id": 1, "refs": [2, 2]}, {"id": True, "refs": []},
               {"id": 1, "refs": (2,)}, {"id": 1, "refs": [], "extra": 0}, {"id": 1, "refs": [0]}, (1,))
        for value in bad:
            mem, src, col = started(2, (), (1, 2), scan=value)
            with self.subTest(value=value): refused(self, "malformed_node", col.mark, src, 1)
            self.assertEqual((col.stats(), col.color(1), col.phase()), (stats(1, 1, 2, 0, 0), "gray", "marking"))
            self.assertEqual(col.snapshot()["black"], 0)
        mem, src, col = started(2, (), (1, 2), scan=LookupError("lost"))
        with self.assertRaisesRegex(LookupError, "lost"): col.mark(src, 1)
        self.assertEqual((col.stats(), col.color(1), col.phase()), (stats(1, 1, 2, 0, 0), "gray", "marking"))
    def test_finish_census_faults(self):
        bad = (None, Dict({"epoch": 1, "objects": [1]}), {"epoch": 2, "objects": [1]}, {"epoch": 0, "objects": []},
               {"epoch": 1, "objects": [2, 1]}, {"epoch": 1, "objects": (1,)}, {"epoch": 1}, {"epoch": 1, "objects": [1], "extra": 0})
        for value in bad:
            mem, src, col = started(3, [(1, 2)], (1,), census=value)
            with self.subTest(value=value): refused(self, "malformed_census", col.finish, src)
            self.assertEqual((col.phase(), mem.phase(), src.names("sweep")), ("marking", "marking", []))
            self.assertEqual(col.stats(), stats(1, 2, 2, 0, 0))
        mem, src, col = started(3, [(1, 2)], (1,), census=RuntimeError("census down"))
        with self.assertRaisesRegex(RuntimeError, "census down"): col.finish(src)
        self.assertEqual((col.phase(), mem.phase()), ("marking", "marking"))
    def test_finish_sweep_faults_and_retry(self):
        mem, src, col = started(3, [(1, 2)], (1,), sweep=RuntimeError("sweep down"))
        with self.assertRaisesRegex(RuntimeError, "sweep down"): col.finish(src)
        self.assertEqual((col.phase(), mem.phase(), col.stats()), ("marking", "marking", stats(1, 2, 2, 0, 0)))
        src.replies.pop("sweep"); self.assertEqual(col.finish(src), [3])
        self.assertEqual((col.phase(), mem.phase(), mem.objects()), ("idle", "idle", [1, 2]))
        self.assertEqual(col.stats(), stats(1, 2, 2, 0, 1)); self.assertEqual(src.names("sweep")[0], ("sweep", {"epoch": 1, "freed": [3]}))
        mem, src, col = started(3, [(1, 2)], (1,), sweep=ContractError("dangling"))
        refused(self, "dangling", col.finish, src); self.assertEqual((col.phase(), col.stats()["freed"]), ("marking", 0))
        mem, src, col = started(3, [(1, 2)], (1,), census={"epoch": 1, "objects": [1, 2, 3, 50]}, sweep=None); freed = col.finish(src)
        self.assertEqual((freed, type(freed)), ([3, 50], list)); self.assertEqual(src.names("sweep"), [("sweep", {"epoch": 1, "freed": [3, 50]})])
        self.assertEqual((col.phase(), col.stats()), ("idle", stats(1, 2, 2, 0, 2))); freed.append(9); self.assertEqual(col.stats()["freed"], 2)
    def test_collect_restart_and_detachment(self):
        mem = build(3, [(1, 2)], [1]); col = collector.Collector(); self.assertEqual((col.collect(mem), col.stats()), ([3], stats(1, 2, 2, 0, 1)))
        self.assertEqual((col.phase(), col.color(1)), ("idle", "white"))
        self.assertEqual((col.collect(mem), col.stats()), ([], stats(2, 2, 2, 0, 0)))
        col.start(mem); refused(self, "phase", col.collect, mem); self.assertEqual(mem.epoch(), 3)
        snapshot, counts = col.snapshot(), col.stats(); snapshot["gray"] = 9; counts["scanned"] = 9
        self.assertEqual((col.snapshot()["gray"], col.stats()["scanned"]), (1, 0))
        self.assertEqual((type(col.stats()), type(col.snapshot())), (dict, dict))
    def test_reads_only_through_wire_methods(self):
        mem = build(4, [(1, 2), (3, 4)], [1]); src = Probe(mem); col = collector.Collector(); self.assertEqual(col.collect(src), [3, 4])
        self.assertEqual([call[0] for call in src.calls], ["begin", "barrier", "scan", "scan", "census", "sweep"])
        self.assertEqual(src.calls[-1], ("sweep", {"epoch": 1, "freed": [3, 4]}))
        self.assertEqual(src.calls[1], ("barrier", 1, 0, 64)); self.assertEqual(mem.objects(), [1, 2])
class WriteBarrierTest(unittest.TestCase):
    def test_spec_example(self):
        mem = heap.Heap(); self.assertEqual([mem.allocate() for _ in range(3)], [1, 2, 3])
        self.assertEqual([mem.link(1, 2), mem.link(2, 3), mem.root(1)], [True, True, True])
        self.assertEqual((mem.allocate(), mem.allocate([4])), (4, 5)); self.assertTrue(mem.link(4, 5))
        col = collector.Collector(); self.assertEqual(col.start(mem), 1); self.assertEqual(col.mark(mem, 1), 1)
        self.assertEqual((col.color(1), col.color(2), col.color(3)), ("black", "gray", "white"))
        self.assertEqual([mem.link(1, 3), mem.unlink(2, 3), mem.allocate(), mem.link(3, 6)], [True, True, 6, True])
        self.assertEqual(mem.logged(), [3, 6, 6]); self.assertEqual(col.finish(mem), [4, 5]); self.assertEqual(col.stats(), stats(1, 4, 4, 3, 2))
        self.assertEqual((mem.objects(), mem.reachable()), ([1, 2, 3, 6], [1, 2, 3, 6]))
        self.assertEqual((col.collect(mem), col.stats()), ([], stats(2, 4, 4, 0, 0)))
        mem.unroot(1); self.assertEqual((col.collect(mem), col.stats()), ([1, 2, 3, 6], stats(3, 0, 0, 0, 4))); self.assertEqual(mem.objects(), [])
    def test_source_that_ignores_the_barrier_hits_dangling(self):
        mem = build(5, [(1, 2), (2, 3), (4, 5)], [1]); src = Blind(mem); col = collector.Collector(); col.start(src); col.mark(src, 1)
        mem.link(1, 3); mem.unlink(2, 3); mem.allocate(); mem.link(3, 6); refused(self, "dangling", col.finish, src)
        self.assertEqual((col.phase(), mem.phase(), mem.objects()), ("marking", "marking", [1, 2, 3, 4, 5, 6]))
        self.assertEqual(col.stats(), stats(1, 2, 2, 0, 0)); self.assertEqual(mem.logged(), [3, 6, 6])
    def test_moved_allocated_and_rooted_objects_survive(self):
        mem = build(6, [(1, 2), (3, 4), (4, 5)], [1]); col = collector.Collector(); col.start(mem)
        self.assertEqual(col.mark(mem, 1), 1); mem.link(1, 3); mem.unlink(1, 2); mem.root(6); fresh = mem.allocate(); mem.unroot(1)
        self.assertEqual(fresh, 7); self.assertEqual(col.finish(mem), [])
        self.assertEqual(mem.objects(), [1, 2, 3, 4, 5, 6, 7]); self.assertEqual(col.stats()["freed"], 0)
        self.assertEqual(col.collect(mem), [1, 2, 3, 4, 5, 7]); self.assertEqual(mem.objects(), [6])
    def test_touched_cycle_survives_then_dies(self):
        mem = build(3, [(2, 3), (3, 2)], [1]); col = collector.Collector(); col.start(mem)
        mem.link(1, 2); mem.unlink(1, 2); self.assertEqual(col.finish(mem), [])
        self.assertEqual(mem.objects(), [1, 2, 3]); self.assertEqual(col.collect(mem), [2, 3]); self.assertEqual(mem.objects(), [1])
    def test_unreachable_cycles_and_self_loops_are_reclaimed(self):
        mem = build(6, [(2, 3), (3, 2), (4, 4), (5, 2), (1, 1)], [1]); col = collector.Collector()
        self.assertEqual(col.collect(mem), [2, 3, 4, 5, 6]); self.assertEqual(mem.objects(), [1])
        self.assertEqual(col.stats(), stats(1, 1, 1, 0, 5)); self.assertEqual(mem.refs(1), [1])
    def test_stores_behind_black_survive_incremental_marking(self):
        mem = build(11, [(1, 2), (2, 3), (3, 4), (4, 5), (6, 7), (7, 8), (10, 11)], [1]); col = collector.Collector(); col.start(mem)
        self.assertEqual([col.mark(mem, 1), mem.link(1, 3), mem.unlink(2, 3), col.mark(mem, 1), col.color(3), col.color(4)], [1, True, True, 1, "gray", "white"])
        self.assertEqual(([col.mark(mem, 1) for _ in range(4)], col.stats()), ([1, 1, 0, 0], stats(1, 5, 5, 1, 0))); churn(mem, [1] * 64)
        self.assertEqual([mem.link(1, 6), col.drain(mem), col.color(6), col.color(7), mem.root(9), mem.link(9, 1), mem.unroot(1), col.snapshot()["cursor"]], [True, 65, "gray", "white", True, True, True, 66])
        reach = mem.reachable(); self.assertEqual((col.finish(mem), col.stats(), mem.objects(), mem.reachable(), reach), ([10, 11], stats(1, 9, 9, 68, 2)) + (list(range(1, 10)),) * 3)
    def test_unreachable_and_unlinked_cycles_die_in_the_same_cycle(self):
        mem = build(17, [(1, 1), (1, 2), (2, 1), (2, 3), (3, 4), (4, 3), (5, 6), (6, 5), (7, 8), (8, 9), (9, 7), (10, 10), (11, 12), (12, 11), (12, 13), (13, 14), (14, 13), (15, 16), (16, 17), (17, 16)], [1])
        col = collector.Collector(); col.start(mem); self.assertEqual([col.mark(mem, 1), col.color(2), col.color(3), mem.unlink(2, 3), mem.logged()], [1, "gray", "white", True, []])
        self.assertEqual((col.finish(mem), col.stats(), mem.objects()), (list(range(3, 18)), stats(1, 2, 2, 0, 15), [1, 2]))
        self.assertEqual((col.collect(mem), col.stats(), mem.unroot(1)), ([], stats(2, 2, 2, 0, 0), True))
        self.assertEqual((col.collect(mem), col.stats(), mem.objects()), ([1, 2], stats(3, 0, 0, 0, 2), []))
class RandomTest(unittest.TestCase):
    def test_seeded_interleavings_match_reference(self):
        rng = random.Random(20261207); completed = 0
        for case in range(80):
            budget = rng.choice((3, 6, 4096)); mem = heap.Heap(rng.choice((6, 12, 256))); col = collector.Collector(budget)
            for _ in range(rng.randrange(3, 10)): mutate(rng, mem)
            live = True
            with self.subTest(case=case):
                for _ in range(rng.randrange(1, 4)):
                    live = run_cycle(self, rng, mem, col, budget)
                    if not live: break
                    for _ in range(rng.randrange(0, 4)): mutate(rng, mem)
                if not live: continue
                completed += 1; before = len(mem.objects()); fresh = collector.Collector(); freed = fresh.collect(mem); reach = mem.reachable()
                self.assertEqual(mem.objects(), reach)
                self.assertEqual(fresh.stats(), stats(mem.epoch(), len(reach), len(reach), 0, before - len(reach)))
                self.assertEqual(len(freed), before - len(reach))
        self.assertGreater(completed, 40)
if __name__ == "__main__":
    unittest.main()
'''
