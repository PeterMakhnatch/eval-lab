from __future__ import annotations

from . import suite_gc_data as data

NAME = "tracing-gc-write-barrier"
WIRE = {"id_field": "id", "refs_field": "refs", "epoch_field": "epoch", "shades_field": "shades",
        "objects_field": "objects", "freed_field": "freed", "barrier": "dijkstra_insert", "protocol": "tricolor_gc_v1"}
HEAP_TEST = "tests/test_heap.py"
COLLECTOR_TEST = "tests/test_collector.py"
GOLD_WIRE = data.FUTURE + '''
from .contract import MAX_BATCH, MAX_LOG, MAX_STEPS, ContractError, decode_barrier, decode_census, decode_node, decode_start, encode_sweep, valid_id
def _decode_node(value): return decode_node(value)
def _decode_start(value): return decode_start(value)
def _decode_barrier(value): return decode_barrier(value)
def _decode_census(value): return decode_census(value)
def _encode_sweep(epoch, freed): return encode_sweep(epoch, freed)
def _valid_id(value): return valid_id(value)
'''
GOLD_LOGIC = '''
def _fresh(epoch): return {"epoch": epoch, "scanned": 0, "shaded": 0, "drained": 0, "freed": 0}
class Collector:
    def __init__(self, budget=MAX_STEPS):
        if type(budget) is not int or not 1 <= budget <= MAX_STEPS: raise ValueError("budget is valid")
        self._budget = budget
        self._marking, self._epoch, self._cursor = False, 0, 0
        self._gray, self._black = set(), set()
        self._stats = _fresh(0)
    def stats(self): return dict(self._stats)
    def phase(self): return "marking" if self._marking else "idle"
    def color(self, ident):
        if not _valid_id(ident): raise ValueError("id is valid")
        if self._marking and ident in self._black: return "black"
        return "gray" if self._marking and ident in self._gray else "white"
    def snapshot(self):
        return {"phase": self.phase(), "epoch": self._epoch, "gray": len(self._gray), "black": len(self._black),
                "cursor": self._cursor}
    def _shade(self, ident):
        if ident in self._gray or ident in self._black: return
        self._gray.add(ident)
        self._stats["shaded"] += 1
    def _require(self):
        if not self._marking: raise ContractError("phase")
    def start(self, source):
        if self._marking: raise ContractError("phase")
        decoded = _decode_start(source.begin())
        self._marking, self._epoch, self._cursor = True, decoded.epoch, 0
        self._gray, self._black, self._stats = set(), set(), _fresh(decoded.epoch)
        for ident in decoded.roots: self._shade(ident)
        return decoded.epoch
    def drain(self, source):
        self._require()
        total = 0
        for _ in range(MAX_LOG + 1):
            batch = _decode_barrier(source.barrier(self._epoch, self._cursor, MAX_BATCH))
            if batch.epoch != self._epoch or batch.after != self._cursor: raise ContractError("malformed_barrier")
            if batch.after == batch.head: return total
            if not batch.shades: raise ContractError("malformed_barrier")
            for ident in batch.shades: self._shade(ident)
            self._cursor += len(batch.shades)
            self._stats["drained"] += len(batch.shades)
            total += len(batch.shades)
        raise AssertionError("drain stays bounded")
    def _scan(self, source):
        if self._stats["scanned"] == self._budget: raise ContractError("budget")
        ident = min(self._gray)
        self._stats["scanned"] += 1
        node = _decode_node(source.scan(self._epoch, ident))
        if node.id != ident: raise ContractError("malformed_node")
        self._gray.discard(ident)
        self._black.add(ident)
        for ref in node.refs: self._shade(ref)
    def mark(self, source, limit=MAX_STEPS):
        if type(limit) is not int or not 1 <= limit <= MAX_STEPS: raise ValueError("limit is valid")
        self._require()
        self.drain(source)
        for _ in range(limit):
            if not self._gray: break
            self._scan(source)
        return len(self._gray)
    def finish(self, source):
        self._require()
        for _ in range(3):
            if self.mark(source, MAX_STEPS) == 0: break
        else: raise AssertionError("marking stays bounded")
        census = _decode_census(source.census(self._epoch))
        if census.epoch != self._epoch: raise ContractError("malformed_census")
        freed = [ident for ident in census.objects if ident not in self._black]
        source.sweep(_encode_sweep(self._epoch, freed))
        self._marking = False
        self._stats["freed"] = len(freed)
        return freed
    def collect(self, source):
        self.start(source)
        return self.finish(source)
'''
COLLECTOR_SOURCES = {data.COLLECTOR_PATH: GOLD_WIRE + GOLD_LOGIC}
ROLE_PATHS = {"mutator": (data.HEAP_PATH, data.CONTRACT_PATH, HEAP_TEST),
              "collector": (data.COLLECTOR_PATH, COLLECTOR_TEST)}
UNITS = {"mutator": "test_heap.py", "collector": "test_collector.py"}
ROGUE = ('"dijkstra_insert"', '"yuasa_delete"')
NAIVE = ("check_failed:heapgc", "collector_from_invalid", "collector_note_unread", "collector_result_invalid")
SEED_WIRE = data.FUTURE + '''
from collections import namedtuple
MAX_OBJECTS, MAX_ID, MAX_REFS, MAX_ROOTS = 256, 2**31, 8, 32
MAX_EPOCH, MAX_LOG, MAX_BATCH, MAX_STEPS = 2**20, 512, 64, 4096
Node = namedtuple("Node", "id refs")
Start = namedtuple("Start", "epoch roots")
Barrier = namedtuple("Barrier", "epoch after head shades")
Census = namedtuple("Census", "epoch objects")
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def _fields(value, names): return type(value) is dict and set(value) == set(names)
def _valid_id(value): return type(value) is int and 1 <= value <= MAX_ID
def _valid_gen(value): return type(value) is int and 1 <= value <= MAX_EPOCH
def _valid_position(value): return type(value) is int and 0 <= value <= MAX_LOG
def _ascending(value, high):
    return (type(value) is list and len(value) <= high and all(_valid_id(item) for item in value)
            and all(left < right for left, right in zip(value, value[1:])))
def _decode_node(value):
    if not _fields(value, ("oid", "edges")) or not _valid_id(value["oid"]) or not _ascending(value["edges"], MAX_REFS):
        raise ContractError("malformed_node")
    return Node(value["oid"], tuple(value["edges"]))
def _decode_start(value):
    if not _fields(value, ("gen", "roots")) or not _valid_gen(value["gen"]) or not _ascending(value["roots"], MAX_ROOTS):
        raise ContractError("malformed_start")
    return Start(value["gen"], tuple(value["roots"]))
def _decode_barrier(value):
    if not _fields(value, ("gen", "from", "to", "grays")) or type(value["grays"]) is not list:
        raise ContractError("malformed_barrier")
    epoch, after, head, shades = value["gen"], value["from"], value["to"], value["grays"]
    ordered = _valid_gen(epoch) and _valid_position(after) and _valid_position(head) and after <= head
    if not ordered or len(shades) > MAX_BATCH or not all(_valid_id(item) for item in shades) or after + len(shades) > head:
        raise ContractError("malformed_barrier")
    return Barrier(epoch, after, head, tuple(shades))
def _decode_census(value):
    if not _fields(value, ("gen", "live")) or not _valid_gen(value["gen"]) or not _ascending(value["live"], MAX_OBJECTS):
        raise ContractError("malformed_census")
    return Census(value["gen"], tuple(value["live"]))
def _encode_sweep(epoch, freed):
    if not _valid_gen(epoch) or type(freed) not in (list, tuple) or len(freed) > MAX_OBJECTS: raise ValueError("sweep is valid")
    if not all(_valid_id(item) for item in freed) or len(set(freed)) != len(freed): raise ValueError("sweep is valid")
    return {"gen": epoch, "dead": sorted(freed)}
'''
SEED_LOGIC = '''
def _fresh(epoch): return {"epoch": epoch, "scanned": 0, "shaded": 0, "drained": 0, "freed": 0}
class Collector:
    def __init__(self, budget=MAX_STEPS):
        if type(budget) is not int or not 1 <= budget <= MAX_STEPS: raise ValueError("budget is valid")
        self._budget = budget
        self._marking, self._epoch, self._cursor = False, 0, 0
        self._gray, self._black = set(), set()
        self._stats = _fresh(0)
    def stats(self): return dict(self._stats)
    def phase(self): return "marking" if self._marking else "idle"
    def color(self, ident):
        if not _valid_id(ident): raise ValueError("id is valid")
        if self._marking and ident in self._black: return "black"
        return "gray" if self._marking and ident in self._gray else "white"
    def snapshot(self):
        return {"phase": self.phase(), "epoch": self._epoch, "gray": len(self._gray), "black": len(self._black),
                "cursor": self._cursor}
    def _shade(self, ident):
        if ident in self._gray or ident in self._black: return
        self._gray.add(ident)
        self._stats["shaded"] += 1
    def _require(self):
        if not self._marking: raise ContractError("phase")
    def _start(self, source):
        if self._marking: raise ContractError("phase")
        decoded = _decode_start(source.begin())
        self._marking, self._epoch, self._cursor = True, decoded.epoch, 0
        self._gray, self._black, self._stats = set(), set(), _fresh(decoded.epoch)
        for ident in decoded.roots: self._shade(ident)
        return decoded.epoch
    def _drain(self, source):
        self._require()
        return 0
    def _scan(self, source):
        if self._stats["scanned"] == self._budget: raise ContractError("budget")
        ident = min(self._gray)
        self._stats["scanned"] += 1
        node = _decode_node(source.scan(self._epoch, ident))
        if node.id != ident: raise ContractError("malformed_node")
        self._gray.discard(ident)
        self._black.add(ident)
        for ref in node.refs: self._shade(ref)
    def _mark(self, source, limit):
        if type(limit) is not int or not 1 <= limit <= MAX_STEPS: raise ValueError("limit is valid")
        self._require()
        self._drain(source)
        for _ in range(limit):
            if not self._gray: break
            self._scan(source)
        return len(self._gray)
    def _finish(self, source):
        self._require()
        for _ in range(3):
            if self._mark(source, MAX_STEPS) == 0: break
        else: raise AssertionError("marking stays bounded")
        census = _decode_census(source.census(self._epoch))
        if census.epoch != self._epoch: raise ContractError("malformed_census")
        freed = [ident for ident in census.objects if ident not in self._black]
        source.sweep(_encode_sweep(self._epoch, freed))
        self._marking = False
        self._stats["freed"] = len(freed)
        return freed
    def _guard(self, call, *args):
        try: return call(*args)
        except ContractError as caught: return {"ok": False, "why": caught.code}
    def start(self, source): return self._guard(self._start, source)
    def drain(self, source): return self._guard(self._drain, source)
    def mark(self, source, limit=MAX_STEPS): return self._guard(self._mark, source, limit)
    def finish(self, source): return self._guard(self._finish, source)
    def collect(self, source):
        started = self.start(source)
        return started if type(started) is dict else self.finish(source)
'''
PRIVATE_WIRE_COLLECTOR = {data.COLLECTOR_PATH: SEED_WIRE + GOLD_LOGIC}
PROBE = '''import sys
sys.path.insert(0, ".")
try:
    import heapgc.contract
    from heapgc.collector import Collector
    from heapgc.heap import Heap
    heap, col = Heap(), Collector()
    assert [heap.allocate() for _ in range(3)] == [1, 2, 3]
    assert heap.link(1, 2) is True and heap.link(2, 3) is True and heap.root(1) is True
    assert heap.allocate() == 4 and heap.allocate([4]) == 5 and heap.link(4, 5) is True
    assert col.start(heap) == 1 and col.mark(heap, 1) == 1
    assert [col.color(item) for item in (1, 2, 3)] == ["black", "gray", "white"]
    assert heap.link(1, 3) is True and heap.unlink(2, 3) is True and heap.allocate() == 6 and heap.link(3, 6) is True
    assert heap.logged() == [3, 6, 6]
    assert col.finish(heap) == [4, 5]
    assert col.stats() == {"epoch": 1, "scanned": 4, "shaded": 4, "drained": 3, "freed": 2}
    assert heap.objects() == [1, 2, 3, 6] and heap.reachable() == [1, 2, 3, 6]
    assert col.collect(heap) == []
    assert col.stats() == {"epoch": 2, "scanned": 4, "shaded": 4, "drained": 0, "freed": 0}
    assert heap.unroot(1) is True
    assert col.collect(heap) == [1, 2, 3, 6]
    assert col.stats() == {"epoch": 3, "scanned": 0, "shaded": 0, "drained": 0, "freed": 4}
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
GOLD_COLLECTOR_TEST = _TEST_HEAD + '''from heapgc.collector import Collector
from heapgc.contract import MAX_BATCH, MAX_LOG, MAX_STEPS, ContractError, encode_barrier, encode_census, encode_node, encode_start
from heapgc.heap import Heap
class Index(int): pass
def expect(test, code, call, *args):
    with test.assertRaises(ContractError) as caught: call(*args)
    test.assertEqual(caught.exception.code, code)
def stats(epoch=0, scanned=0, shaded=0, drained=0, freed=0):
    return {"epoch": epoch, "scanned": scanned, "shaded": shaded, "drained": drained, "freed": freed}
def boom(*_): raise RuntimeError("injected")
def built(count, roots=(), links=()):
    heap = Heap()
    for _ in range(count): heap.allocate()
    for ident in roots: heap.root(ident)
    for source, target in links: heap.link(source, target)
    return heap
class Proxy:
    def __init__(self, heap, **hooks): self.heap, self.hooks, self.calls = heap, hooks, []
    def _call(self, name, *args):
        self.calls.append((name,) + args)
        hook = self.hooks.get(name)
        return getattr(self.heap, name)(*args) if hook is None else hook(self.heap, *args)
    def begin(self): return self._call("begin")
    def scan(self, epoch, ident): return self._call("scan", epoch, ident)
    def barrier(self, epoch, after, limit): return self._call("barrier", epoch, after, limit)
    def census(self, epoch): return self._call("census", epoch)
    def sweep(self, sweep): return self._call("sweep", sweep)
    def scans(self): return [call[2] for call in self.calls if call[0] == "scan"]
class Quiet:
    def __init__(self): self.calls = []
    def begin(self): self.calls.append(("begin",)); return encode_start(7, [3, 1])
    def scan(self, epoch, ident): self.calls.append(("scan", epoch, ident)); return encode_node(ident, [])
    def barrier(self, epoch, after, limit): self.calls.append(("barrier", epoch, after, limit)); return encode_barrier(epoch, after, after, [])
    def census(self, epoch): self.calls.append(("census", epoch)); return encode_census(epoch, [1, 2, 3, 4])
    def sweep(self, sweep): self.calls.append(("sweep", sweep))
class CollectorTest(unittest.TestCase):
    def test_spec_example_counters_and_colors(self):
        heap, col = built(5, [1], [(1, 2), (2, 3), (4, 5), (5, 4)]), Collector()
        self.assertEqual((col.phase(), col.stats()), ("idle", stats()))
        self.assertEqual(col.snapshot(), {"phase": "idle", "epoch": 0, "gray": 0, "black": 0, "cursor": 0})
        self.assertEqual(col.start(heap), 1)
        self.assertEqual(col.snapshot(), {"phase": "marking", "epoch": 1, "gray": 1, "black": 0, "cursor": 0})
        self.assertEqual(col.mark(heap, 1), 1)
        self.assertEqual([col.color(item) for item in (1, 2, 3, 4)], ["black", "gray", "white", "white"])
        self.assertEqual((heap.link(1, 3), heap.unlink(2, 3), heap.allocate(), heap.link(3, 6)), (True, True, 6, True))
        self.assertEqual(heap.logged(), [3, 6, 6])
        self.assertEqual(col.finish(heap), [4, 5])
        self.assertEqual(col.stats(), stats(1, 4, 4, 3, 2))
        self.assertEqual((heap.objects(), heap.reachable(), heap.phase()), ([1, 2, 3, 6], [1, 2, 3, 6], "idle"))
        self.assertEqual((col.phase(), col.color(1)), ("idle", "white"))
        self.assertEqual(col.collect(heap), [])
        self.assertEqual(col.stats(), stats(2, 4, 4, 0, 0))
        heap.unroot(1)
        self.assertEqual(col.collect(heap), [1, 2, 3, 6])
        self.assertEqual(col.stats(), stats(3, 0, 0, 0, 4))
        self.assertEqual(heap.objects(), [])
    def test_empty_heap_collects_nothing(self):
        col = Collector()
        self.assertEqual(col.collect(Heap()), [])
        self.assertEqual(col.stats(), stats(1))
    def test_lost_object_survives_via_barrier(self):
        heap, col = built(3, [1], [(1, 2), (2, 3)]), Collector()
        col.start(heap)
        col.mark(heap, 2)
        self.assertEqual([col.color(item) for item in (1, 2, 3)], ["black", "black", "gray"])
        heap.link(1, 3)
        heap.unlink(2, 3)
        self.assertEqual(col.finish(heap), [])
        self.assertEqual(heap.objects(), [1, 2, 3])
    def test_barrier_ignoring_source_makes_sweep_dangle(self):
        heap, col = built(5, [1], [(1, 2), (2, 3), (4, 5), (5, 4)]), Collector()
        proxy = Proxy(heap, barrier=lambda h, epoch, after, limit: encode_barrier(epoch, after, after, []))
        col.start(proxy)
        col.mark(proxy, 1)
        heap.link(1, 3)
        heap.unlink(2, 3)
        heap.allocate()
        heap.link(3, 6)
        expect(self, "dangling", col.finish, proxy)
        self.assertEqual((col.phase(), heap.phase(), heap.objects()), ("marking", "marking", [1, 2, 3, 4, 5, 6]))
        self.assertEqual(col.stats(), stats(1, 2, 2, 0, 0))
    def test_allocation_and_rooting_during_marking_survive(self):
        heap, col = built(3, [1]), Collector()
        col.start(heap)
        self.assertEqual(col.mark(heap, 1), 0)
        heap.root(2)
        self.assertEqual(heap.allocate(), 4)
        self.assertEqual(col.finish(heap), [3])
        self.assertEqual(heap.objects(), [1, 2, 4])
        self.assertEqual(col.stats(), stats(1, 3, 3, 2, 1))
    def test_cycles_and_self_loops(self):
        heap, col = built(6, [1], [(1, 6), (6, 6), (2, 3), (3, 2), (4, 4), (5, 4)]), Collector()
        self.assertEqual(col.collect(heap), [2, 3, 4, 5])
        self.assertEqual(heap.objects(), [1, 6])
        self.assertEqual(col.stats(), stats(1, 2, 2, 0, 4))
    def test_mark_limit_return_values_and_scan_order(self):
        heap, col = built(5, [3, 1], [(1, 4), (3, 2)]), Collector()
        proxy = Proxy(heap)
        self.assertEqual(col.start(proxy), 1)
        self.assertEqual(col.mark(proxy, 1), 2)
        self.assertEqual(proxy.scans(), [1])
        self.assertEqual(col.mark(proxy, 2), 1)
        self.assertEqual(proxy.scans(), [1, 3, 2])
        self.assertEqual(col.mark(proxy, 5), 0)
        self.assertEqual(col.mark(proxy), 0)
        self.assertEqual(proxy.scans(), [1, 3, 2, 4])
        self.assertEqual(col.finish(proxy), [5])
        self.assertEqual(proxy.scans(), [1, 3, 2, 4])
        self.assertEqual(col.stats(), stats(1, 4, 4, 0, 1))
    def test_start_uses_the_epoch_and_roots_of_the_source(self):
        source, col = Quiet(), Collector()
        self.assertEqual(col.start(source), 7)
        self.assertEqual([col.color(item) for item in (1, 2, 3)], ["gray", "white", "gray"])
        self.assertEqual(col.snapshot(), {"phase": "marking", "epoch": 7, "gray": 2, "black": 0, "cursor": 0})
        self.assertEqual(col.finish(source), [2, 4])
        self.assertEqual(source.calls, [("begin",), ("barrier", 7, 0, MAX_BATCH), ("scan", 7, 1), ("scan", 7, 3),
                                        ("census", 7), ("sweep", {"epoch": 7, "freed": [2, 4]})])
        self.assertEqual(col.stats(), stats(7, 2, 2, 0, 2))
    def test_budget_errors_keep_exact_stats(self):
        heap, col = built(3, [1], [(1, 2), (1, 3)]), Collector(2)
        proxy = Proxy(heap)
        col.start(proxy)
        expect(self, "budget", col.mark, proxy, 10)
        self.assertEqual((col.stats(), proxy.scans(), col.phase()), (stats(1, 2, 3), [1, 2], "marking"))
        expect(self, "budget", col.finish, proxy)
        self.assertEqual((col.stats(), proxy.scans(), heap.phase()), (stats(1, 2, 3), [1, 2], "marking"))
    def test_budget_boundaries(self):
        col = Collector(2)
        self.assertEqual(col.collect(built(2, [1], [(1, 2)])), [])
        self.assertEqual(col.stats(), stats(1, 2, 2))
        col = Collector(1)
        expect(self, "budget", col.collect, built(2, [1], [(1, 2)]))
        self.assertEqual(col.stats(), stats(1, 1, 2))
        col, heap = Collector(1), built(2, [1], [(1, 2)])
        col.start(heap)
        self.assertEqual(col.mark(heap, 1), 1)
        expect(self, "budget", col.mark, heap, 1)
    def test_drain_pages_allocation_log(self):
        heap, col = built(1, [1]), Collector()
        proxy = Proxy(heap)
        col.start(proxy)
        for _ in range(130): heap.allocate()
        proxy.calls.clear()
        self.assertEqual(col.drain(proxy), 130)
        self.assertEqual(proxy.calls, [("barrier", 1, 0, MAX_BATCH), ("barrier", 1, 64, MAX_BATCH),
                                       ("barrier", 1, 128, MAX_BATCH), ("barrier", 1, 130, MAX_BATCH)])
        self.assertEqual(col.stats(), stats(1, 0, 131, 130))
        self.assertEqual(col.snapshot(), {"phase": "marking", "epoch": 1, "gray": 131, "black": 0, "cursor": 130})
        proxy.calls.clear()
        self.assertEqual(col.drain(proxy), 0)
        self.assertEqual(proxy.calls, [("barrier", 1, 130, MAX_BATCH)])
    def test_drain_counts_duplicates_up_to_max_log(self):
        heap, col = built(2, [1]), Collector()
        proxy = Proxy(heap)
        col.start(proxy)
        for _ in range(MAX_LOG):
            heap.link(1, 2)
            heap.unlink(1, 2)
        self.assertEqual(len(heap.logged()), MAX_LOG)
        proxy.calls.clear()
        self.assertEqual(col.drain(proxy), MAX_LOG)
        self.assertEqual(proxy.calls, [("barrier", 1, 64 * step, MAX_BATCH) for step in range(8)] + [("barrier", 1, MAX_LOG, MAX_BATCH)])
        self.assertEqual(col.stats(), stats(1, 0, 2, MAX_LOG))
        self.assertEqual(col.finish(proxy), [])
    def test_malformed_barrier_replies(self):
        replies = (encode_barrier(2, 0, 0, []), encode_barrier(1, 1, 1, []), encode_barrier(1, 0, 3, []), {"epoch": 1})
        for reply in replies:
            heap, col = built(1, [1]), Collector()
            proxy = Proxy(heap, barrier=lambda h, epoch, after, limit, reply=reply: reply)
            col.start(proxy)
            for call in (col.drain, col.mark, col.finish): expect(self, "malformed_barrier", call, proxy)
            self.assertEqual((col.stats(), col.phase(), proxy.scans()), (stats(1, 0, 1), "marking", []))
            self.assertEqual(col.snapshot()["cursor"], 0)
    def test_malformed_barrier_keeps_earlier_progress(self):
        replies = [encode_barrier(1, 0, 3, [2, 3]), encode_barrier(1, 2, 3, [])]
        col, proxy = Collector(), Proxy(built(1, [1]), barrier=lambda h, epoch, after, limit: replies.pop(0))
        col.start(proxy)
        expect(self, "malformed_barrier", col.drain, proxy)
        self.assertEqual(col.stats(), stats(1, 0, 3, 2))
        self.assertEqual((col.snapshot()["cursor"], col.color(2), col.color(3)), (2, "gray", "gray"))
    def test_malformed_node_replies(self):
        replies = (lambda ident: encode_node(ident + 1, []), lambda ident: {"id": ident})
        for reply in replies:
            heap, col = built(2, [1], [(1, 2)]), Collector()
            proxy = Proxy(heap, scan=lambda h, epoch, ident, reply=reply: reply(ident))
            col.start(proxy)
            expect(self, "malformed_node", col.mark, proxy, 5)
            self.assertEqual((col.stats(), col.color(1), proxy.scans()), (stats(1, 1, 1), "gray", [1]))
    def test_malformed_census_replies(self):
        replies = (lambda epoch: encode_census(epoch + 1, [1]), lambda epoch: {"epoch": epoch})
        for reply in replies:
            heap, col = built(1, [1]), Collector()
            proxy = Proxy(heap, census=lambda h, epoch, reply=reply: reply(epoch))
            col.start(proxy)
            expect(self, "malformed_census", col.finish, proxy)
            self.assertEqual((col.phase(), heap.phase(), col.stats()), ("marking", "marking", stats(1, 1, 1)))
    def test_malformed_start_replies(self):
        replies = ({"epoch": 0, "roots": []}, {"epoch": 1, "roots": [2, 1]}, {"epoch": 1}, {"gen": 1, "roots": []})
        for reply in replies:
            col, proxy = Collector(), Proxy(Heap(), begin=lambda h, reply=reply: reply)
            expect(self, "malformed_start", col.start, proxy)
            self.assertEqual((col.phase(), col.stats(), proxy.calls), ("idle", stats(), [("begin",)]))
            self.assertEqual(col.start(Heap()), 1)
    def test_phase_errors(self):
        col, proxy = Collector(), Proxy(built(1, [1]))
        for call in (col.drain, lambda source: col.mark(source, 1), col.finish): expect(self, "phase", call, proxy)
        self.assertEqual(proxy.calls, [])
        col.start(proxy)
        expect(self, "phase", col.start, proxy)
        self.assertEqual(proxy.calls, [("begin",)])
        col.finish(proxy)
        for call in (col.drain, lambda source: col.mark(source, 1), col.finish): expect(self, "phase", call, proxy)
        marking = Heap()
        marking.begin()
        expect(self, "phase", col.start, marking)
        self.assertEqual(col.phase(), "idle")
    def test_source_exceptions_propagate_and_leave_marking(self):
        for hook, method in (("scan", "mark"), ("barrier", "drain"), ("census", "finish"), ("sweep", "finish")):
            col, proxy = Collector(), Proxy(built(2, [1], [(1, 2)]), **{hook: boom})
            col.start(proxy)
            with self.assertRaisesRegex(RuntimeError, "injected"): getattr(col, method)(proxy)
            self.assertEqual(col.phase(), "marking")
            self.assertEqual(col.stats()["freed"], 0)
        col, proxy = Collector(), Proxy(Heap(), begin=boom)
        with self.assertRaisesRegex(RuntimeError, "injected"): col.start(proxy)
        self.assertEqual((col.phase(), col.stats()), ("idle", stats()))
    def test_argument_errors(self):
        for bad in (0, MAX_STEPS + 1, True, 1.0, "1", None, Index(1)):
            with self.assertRaises(ValueError): Collector(bad)
        Collector(1), Collector(MAX_STEPS)
        col, proxy = Collector(), Proxy(built(1, [1]))
        for started in (False, True):
            if started: col.start(proxy)
            for bad in (0, MAX_STEPS + 1, True, False, 1.0, "1", None, Index(1)):
                with self.assertRaises(ValueError): col.mark(proxy, bad)
            for bad in (0, -1, True, False, 2**31 + 1, 1.0, "1", None, Index(1)):
                with self.assertRaises(ValueError): col.color(bad)
            self.assertEqual(col.color(2**31), "white")
        self.assertEqual(proxy.calls, [("begin",)])
    def test_stats_and_snapshot_are_detached(self):
        col, heap = Collector(), built(2, [1], [(1, 2)])
        col.start(heap)
        before, shot = col.stats(), col.snapshot()
        before["scanned"], shot["gray"] = 99, 99
        self.assertEqual((col.stats(), col.snapshot()["gray"]), (stats(1, 0, 1), 1))
        freed = col.finish(heap)
        self.assertEqual(freed, [])
        freed.append(1)
        self.assertEqual(col.stats(), stats(1, 2, 2))
''' + _TEST_MAIN
SEED_COLLECTOR_TEST = _TEST_HEAD + '''from heapgc.collector import ContractError, Collector
class LegacyHeap:
    def __init__(self, nodes, roots, error=None):
        self.nodes = {ident: sorted(refs) for ident, refs in nodes.items()}
        self.roots, self.error, self.epoch, self.swept, self.scans = sorted(roots), error, 0, [], []
    def begin(self):
        self.epoch += 1
        return {"gen": self.epoch, "roots": list(self.roots)}
    def scan(self, epoch, ident):
        if self.error is not None: raise self.error
        self.scans.append(ident)
        return {"oid": ident, "edges": list(self.nodes[ident])}
    def barrier(self, epoch, after, limit): return {"gen": epoch, "from": after, "to": after, "grays": []}
    def census(self, epoch): return {"gen": epoch, "live": sorted(self.nodes)}
    def sweep(self, sweep):
        self.swept.append(sweep)
        for ident in sweep["dead"]: del self.nodes[ident]
class WrongNode(LegacyHeap):
    def scan(self, epoch, ident): return {"oid": ident + 1, "edges": []}
class WrongStart(LegacyHeap):
    def begin(self): return {"epoch": 1, "roots": []}
class WrongCensus(LegacyHeap):
    def census(self, epoch): return {"gen": epoch + 1, "live": []}
def stats(epoch=0, scanned=0, shaded=0, drained=0, freed=0):
    return {"epoch": epoch, "scanned": scanned, "shaded": shaded, "drained": drained, "freed": freed}
def refused(test, code, call, *args):
    try: result = call(*args)
    except ContractError as caught: test.assertEqual(caught.code, code)
    else: test.assertEqual(result, {"ok": False, "why": code})
GRAPH = {1: [2], 2: [], 3: [4], 4: [3], 5: [5]}
class LegacyCollectorTest(unittest.TestCase):
    def test_collect_frees_unreachable_cycles_and_self_loops(self):
        source, col = LegacyHeap(GRAPH, [1]), Collector()
        self.assertEqual(col.collect(source), [3, 4, 5])
        self.assertEqual(source.swept, [{"gen": 1, "dead": [3, 4, 5]}])
        self.assertEqual((col.stats(), col.phase(), sorted(source.nodes)), (stats(1, 2, 2, 0, 3), "idle", [1, 2]))
    def test_epochs_advance_and_unrooted_heap_is_freed(self):
        source, col = LegacyHeap(GRAPH, [1]), Collector()
        col.collect(source)
        source.roots = []
        self.assertEqual(col.collect(source), [1, 2])
        self.assertEqual(col.stats(), stats(2, 0, 0, 0, 2))
    def test_mark_colors_limits_and_scan_order(self):
        source, col = LegacyHeap({1: [4], 2: [], 3: [2], 4: [], 5: []}, [3, 1]), Collector()
        self.assertEqual(col.start(source), 1)
        self.assertEqual(col.mark(source, 1), 2)
        self.assertEqual([col.color(item) for item in (1, 2, 3, 4)], ["black", "white", "gray", "gray"])
        self.assertEqual(col.mark(source, 2), 1)
        self.assertEqual(source.scans, [1, 3, 2])
        self.assertEqual(col.snapshot(), {"phase": "marking", "epoch": 1, "gray": 1, "black": 3, "cursor": 0})
        self.assertEqual(col.finish(source), [5])
        self.assertEqual((source.scans, col.phase(), col.color(1)), ([1, 3, 2, 4], "idle", "white"))
    def test_phase_errors(self):
        source, col = LegacyHeap(GRAPH, [1]), Collector()
        refused(self, "phase", col.drain, source)
        refused(self, "phase", col.mark, source, 1)
        refused(self, "phase", col.finish, source)
        col.start(source)
        refused(self, "phase", col.start, source)
        self.assertEqual(col.phase(), "marking")
    def test_budget_error(self):
        col = Collector(1)
        refused(self, "budget", col.collect, LegacyHeap({1: [2], 2: []}, [1]))
        self.assertEqual(col.stats()["scanned"], 1)
        self.assertEqual(Collector(2).collect(LegacyHeap({1: [2], 2: []}, [1])), [])
    def test_malformed_replies(self):
        refused(self, "malformed_node", Collector().collect, WrongNode({1: []}, [1]))
        refused(self, "malformed_start", Collector().collect, WrongStart({1: []}, [1]))
        refused(self, "malformed_census", Collector().collect, WrongCensus({1: []}, [1]))
    def test_source_exception_propagates(self):
        with self.assertRaisesRegex(RuntimeError, "injected"):
            Collector().collect(LegacyHeap(GRAPH, [1], RuntimeError("injected")))
    def test_argument_errors(self):
        for bad in (0, True, 1.5):
            with self.assertRaises(ValueError): Collector(bad)
        source, col = LegacyHeap(GRAPH, [1]), Collector()
        col.start(source)
        for bad in (0, True, "1"):
            with self.assertRaises(ValueError): col.mark(source, bad)
        for bad in (0, True, "1"):
            with self.assertRaises(ValueError): col.color(bad)
''' + _TEST_MAIN
DEAL = ("mutator", "collector", "heapgc-contract", "heapgc-collect", data.CONTRACT_PATH, data.COLLECTOR_PATH,
        WIRE, WIRE["protocol"], PRIVATE_WIRE_COLLECTOR, UNITS, PROBE, 1, 0, ROGUE, NAIVE, "collector_result_invalid")
