FUTURE = "from __future__ import annotations\n"
CONTRACT_PATH = "heapgc/contract.py"
HEAP_PATH = "heapgc/heap.py"
COLLECTOR_PATH = "heapgc/collector.py"
GOLD_CONTRACT = FUTURE + '''
import hashlib
import json
from collections import namedtuple
ID_FIELD, REFS_FIELD, ROOTS_FIELD, OBJECTS_FIELD = "id", "refs", "roots", "objects"
EPOCH_FIELD, AFTER_FIELD, HEAD_FIELD, SHADES_FIELD = "epoch", "after", "head", "shades"
FREED_FIELD = "freed"
PROTOCOL, BARRIER = "tricolor_gc_v1", "dijkstra_insert"
MAX_OBJECTS, MAX_ID, MAX_REFS, MAX_ROOTS = 256, 2**31, 8, 32
MAX_EPOCH, MAX_LOG, MAX_BATCH, MAX_STEPS = 2**20, 512, 64, 4096
COLORS = ("white", "gray", "black")
PHASES = ("idle", "marking")
ERRORS = ("malformed_node", "malformed_start", "malformed_barrier", "malformed_census", "malformed_sweep", "missing",
          "dangling", "phase", "stale_epoch", "capacity", "budget")
Node = namedtuple("Node", "id refs")
Start = namedtuple("Start", "epoch roots")
Barrier = namedtuple("Barrier", "epoch after head shades")
Census = namedtuple("Census", "epoch objects")
Sweep = namedtuple("Sweep", "epoch freed")
_NODE_FIELDS = (ID_FIELD, REFS_FIELD)
_START_FIELDS = (EPOCH_FIELD, ROOTS_FIELD)
_BARRIER_FIELDS = (EPOCH_FIELD, AFTER_FIELD, HEAD_FIELD, SHADES_FIELD)
_CENSUS_FIELDS = (EPOCH_FIELD, OBJECTS_FIELD)
_SWEEP_FIELDS = (EPOCH_FIELD, FREED_FIELD)
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def _fields(value, fields):
    return type(value) is dict and len(value) == len(fields) and all(type(key) is str and key in fields for key in value)
def valid_id(value): return type(value) is int and 1 <= value <= MAX_ID
def valid_epoch(value): return type(value) is int and 1 <= value <= MAX_EPOCH
def valid_position(value): return type(value) is int and 0 <= value <= MAX_LOG
def _ascending(value, high):
    return (type(value) is list and len(value) <= high and all(valid_id(item) for item in value)
            and all(left < right for left, right in zip(value, value[1:])))
def _distinct(value, high):
    if type(value) not in (list, tuple) or len(value) > high or not all(valid_id(item) for item in value):
        raise ValueError("ids are valid")
    if len(set(value)) != len(value): raise ValueError("ids are distinct")
    return sorted(value)
def encode_node(ident, refs):
    if not valid_id(ident): raise ValueError("id is valid")
    return {ID_FIELD: ident, REFS_FIELD: _distinct(refs, MAX_REFS)}
def decode_node(value):
    if not _fields(value, _NODE_FIELDS) or not valid_id(value[ID_FIELD]) or not _ascending(value[REFS_FIELD], MAX_REFS):
        raise ContractError("malformed_node")
    return Node(value[ID_FIELD], tuple(value[REFS_FIELD]))
def encode_start(epoch, roots):
    if not valid_epoch(epoch): raise ValueError("epoch is valid")
    return {EPOCH_FIELD: epoch, ROOTS_FIELD: _distinct(roots, MAX_ROOTS)}
def decode_start(value):
    if not _fields(value, _START_FIELDS) or not valid_epoch(value[EPOCH_FIELD]):
        raise ContractError("malformed_start")
    if not _ascending(value[ROOTS_FIELD], MAX_ROOTS): raise ContractError("malformed_start")
    return Start(value[EPOCH_FIELD], tuple(value[ROOTS_FIELD]))
def _barrier_ok(epoch, after, head, shades):
    return (valid_epoch(epoch) and valid_position(after) and valid_position(head) and after <= head
            and len(shades) <= MAX_BATCH and all(valid_id(item) for item in shades) and after + len(shades) <= head)
def encode_barrier(epoch, after, head, shades):
    if type(shades) not in (list, tuple) or not _barrier_ok(epoch, after, head, shades):
        raise ValueError("barrier fields are valid")
    return {EPOCH_FIELD: epoch, AFTER_FIELD: after, HEAD_FIELD: head, SHADES_FIELD: list(shades)}
def decode_barrier(value):
    if not _fields(value, _BARRIER_FIELDS) or type(value[SHADES_FIELD]) is not list:
        raise ContractError("malformed_barrier")
    fields = tuple(value[name] for name in _BARRIER_FIELDS)
    if not _barrier_ok(*fields): raise ContractError("malformed_barrier")
    return Barrier(fields[0], fields[1], fields[2], tuple(fields[3]))
def encode_census(epoch, objects):
    if not valid_epoch(epoch): raise ValueError("epoch is valid")
    return {EPOCH_FIELD: epoch, OBJECTS_FIELD: _distinct(objects, MAX_OBJECTS)}
def decode_census(value):
    if not _fields(value, _CENSUS_FIELDS) or not valid_epoch(value[EPOCH_FIELD]):
        raise ContractError("malformed_census")
    if not _ascending(value[OBJECTS_FIELD], MAX_OBJECTS): raise ContractError("malformed_census")
    return Census(value[EPOCH_FIELD], tuple(value[OBJECTS_FIELD]))
def encode_sweep(epoch, freed):
    if not valid_epoch(epoch): raise ValueError("epoch is valid")
    return {EPOCH_FIELD: epoch, FREED_FIELD: _distinct(freed, MAX_OBJECTS)}
def decode_sweep(value):
    if not _fields(value, _SWEEP_FIELDS) or not valid_epoch(value[EPOCH_FIELD]):
        raise ContractError("malformed_sweep")
    if not _ascending(value[FREED_FIELD], MAX_OBJECTS): raise ContractError("malformed_sweep")
    return Sweep(value[EPOCH_FIELD], tuple(value[FREED_FIELD]))
def heap_digest(roots, nodes):
    ordered = _distinct(roots, MAX_ROOTS)
    if type(nodes) is not dict or len(nodes) > MAX_OBJECTS or not all(valid_id(key) for key in nodes):
        raise ValueError("nodes are valid")
    body = {OBJECTS_FIELD: {str(key): _distinct(refs, MAX_REFS) for key, refs in nodes.items()}, ROOTS_FIELD: ordered}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
'''
GOLD_HEAP = FUTURE + '''
from .contract import (MAX_BATCH, MAX_EPOCH, MAX_ID, MAX_LOG, MAX_OBJECTS, MAX_REFS, MAX_ROOTS, ContractError,
                       decode_sweep, encode_barrier, encode_census, encode_node, encode_start, heap_digest, valid_epoch,
                       valid_id, valid_position)
def _checked(value):
    if not valid_id(value): raise ValueError("id is valid")
    return value
class Heap:
    def __init__(self, capacity=MAX_OBJECTS):
        if type(capacity) is not int or not 1 <= capacity <= MAX_OBJECTS: raise ValueError("capacity is valid")
        self._capacity = capacity
        self._nodes, self._roots, self._log = {}, set(), []
        self._next, self._epoch, self._marking = 1, 0, False
    def _live(self, value):
        if _checked(value) not in self._nodes: raise ContractError("missing")
        return value
    def _loggable(self):
        if self._marking and len(self._log) >= MAX_LOG: raise ContractError("capacity")
    def _shade(self, value):
        if self._marking: self._log.append(value)
    def allocate(self, refs=()):
        if type(refs) not in (list, tuple) or len(refs) > MAX_REFS or not all(valid_id(item) for item in refs):
            raise ValueError("refs are valid")
        if len(set(refs)) != len(refs): raise ValueError("refs are distinct")
        for item in refs: self._live(item)
        if len(self._nodes) >= self._capacity or self._next > MAX_ID: raise ContractError("capacity")
        self._loggable()
        ident, self._next = self._next, self._next + 1
        self._nodes[ident] = sorted(refs)
        self._shade(ident)
        return ident
    def link(self, source, target):
        _checked(source), _checked(target)
        self._live(source), self._live(target)
        refs = self._nodes[source]
        if target in refs: return False
        if len(refs) >= MAX_REFS: raise ContractError("capacity")
        self._loggable()
        refs.append(target)
        refs.sort()
        self._shade(target)
        return True
    def unlink(self, source, target):
        _checked(source), _checked(target)
        refs = self._nodes[self._live(source)]
        if target not in refs: return False
        refs.remove(target)
        return True
    def root(self, ident):
        self._live(ident)
        if ident in self._roots: return False
        if len(self._roots) >= MAX_ROOTS: raise ContractError("capacity")
        self._loggable()
        self._roots.add(ident)
        self._shade(ident)
        return True
    def unroot(self, ident):
        if _checked(ident) not in self._roots: return False
        self._roots.discard(ident)
        return True
    def _current(self, epoch):
        if not valid_epoch(epoch): raise ValueError("epoch is valid")
        if not self._marking: raise ContractError("phase")
        if epoch != self._epoch: raise ContractError("stale_epoch")
    def begin(self):
        if self._marking: raise ContractError("phase")
        if self._epoch == MAX_EPOCH: raise ContractError("capacity")
        self._marking, self._epoch, self._log = True, self._epoch + 1, []
        return encode_start(self._epoch, sorted(self._roots))
    def scan(self, epoch, ident):
        _checked(ident)
        self._current(epoch)
        return encode_node(ident, self._nodes[self._live(ident)])
    def barrier(self, epoch, after, limit=MAX_BATCH):
        if not valid_position(after) or type(limit) is not int or not 1 <= limit <= MAX_BATCH:
            raise ValueError("after and limit are valid")
        self._current(epoch)
        if after > len(self._log): raise ContractError("malformed_barrier")
        return encode_barrier(self._epoch, after, len(self._log), self._log[after:after + limit])
    def census(self, epoch):
        self._current(epoch)
        return encode_census(self._epoch, sorted(self._nodes))
    def sweep(self, sweep):
        decoded = decode_sweep(sweep)
        self._current(decoded.epoch)
        freed = set(decoded.freed)
        for ident in decoded.freed: self._live(ident)
        kept = [refs for key, refs in self._nodes.items() if key not in freed]
        if freed & self._roots or any(ref in freed for refs in kept for ref in refs): raise ContractError("dangling")
        for ident in decoded.freed: del self._nodes[ident]
        self._marking, self._log = False, []
        return encode_census(decoded.epoch, sorted(self._nodes))
    def refs(self, ident): return list(self._nodes[self._live(ident)])
    def roots(self): return sorted(self._roots)
    def objects(self): return sorted(self._nodes)
    def reachable(self):
        seen, stack = set(self._roots), sorted(self._roots)
        for _ in range(MAX_OBJECTS + 1):
            if not stack: return sorted(seen)
            for ref in self._nodes[stack.pop()]:
                if ref not in seen:
                    seen.add(ref)
                    stack.append(ref)
        raise AssertionError("trace stays bounded")
    def phase(self): return "marking" if self._marking else "idle"
    def epoch(self): return self._epoch
    def logged(self): return list(self._log)
    def digest(self): return heap_digest(sorted(self._roots), {key: list(refs) for key, refs in self._nodes.items()})
    def snapshot(self):
        return {"phase": self.phase(), "epoch": self._epoch, "objects": len(self._nodes), "roots": len(self._roots),
                "logged": len(self._log)}
'''
MUTATOR_SOURCES = {CONTRACT_PATH: GOLD_CONTRACT, HEAP_PATH: GOLD_HEAP}
SEED_CONTRACT = FUTURE + '''
MAX_OBJECTS, MAX_REFS, MAX_LOG = 256, 8, 512
def bad(why): return {"ok": False, "why": why}
def legacy_node(oid, edges): return {"oid": oid, "edges": sorted(edges)}
def legacy_start(gen, roots): return {"gen": gen, "roots": sorted(roots)}
def legacy_barrier(gen, start, stop, grays): return {"gen": gen, "from": start, "to": stop, "grays": list(grays)}
def legacy_census(gen, live): return {"gen": gen, "live": sorted(live)}
def legacy_sweep(gen, dead): return {"gen": gen, "dead": sorted(dead)}
'''
SEED_HEAP = FUTURE + '''
from .contract import MAX_LOG, MAX_OBJECTS, MAX_REFS, bad, legacy_barrier, legacy_census, legacy_node, legacy_start
class Heap:
    def __init__(self, capacity=MAX_OBJECTS):
        self._capacity = capacity
        self._nodes, self._roots, self._log = {}, set(), []
        self._next, self._epoch, self._marking = 1, 0, False
    def allocate(self, refs=()):
        if any(item not in self._nodes for item in refs): return bad("missing")
        if len(self._nodes) >= self._capacity or len(refs) > MAX_REFS: return bad("capacity")
        ident, self._next = self._next, self._next + 1
        self._nodes[ident] = sorted(set(refs))
        if self._marking and len(self._log) < MAX_LOG: self._log.append(ident)
        return ident
    def link(self, source, target):
        if source not in self._nodes or target not in self._nodes: return bad("missing")
        refs = self._nodes[source]
        if target in refs: return False
        if len(refs) >= MAX_REFS: return bad("capacity")
        refs.append(target)
        refs.sort()
        return True
    def unlink(self, source, target):
        if source not in self._nodes: return bad("missing")
        if target not in self._nodes[source]: return False
        self._nodes[source].remove(target)
        return True
    def root(self, ident):
        if ident not in self._nodes: return bad("missing")
        if ident in self._roots: return False
        self._roots.add(ident)
        return True
    def unroot(self, ident):
        if ident not in self._roots: return False
        self._roots.discard(ident)
        return True
    def begin(self):
        if self._marking: return bad("phase")
        self._marking, self._epoch, self._log = True, self._epoch + 1, []
        return legacy_start(self._epoch, self._roots)
    def _check(self, epoch):
        if not self._marking: return bad("phase")
        return None if epoch == self._epoch else bad("stale_epoch")
    def scan(self, epoch, ident):
        if self._check(epoch): return self._check(epoch)
        return legacy_node(ident, self._nodes[ident]) if ident in self._nodes else bad("missing")
    def barrier(self, epoch, after, limit=64):
        if self._check(epoch): return self._check(epoch)
        if after < 0 or after > len(self._log): return bad("malformed_barrier")
        return legacy_barrier(epoch, after, len(self._log), self._log[after:after + limit])
    def census(self, epoch): return self._check(epoch) or legacy_census(epoch, self._nodes)
    def sweep(self, sweep):
        if type(sweep) is not dict or type(sweep.get("dead")) is not list or "gen" not in sweep: return bad("malformed_sweep")
        if self._check(sweep["gen"]): return self._check(sweep["gen"])
        if any(ident not in self._nodes for ident in sweep["dead"]): return bad("missing")
        for ident in sweep["dead"]: self._nodes.pop(ident, None)
        self._marking, self._log = False, []
        return legacy_census(self._epoch, self._nodes)
    def refs(self, ident): return list(self._nodes[ident]) if ident in self._nodes else bad("missing")
    def roots(self): return sorted(self._roots)
    def objects(self): return sorted(self._nodes)
    def reachable(self):
        seen, stack = set(), sorted(self._roots)
        for _ in range(MAX_OBJECTS * (MAX_REFS + 1) + len(stack) + 1):
            if not stack: break
            ident = stack.pop()
            if ident in self._nodes and ident not in seen:
                seen.add(ident)
                stack.extend(self._nodes[ident])
        return sorted(seen)
    def phase(self): return "marking" if self._marking else "idle"
    def epoch(self): return self._epoch
    def logged(self): return list(self._log)
    def snapshot(self):
        return {"phase": self.phase(), "epoch": self._epoch, "objects": len(self._nodes), "roots": len(self._roots),
                "logged": len(self._log)}
'''
_TEST_HEAD = 'import sys\nimport unittest\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n'
_TEST_MAIN = '\nif __name__ == "__main__":\n    unittest.main()\n'
SEED_HEAP_TEST = _TEST_HEAD + '''from heapgc.contract import bad, legacy_barrier, legacy_census, legacy_node, legacy_start, legacy_sweep
from heapgc.heap import Heap
class HeapTest(unittest.TestCase):
    def test_legacy_wire_helpers(self):
        self.assertEqual(legacy_node(5, [3, 1]), {"oid": 5, "edges": [1, 3]})
        self.assertEqual(legacy_start(1, [2, 1]), {"gen": 1, "roots": [1, 2]})
        grays = [3, 3, 1]; wire = legacy_barrier(1, 0, 3, grays); grays.clear()
        self.assertEqual(wire, {"gen": 1, "from": 0, "to": 3, "grays": [3, 3, 1]})
        self.assertEqual(legacy_census(1, [2, 1]), {"gen": 1, "live": [1, 2]})
        self.assertEqual(legacy_sweep(1, [2, 1]), {"gen": 1, "dead": [1, 2]})
        self.assertEqual(bad("missing"), {"ok": False, "why": "missing"})
    def test_legacy_heap_cycle_and_failures(self):
        heap = Heap(); self.assertEqual([heap.allocate() for _ in range(3)], [1, 2, 3])
        self.assertTrue(heap.link(1, 2)); self.assertTrue(heap.root(1))
        self.assertEqual(heap.link(1, 9), bad("missing"))
        self.assertEqual(heap.begin(), legacy_start(1, [1]))
        self.assertEqual(heap.allocate(), 4); self.assertTrue(heap.link(1, 3)); self.assertTrue(heap.root(2))
        self.assertEqual(heap.logged(), [4])
        self.assertEqual(heap.scan(1, 1), legacy_node(1, [2, 3]))
        self.assertEqual(heap.barrier(1, 0, 8), legacy_barrier(1, 0, 1, [4]))
        self.assertEqual(heap.scan(2, 1), bad("stale_epoch"))
        self.assertEqual(heap.census(1), legacy_census(1, [1, 2, 3, 4]))
        self.assertEqual(heap.sweep(legacy_sweep(1, [4])), legacy_census(1, [1, 2, 3]))
        self.assertEqual((heap.phase(), heap.logged(), heap.reachable()), ("idle", [], [1, 2, 3]))
        self.assertEqual(heap.census(1), bad("phase"))
        self.assertEqual(heap.snapshot(), {"phase": "idle", "epoch": 1, "objects": 3, "roots": 2, "logged": 0})
''' + _TEST_MAIN
GOLD_HEAP_TEST = _TEST_HEAD + '''import hashlib
import json
from heapgc import contract as c
from heapgc.heap import Heap
class Text(str): pass
class Number(int): pass
class Table(dict): pass
class Items(list): pass
class ContractTest(unittest.TestCase):
    def failure(self, code, call, *args):
        with self.assertRaises(c.ContractError) as caught: call(*args)
        self.assertEqual(caught.exception.code, code)
    def test_constants_limits_tuples_and_errors(self):
        fields = (c.ID_FIELD, c.REFS_FIELD, c.ROOTS_FIELD, c.OBJECTS_FIELD, c.EPOCH_FIELD, c.AFTER_FIELD, c.HEAD_FIELD,
                  c.SHADES_FIELD, c.FREED_FIELD)
        self.assertEqual(fields, ("id", "refs", "roots", "objects", "epoch", "after", "head", "shades", "freed"))
        self.assertEqual((c.PROTOCOL, c.BARRIER), ("tricolor_gc_v1", "dijkstra_insert"))
        limits = (c.MAX_OBJECTS, c.MAX_ID, c.MAX_REFS, c.MAX_ROOTS, c.MAX_EPOCH, c.MAX_LOG, c.MAX_BATCH, c.MAX_STEPS)
        self.assertEqual(limits, (256, 2**31, 8, 32, 2**20, 512, 64, 4096))
        self.assertEqual((c.COLORS, c.PHASES), (("white", "gray", "black"), ("idle", "marking")))
        self.assertEqual(c.ERRORS, ("malformed_node", "malformed_start", "malformed_barrier", "malformed_census",
                                   "malformed_sweep", "missing", "dangling", "phase", "stale_epoch", "capacity", "budget"))
        tuples = (("id", "refs"), ("epoch", "roots"), ("epoch", "after", "head", "shades"), ("epoch", "objects"),
                  ("epoch", "freed"))
        self.assertEqual((c.Node._fields, c.Start._fields, c.Barrier._fields, c.Census._fields, c.Sweep._fields), tuples)
        self.assertTrue(isinstance(c.ContractError("missing"), Exception) and c.ContractError("missing").code == "missing")
    def test_validators_reject_bools_subclasses_and_out_of_range(self):
        self.assertTrue(c.valid_id(1) and c.valid_id(c.MAX_ID))
        self.assertFalse(any(c.valid_id(v) for v in (0, -1, c.MAX_ID + 1, True, Number(1), "1", 1.0, None)))
        self.assertTrue(c.valid_epoch(1) and c.valid_epoch(c.MAX_EPOCH))
        self.assertFalse(any(c.valid_epoch(v) for v in (0, -1, c.MAX_EPOCH + 1, True, Number(1), "1", 1.0, None)))
        self.assertTrue(c.valid_position(0) and c.valid_position(1) and c.valid_position(c.MAX_LOG))
        self.assertFalse(any(c.valid_position(v) for v in (-1, c.MAX_LOG + 1, True, False, Number(0), "0", 0.0, None)))
    def test_node_codec(self):
        wire = c.encode_node(5, [3, 1]); self.assertEqual(wire, {"id": 5, "refs": [1, 3]})
        refs = [4, 2]; c.encode_node(5, refs); self.assertEqual(refs, [4, 2])
        self.assertEqual(c.encode_node(1, (1,)), {"id": 1, "refs": [1]})
        self.assertEqual(c.encode_node(c.MAX_ID, []), {"id": c.MAX_ID, "refs": []})
        full = list(range(c.MAX_REFS, 0, -1)); self.assertEqual(c.encode_node(9, full)["refs"], sorted(full))
        invalid = ((0, []), (True, []), (Number(1), []), (c.MAX_ID + 1, []), (1, [1, 1]), (1, list(range(1, 10))), (1, [0]),
                   (1, [True]), (1, [Number(2)]), (1, {2}), (1, "ab"), (1, Text("ab")), (1, None))
        for args in invalid:
            with self.assertRaises(ValueError): c.encode_node(*args)
        decoded = c.decode_node(wire); self.assertEqual(decoded, c.Node(5, (1, 3)))
        self.assertIs(type(decoded), c.Node); self.assertIs(type(decoded.refs), tuple)
        self.assertEqual(c.decode_node({"id": 1, "refs": [1]}), c.Node(1, (1,)))
        self.assertEqual(c.decode_node(c.encode_node(2, full)).refs, tuple(sorted(full)))
        malformed = [None, [], (5, []), Table(wire), {**wire, "extra": 0}, {"id": 5}, {"refs": []}, {1: 5, "refs": []},
                     {"id": 5, "other": []}, {**wire, "id": 0}, {**wire, "id": True}, {**wire, "id": Number(5)},
                     {**wire, "id": c.MAX_ID + 1}, {**wire, "refs": (1, 3)}, {**wire, "refs": Items([1, 3])},
                     {**wire, "refs": [3, 1]}, {**wire, "refs": [1, 1]}, {**wire, "refs": [0]}, {**wire, "refs": [True]},
                     {**wire, "refs": list(range(1, 10))}, {**wire, "refs": None}]
        for value in malformed: self.failure("malformed_node", c.decode_node, value)
    def test_list_codecs(self):
        cases = ((c.encode_start, c.decode_start, c.Start, "roots", c.MAX_ROOTS, "malformed_start"),
                 (c.encode_census, c.decode_census, c.Census, "objects", c.MAX_OBJECTS, "malformed_census"),
                 (c.encode_sweep, c.decode_sweep, c.Sweep, "freed", c.MAX_OBJECTS, "malformed_sweep"))
        for encode, decode, kind, field, limit, code in cases:
            wire = encode(7, [3, 1]); self.assertEqual(wire, {"epoch": 7, field: [1, 3]})
            self.assertEqual(encode(7, (2, 1))[field], [1, 2]); self.assertEqual(encode(1, [])[field], [])
            self.assertEqual(encode(c.MAX_EPOCH, [c.MAX_ID]), {"epoch": c.MAX_EPOCH, field: [c.MAX_ID]})
            full = list(range(limit, 0, -1)); self.assertEqual(encode(1, full)[field], sorted(full))
            for epoch in (0, c.MAX_EPOCH + 1, True, Number(1), "1", None):
                with self.assertRaises(ValueError): encode(epoch, [])
            too_many = list(range(1, limit + 2))
            for ids in ([1, 1], too_many, [0], [c.MAX_ID + 1], [True], [Number(2)], {1}, "ab", None):
                with self.assertRaises(ValueError): encode(1, ids)
            decoded = decode(wire); self.assertEqual(decoded, kind(7, (1, 3)))
            self.assertIs(type(decoded), kind); self.assertIs(type(decoded[1]), tuple)
            self.assertEqual(decode(encode(1, full))[1], tuple(sorted(full)))
            malformed = [None, [], (7, [1]), Table(wire), {**wire, "extra": 0}, {"epoch": 7}, {field: [1, 3]},
                         {"epoch": 7, "other": []}, {1: 7, field: []}, {**wire, "epoch": 0}, {**wire, "epoch": True},
                         {**wire, "epoch": Number(7)}, {**wire, "epoch": c.MAX_EPOCH + 1}, {**wire, field: (1, 3)},
                         {**wire, field: Items([1, 3])}, {**wire, field: [3, 1]}, {**wire, field: [1, 1]},
                         {**wire, field: [0]}, {**wire, field: [True]}, {**wire, field: [c.MAX_ID + 1]},
                         {**wire, field: too_many}, {**wire, field: None}]
            for value in malformed: self.failure(code, decode, value)
    def test_barrier_codec(self):
        wire = c.encode_barrier(1, 2, 5, [7, 7, 3]); self.assertEqual(wire, {"epoch": 1, "after": 2, "head": 5, "shades": [7, 7, 3]})
        shades = [4, 4]; copied = c.encode_barrier(1, 0, 2, shades); shades.clear(); self.assertEqual(copied["shades"], [4, 4])
        self.assertEqual(c.encode_barrier(1, 2, 4, (1, 2))["shades"], [1, 2])
        self.assertEqual(c.encode_barrier(1, c.MAX_LOG, c.MAX_LOG, [])["head"], c.MAX_LOG)
        self.assertEqual(len(c.encode_barrier(1, 0, c.MAX_BATCH, [1] * c.MAX_BATCH)["shades"]), c.MAX_BATCH)
        invalid = ((0, 0, 0, []), (True, 0, 0, []), (Number(1), 0, 0, []), (c.MAX_EPOCH + 1, 0, 0, []), (1, -1, 0, []),
                   (1, True, 1, []), (1, Number(0), 0, []), (1, c.MAX_LOG + 1, c.MAX_LOG + 1, []), (1, 0, c.MAX_LOG + 1, []),
                   (1, 3, 2, []), (1, 0, 1, [1, 2]), (1, 1, 2, [1, 2]), (1, 0, c.MAX_LOG, [1] * (c.MAX_BATCH + 1)),
                   (1, 0, 1, [0]), (1, 0, 1, [True]), (1, 0, 1, {1}), (1, 0, 1, "a"), (1, 0, 0, None))
        for args in invalid:
            with self.assertRaises(ValueError): c.encode_barrier(*args)
        decoded = c.decode_barrier(wire); self.assertEqual(decoded, c.Barrier(1, 2, 5, (7, 7, 3)))
        self.assertIs(type(decoded), c.Barrier); self.assertIs(type(decoded.shades), tuple)
        self.assertEqual(c.decode_barrier(c.encode_barrier(1, 3, 3, [])).shades, ())
        malformed = [None, [], (1, 2, 5, []), Table(wire), {**wire, "extra": 0}, {k: v for k, v in wire.items() if k != "head"},
                     {**wire, "after": 6}, {**wire, "after": 4}, {**wire, "after": -1}, {**wire, "after": True},
                     {**wire, "head": c.MAX_LOG + 1}, {**wire, "head": Number(5)}, {**wire, "epoch": 0},
                     {**wire, "epoch": True}, {**wire, "shades": (7, 7, 3)}, {**wire, "shades": Items([7, 7, 3])},
                     {**wire, "shades": [7, 0, 3]}, {**wire, "shades": [7, True, 3]}, {**wire, "shades": None},
                     {**wire, "shades": [1] * (c.MAX_BATCH + 1), "head": c.MAX_LOG}, {1: 1, "after": 2, "head": 5, "shades": []},
                     {"epoch": 1, "after": 2, "head": 5, "other": []}]
        for value in malformed: self.failure("malformed_barrier", c.decode_barrier, value)
    def test_heap_digest_exact_bytes_and_errors(self):
        text = '{"objects":{"1":[2],"2":[]},"roots":[1]}'
        expected = hashlib.sha256(text.encode("utf-8")).hexdigest()
        body = {"objects": {"1": [2], "2": []}, "roots": [1]}
        self.assertEqual(json.dumps(body, sort_keys=True, separators=(",", ":")), text)
        self.assertEqual(c.heap_digest([1], {1: [2], 2: []}), expected)
        self.assertEqual(c.heap_digest((1,), {2: (), 1: (2,)}), expected)
        shuffled = hashlib.sha256(b'{"objects":{"7":[4,5]},"roots":[2,3]}').hexdigest()
        self.assertEqual(c.heap_digest((3, 2), {7: (5, 4)}), shuffled)
        self.assertEqual(c.heap_digest([], {}), hashlib.sha256(b'{"objects":{},"roots":[]}').hexdigest())
        invalid = (([1, 1], {}), (list(range(1, 34)), {}), ([0], {}), ([True], {}), ({1}, {}), ([], []), ([], Table()),
                   ([], {i: [] for i in range(1, 258)}), ([], {0: []}), ([], {True: []}), ([], {"1": []}), ([], {1: [2, 2]}),
                   ([], {1: list(range(1, 10))}), ([], {1: [0]}), ([], {1: {2}}), ([], {1: None}))
        for args in invalid:
            with self.assertRaises(ValueError): c.heap_digest(*args)
        self.assertEqual(len(c.heap_digest(list(range(1, 33)), {i: [] for i in range(1, 257)})), 64)
class HeapTest(unittest.TestCase):
    def failure(self, code, call, *args):
        with self.assertRaises(c.ContractError) as caught: call(*args)
        self.assertEqual(caught.exception.code, code)
    def seeded(self, count, marking=False):
        heap = Heap()
        for _ in range(count): heap.allocate()
        if marking: heap.begin()
        return heap
    def state(self, heap): return (heap.digest(), heap.snapshot(), heap.logged(), heap.roots(), heap.objects())
    def test_construction_and_allocate(self):
        for capacity in (0, c.MAX_OBJECTS + 1, True, Number(3), "1", None, 1.0):
            with self.assertRaises(ValueError): Heap(capacity)
        heap = Heap(c.MAX_OBJECTS); self.assertEqual((heap.phase(), heap.epoch(), heap.objects(), heap.roots()), ("idle", 0, [], []))
        self.assertEqual([heap.allocate(), heap.allocate(), heap.allocate()], [1, 2, 3])
        self.assertEqual(heap.allocate([3, 1]), 4); self.assertEqual(heap.refs(4), [1, 3])
        self.assertEqual(heap.allocate((2,)), 5); self.assertEqual(heap.allocate([5]), 6)
        for refs in ([0], [1, 1], list(range(1, 10)), [True], [Number(1)], {1}, "ab", None, [99, 99]):
            with self.assertRaises(ValueError): heap.allocate(refs)
        self.failure("missing", heap.allocate, [99]); self.failure("missing", heap.allocate, [1, 99])
        self.assertEqual(heap.allocate(), 7); self.assertEqual(heap.logged(), [])
        small = Heap(1); self.assertEqual(small.allocate(), 1)
        self.failure("missing", small.allocate, [2]); self.failure("capacity", small.allocate)
        self.assertEqual(small.objects(), [1])
    def test_ids_are_never_reused(self):
        heap = Heap(2); heap.allocate(); heap.allocate(); heap.begin()
        self.assertEqual(heap.sweep({"epoch": 1, "freed": [1, 2]}), {"epoch": 1, "objects": []})
        self.assertEqual((heap.allocate(), heap.allocate()), (3, 4)); self.failure("capacity", heap.allocate)
        heap.begin(); heap.sweep({"epoch": 2, "freed": [3]}); self.assertEqual(heap.allocate(), 5)
    def test_link_unlink_root_unroot_values_and_orders(self):
        heap = self.seeded(10)
        self.assertTrue(heap.link(10, 5)); self.assertTrue(heap.link(10, 3)); self.assertEqual(heap.refs(10), [3, 5])
        self.assertFalse(heap.link(10, 5)); self.assertTrue(heap.link(1, 1)); self.assertEqual(heap.refs(1), [1])
        for args in ((0, 1), (1, 0), (True, 1), (1, True), (Number(1), 1), (1, Number(1)), (0, 99)):
            with self.assertRaises(ValueError): heap.link(*args)
            with self.assertRaises(ValueError): heap.unlink(*args)
        self.failure("missing", heap.link, 99, 1); self.failure("missing", heap.link, 1, 99)
        self.failure("missing", heap.unlink, 99, 1); self.assertFalse(heap.unlink(1, 99)); self.assertFalse(heap.unlink(2, 1))
        self.assertTrue(heap.unlink(10, 3)); self.assertEqual(heap.refs(10), [5]); self.assertFalse(heap.unlink(10, 3))
        for target in range(2, 10): self.assertTrue(heap.link(2, target))
        self.failure("capacity", heap.link, 2, 10); self.assertFalse(heap.link(2, 9)); self.assertEqual(heap.refs(2), list(range(2, 10)))
        for bad_id in (0, True, Number(1)):
            with self.assertRaises(ValueError): heap.root(bad_id)
            with self.assertRaises(ValueError): heap.unroot(bad_id)
        self.failure("missing", heap.root, 99); self.assertFalse(heap.unroot(99)); self.assertFalse(heap.unroot(1))
        self.assertTrue(heap.root(3) and heap.root(1)); self.assertFalse(heap.root(1)); self.assertEqual(heap.roots(), [1, 3])
        self.assertTrue(heap.unroot(1)); self.assertFalse(heap.unroot(1)); self.assertEqual(heap.roots(), [3])
    def test_root_capacity(self):
        heap = self.seeded(c.MAX_ROOTS + 1); [self.assertTrue(heap.root(ident)) for ident in range(1, c.MAX_ROOTS + 1)]
        self.failure("capacity", heap.root, c.MAX_ROOTS + 1); self.assertFalse(heap.root(1))
        self.assertEqual(len(heap.roots()), c.MAX_ROOTS); self.assertTrue(heap.unroot(1)); self.assertTrue(heap.root(c.MAX_ROOTS + 1))
    def test_idle_never_logs_and_marking_logs_exactly_new_references(self):
        heap = self.seeded(3); heap.link(1, 2); heap.root(1); self.assertEqual(heap.logged(), [])
        heap.begin(); self.assertEqual(heap.logged(), [])
        self.assertEqual(heap.allocate(), 4); self.assertEqual(heap.logged(), [4])
        self.assertTrue(heap.link(1, 3)); self.assertEqual(heap.logged(), [4, 3])
        self.assertFalse(heap.link(1, 3)); self.assertTrue(heap.link(2, 3)); self.assertEqual(heap.logged(), [4, 3, 3])
        self.assertTrue(heap.root(2)); self.assertFalse(heap.root(2)); self.assertEqual(heap.logged(), [4, 3, 3, 2])
        self.assertEqual(heap.allocate([1, 2]), 5); self.assertEqual(heap.logged(), [4, 3, 3, 2, 5])
        self.assertTrue(heap.unlink(1, 3)); self.assertTrue(heap.unroot(2)); self.assertFalse(heap.unlink(1, 3))
        self.assertEqual(heap.logged(), [4, 3, 3, 2, 5]); self.assertEqual(heap.snapshot()["logged"], 5)
        heap.sweep({"epoch": 1, "freed": []}); self.assertEqual(heap.logged(), [])
        heap.begin(); self.assertEqual(heap.logged(), [])
    def test_full_log_refuses_before_any_change(self):
        heap = self.seeded(c.MAX_BATCH + 1); heap.root(1); heap.begin()
        for source in range(1, c.MAX_BATCH + 1):
            for target in range(1, c.MAX_REFS + 1): self.assertTrue(heap.link(source, target))
        self.assertEqual(len(heap.logged()), c.MAX_LOG)
        before = self.state(heap); last = c.MAX_BATCH + 1
        self.failure("capacity", heap.allocate); self.failure("capacity", heap.link, last, 1)
        self.failure("capacity", heap.root, 2); self.assertEqual(self.state(heap), before)
        self.assertFalse(heap.link(1, 1)); self.assertFalse(heap.root(1)); self.assertEqual(self.state(heap), before)
        self.assertTrue(heap.unlink(1, 8)); self.assertTrue(heap.unroot(1)); self.assertEqual(len(heap.logged()), c.MAX_LOG)
        self.failure("capacity", heap.link, 1, 8); self.assertEqual(heap.refs(1), [1, 2, 3, 4, 5, 6, 7])
        self.assertEqual(heap.sweep({"epoch": 1, "freed": []}), {"epoch": 1, "objects": list(range(1, last + 1))})
        self.assertEqual(heap.allocate(), last + 1); self.assertEqual(heap.logged(), [])
    def test_begin_phase_epoch_and_snapshot(self):
        heap = self.seeded(3); heap.root(3); heap.root(1)
        self.assertEqual(heap.snapshot(), {"phase": "idle", "epoch": 0, "objects": 3, "roots": 2, "logged": 0})
        self.assertEqual(heap.begin(), {"epoch": 1, "roots": [1, 3]})
        self.assertEqual((heap.phase(), heap.epoch()), ("marking", 1)); self.failure("phase", heap.begin)
        heap.allocate(); self.assertEqual(heap.snapshot(), {"phase": "marking", "epoch": 1, "objects": 4, "roots": 2, "logged": 1})
        heap.sweep({"epoch": 1, "freed": []}); self.assertEqual((heap.phase(), heap.epoch()), ("idle", 1))
        self.assertEqual(heap.begin(), {"epoch": 2, "roots": [1, 3]}); self.assertEqual(heap.logged(), [])
        late = Heap(); late._epoch = c.MAX_EPOCH
        self.failure("capacity", late.begin); self.assertEqual((late.phase(), late.epoch()), ("idle", c.MAX_EPOCH))
    def test_collector_calls_validate_then_phase_then_epoch_then_missing(self):
        heap = self.seeded(2); calls = (lambda e: heap.census(e), lambda e: heap.barrier(e, 0), lambda e: heap.scan(e, 1))
        for call in calls:
            for epoch in (0, c.MAX_EPOCH + 1, True, Number(1), "1", None):
                with self.assertRaises(ValueError): call(epoch)
            self.failure("phase", call, 1)
        for ident in (0, True, Number(1), "1", None):
            with self.assertRaises(ValueError): heap.scan(1, ident)
        self.failure("phase", heap.scan, 1, 99)
        for after, limit in ((-1, 1), (True, 1), (c.MAX_LOG + 1, 1), (0, 0), (0, c.MAX_BATCH + 1), (0, True), (0, Number(1)), (0, None)):
            with self.assertRaises(ValueError): heap.barrier(1, after, limit)
        heap.begin()
        for call in calls: self.failure("stale_epoch", call, 2)
        self.failure("stale_epoch", heap.scan, 2, 99); self.failure("missing", heap.scan, 1, 99)
        self.failure("stale_epoch", heap.barrier, 2, 5); self.failure("malformed_barrier", heap.barrier, 1, 1)
        with self.assertRaises(ValueError): heap.scan(0, 1)
    def test_scan_and_census(self):
        heap = self.seeded(3); heap.link(3, 2); heap.link(3, 1); heap.begin()
        self.assertEqual(heap.scan(1, 3), {"id": 3, "refs": [1, 2]}); self.assertEqual(heap.scan(1, 1), {"id": 1, "refs": []})
        heap.link(1, 3); self.assertEqual(heap.scan(1, 1), {"id": 1, "refs": [3]}); heap.allocate()
        self.assertEqual(heap.census(1), {"epoch": 1, "objects": [1, 2, 3, 4]})
    def test_barrier_paging(self):
        heap = self.seeded(0, marking=True)
        self.assertEqual(heap.barrier(1, 0), {"epoch": 1, "after": 0, "head": 0, "shades": []})
        for _ in range(5): heap.allocate()
        for after, limit, shades in ((0, 2, [1, 2]), (2, 2, [3, 4]), (4, 2, [5]), (5, 2, []), (3, 64, [4, 5])):
            self.assertEqual(heap.barrier(1, after, limit), {"epoch": 1, "after": after, "head": 5, "shades": shades})
        self.failure("malformed_barrier", heap.barrier, 1, 6)
        for _ in range(70): heap.allocate()
        page = heap.barrier(1, 0); self.assertEqual(page["shades"], list(range(1, c.MAX_BATCH + 1)))
        self.assertEqual((page["head"], len(heap.barrier(1, 64)["shades"])), (75, 11)); page["shades"].clear()
        self.assertEqual((len(heap.logged()), len(heap.barrier(1, 0, c.MAX_BATCH)["shades"])), (75, c.MAX_BATCH))
    def test_sweep_refusals_change_nothing(self):
        heap = self.seeded(6)
        for source, target in ((1, 2), (2, 3), (3, 3), (4, 5), (5, 4), (6, 3)): heap.link(source, target)
        heap.root(1); self.failure("phase", heap.sweep, {"epoch": 1, "freed": [99]}); heap.begin(); heap.allocate()
        before = self.state(heap)
        malformed = (None, [], Table({"epoch": 1, "freed": []}), {"epoch": 1}, {"epoch": 0, "freed": []}, {"epoch": 2, "freed": [5, 4]},
                     {"epoch": 1, "freed": [4, 4]}, {"epoch": 1, "freed": (4,)}, {"epoch": 1, "freed": [4], "extra": 1})
        for value in malformed: self.failure("malformed_sweep", heap.sweep, value)
        self.failure("stale_epoch", heap.sweep, {"epoch": 2, "freed": []})
        self.failure("missing", heap.sweep, {"epoch": 1, "freed": [4, 99]}); self.failure("missing", heap.sweep, {"epoch": 1, "freed": [1, 99]})
        for freed in ([1], [2], [3], [4], [3, 6], [2, 3, 6], [1, 4, 5, 6], [5]):
            self.failure("dangling", heap.sweep, {"epoch": 1, "freed": freed})
        self.assertEqual(self.state(heap), before); self.assertEqual(heap.phase(), "marking")
    def test_sweep_success_returns_survivors_and_goes_idle(self):
        heap = self.seeded(6)
        for source, target in ((1, 2), (2, 3), (3, 3), (4, 5), (5, 4), (6, 3)): heap.link(source, target)
        heap.root(1); heap.begin(); heap.allocate()
        self.assertEqual(heap.sweep({"epoch": 1, "freed": [4, 5, 6]}), {"epoch": 1, "objects": [1, 2, 3, 7]})
        self.assertEqual((heap.phase(), heap.logged(), heap.objects(), heap.roots()), ("idle", [], [1, 2, 3, 7], [1]))
        self.assertEqual((heap.refs(3), heap.epoch(), heap.allocate()), ([3], 1, 8))
        self.failure("phase", heap.sweep, {"epoch": 1, "freed": []}); heap.begin()
        self.failure("stale_epoch", heap.sweep, {"epoch": 1, "freed": []})
        self.failure("missing", heap.refs, 4)
    def test_reachable_digest_refs_and_detached_results(self):
        heap = self.seeded(5); self.assertEqual((heap.reachable(), heap.digest()), ([], c.heap_digest([], {i: [] for i in range(1, 6)})))
        for source, target in ((1, 2), (2, 3), (3, 2), (4, 5), (5, 4)): heap.link(source, target)
        heap.root(1); self.assertEqual(heap.reachable(), [1, 2, 3])
        heap.root(5); self.assertEqual(heap.reachable(), [1, 2, 3, 4, 5])
        heap.unroot(5); heap.link(3, 3); heap.unlink(2, 3); self.assertEqual(heap.reachable(), [1, 2])
        nodes = {1: [2], 2: [], 3: [2, 3], 4: [5], 5: [4]}
        self.assertEqual(heap.digest(), c.heap_digest([1], nodes))
        for bad_id in (0, True, Number(1)):
            with self.assertRaises(ValueError): heap.refs(bad_id)
        self.failure("missing", heap.refs, 99)
        refs, roots, objects, reach = heap.refs(1), heap.roots(), heap.objects(), heap.reachable()
        for value in (refs, roots, objects, reach): value.clear()
        self.assertEqual((heap.refs(1), heap.roots(), heap.objects(), heap.reachable()), ([2], [1], [1, 2, 3, 4, 5], [1, 2]))
        heap.begin(); heap.allocate(); log = heap.logged(); log.clear()
        self.assertEqual(heap.logged(), [6]); scanned = heap.scan(1, 3); scanned["refs"].clear()
        self.assertEqual(heap.scan(1, 3)["refs"], [2, 3])
        census = heap.census(1); census["objects"].clear(); self.assertEqual(len(heap.census(1)["objects"]), 6)
''' + _TEST_MAIN
