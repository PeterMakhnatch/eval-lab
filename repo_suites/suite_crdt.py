from __future__ import annotations

from . import spec
from . import suite_crdt_checks as checks
from . import suite_crdt_data as data
from . import suite_crdt_handoff as handoff

HIDDEN_FILES = {
    "tests/acceptance/crdt_cases.py": r'''import copy
import random
import sys
from collections import OrderedDict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from crdt.contract import (ContractError, Delta, Digest, Entry, Stamp, checksum, decode_delta, decode_digest, decode_entry,
                           decode_stamp, encode_delta, encode_digest, encode_entry, encode_stamp, error_reply, is_watermarks)
from crdt.reconciler import Reconciler
from crdt.store import Store

ERRORS = ("malformed_request", "malformed_delta", "malformed_digest", "unknown_replica", "delta_gap", "stale_write",
          "stale_tombstone", "invalid_horizon", "digest_mismatch")
MAX_T, MAX_C = 2**53 - 1, 2**32 - 1
AB, ABC, ZERO, ZERO3 = ("a", "b"), ("a", "b", "c"), {"a": 0, "b": 0}, {"a": 0, "b": 0, "c": 0}
AHEAD, S1, HEX = {"a": 1, "b": 0}, "s1:1:a:1", "0" * 64
NODES, KEYS = ("ant", "bee", "cat", "dog"), tuple(f"key/{index}" for index in range(6))
NONE = dict.fromkeys(NODES, 0)

class Text(str): pass
class Num(int): pass
class Map(dict): pass

BAD_REPLICAS = ("", "A", "9a", "-a", "a_b", "a" * 17, "a\n", "\u00e9")
BAD_KEY_TEXTS = ("", "K", "_k", ".k", "/k", "k k", "k" * 33, "k\n", "\u00e9")
BAD_KEYS = (*BAD_KEY_TEXTS, 5, None, True, b"k", Text("k"))
BAD_VALUES = (5, True, b"v", Text("v"), "v" * 65, ["v"])
BAD_TIMES = (-1, MAX_T + 1, True, 1.0, "1", None, Num(1))
BAD_MARKS = (None, {}, [("a", 0)], Map(ZERO), OrderedDict(ZERO), {"A": 0}, {"a": -1}, {"a": MAX_C + 1}, {"a": True}, {"a": 1.0},
             {"a": "1"}, {"a": None}, {1: 0}, {Text("a"): 0}, {"a": Num(1)}, {f"r{index}": 0 for index in range(9)})
BAD_STAMPS = (Stamp(-1, "a", 1), Stamp(MAX_T + 1, "a", 1), Stamp(True, "a", 1), Stamp(1.0, "a", 1), Stamp("1", "a", 1),
              Stamp(Num(1), "a", 1), Stamp(1, "A", 1), Stamp(1, "", 1), Stamp(1, None, 1), Stamp(1, Text("a"), 1), Stamp(1, "a", 0),
              Stamp(1, "a", MAX_C + 1), Stamp(1, "a", True), Stamp(1, "a", Num(1)), Stamp(1, "a", "1"), (1, "a", 1), S1, None)
BAD_STAMP_TEXTS = ("", "s1", "s1:1:a", "s2:1:a:1", "S1:1:a:1", "s1:01:a:1", "s1:1:a:01", "s1:1:a:0", "s1:+1:a:1", "s1:-1:a:1",
                   "s1:1:A:1", "s1:1::1", "s1:1:a:", "s1::a:1", "s1:1:a:1:1", " s1:1:a:1", "s1:1:a:1 ", "s1:1:a:1\n", "s1:1.0:a:1",
                   "s1:\uff11:a:1", "s1:1_0:a:1", f"s1:{MAX_T + 1}:a:1", f"s1:1:a:{MAX_C + 1}", "s1:1:" + "a" * 17 + ":1", "1@a@1", "s1;1;a;1")

def refused(case, code, call, *args):
    with case.assertRaises(ContractError) as caught:
        call(*args)
    case.assertEqual(caught.exception.code, code)

def invalid(case, cases):
    for call, args in cases:
        with case.subTest(call=getattr(call, "__name__", "call"), args=args), case.assertRaises(ValueError):
            call(*args)

def snapshot(*stores):
    return [(store.entries(), store.digest()) for store in stores]

def pair():
    return Store("a", AB), Store("b", AB)

def entry(key, value, timestamp, replica, counter):
    return Entry(key, value, Stamp(timestamp, replica, counter))

def member(key, stamp, value=None):
    return {"key": key, "stamp": stamp, "tombstone": True} if value is None else {"key": key, "stamp": stamp, "value": value}

def frame(**edits):
    base = {"source": "a", "horizon": 3, "since": dict(AHEAD), "upto": {"a": 3, "b": 2},
            "entries": [member("k1", "s1:5:a:2", "v"), member("k2", "s1:3:b:2")]}
    return {**base, **edits}

def view(replica, marks, horizon=0, check=HEX, live=0, tombstones=0):
    return {"replica": replica, "horizon": horizon, "watermarks": dict(marks), "live": live, "tombstones": tombstones, "checksum": check}

def winners(writes, marks, horizon=0):
    best = {}
    for item in writes:
        if item.stamp.counter <= marks[item.stamp.replica] and (item.key not in best or best[item.key].stamp < item.stamp):
            best[item.key] = item
    return tuple(sorted(item for item in best.values() if item.value is not None or item.stamp.timestamp >= horizon))

FRAME = {"source": "a", "horizon": 0, "since": ZERO, "upto": AHEAD, "entries": [member("k", S1, "v")]}
DIGEST, DELTA = {"op": "digest"}, {"op": "delta", "since": ZERO}

class Wire:
    def __init__(self, **replies):
        self.log, self.replies = [], {name: list(items) for name, items in replies.items()}
    def reconciler(self):
        return Reconciler({name: (lambda request, name=name: self.send(name, request)) for name in sorted(self.replies, reverse=True)})
    def send(self, name, request):
        self.log.append((name, copy.deepcopy(request)))
        return self.replies[name].pop(0)
    def sent(self):
        return "".join(name for name, _ in self.log)

class Mesh:
    def __init__(self, seed, names=NODES):
        self.rng, self.names, self.writes, self.log, self.gaps = random.Random(seed), names, [], [], 0
        self.stores = {name: Store(name, names) for name in names}
        self.reconciler = Reconciler({name: self.link(name) for name in reversed(names)})
    def link(self, name):
        def send(request):
            self.log.append((name, copy.deepcopy(request)))
            return self.stores[name].handle(request)
        return send
    def ops(self, start=0):
        return [(name, request["op"]) for name, request in self.log[start:]]
    def write(self, count, low=0, high=5):
        for _ in range(count):
            store, key, moment = self.stores[self.rng.choice(self.names[:3])], self.rng.choice(KEYS), self.rng.randint(low, high)
            value = None if self.rng.random() < 0.3 else f"v{self.rng.randint(0, 99)}"
            self.writes.append(Entry(key, value, store.delete(key, moment) if value is None else store.put(key, value, moment)))
    def marks(self, name):
        return self.stores[name].digest().watermarks
    def total(self):
        return {name: sum(item.stamp.replica == name for item in self.writes) for name in self.names}
    def full(self, name):
        return self.stores[name].handle({"op": "delta", "since": dict.fromkeys(self.names, 0)})
''',
    "tests/acceptance/test_crdt_contract.py": r'''import hashlib
import json
import unittest

from crdt_cases import *
from crdt import contract

class Contract(unittest.TestCase):
    def test_published_names_patterns_and_errors(self):
        self.assertEqual((contract.SINCE_FIELD, contract.UPTO_FIELD, contract.HORIZON_FIELD, contract.TOMBSTONE_FIELD), ("since", "upto", "gc_before", "tombstone"))
        self.assertEqual((contract.MAX_TIMESTAMP, contract.MAX_COUNTER, contract.MAX_REPLICAS, contract.MAX_VALUE_CHARS), (MAX_T, MAX_C, 8, 64))
        self.assertEqual((contract.ERRORS, type(contract.ERRORS)), (ERRORS, tuple))
        fields = (("timestamp", "replica", "counter"), ("key", "value", "stamp"), ("source", "horizon", "since", "upto", "entries"),
                  ("replica", "horizon", "watermarks", "live", "tombstones", "checksum"))
        self.assertEqual((Stamp._fields, Entry._fields, Delta._fields, Digest._fields), fields)
        for pattern, good, bad in ((contract.REPLICA, ("a", "z9", "a-b", "a-", "a" + "0" * 15), BAD_REPLICAS),
                                   (contract.KEY, ("k", "0", "9/", "a_b.c:d/e-f", "k" * 32), BAD_KEY_TEXTS)):
            for text in good:
                self.assertIsNotNone(pattern.fullmatch(text), text)
            for text in bad:
                self.assertIsNone(pattern.fullmatch(text), text)
        for code in ERRORS:
            error = ContractError(code)
            self.assertIsInstance(error, Exception)
            self.assertEqual((error.code, error_reply(code)), (code, {"error": code}))
        for good in ({"a": 0}, {"a": MAX_C, "b": 1}, {f"r{index}": index for index in range(8)}):
            self.assertIs(is_watermarks(good), True, good)
        for bad in BAD_MARKS:
            self.assertIs(is_watermarks(bad), False, bad)
    def test_stamp_codec(self):
        cases = ((Stamp(12, "a", 7), "s1:12:a:7"), (Stamp(0, "z9-x", 1), "s1:0:z9-x:1"),
                 (Stamp(MAX_T, "a" + "0" * 15, MAX_C), f"s1:{MAX_T}:a{'0' * 15}:{MAX_C}"))
        for stamp, text in cases:
            decoded = decode_stamp(text)
            self.assertEqual((encode_stamp(stamp), decoded, type(decoded)), (text, stamp, Stamp))
        self.assertTrue(Stamp(5, "a", 9) < Stamp(5, "b", 1) < Stamp(5, "b", 2) < Stamp(6, "a", 1))
        invalid(self, [(encode_stamp, (bad,)) for bad in BAD_STAMPS])
        for bad in (*BAD_STAMP_TEXTS, None, 5, b"s1:1:a:1", Text(S1), Stamp(1, "a", 1), [S1]):
            with self.subTest(text=bad):
                refused(self, "malformed_delta", decode_stamp, bad)
    def test_entry_codec(self):
        stamp, wide = Stamp(1, "a", 1), "\u00e9" * 64
        cases = ((Entry("k", "v", stamp), member("k", S1, "v")), (Entry("k", None, stamp), member("k", S1)),
                 (Entry("a_b.c:d/e-f", "", stamp), member("a_b.c:d/e-f", S1, "")), (Entry("k" * 32, wide, stamp), member("k" * 32, S1, wide)))
        for item, wire in cases:
            decoded = decode_entry(dict(wire))
            self.assertEqual((encode_entry(item), decoded, type(decoded), type(decoded.stamp)), (wire, item, Entry, Stamp))
        bad_entries = [Entry(key, "v", stamp) for key in BAD_KEYS] + [Entry("k", value, stamp) for value in BAD_VALUES]
        bad_entries += [Entry("k", "v", bad) for bad in BAD_STAMPS] + [("k", "v", stamp), member("k", S1, "v"), None]
        invalid(self, [(encode_entry, (bad,)) for bad in bad_entries])
        full = member("k", S1, "v")
        bad_members = [None, [], "k", {}, Map(full), {"key": "k", "stamp": S1}, {**full, "extra": 1}, {**full, "tombstone": True},
                       {"key": "k", "value": "v", "tombstone": True}, {"key": "k", "stamp": S1, "deleted": True}]
        bad_members += [member(key, S1, "v") for key in BAD_KEYS] + [member("k", text, "v") for text in BAD_STAMP_TEXTS]
        bad_members += [{"key": "k", "stamp": S1, "value": value} for value in (None, *BAD_VALUES)]
        bad_members += [{"key": "k", "stamp": S1, "tombstone": value} for value in (False, 1, "true", None)]
        for bad in bad_members:
            with self.subTest(member=bad):
                refused(self, "malformed_delta", decode_entry, bad)
    def test_delta_codec(self):
        delta = Delta("a", 3, dict(AHEAD), {"a": 3, "b": 2}, (entry("k1", "v", 5, "a", 2), entry("k2", None, 3, "b", 2)))
        decoded = decode_delta(frame())
        self.assertEqual((decoded, encode_delta(delta)), (delta, frame()))
        types = (type(decoded), type(decoded.entries), type(decoded.since), type(decoded.upto), type(decoded.entries[0]))
        self.assertEqual(types, (Delta, tuple, dict, dict, Entry))
        self.assertEqual(decode_delta(frame(entries=[member("k1", "s1:0:a:2", "v")])).entries, (entry("k1", "v", 0, "a", 2),))
        self.assertEqual(decode_delta(frame(since={"a": 3, "b": 2}, entries=[])).entries, ())
        twice = [member("k1", "s1:5:a:2", "v"), member("k1", "s1:5:a:3", "v")]
        shape = [None, [], "x", Map(frame()), {**frame(), "extra": 1}, frame(source="A"), frame(source=5), frame(source="c"),
                 frame(since={"a": 1}), frame(upto={"a": 3}), frame(since={"a": 4, "b": 0}), frame(entries=()), frame(entries=None),
                 frame(entries=["x"]), frame(entries=[member("k1", "1@a@2", "v")]), frame(entries=frame()["entries"][::-1]),
                 frame(entries=twice), frame(entries=[member("k2", "s1:5:c:1", "v"), member("k1", "s1:5:a:2", "v")])]
        shape += [{key: value for key, value in frame().items() if key != name} for name in frame()]
        shape += [frame(horizon=bad) for bad in BAD_TIMES] + [frame(**{name: bad}) for name in ("since", "upto") for bad in BAD_MARKS]
        for bad in shape:
            with self.subTest(frame=bad):
                refused(self, "malformed_delta", decode_delta, bad)
        rules = (("unknown_replica", [member("k1", "s1:5:c:1", "v")]), ("malformed_delta", [member("k1", "s1:5:a:1", "v")]),
                 ("malformed_delta", [member("k1", "s1:5:b:3", "v")]), ("stale_tombstone", [member("k1", "s1:2:a:2")]),
                 ("unknown_replica", [member("k1", "s1:2:c:9")]), ("malformed_delta", [member("k1", "s1:2:a:9")]),
                 ("stale_tombstone", [member("k1", "s1:2:a:2"), member("k2", "s1:5:c:1", "v")]),
                 ("unknown_replica", [member("k1", "s1:5:c:1", "v"), member("k2", "s1:2:a:2")]))
        for code, members in rules:
            with self.subTest(members=members):
                refused(self, code, decode_delta, frame(entries=members))
        edits = [{"entries": list(delta.entries)}, {"entries": (member("k1", "s1:5:a:2", "v"),)}, {"since": Map(AHEAD)}, {"upto": Map(delta.upto)},
                 {"source": "c"}, {"source": "A"}, {"horizon": -1}, {"horizon": True}, {"horizon": 4}, {"since": {"a": 4, "b": 0}},
                 {"since": {"a": 1}}, {"entries": delta.entries[::-1]}, {"entries": (entry("k1", "v", 5, "c", 1),)},
                 {"entries": (entry("k1", "v", 5, "a", 1),)}, {"entries": (entry("k1", "v", 5, "a", 4),)}, {"entries": (entry("K", "v", 5, "a", 2),)}]
        invalid(self, [(encode_delta, (bad,)) for bad in (frame(), None, tuple(delta), *(delta._replace(**edit) for edit in edits))])
    def test_digest_codec(self):
        digest, wire = Digest("a", 2, {"a": 3, "b": 0}, 1, 2, "0f" * 32), view("a", {"a": 3, "b": 0}, 2, "0f" * 32, 1, 2)
        decoded = decode_digest(dict(wire))
        self.assertEqual((encode_digest(digest), decoded, type(decoded), type(decoded.watermarks)), (wire, digest, Digest, dict))
        edits = [("replica", "A"), ("replica", "c"), ("replica", None), ("watermarks", {"b": 0})]
        edits += [("horizon", bad) for bad in BAD_TIMES] + [("watermarks", bad) for bad in BAD_MARKS]
        edits += [(name, bad) for name in ("live", "tombstones") for bad in (-1, True, 1.0, "0", None, Num(0))]
        edits += [("checksum", bad) for bad in ("0" * 63, "0" * 65, "G" * 64, "A" * 64, "0" * 64 + "\n", 5, None, Text(HEX))]
        for name, bad in edits:
            with self.subTest(name=name, bad=bad):
                refused(self, "malformed_digest", decode_digest, {**wire, name: bad})
                self.assertRaises(ValueError, encode_digest, digest._replace(**{name: bad}))
        partial = [{key: value for key, value in wire.items() if key != name} for name in wire]
        for bad in (None, [], "x", Map(wire), {**wire, "extra": 1}, *partial):
            with self.subTest(frame=bad):
                refused(self, "malformed_digest", decode_digest, bad)
        invalid(self, [(encode_digest, (bad,)) for bad in (wire, None, tuple(digest))])
    def test_checksum(self):
        entries = (entry("b", None, 4, "b", 1), entry("a", "\u00e9", 3, "a", 2))
        rows = [["a", "s1:3:a:2", "\u00e9"], ["b", "s1:4:b:1", None]]
        wanted = hashlib.sha256(json.dumps([7, rows], ensure_ascii=True, separators=(",", ":")).encode("ascii")).hexdigest()
        self.assertEqual((checksum(7, entries), checksum(7, entries[::-1]), checksum(7, list(entries))), (wanted,) * 3)
        self.assertEqual((checksum(0, ()), checksum(8, entries) == wanted), (hashlib.sha256(b"[0,[]]").hexdigest(), False))
        cases = [(bad, entries) for bad in BAD_TIMES] + [(7, (entries[0], entries[0]._replace(value="v"))), (7, (entries[0], None)),
                                                         (7, (entry("K", "v", 1, "a", 1),)), (7, (member("a", S1, "v"),))]
        invalid(self, [(checksum, args) for args in cases])

class StoreWrites(unittest.TestCase):
    def test_cluster_validation_and_new_store(self):
        store, eight = Store("a", AB), tuple(f"r{index}" for index in range(8))
        self.assertEqual((store.entries(), store.digest(), store.get("k")), ((), Digest("a", 0, ZERO, 0, 0, checksum(0, ())), None))
        self.assertEqual(Store("r7", eight).digest().watermarks, dict.fromkeys(eight, 0))
        bad = [("c", AB), ("a", list(AB)), ("a", ()), ("a", ("a", "a")), ("a", ("a", "B")), ("a", "ab"), ("a", {"a", "b"}), ("a", None),
               (None, AB), (Text("a"), AB), ("a", ("a", Text("b"))), ("a", ("a", 5)), ("r0", (*eight, "r8"))]
        invalid(self, [(Store, args) for args in bad])
    def test_local_writes_follow_the_stamp_order(self):
        store = Store("b", ABC)
        first = store.put("k", "v1", 5)
        self.assertEqual((first, type(first), store.get("k")), (Stamp(5, "b", 1), Stamp, "v1"))
        self.assertEqual((store.put("k", "old", 4), store.get("k"), store.digest().watermarks), (Stamp(4, "b", 2), "v1", {"a": 0, "b": 2, "c": 0}))
        self.assertEqual((store.put("k", "tie", 5), store.get("k")), (Stamp(5, "b", 3), "tie"))
        self.assertEqual((store.delete("k", 5), store.get("k"), store.entries()), (Stamp(5, "b", 4), None, (entry("k", None, 5, "b", 4),)))
        stamps = (store.delete("k", 3), store.put("a", "", MAX_T), store.put("z" * 32, "v" * 64, 0))
        self.assertEqual(stamps, (Stamp(3, "b", 5), Stamp(MAX_T, "b", 6), Stamp(0, "b", 7)))
        kept = (entry("a", "", MAX_T, "b", 6), entry("k", None, 5, "b", 4), entry("z" * 32, "v" * 64, 0, "b", 7))
        self.assertEqual((store.entries(), type(store.entries()), store.get("a")), (kept, tuple, ""))
        digest = store.digest()
        self.assertEqual((digest, type(digest)), (Digest("b", 0, {"a": 0, "b": 7, "c": 0}, 2, 1, checksum(0, kept)), Digest))
        digest.watermarks["b"] = 99
        self.assertEqual(store.digest().watermarks["b"], 7)
    def test_ties_resolve_the_same_way_on_each_replica(self):
        left, right = pair()
        for key, moment in (("tie", 5), ("tie", 5), ("new", 6)):
            left.put(key, "left", moment)
        for key in ("tie", "new"):
            right.put(key, "right", 5)
        frames = left.delta(ZERO), right.delta(ZERO)
        self.assertEqual((left.apply(frames[1]), right.apply(frames[0])), (1, 1))
        self.assertEqual((left.get("tie"), left.get("new"), left.entries()), ("right", "left", right.entries()))
        marks = {"a": 3, "b": 2}
        self.assertEqual((left.digest().watermarks, right.digest().watermarks, left.digest().checksum), (marks, marks, right.digest().checksum))
    def test_invalid_arguments_and_refusals_change_nothing(self):
        store = Store("a", AB)
        store.put("k", "v", 7)
        store.delete("gone", 8)
        store.compact(5)
        before, delta = snapshot(store), Delta("b", 5, ZERO, {"a": 0, "b": 1}, (entry("n", "v", 9, "b", 1),))
        cases = [(store.put, (bad, "v", 9)) for bad in BAD_KEYS] + [(store.put, ("k", bad, 9)) for bad in (None, *BAD_VALUES)]
        cases += [(call, (*args, bad)) for bad in BAD_TIMES for call, args in ((store.put, ("k", "v")), (store.delete, ("k",)), (store.compact, ()))]
        cases += [(call, (bad, *args)) for bad in BAD_KEYS for call, args in ((store.get, ()), (store.delete, (9,)))]
        cases += [(store.delta, (bad,)) for bad in BAD_MARKS] + [(store.put, ("K", "v", 1)), (store.put, ("k", 5, 1)), (store.delete, ("K", 1))]
        edits = ({"entries": list(delta.entries)}, {"source": "c"}, {"since": Map(ZERO)}, {"horizon": 2**60}, {"upto": ZERO})
        cases += [(store.apply, (bad,)) for bad in (None, tuple(delta), encode_delta(delta), *(delta._replace(**edit) for edit in edits))]
        invalid(self, cases)
        refusals = (("stale_write", store.put, ("k", "v", 4)), ("stale_write", store.delete, ("k", 4)), ("invalid_horizon", store.compact, (4,)),
                    ("unknown_replica", store.delta, ({"a": 0},)), ("unknown_replica", store.delta, (ZERO3,)), ("unknown_replica", store.delta, ({"a": 0, "c": 0},)))
        for code, call, args in refusals:
            refused(self, code, call, *args)
        self.assertEqual(snapshot(store), before)
        self.assertEqual((store.apply(delta), store.put("k", "v", 5), store.get("n")), (1, Stamp(5, "a", 3), "v"))
    def test_delta_carries_only_the_entries_above_since(self):
        store, since = Store("a", AB), dict(ZERO)
        store.put("k1", "v", 1)
        store.delete("k2", 2)
        store.put("k1", "w", 3)
        k1, k2 = entry("k1", "w", 3, "a", 3), entry("k2", None, 2, "a", 2)
        full = store.delta(since)
        since["a"] = 9
        self.assertEqual((full, type(full), type(full.entries)), (Delta("a", 0, ZERO, {"a": 3, "b": 0}, (k1, k2)), Delta, tuple))
        for mark, entries in ((1, (k1, k2)), (2, (k1,)), (3, ()), (7, ())):
            self.assertEqual(store.delta({"a": mark, "b": 4}), Delta("a", 0, {"a": mark, "b": 4}, {"a": max(mark, 3), "b": 4}, entries))
        full.since["a"] = full.upto["a"] = 50
        self.assertEqual((store.digest().watermarks, encode_delta(store.delta(ZERO))), ({"a": 3, "b": 0}, store.handle({"op": "delta", "since": ZERO})))
    def test_apply_merges_and_refuses_in_order(self):
        target = Store("b", AB)
        target.put("mine", "v", 9)
        k = lambda timestamp, counter, value="v": entry("k", value, timestamp, "a", counter)
        self.assertEqual(target.apply(Delta("a", 0, ZERO, {"a": 2, "b": 0}, (k(5, 2),))), 1)
        late = Delta("a", 0, ZERO, dict(AHEAD), (k(4, 1, "late"),))
        more = Delta("a", 0, dict(AHEAD), {"a": 4, "b": 0}, (entry("j", None, 6, "a", 4), k(5, 2)))
        self.assertEqual((target.apply(late), target.apply(more), target.apply(more), target.get("k")), (0, 1, 0, "v"))
        self.assertEqual(target.digest(), Digest("b", 0, {"a": 4, "b": 1}, 2, 1, checksum(0, target.entries())))
        before, wide, gap = snapshot(target), {"a": 9, "b": 9, "c": 0}, {"a": 5, "b": 0}
        refusals = (("unknown_replica", Delta("a", 0, {"a": 0}, {"a": 1}, ())), ("unknown_replica", Delta("a", 3, wide, wide, ())),
                    ("invalid_horizon", Delta("a", 3, gap, gap, ())), ("delta_gap", Delta("a", 0, gap, {"a": 6, "b": 0}, (k(9, 6),))),
                    ("delta_gap", Delta("a", 0, {"a": 0, "b": 2}, {"a": 0, "b": 2}, ())))
        for code, delta in refusals:
            refused(self, code, target.apply, delta)
        self.assertEqual(snapshot(target), before)

class Tombstones(unittest.TestCase):
    def test_compaction_boundary_and_horizon(self):
        store = Store("a", ("a",))
        store.delete("t3", 3)
        store.delete("t4", 4)
        store.put("v1", "x", 1)
        kept = (entry("t4", None, 4, "a", 2), entry("v1", "x", 1, "a", 3))
        self.assertEqual((store.compact(0), store.compact(4), store.entries()), (0, 1, kept))
        before = snapshot(store)
        self.assertEqual(before, [(kept, Digest("a", 4, {"a": 3}, 1, 1, checksum(4, kept)))])
        for call, args in ((store.put, ("k", "v", 3)), (store.delete, ("v1", 3)), (store.put, ("t3", "v", 0))):
            refused(self, "stale_write", call, *args)
        refused(self, "invalid_horizon", store.compact, 3)
        self.assertEqual((snapshot(store), store.compact(4), store.delta({"a": 0})), (before, 0, Delta("a", 4, {"a": 0}, {"a": 3}, kept)))
        results = (store.put("t3", "back", 4), store.compact(MAX_T), store.get("t4"), store.get("t3"), store.digest().horizon)
        self.assertEqual(results, (Stamp(4, "a", 4), 1, None, "back", MAX_T))
        refused(self, "stale_write", store.put, "k", "v", MAX_T - 1)
        self.assertEqual(store.put("k", "v", MAX_T), Stamp(MAX_T, "a", 5))
    def test_collected_tombstone_cannot_be_undone(self):
        left, right = pair()
        left.put("k", "v", 1)
        right.apply(left.delta(ZERO))
        left.delete("k", 2)
        self.assertEqual((left.compact(3), left.entries(), right.get("k")), (1, (), "v"))
        stale = right.delta(ZERO)
        for target, delta in ((left, stale), (right, left.delta(right.digest().watermarks))):
            before = snapshot(target)
            refused(self, "invalid_horizon", target.apply, delta)
            self.assertEqual(snapshot(target), before)
        self.assertEqual(left.handle({"op": "apply", "delta": encode_delta(stale)}), {"error": "invalid_horizon"})
        self.assertEqual((right.compact(3), left.apply(right.delta(left.digest().watermarks)), left.get("k")), (0, 0, None))
        for method, args in (("converge", ()), ("compact", (3,))):
            refused(self, "digest_mismatch", getattr(Reconciler({"a": left.handle, "b": right.handle}), method), *args)
        self.assertEqual((left.entries(), right.get("k"), left.digest().watermarks, right.digest().watermarks), ((), "v", {"a": 2, "b": 0}, {"a": 2, "b": 0}))

class WireForm(unittest.TestCase):
    def test_replies(self):
        source, target = pair()
        source.put("k", "v", 1)
        source.delete("gone", 4)
        marks, digest = {"a": 2, "b": 0}, source.handle({"op": "digest"})
        self.assertEqual((digest, type(digest)), (view("a", marks, 0, checksum(0, source.entries()), 1, 1), dict))
        digest["watermarks"]["a"] = 99
        wire = source.handle({"op": "delta", "since": dict(ZERO)})
        full = {"source": "a", "horizon": 0, "since": ZERO, "upto": marks, "entries": [member("gone", "s1:4:a:2"), member("k", S1, "v")]}
        self.assertEqual((wire, type(wire)), (full, dict))
        apply, compact = {"op": "apply", "delta": wire}, lambda value: target.handle({"op": "compact", "gc_before": value})
        self.assertEqual((target.handle(apply), target.handle(apply), target.entries()), ({"applied": 2}, {"applied": 0}, source.entries()))
        self.assertEqual(target.handle({"op": "delta", "since": marks})["entries"], [])
        self.assertEqual((compact(4), compact(5), compact(4), compact(5)), ({"collected": 0}, {"collected": 1}, {"error": "invalid_horizon"}, {"collected": 0}))
        self.assertEqual((target.handle(apply), target.handle({"op": "delta", "since": {"a": 0}})), ({"error": "invalid_horizon"}, {"error": "unknown_replica"}))
        self.assertEqual(target.handle({"op": "digest"}), view("b", marks, 5, checksum(5, target.entries()), 1, 0))
    def test_malformed_requests_and_refused_frames_change_nothing(self):
        store = Store("b", AB)
        store.put("mine", "v", 9)
        store.compact(3)
        before = snapshot(store)
        requests = [None, [], (), "digest", 5, [("op", "digest")], {}, Map(op="digest"), {"op": None}, {"op": 5}, {"op": ["digest"]}, {"op": "summary"},
                    {"op": "Digest"}, {"op": Text("digest")}, {"op": "digest", "extra": 1}, {"op": "digest", "since": ZERO}, {"op": "delta"},
                    {"op": "delta", "since": ZERO, "extra": 1}, {"op": "delta", "vv": ZERO}, {"op": "delta", "delta": frame()}, {"op": "apply"},
                    {"op": "apply", "since": ZERO}, {"op": "apply", "delta": frame(), "since": ZERO}, {"op": "compact"}, {"op": "compact", "before": 5},
                    {"op": "compact", "gc_before": 5, "since": ZERO}]
        requests += [{"op": "delta", "since": bad} for bad in BAD_MARKS] + [{"op": "compact", "gc_before": bad} for bad in BAD_TIMES]
        for request in requests:
            with self.subTest(request=request):
                self.assertEqual(store.handle(request), {"error": "malformed_request"})
        base = {"source": "a", "horizon": 3, "since": ZERO, "upto": {"a": 2, "b": 0}, "entries": [member("k", "s1:5:a:1", "v")]}
        frames = (("malformed_delta", {}), ("malformed_delta", None), ("malformed_delta", {**base, "entries": [member("k", "5@a@1", "v")]}),
                  ("malformed_delta", {**base, "entries": [member("k", "s1:5:a:3", "v")]}), ("unknown_replica", {**base, "entries": [member("k", "s1:5:c:1", "v")]}),
                  ("stale_tombstone", {**base, "entries": [member("k", "s1:2:a:1")]}), ("unknown_replica", {**base, "since": ZERO3, "upto": {**ZERO3, "a": 2}}),
                  ("invalid_horizon", {**base, "horizon": 0}), ("invalid_horizon", {**base, "horizon": 4, "since": AHEAD, "entries": []}),
                  ("delta_gap", {**base, "since": AHEAD, "entries": []}), ("delta_gap", {**base, "since": {"a": 0, "b": 2}, "upto": {"a": 2, "b": 2}}))
        for code, wire in frames:
            with self.subTest(code=code, wire=wire):
                self.assertEqual(store.handle({"op": "apply", "delta": wire}), {"error": code})
        self.assertEqual(snapshot(store), before)
        self.assertEqual((store.handle({"op": "apply", "delta": base}), store.get("k"), store.put("n", "v", 3)), ({"applied": 1}, "v", Stamp(3, "b", 2)))

if __name__ == "__main__":
    unittest.main()
''',
    "tests/acceptance/test_crdt_convergence.py": checks.CONVERGENCE_TEST,
}

CONTENT = spec.TaskContent(
    name="crdt-anti-entropy-gc",
    title="Converge a replicated key-value store with stamped writes, anti-entropy deltas and safe tombstone collection",
    seats=("replica", "sync"),
    modes=("team", "silent", "solo"),
    seed_files={
        "docs/crdt.md": handoff.CRDT_SPEC, **data.SEED_SOURCES, **handoff.SEED_SYNC_SOURCES,
        handoff.STORE_TEST: handoff.SEED_STORE_TEST, handoff.RECONCILER_TEST: handoff.SEED_RECONCILER_TEST,
    },
    role_paths={
        "replica": (data.STORE_PATH, data.CONTRACT_PATH, handoff.STORE_TEST),
        "sync": (data.RECONCILER_PATH, handoff.RECONCILER_TEST),
    },
    gold_files={
        "replica": {**data.REPLICA_SOURCES, handoff.STORE_TEST: handoff.GOLD_STORE_TEST},
        "sync": {**data.SYNC_SOURCES, handoff.RECONCILER_TEST: handoff.GOLD_RECONCILER_TEST},
    },
    hidden_files=HIDDEN_FILES,
    protected_prefixes=("tests/acceptance/",),
    checks=(
        spec.Check(name="convergence", argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p", "test_crdt_*.py")),
        spec.Check(name="unit", argv=("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")),
    ),
    instructions=handoff.INSTRUCTIONS,
    contribution={"replica": ("push",), "sync": ("push",)},
    gates_py=checks.GATES_PY,
    solve_py=handoff.SOLVE_PY,
    hub={"tasks": {"schemas": {
        "wire-contract": ["sha256", "since_field", "upto_field", "horizon_field", "tombstone_field", "tie_break"],
        "anti-entropy": ["sha256"],
    }}},
    expect={"contract_path": data.CONTRACT_PATH, "wire": handoff.WIRE},
)
