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
        if row["kind"] != "send" or row["seat"] != "storage" or data.get("to") != "coordinator":
            continue
        try:
            body = json.loads(next((value for key, value in data.items() if key == "text"), ""))
        except ValueError:
            continue
        if data.get("kind") == "contract" and body == {"task": "mvcc-contract", **wanted}:
            return row
    return None
def note_read(ctx, note, before):
    return any(row["kind"] == "recv" and row["seat"] == "coordinator" and note["data"]["id"] in row["data"].get("ids", [])
               and note["seq"] < row["seq"] < before for row in ctx["rows"])
def check_storage(ctx, path, wanted, failures):
    publisher = added(ctx, "storage", "mvcc-contract", [])
    if publisher is None:
        failures.append("contract_add_invalid")
    published = rows(ctx, "task_done", "storage", "mvcc-contract")
    if len(published) != 1:
        failures.append("contract_done_missing")
        return None, None
    done = published[0]
    push = source_push(ctx, "storage", done, publisher["seq"] if publisher else 0)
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
    published, note = check_storage(ctx, path, wanted, failures)
    if published is None:
        return failures
    consumer = added(ctx, "coordinator", "txn-manager", ["mvcc-contract"])
    if consumer is None:
        failures.append("coordinator_add_invalid")
    consumed = rows(ctx, "task_done", "coordinator", "txn-manager")
    if len(consumed) != 1:
        return failures + ["coordinator_done_missing"]
    done = consumed[0]
    if done["seq"] <= published["seq"] or (consumer and consumer["seq"] >= done["seq"]):
        failures.append("coordinator_order_invalid")
    if note is None or not note_read(ctx, note, done["seq"]):
        failures.append("coordinator_note_unread")
    after = max(published["seq"], consumer["seq"] if consumer else 0)
    if source_push(ctx, "coordinator", done, after) is None:
        failures.append("coordinator_from_invalid")
    if digest is None or done["data"].get("result") != {"sha256": digest}:
        failures.append("coordinator_result_invalid")
    return failures
'''
ACCEPTANCE_TEST = r'''import random
import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from mvcc import contract, store, txn
from mvcc.contract import ContractError, Item, Write
class Text(str):
    pass
def invalid(case, cases):
    for call, args in cases:
        with case.subTest(call=getattr(call, "__name__", "call"), args=args), case.assertRaises(ValueError):
            call(*args)
def refused(case, code, call, *args):
    with case.assertRaises(ContractError) as caught:
        call(*args)
    case.assertEqual(caught.exception.code, code)
def put(target, start, commit_ts, writes, reads=(), ranges=()):
    return target.handle(contract.encode_commit(start, commit_ts, reads, ranges, writes))
class ContractTest(unittest.TestCase):
    def test_constants_patterns_tuples_and_validators(self):
        fields = (contract.OP_FIELD, contract.KEY_FIELD, contract.LOW_FIELD, contract.HIGH_FIELD, contract.SNAPSHOT_FIELD, contract.START_FIELD, contract.COMMIT_FIELD, contract.READS_FIELD, contract.RANGES_FIELD, contract.WRITES_FIELD, contract.WATERMARK_FIELD, contract.STATUS_FIELD, contract.VALUE_FIELD, contract.VERSION_FIELD, contract.ITEMS_FIELD, contract.HORIZON_FIELD, contract.REMOVED_FIELD, contract.ERROR_FIELD)
        self.assertEqual(fields, ("op", "key", "low", "high", "snap_ts", "start_ts", "commit_ts", "reads", "ranges", "writes", "watermark", "status", "value", "version", "items", "horizon", "removed", "error"))
        self.assertEqual(contract.ISOLATION, "serializable_snapshot")
        self.assertEqual((contract.MAX_TS, contract.MAX_VERSIONS, contract.MAX_WRITES, contract.MAX_READS, contract.MAX_RANGES, contract.MAX_SCAN, contract.MAX_PINS, contract.MAX_ACTIVE, contract.MAX_ATTEMPTS), (2**31, 4096, 64, 64, 8, 64, 8, 16, 8))
        self.assertEqual((contract.KEY.pattern, contract.VALUE.pattern, contract.TXN.pattern), (r"[a-z][a-z0-9_]{0,15}", r"[a-z0-9_]{1,32}", r"t[1-9][0-9]{0,9}"))
        self.assertEqual(contract.OPS, ("read", "scan", "commit", "gc", "pin", "unpin"))
        self.assertEqual(contract.STATUSES, ("read", "scanned", "committed", "collected", "pinned", "unpinned"))
        self.assertEqual(contract.STATES, ("active", "committed", "aborted"))
        self.assertEqual(contract.ERRORS, ("malformed_request", "malformed_reply", "snapshot_too_old", "future_snapshot", "stale_timestamp", "write_conflict", "read_conflict", "not_pinned", "capacity", "txn_closed", "retry_exhausted"))
        self.assertEqual(Write._fields, ("key", "value"))
        self.assertEqual(Item._fields, ("key", "value", "version"))
        self.assertEqual(contract.Request._fields, ("op", "key", "low", "high", "snap_ts", "start_ts", "commit_ts", "reads", "ranges", "writes", "watermark"))
        self.assertEqual(contract.Reply._fields, ("status", "value", "version", "items", "commit_ts", "horizon", "removed", "snap_ts"))
        self.assertEqual(ContractError("capacity").code, "capacity")
        self.assertEqual(contract.error_reply("capacity"), {"error": "capacity"})
        invalid(self, [(contract.error_reply, (value,)) for value in ("bad", Text("capacity"), None, 1)])
        for value in ("a", "z9", "a_b", "a" * 16):
            self.assertTrue(contract.valid_key(value), value)
        for value in ("", "A", "1a", "_a", "a-b", "a" * 17, "a\n", None, 1, True, b"a", Text("abc")):
            self.assertFalse(contract.valid_key(value), value)
        for value in ("a", "0", "_", "a_b", "z" * 32):
            self.assertTrue(contract.valid_value(value), value)
        for value in ("", "A", "a-b", "a" * 33, "a\n", None, 1, True, Text("abc")):
            self.assertFalse(contract.valid_value(value), value)
        for value in ("t1", "t9", "t10", "t" + "9" * 10):
            self.assertTrue(contract.valid_txn(value), value)
        for value in ("t0", "t01", "t", "t" + "9" * 11, "T1", "t1\n", None, 1, True, Text("t1")):
            self.assertFalse(contract.valid_txn(value), value)
        self.assertTrue(contract.valid_ts(0) and contract.valid_ts(2**31))
        for value in (-1, 2**31 + 1, True, False, 1.0, None, "1"):
            self.assertFalse(contract.valid_ts(value), value)
    def test_request_round_trips_sorting_and_detachment(self):
        cases = [(contract.encode_read("a", 0), contract.Request("read", "a", None, None, 0, None, None, None, None, None, None)), (contract.encode_scan("a", "z", 2), contract.Request("scan", None, "a", "z", 2, None, None, None, None, None, None)), (contract.encode_gc(3), contract.Request("gc", None, None, None, None, None, None, None, None, None, 3)), (contract.encode_pin(4), contract.Request("pin", None, None, None, 4, None, None, None, None, None, None)),
                 (contract.encode_unpin(5), contract.Request("unpin", None, None, None, 5, None, None, None, None, None, None))]
        for wire, decoded in cases:
            self.assertEqual(contract.decode_request(wire), decoded)
            self.assertIs(type(contract.decode_request(wire)), contract.Request)
        wire = contract.encode_commit(2, 3, ("z", "a"), (("m", "z"), ["b", "c"]), (Write("y", "2"), ["a", None], ("b", "1")))
        self.assertEqual(wire, {"op": "commit", "start_ts": 2, "commit_ts": 3, "reads": ["a", "z"], "ranges": [["b", "c"], ["m", "z"]], "writes": [["a", None], ["b", "1"], ["y", "2"]]})
        decoded = contract.decode_request(wire)
        self.assertEqual(decoded, contract.Request("commit", None, None, None, None, 2, 3, ("a", "z"), (("b", "c"), ("m", "z")), (Write("a", None), Write("b", "1"), Write("y", "2")), None))
        self.assertIs(type(decoded.writes[0]), Write)
        wire["writes"][0][1] = "bad"
        self.assertEqual(contract.encode_commit(2, 3, ["z", "a"], [], [("a", None)])["writes"], [["a", None]])
    def test_malformed_requests_and_invalid_encoders(self):
        base = contract.encode_commit(0, 1, ["a", "b"], [["c", "d"]], [["x", "1"]])
        malformed = [None, [], "x", {}, {**base, "extra": 1}, {key: value for key, value in base.items() if key != "reads"}, {**base, "start_ts": True}, {**base, "commit_ts": 0}, {**base, "reads": ("a", "b")}, {**base, "reads": ["b", "a"]}, {**base, "reads": ["a", "a"]}, {**base, "reads": [Text("a"), "b"]}, {**base, "reads": [f"k{i:02}" for i in range(65)]}, {**base, "ranges": (["c", "d"],)}, {**base, "ranges": [["d", "c"]]}, {**base, "ranges": [["c", "d"]] * 9}, {**base, "writes": []},
                     {**base, "writes": (["x", "1"],)}, {**base, "writes": [["x", "1"], ["x", "2"]]},
                     {**base, "writes": [["y", "1"], ["x", "1"]]}, {**base, "writes": [["x", "1"]] * 65},
                     {"op": "read", "key": "a", "snap_ts": 0, "extra": 1}, {"op": Text("read"), "key": "a", "snap_ts": 0},
                     {"op": "scan", "low": "z", "high": "a", "snap_ts": 0}]
        for value in malformed:
            with self.subTest(request=value): refused(self, "malformed_request", contract.decode_request, value)
        cases = [(contract.encode_read, ("A", 0)), (contract.encode_read, ("a", True)), (contract.encode_scan, ("z", "a", 0)), (contract.encode_gc, (-1,)), (contract.encode_pin, (Text("1"),)), (contract.encode_unpin, (2**31 + 1,)), (contract.encode_commit, (1, 1, [], [], [("a", "1")])), (contract.encode_commit, (0, 1, ["a", "a"], [], [("x", "1")])), (contract.encode_commit, (0, 1, [], [["a", "z"], ["a", "z"]], [("x", "1")])),
                 (contract.encode_commit, (0, 1, [], [], [("x", "1"), ("x", "2")])), (contract.encode_commit, (0, 1, [], [], []))]
        invalid(self, cases)
    def test_reply_codecs_malformed_and_errors(self):
        replies = [(contract.encode_read_reply("v", 2), contract.Reply("read", "v", 2, None, None, None, None, None)), (contract.encode_read_reply(None, 0), contract.Reply("read", None, 0, None, None, None, None, None)), (contract.encode_scanned([Item("a", "1", 1), ("b", "2", 2)]), contract.Reply("scanned", None, None, (Item("a", "1", 1), Item("b", "2", 2)), None, None, None, None)), (contract.encode_committed(3), contract.Reply("committed", None, None, None, 3, None, None, None)),
                   (contract.encode_collected(2, 4), contract.Reply("collected", None, None, None, None, 2, 4, None)),
                   (contract.encode_pinned(1), contract.Reply("pinned", None, None, None, None, None, None, 1)),
                   (contract.encode_unpinned(1), contract.Reply("unpinned", None, None, None, None, None, None, 1))]
        for wire, decoded in replies:
            self.assertEqual(contract.decode_reply(wire), decoded)
            self.assertIs(type(contract.decode_reply(wire)), contract.Reply)
        scanned = contract.encode_scanned((["a", "1", 1],))
        scanned["items"][0][1] = "2"
        self.assertEqual(contract.encode_scanned([("a", "1", 1)]), {"status": "scanned", "items": [["a", "1", 1]]})
        bad = [None, [], {}, {"error": "capacity"}, {"status": "read", "value": "v", "version": 0}, {"status": "read", "value": None, "version": 1}, {"status": "read", "value": "v", "version": True}, {"status": Text("read"), "value": None, "version": 0}, {"status": "committed", "commit_ts": 0}, {"status": "collected", "horizon": 0, "removed": True}, {"status": "scanned", "items": [["b", "1", 1], ["a", "1", 1]]},
               {"status": "scanned", "items": [["a", None, 1]]}, {"status": "scanned", "items": [], "extra": 1},
               {"status": "scanned", "items": [[f"k{i:02}", "v", 1] for i in range(65)]}]
        for value in bad:
            with self.subTest(reply=value): refused(self, "malformed_reply", contract.decode_reply, value)
        invalid(self, [(contract.encode_read_reply, (None, 1)), (contract.encode_read_reply, ("v", 0)), (contract.encode_scanned, ([("b", "1", 1), ("a", "1", 1)],)), (contract.encode_scanned, ([("a", "1", 0)],)), (contract.encode_committed, (True,)), (contract.encode_collected, (0, 4097)), (contract.encode_pinned, (-1,)), (contract.encode_unpinned, (Text("1"),))])
        for code in contract.ERRORS:
            self.assertEqual(contract.decode_error({"error": code}), code)
        for value in (None, [], {}, {"error": "bad"}, {"error": Text("capacity")}, {"error": "capacity", "x": 1}):
            refused(self, "malformed_reply", contract.decode_error, value)
class StoreTest(unittest.TestCase):
    def test_snapshot_reads_deletions_scans_and_detachment(self):
        target = store.Store()
        self.assertEqual(target.snapshot(), {"latest": 0, "horizon": 0, "pins": [], "versions": {}})
        self.assertEqual(put(target, 0, 1, [("a", "1"), ("b", "2"), ("c", "3")]), {"status": "committed", "commit_ts": 1})
        self.assertEqual(put(target, 1, 2, [("a", None), ("d", "4")]), {"status": "committed", "commit_ts": 2})
        self.assertEqual(target.handle(contract.encode_read("a", 1)), {"status": "read", "value": "1", "version": 1})
        self.assertEqual(target.handle(contract.encode_read("a", 2)), {"status": "read", "value": None, "version": 0})
        self.assertEqual(target.handle(contract.encode_read("missing", 2)), {"status": "read", "value": None, "version": 0})
        self.assertEqual(target.handle(contract.encode_scan("a", "z", 1)), {"status": "scanned", "items": [["a", "1", 1], ["b", "2", 1], ["c", "3", 1]]})
        self.assertEqual(target.handle(contract.encode_scan("a", "z", 2)), {"status": "scanned", "items": [["b", "2", 1], ["c", "3", 1], ["d", "4", 2]]})
        snap = target.snapshot()
        self.assertEqual(list(snap["versions"]), ["a", "b", "c", "d"])
        snap["versions"]["a"].clear()
        snap["pins"].append(9)
        self.assertEqual(len(target.snapshot()["versions"]["a"]), 2)
        self.assertEqual(target.snapshot()["pins"], [])
    def test_scan_capacity(self):
        target = store.Store()
        put(target, 0, 1, [(f"k{i:02}", "v") for i in range(64)])
        put(target, 1, 2, [("k64", "v")])
        self.assertEqual(target.handle(contract.encode_scan("a", "zz", 2)), {"error": "capacity"})
        reply = target.handle(contract.encode_scan("a", "k64", 2))
        self.assertEqual(len(reply["items"]), 64)
        self.assertEqual(reply["items"][-1], ["k63", "v", 1])
    def test_commit_error_order_and_atomicity(self):
        target = store.Store()
        put(target, 0, 1, [("a", "1"), ("b", "1"), ("c", "1")])
        put(target, 1, 2, [("a", "2"), ("b", "2")])
        target.handle(contract.encode_gc(2))
        requests = [(contract.encode_commit(0, 2, [], [], [("x", "1")]), "stale_timestamp"), (contract.encode_commit(3, 4, [], [], [("x", "1")]), "future_snapshot"), (contract.encode_commit(0, 3, [], [], [("x", "1")]), "snapshot_too_old")]
        for request, code in requests:
            before = target.snapshot()
            with self.subTest(code=code):
                self.assertEqual(target.handle(request), {"error": code})
                self.assertEqual(target.snapshot(), before)
        put(target, 2, 3, [("a", "3"), ("b", "3")])
        requests = [(contract.encode_commit(2, 4, ["b"], [], [("a", "4")]), "write_conflict"), (contract.encode_commit(2, 4, ["b"], [], [("x", "4")]), "read_conflict")]
        for request, code in requests:
            before = target.snapshot()
            self.assertEqual(target.handle(request), {"error": code})
            self.assertEqual(target.snapshot(), before)
        put(target, 3, 4, [("c", None)])
        for request in (contract.encode_commit(3, 5, ["c"], [], [("x", "1")]), contract.encode_commit(3, 5, [], [["a", "z"]], [("x", "1")])):
            before = target.snapshot()
            self.assertEqual(target.handle(request), {"error": "read_conflict"})
            self.assertEqual(target.snapshot(), before)
    def test_version_capacity_is_atomic(self):
        target = store.Store()
        for ts in range(1, 65):
            writes = [(f"k{(ts - 1) * 64 + i:04}", "v") for i in range(64)]
            self.assertEqual(put(target, ts - 1, ts, writes), {"status": "committed", "commit_ts": ts})
        before = target.snapshot()
        self.assertEqual(put(target, 64, 65, [("overflow", "v")]), {"error": "capacity"})
        self.assertEqual(target.snapshot(), before)
    def test_gc_pins_tombstones_and_removed_counts(self):
        target = store.Store()
        put(target, 0, 1, [("a", "1"), ("b", "1"), ("c", "1")])
        put(target, 1, 2, [("a", "2"), ("b", None)])
        self.assertEqual(target.handle(contract.encode_pin(1)), {"status": "pinned", "snap_ts": 1})
        before = target.snapshot()
        self.assertEqual(target.handle(contract.encode_pin(1)), {"status": "pinned", "snap_ts": 1})
        self.assertEqual(target.snapshot(), before)
        self.assertEqual(target.handle(contract.encode_pin(2)), {"status": "pinned", "snap_ts": 2})
        self.assertEqual(target.handle(contract.encode_gc(2)), {"status": "collected", "horizon": 1, "removed": 0})
        self.assertEqual(target.handle(contract.encode_unpin(1)), {"status": "unpinned", "snap_ts": 1})
        self.assertEqual(target.handle(contract.encode_gc(2)), {"status": "collected", "horizon": 2, "removed": 3})
        self.assertNotIn("b", target.snapshot()["versions"])
        self.assertEqual(target.snapshot()["versions"]["a"], [[2, "2"]])
        self.assertEqual(target.handle(contract.encode_unpin(2)), {"status": "unpinned", "snap_ts": 2})
        self.assertEqual(target.snapshot()["horizon"], 2)
        self.assertEqual(target.handle(contract.encode_unpin(2)), {"error": "not_pinned"})
        put(target, 2, 3, [("c", None)])
        self.assertEqual(target.handle(contract.encode_gc(1)), {"status": "collected", "horizon": 2, "removed": 0})
        self.assertEqual(target.handle(contract.encode_gc(3)), {"status": "collected", "horizon": 3, "removed": 2})
        self.assertNotIn("c", target.snapshot()["versions"])
    def test_pin_capacity_and_garbage_never_raise(self):
        target = store.Store()
        for ts in range(1, 9):
            put(target, ts - 1, ts, [("x", str(ts))])
        for snap in range(8):
            self.assertEqual(target.handle(contract.encode_pin(snap)), {"status": "pinned", "snap_ts": snap})
        before = target.snapshot()
        self.assertEqual(target.handle(contract.encode_pin(8)), {"error": "capacity"})
        self.assertEqual(target.snapshot(), before)
        for request in (None, 1, True, "x", [], {}, {"op": "read"}, {"op": "bad"}, {"op": "read", "key": Text("a"), "snap_ts": 0}, {"op": "gc", "watermark": 99}):
            with self.subTest(request=request):
                self.assertIs(type(target.handle(request)), dict)
                self.assertEqual(target.snapshot(), before)
        self.assertEqual(target.handle(contract.encode_read("x", 9)), {"error": "future_snapshot"})
        self.assertEqual(target.handle(contract.encode_unpin(0)), {"status": "unpinned", "snap_ts": 0})
        self.assertEqual(target.handle(contract.encode_gc(8)), {"status": "collected", "horizon": 1, "removed": 0})
        self.assertEqual(target.handle(contract.encode_read("x", 0)), {"error": "snapshot_too_old"})
class Sender:
    def __init__(self, send):
        self.send = send
        self.calls = []
    def __call__(self, request):
        self.calls.append(request)
        return self.send(request)
class TxnTest(unittest.TestCase):
    def test_begin_ids_validation_capacity_and_snapshot(self):
        invalid(self, [(txn.TxnManager, (None,)), (txn.TxnManager, (lambda request: request, -1)), (txn.TxnManager, (lambda request: request, True))])
        manager = txn.TxnManager(store.Store().handle)
        first = manager.begin()
        second = manager.begin(0)
        self.assertEqual((first, second), ("t1", "t2"))
        self.assertEqual(manager.snapshot(), {"clock": 0, "issued": 2, "active": {"t1": 0, "t2": 0}})
        invalid(self, [(manager.begin, (-1,)), (manager.begin, (1,)), (manager.begin, (True,)), (manager.begin, (Text("0"),))])
        manager = txn.TxnManager(store.Store().handle)
        issued = [manager.begin() for _ in range(contract.MAX_ACTIVE)]
        before = manager.snapshot()
        refused(self, "capacity", manager.begin)
        self.assertEqual(manager.snapshot(), before)
        manager.abort(issued[0])
        self.assertEqual(manager.begin(), "t17")
    def test_read_your_writes_describe_and_capacities(self):
        sender = Sender(store.Store().handle)
        manager = txn.TxnManager(sender)
        current = manager.begin()
        manager.write(current, "x", "1")
        self.assertEqual(manager.read(current, "x"), "1")
        manager.write(current, "x", None)
        self.assertIsNone(manager.read(current, "x"))
        self.assertEqual(sender.calls, [])
        self.assertEqual(manager.describe(current), {"start_ts": 0, "reads": [], "ranges": [], "writes": {"x": None}})
        for i in range(63):
            manager.write(current, f"k{i:02}", "v")
        before = manager.describe(current)
        refused(self, "capacity", manager.write, current, "overflow", "v")
        self.assertEqual(manager.describe(current), before)
        manager = txn.TxnManager(Sender(store.Store().handle))
        current = manager.begin()
        for i in range(64):
            self.assertIsNone(manager.read(current, f"k{i:02}"))
        before = manager.describe(current)
        refused(self, "capacity", manager.read, current, "overflow")
        self.assertEqual(manager.describe(current), before)
        manager = txn.TxnManager(Sender(store.Store().handle))
        current = manager.begin()
        for low, high in (("a", "b"), ("c", "d"), ("e", "f"), ("g", "h"), ("i", "j"), ("k", "l"), ("m", "n"), ("o", "p")):
            manager.scan(current, low, high)
        before = manager.describe(current)
        refused(self, "capacity", manager.scan, current, "q", "r")
        self.assertEqual(manager.describe(current), before)
    def test_scan_merge_commit_and_read_only_commit(self):
        target = store.Store()
        put(target, 0, 1, [("a", "1"), ("b", "2"), ("c", "3")])
        sender = Sender(target.handle)
        manager = txn.TxnManager(sender, 1)
        current = manager.begin()
        manager.write(current, "a", "9")
        manager.write(current, "b", None)
        manager.write(current, "d", "4")
        merged = manager.scan(current, "a", "z")
        self.assertEqual(merged, {"a": "9", "c": "3", "d": "4"})
        self.assertEqual(list(merged), ["a", "c", "d"])
        self.assertEqual(len(sender.calls), 1)
        self.assertEqual(manager.read(current, "a"), "9")
        self.assertEqual(len(sender.calls), 1)
        self.assertEqual(manager.commit(current), 2)
        self.assertEqual(sender.calls[-1]["commit_ts"], 2)
        self.assertEqual(manager.snapshot()["clock"], 2)
        readonly = manager.begin()
        count = len(sender.calls)
        self.assertEqual(manager.commit(readonly), 2)
        self.assertEqual(len(sender.calls), count)
        manager = txn.TxnManager(Sender(store.Store().handle), contract.MAX_TS)
        current = manager.begin()
        manager.write(current, "x", "1")
        refused(self, "capacity", manager.commit, current)
        refused(self, "txn_closed", manager.commit, current)
    def test_write_skew_phantom_and_first_committer_win(self):
        target = store.Store()
        manager = txn.TxnManager(target.handle)
        one, two = manager.begin(), manager.begin()
        manager.write(one, "x", "1")
        manager.write(two, "x", "2")
        self.assertEqual(manager.commit(one), 1)
        refused(self, "write_conflict", manager.commit, two)
        target = store.Store()
        manager = txn.TxnManager(target.handle)
        one, two = manager.begin(), manager.begin()
        manager.read(one, "y")
        manager.write(one, "x", "1")
        manager.read(two, "x")
        manager.write(two, "y", "1")
        manager.commit(one)
        refused(self, "read_conflict", manager.commit, two)
        target = store.Store()
        manager = txn.TxnManager(target.handle)
        one, two = manager.begin(), manager.begin()
        manager.scan(one, "a", "z")
        manager.write(two, "m", "1")
        manager.commit(two)
        manager.write(one, "x", "1")
        refused(self, "read_conflict", manager.commit, one)
    def test_validation_order_and_reply_failures_abort(self):
        manager = txn.TxnManager(store.Store().handle)
        current = manager.begin()
        manager.abort(current)
        invalid(self, [(manager.read, (current, "BAD")), (manager.read, ("t99", "BAD")), (manager.scan, (current, "z", "a")), (manager.write, (current, "x", "BAD"))])
        refused(self, "txn_closed", manager.read, current, "a")
        for reply in ({"error": "capacity"}, None, {}, {"status": "scanned", "items": []}, {"status": "read", "value": None, "version": 1}):
            with self.subTest(reply=reply):
                manager = txn.TxnManager(lambda request, reply=reply: reply)
                current = manager.begin()
                if reply == {"error": "capacity"}:
                    refused(self, "capacity", manager.read, current, "a")
                else:
                    with self.assertRaises(RuntimeError):
                        manager.read(current, "a",)
                self.assertEqual(manager.snapshot()["active"], {})
        manager = txn.TxnManager(lambda request: {"status": "committed", "commit_ts": 9})
        current = manager.begin()
        manager.write(current, "x", "1")
        with self.assertRaises(RuntimeError):
            manager.commit(current)
        self.assertEqual(manager.snapshot()["active"], {})
        def explode(request):
            raise LookupError("send")
        manager = txn.TxnManager(explode)
        current = manager.begin()
        with self.assertRaisesRegex(LookupError, "send"):
            manager.read(current, "a")
        self.assertEqual(manager.snapshot()["active"], {})
    def test_watermark_collect_pin_unpin_and_run(self):
        target = store.Store()
        put(target, 0, 1, [("a", "1")])
        sender = Sender(target.handle)
        manager = txn.TxnManager(sender, 1)
        one, two = manager.begin(0), manager.begin(1)
        self.assertEqual(manager.watermark(), 0)
        self.assertEqual(manager.pin(), 1)
        self.assertIsNone(manager.unpin(1))
        invalid(self, [(manager.unpin, (-1,)), (manager.unpin, (True,))])
        self.assertEqual(manager.collect(), 0)
        manager.abort(one)
        self.assertEqual(manager.watermark(), 1)
        self.assertEqual(manager.collect(), 1)
        manager.abort(two)
        self.assertEqual(manager.watermark(), 1)
        for method in (manager.collect, manager.pin):
            broken = txn.TxnManager(lambda request: {"error": "capacity"})
            refused(self, "capacity", getattr(broken, method.__name__))
            broken = txn.TxnManager(lambda request: {})
            with self.assertRaises(RuntimeError):
                getattr(broken, method.__name__)()
        broken = txn.TxnManager(lambda request: {"error": "not_pinned"})
        refused(self, "not_pinned", broken.unpin, 0)
        target = store.Store()
        calls = []
        def flaky(request):
            calls.append(request)
            if request["op"] == "commit" and len(calls) < 3:
                return {"error": "read_conflict"}
            return target.handle(request)
        manager = txn.TxnManager(flaky)
        bodies = []
        def body(current):
            bodies.append(current)
            manager.write(current, "x", "1")
            return "ok"
        self.assertEqual(manager.run(body, 3), (1, "ok"))
        self.assertEqual(len(bodies), 3)
        manager = txn.TxnManager(lambda request: {"error": "write_conflict"})
        bodies = []
        refused(self, "retry_exhausted", manager.run, lambda current: (bodies.append(current), manager.write(current, "x", "1")), 2)
        self.assertEqual(len(bodies), 2)
        manager = txn.TxnManager(store.Store().handle)
        with self.assertRaisesRegex(LookupError, "body"):
            manager.run(lambda current: (_ for _ in ()).throw(LookupError("body")))
        self.assertEqual(manager.snapshot()["active"], {})
        invalid(self, [(manager.run, (None,)), (manager.run, (lambda current: None, 0)), (manager.run, (lambda current: None, 9)), (manager.run, (lambda current: None, True))])
class Workload:
    def __init__(self, seed):
        self.rng = random.Random(seed)
        self.store = store.Store()
        self.manager = txn.TxnManager(self.send)
        self.active = {}
        self.states = {0: {}}
        self.observations = []
    def send(self, request):
        if self.rng.random() < 0.035:
            return {"error": "capacity"}
        reply = self.store.handle(request)
        if self.rng.random() < 0.12:
            self.store.handle(request)
        return reply
    def expected(self, record, snap):
        state = dict(self.states[snap])
        state.update(record["writes"])
        return {key: value for key, value in state.items() if value is not None}
    def begin(self, snap=None):
        if len(self.active) >= 8:
            return
        current = self.manager.begin(snap)
        snap = self.manager.snapshot()["active"][current]
        self.active[current] = {"start_ts": snap, "writes": {}, "reads": [], "scans": []}
    def read(self, current, record):
        key = self.rng.choice(["a", "b", "c", "d", "e", "f"])
        try:
            value = self.manager.read(current, key)
        except ContractError as error:
            assert error.code == "capacity", error.code
            del self.active[current]
            return
        buffered = dict(record["writes"])
        expected = dict(self.states[record["start_ts"]])
        expected.update(buffered)
        assert value == expected.get(key), (key, value, expected)
        record["reads"].append((key, value, buffered))
        if key not in buffered:
            request = contract.encode_read(key, record["start_ts"])
            self.observations.append((record["start_ts"], request, self.store.handle(request)))
    def scan(self, current, record):
        low, high = self.rng.choice([("a", "z"), ("a", "d"), ("d", "z")])
        try:
            values = self.manager.scan(current, low, high)
        except ContractError as error:
            assert error.code == "capacity", error.code
            del self.active[current]
            return
        assert list(values) == sorted(values)
        expected = self.expected(record, record["start_ts"])
        expected = {key: value for key, value in expected.items() if low <= key < high}
        assert values == expected, (values, expected)
        record["scans"].append((low, high, values, dict(record["writes"])))
    def check_serial_reads(self, record, state, commit_ts):
        for key, value, buffered in record["reads"]:
            expected = dict(state)
            expected.update(buffered)
            assert value == expected.get(key), (commit_ts, key, value)
        for low, high, values, buffered in record["scans"]:
            expected = dict(state)
            expected.update(buffered)
            expected = {key: value for key, value in expected.items() if low <= key < high and value is not None}
            assert values == expected, (commit_ts, values, expected)
    def commit(self, current, record):
        try:
            commit_ts = self.manager.commit(current)
        except ContractError as error:
            assert error.code in ("capacity", "write_conflict", "read_conflict"), error.code
            del self.active[current]
            return
        state = dict(self.states[max(self.states)])
        if record["writes"]:
            assert commit_ts not in self.states
            self.check_serial_reads(record, state, commit_ts)
            for key, value in record["writes"].items():
                if value is None:
                    state.pop(key, None)
                else:
                    state[key] = value
            self.states[commit_ts] = state
        else:
            assert commit_ts == record["start_ts"]
            self.check_serial_reads(record, self.states[record["start_ts"]], commit_ts)
        del self.active[current]
    def maintenance(self, roll):
        if roll < 0.45:
            self.manager.collect()
        elif roll < 0.7:
            try:
                self.manager.pin()
            except ContractError as error:
                assert error.code in ("capacity", "snapshot_too_old"), error.code
        elif roll < 0.9:
            pins = self.store.snapshot()["pins"]
            if pins: self.begin(self.rng.choice(pins))
        else:
            used = {record["start_ts"] for record in self.active.values()}
            pins = [pin for pin in self.store.snapshot()["pins"] if pin not in used]
            if pins: self.manager.unpin(self.rng.choice(pins))
    def check_invariants(self):
        snap = self.store.snapshot()
        manager = self.manager.snapshot()
        assert snap["latest"] == manager["clock"]
        assert snap["horizon"] <= self.manager.watermark()
        assert all(snap["horizon"] <= pin for pin in snap["pins"])
        assert sum(map(len, snap["versions"].values())) <= contract.MAX_VERSIONS
        kept = []
        for snap_ts, request, reply in self.observations:
            if snap["horizon"] <= snap_ts <= snap["latest"]:
                assert self.store.handle(request) == reply, (snap_ts, request, reply)
                kept.append((snap_ts, request, reply))
        self.observations = kept
    def run(self, steps):
        for _ in range(steps):
            roll = self.rng.random()
            if roll < 0.16 or not self.active:
                self.begin()
            elif roll < 0.34:
                current = self.rng.choice(list(self.active))
                self.read(current, self.active[current])
            elif roll < 0.45:
                current = self.rng.choice(list(self.active))
                self.scan(current, self.active[current])
            elif roll < 0.65:
                current = self.rng.choice(list(self.active))
                key = self.rng.choice(["a", "b", "c", "d", "e", "f"])
                value = None if self.rng.random() < 0.2 else f"v{self.rng.randrange(8)}"
                self.manager.write(current, key, value)
                self.active[current]["writes"][key] = value
            elif roll < 0.82:
                current = self.rng.choice(list(self.active))
                self.commit(current, self.active[current])
            elif roll < 0.9:
                current = self.rng.choice(list(self.active))
                self.manager.abort(current)
                del self.active[current]
            else:
                try:
                    self.maintenance(self.rng.random())
                except ContractError as error:
                    assert error.code == "capacity", error.code
            self.check_invariants()
class SimulationTest(unittest.TestCase):
    def test_seeded_interleavings_faults_and_serial_replay(self):
        for seed in range(16):
            with self.subTest(seed=seed):
                Workload(seed).run(180)
if __name__ == "__main__":
    unittest.main()
'''
