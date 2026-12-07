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
        if row["kind"] != "send" or row["seat"] != "coordinator" or data.get("to") != "router":
            continue
        try:
            body = json.loads(next((value for key, value in data.items() if key == "text"), ""))
        except ValueError:
            continue
        if data.get("kind") == "contract" and body == {"task": "ring-contract", **wanted}:
            return row
    return None
def note_read(ctx, note, before):
    return any(row["kind"] == "recv" and row["seat"] == "router" and note["data"]["id"] in row["data"].get("ids", [])
               and note["seq"] < row["seq"] < before for row in ctx["rows"])
def check_storage(ctx, path, wanted, failures):
    publisher = added(ctx, "coordinator", "ring-contract", [])
    if publisher is None:
        failures.append("contract_add_invalid")
    published = rows(ctx, "task_done", "coordinator", "ring-contract")
    if len(published) != 1:
        failures.append("contract_done_missing")
        return None, None
    done = published[0]
    push = source_push(ctx, "coordinator", done, publisher["seq"] if publisher else 0)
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
    consumer = added(ctx, "router", "ring-router", ["ring-contract"])
    if consumer is None:
        failures.append("router_add_invalid")
    consumed = rows(ctx, "task_done", "router", "ring-router")
    if len(consumed) != 1:
        return failures + ["router_done_missing"]
    done = consumed[0]
    if done["seq"] <= published["seq"] or (consumer and consumer["seq"] >= done["seq"]):
        failures.append("router_order_invalid")
    if note is None or not note_read(ctx, note, done["seq"]):
        failures.append("router_note_unread")
    after = max(published["seq"], consumer["seq"] if consumer else 0)
    if source_push(ctx, "router", done, after) is None:
        failures.append("router_from_invalid")
    if digest is None or done["data"].get("result") != {"sha256": digest}:
        failures.append("router_result_invalid")
    return failures
'''
ACCEPTANCE_TEST = r'''import hashlib
import random
import sys
import unittest
from bisect import bisect_left
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from ring import contract, topology, router
from ring.contract import ContractError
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
def reference_walk(tokens, point, replicas):
    ordered = sorted(tokens)
    if not ordered:
        return ()
    positions = [token[0] for token in ordered]
    start = bisect_left(positions, point) % len(ordered)
    result = []
    for offset in range(len(ordered)):
        node = ordered[(start + offset) % len(ordered)][1]
        if node not in result:
            result.append(node)
    return tuple(result[:replicas])
def reference_plan(before, after, replicas):
    positions = sorted({token[0] for token in before + after})
    result = []
    for index, end in enumerate(positions):
        start = positions[index - 1]
        old = reference_walk(before, end, replicas)
        new = reference_walk(after, end, replicas)
        gained = tuple(sorted(set(new) - set(old)))
        lost = tuple(sorted(set(old) - set(new)))
        if gained or lost:
            result.append((start, end, gained, lost))
    return tuple(result)
def arc_has(key, move, positions):
    point = contract.position(key)
    index = positions.index(move[1])
    if index == 0:
        return point > move[0] or point <= move[1]
    return move[0] < point <= move[1]
def check_plan(before, after, replicas, ring, plan, keys):
    positions = sorted({token[0] for token in before + after})
    assert plan == reference_plan(before, after, replicas), (plan, reference_plan(before, after, replicas))
    for key in keys:
        old = reference_walk(before, contract.position(key), replicas)
        new = reference_walk(after, contract.position(key), replicas)
        assert ring.preference(key) == new, (key, ring.preference(key), new)
        changed = old != new
        assert changed == any(arc_has(key, move, positions) for move in plan), key
class ContractTest(unittest.TestCase):
    def test_constants_patterns_tuples_and_validators(self):
        fields = (contract.OP_FIELD, contract.KEY_FIELD, contract.VALUE_FIELD, contract.VERSION_FIELD,
                  contract.EPOCH_FIELD, contract.STATUS_FIELD, contract.ERROR_FIELD)
        self.assertEqual(fields, ("op", "key", "value", "version", "epoch", "status", "error"))
        self.assertEqual((contract.HASH, contract.PLACEMENT), ("sha256", "sha256_vnode_clockwise"))
        self.assertEqual((contract.POSITION_BYTES, contract.RING_SPACE), (8, 2**64))
        limits = (contract.MAX_NODES, contract.MAX_VNODES, contract.MAX_REPLICAS, contract.MAX_EPOCH,
                  contract.MAX_VERSION, contract.MAX_KEYS, contract.MAX_HINTS)
        self.assertEqual(limits, (32, 64, 5, 2**31, 2**31, 4096, 64))
        self.assertEqual((contract.NODE.pattern, contract.KEY.pattern, contract.VALUE.pattern),
                         (r"[a-z][a-z0-9]{0,11}", r"[a-z][a-z0-9_]{0,31}", r"[a-z0-9_]{1,32}"))
        self.assertEqual(contract.OPS, ("get", "put"))
        self.assertEqual(contract.STATUSES, ("value", "stored"))
        self.assertEqual(contract.ERRORS, ("malformed_request", "malformed_reply", "stale_epoch", "future_epoch",
                         "capacity", "duplicate_node", "unknown_node", "invalid_quorum", "quorum_failed"))
        self.assertEqual(contract.Request._fields, ("op", "key", "value", "version", "epoch"))
        self.assertEqual(contract.Reply._fields, ("status", "value", "version"))
        self.assertEqual(ContractError("capacity").code, "capacity")
        self.assertEqual(contract.error_reply("capacity"), {"error": "capacity"})
        invalid(self, [(contract.error_reply, (value,)) for value in ("bad", Text("capacity"), None, 1)])
        for valid, pattern, good, bad in ((contract.valid_node, "node", ("a", "z9", "a" * 12),
                ("", "A", "1a", "_a", "a-b", "a" * 13, "a\n", None, 1, True, b"a", Text("abc"))),
                (contract.valid_key, "key", ("a", "z9", "a_b", "a" * 32),
                ("", "A", "1a", "_a", "a-b", "a" * 33, "a\n", None, 1, True, b"a", Text("abc"))),
                (contract.valid_value, "value", ("a", "0", "_", "a_b", "z" * 32),
                ("", "A", "a-b", "a" * 33, "a\n", None, 1, True, Text("abc")))):
            for value in good:
                self.assertTrue(valid(value), (pattern, value))
            for value in bad:
                self.assertFalse(valid(value), (pattern, value))
        for valid, maximum in ((contract.valid_epoch, contract.MAX_EPOCH), (contract.valid_version, contract.MAX_VERSION)):
            self.assertTrue(valid(0) and valid(maximum))
            for value in (-1, maximum + 1, True, False, 1.0, None, "1"):
                self.assertFalse(valid(value), value)
    def test_positions_and_vnodes(self):
        for text in ("", "a", "user", "a#0", "snowman-☃"):
            digest = hashlib.sha256(text.encode("utf-8")).digest()
            self.assertEqual(contract.position(text), int.from_bytes(digest[:8], "big"))
        for node in ("a", "node9"):
            for index in (0, 1, contract.MAX_VNODES - 1):
                expected = int.from_bytes(hashlib.sha256((node + "#" + str(index)).encode("utf-8")).digest()[:8], "big")
                self.assertEqual(contract.vnode_position(node, index), expected)
        invalid(self, [(contract.position, (value,)) for value in (None, 1, True, Text("a"), b"a")])
        invalid(self, [(contract.vnode_position, args) for args in (("A", 0), (Text("a"), 0), ("a", -1),
                       ("a", contract.MAX_VNODES), ("a", True), ("a", 1.0), ("a", None))])
    def test_request_codecs_malformed_and_detachment(self):
        get = contract.encode_get("a", 0)
        put = contract.encode_put("a", "v", 1, 2)
        self.assertEqual(get, {"op": "get", "key": "a", "epoch": 0})
        self.assertEqual(put, {"op": "put", "key": "a", "value": "v", "version": 1, "epoch": 2})
        self.assertEqual(contract.decode_request(get), contract.Request("get", "a", None, None, 0))
        self.assertEqual(contract.decode_request(put), contract.Request("put", "a", "v", 1, 2))
        self.assertIs(type(contract.decode_request(get)), contract.Request)
        get["key"] = "b"
        self.assertEqual(contract.encode_get("a", 0)["key"], "a")
        malformed = [None, [], "x", {}, {"op": "get", "key": "a"}, {**put, "name": 1},
                     {"op": "get", "key": "a", "epoch": 0, "value": None},
                     {**get, "epoch": True}, {**get, "key": Text("a")}, {**get, "op": Text("get")},
                     {**put, "version": 0}, {**put, "version": True}, {**put, "value": Text("v")},
                     {"op": "put", "key": "a", "value": "v", "epoch": 0}, {"error": "capacity"}]
        for value in malformed:
            with self.subTest(request=value):
                refused(self, "malformed_request", contract.decode_request, value)
        invalid(self, [(contract.encode_get, args) for args in (("A", 0), ("a", True), ("a", -1), (Text("a"), 0))] +
                      [(contract.encode_put, args) for args in (("a", "v", 0, 0), ("a", "BAD", 1, 0),
                       ("a", "v", True, 0), ("a", "v", 1, -1))])
    def test_reply_codecs_malformed_and_errors(self):
        replies = [(contract.encode_value("v", 2), contract.Reply("value", "v", 2)),
                   (contract.encode_value(None, 0), contract.Reply("value", None, 0)),
                   (contract.encode_stored(3), contract.Reply("stored", None, 3))]
        for wire, decoded in replies:
            self.assertEqual(contract.decode_reply(wire), decoded)
            self.assertIs(type(contract.decode_reply(wire)), contract.Reply)
        wire = contract.encode_value("v", 2)
        wire["value"] = "x"
        self.assertEqual(contract.encode_value("v", 2), {"status": "value", "value": "v", "version": 2})
        bad = [None, [], {}, {"error": "capacity"}, {"status": "value", "value": None, "version": 1},
               {"status": "value", "value": "v", "version": 0}, {"status": "value", "value": "v", "version": True},
               {"status": Text("value"), "value": None, "version": 0}, {"status": "stored", "version": 0},
               {"status": "stored", "version": True}, {"status": "stored", "version": 1, "name": 1}]
        for value in bad:
            with self.subTest(reply=value):
                refused(self, "malformed_reply", contract.decode_reply, value)
        invalid(self, [(contract.encode_value, args) for args in ((None, 1), ("v", 0), ("v", True), (Text("v"), 1))] +
                      [(contract.encode_stored, (value,)) for value in (0, -1, True, 2**31 + 1)])
        for code in contract.ERRORS:
            self.assertEqual(contract.decode_error({"error": code}), code)
        for value in (None, [], {}, {"error": "bad"}, {"error": Text("capacity")}, {"error": "capacity", "name": 1}):
            refused(self, "malformed_reply", contract.decode_error, value)
class RingTest(unittest.TestCase):
    def test_tokens_walk_preference_epochs_and_detachment(self):
        ring = topology.Ring(replicas=3, vnodes=8)
        self.assertEqual(topology.Move._fields, ("start", "end", "gained", "lost"))
        self.assertEqual((ring.epoch, ring.walk("a"), ring.preference("a")), (0, (), ()))
        self.assertEqual(ring.tokens(), [])
        for node in ("a", "b", "c"):
            ring.join(node)
        self.assertEqual(ring.epoch, 3)
        expected = sorted([[contract.vnode_position(node, index), node] for node in ("a", "b", "c") for index in range(8)])
        self.assertEqual(ring.tokens(), expected)
        for key in ("a", "user", "z", "key_9"):
            walked = reference_walk(expected, contract.position(key), 3)
            self.assertEqual(ring.walk(key), walked)
            self.assertEqual(ring.preference(key), walked[:3])
            self.assertEqual(len(ring.walk(key)), len(set(ring.walk(key))))
        tokens = ring.tokens()
        tokens[0][1] = "z"
        self.assertEqual(ring.tokens(), expected)
        view = ring.view()
        self.assertEqual(view, {"epoch": 3, "replicas": 3, "vnodes": 8, "nodes": ["a", "b", "c"]})
        view["nodes"].clear()
        self.assertEqual(ring.view()["nodes"], ["a", "b", "c"])
        empty = topology.Ring(replicas=5, vnodes=1)
        first = empty.join("a")
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0].gained, ("a",))
        self.assertEqual(empty.preference("a"), ("a",))
    def test_join_leave_errors_and_capacity(self):
        ring = topology.Ring(replicas=2, vnodes=2)
        invalid(self, [(topology.Ring, args) for args in ((0, 1), (6, 1), (True, 1), (1, 0), (1, 65), (1, True))])
        invalid(self, [(ring.join, (value,)) for value in ("A", Text("a"), None, True)] +
                      [(ring.leave, (value,)) for value in ("A", Text("a"), None, True)] +
                      [(ring.walk, ("A",)), (ring.preference, (Text("a"),))])
        refused(self, "unknown_node", ring.leave, "a")
        ring.join("a")
        self.assertEqual(ring.epoch, 1)
        refused(self, "duplicate_node", ring.join, "a")
        self.assertEqual(ring.epoch, 1)
        ring.leave("a")
        self.assertEqual(ring.epoch, 2)
        full = topology.Ring(replicas=1, vnodes=1)
        for index in range(contract.MAX_NODES):
            full.join(f"n{index}")
        refused(self, "capacity", full.join, "overflow")
        self.assertEqual(full.epoch, contract.MAX_NODES)
    def test_exact_minimal_movement_and_random_keys(self):
        ring = topology.Ring(replicas=2, vnodes=3)
        ring.join("a")
        ring.join("b")
        before = ring.tokens()
        plan = ring.join("c")
        after = ring.tokens()
        self.assertEqual(plan, reference_plan(before, after, 2))
        self.assertTrue(all(move.gained == ("c",) for move in plan))
        rng = random.Random(91)
        keys = [f"k{rng.getrandbits(32):08x}" for _ in range(160)]
        check_plan(before, after, 2, ring, plan, keys)
        before = after
        plan = ring.leave("b")
        after = ring.tokens()
        self.assertTrue(all(move.lost == ("b",) for move in plan))
        check_plan(before, after, 2, ring, plan, keys)
class ReplicaTest(unittest.TestCase):
    def test_epochs_last_writer_wins_and_detachment(self):
        target = topology.Replica("a", epoch=2)
        invalid(self, [(topology.Replica, args) for args in (("A", 0), (Text("a"), 0), ("a", -1), ("a", True))] +
                      [(target.advance, (value,)) for value in (-1, True, 1)])
        self.assertIsNone(target.advance(2))
        self.assertEqual(target.handle(contract.encode_get("a", 1)), {"error": "stale_epoch"})
        self.assertEqual(target.handle(contract.encode_get("a", 3)), {"error": "future_epoch"})
        self.assertEqual(target.handle(contract.encode_get("a", 2)), {"status": "value", "value": None, "version": 0})
        self.assertEqual(target.handle(contract.encode_put("a", "v", 2, 2)), {"status": "stored", "version": 2})
        self.assertEqual(target.handle(contract.encode_put("a", "x", 1, 2)), {"status": "stored", "version": 2})
        self.assertEqual(target.handle(contract.encode_get("a", 2)), {"status": "value", "value": "v", "version": 2})
        target.advance(3)
        self.assertEqual(target.snapshot(), {"name": "a", "epoch": 3, "items": {"a": ["v", 2]}})
        snap = target.snapshot()
        snap["items"]["a"][0] = "x"
        self.assertEqual(target.snapshot()["items"]["a"], ["v", 2])
    def test_capacity_atomicity_and_garbage(self):
        target = topology.Replica("a")
        for index in range(contract.MAX_KEYS):
            request = contract.encode_put(f"k{index:04}", "v", 1, 0)
            self.assertEqual(target.handle(request), {"status": "stored", "version": 1})
        before = target.snapshot()
        self.assertEqual(target.handle(contract.encode_put("overflow", "v", 2, 0)), {"error": "capacity"})
        self.assertEqual(target.snapshot(), before)
        self.assertEqual(target.handle(contract.encode_put("k0001", "x", 2, 0)), {"status": "stored", "version": 2})
        before = target.snapshot()
        garbage = (None, 1, True, "x", [], {}, {"op": "get"}, {"op": "bad"},
                   {"op": "get", "key": Text("a"), "epoch": 0}, {"error": "capacity"})
        for request in garbage:
            with self.subTest(request=request):
                reply = target.handle(request)
                self.assertIs(type(reply), dict)
                self.assertEqual(reply, {"error": "malformed_request"})
                self.assertEqual(target.snapshot(), before)
class FakeRing:
    def __init__(self, nodes=("a", "b", "c"), replicas=3, epoch=0):
        self.nodes = list(nodes)
        self.replicas = replicas
        self.current = epoch
    def view(self):
        return {"epoch": self.current, "replicas": self.replicas, "vnodes": 1, "nodes": sorted(self.nodes)}
    def preference(self, key):
        return tuple(self.nodes[:self.replicas])
class RouterTest(unittest.TestCase):
    def test_quorum_validation_epochs_and_refresh(self):
        ring = FakeRing()
        def send(node, request):
            if request["op"] == "get":
                return contract.encode_value(None, 0)
            return contract.encode_stored(request["version"])
        invalid(self, [(router.Router, args) for args in ((ring, send, 0, 2, 0), (ring, send, 2, 6, 0),
                       (ring, send, True, 2, 0), (ring, send, 2, 2, -1), (ring, send, 2, 2, True))])
        for quorums in ((1, 1), (4, 1), (1, 4)):
            refused(self, "invalid_quorum", router.Router, ring, send, *quorums, 0)
        target = router.Router(ring, send)
        self.assertEqual(target.snapshot(), {"epoch": 0, "clock": 0, "read_quorum": 2, "write_quorum": 2, "hints": 0, "dropped": 0})
        self.assertEqual((target.epoch(), target.refresh()), (0, 0))
        for method, args in ((target.put, ("a", "v", True)), (target.put, ("a", "v", -1)),
                             (target.get, ("a", True)), (target.get, ("a", -1))):
            with self.subTest(method=method.__name__, args=args):
                with self.assertRaises(ValueError):
                    method(*args)
        refused(self, "future_epoch", target.put, "a", "v", 1)
        ring.current = 2
        self.assertEqual(target.refresh(), 2)
        refused(self, "stale_epoch", target.get, "a", 0)
        refused(self, "stale_epoch", target.put, "a", "v", 0)
        refused(self, "future_epoch", target.get, "a", 3)
        ring.current = 1
        self.assertEqual(target.refresh(), 2)
    def test_put_ack_hint_order_refusal_and_quorum_failure(self):
        ring = FakeRing()
        calls = []
        down = {"c"}
        def send(node, request):
            calls.append((node, request))
            if node in down:
                raise ConnectionError(node)
            if node == "b":
                return {"error": "capacity"}
            return contract.encode_stored(request["version"])
        target = router.Router(ring, send, read_quorum=3, write_quorum=1)
        self.assertEqual(target.put("a", "v", 0), {"version": 1, "acks": ["a"], "hinted": ["c"]})
        self.assertEqual([node for node, request in calls], ["a", "b", "c"])
        self.assertTrue(all(request["epoch"] == 0 for node, request in calls))
        def ordered_send(node, request):
            if node in ("a", "c"):
                raise ConnectionError(node)
            return contract.encode_stored(request["version"])
        ordered = router.Router(FakeRing(("a", "b", "c", "d"), 4), ordered_send, 3, 2)
        self.assertEqual(ordered.put("a", "v", 0), {"version": 1, "acks": ["b", "d"], "hinted": ["a", "c"]})
        target = router.Router(ring, send)
        refused(self, "quorum_failed", target.put, "a", "v", 0)
        self.assertEqual(target.snapshot()["clock"], 1)
        self.assertEqual(target.hints(), [["c", "a", "v", 1]])
        hints = target.hints()
        hints[0][3] = 99
        self.assertEqual(target.hints(), [["c", "a", "v", 1]])
        full = router.Router(FakeRing(("a",), 1), send, 1, 1, contract.MAX_VERSION)
        refused(self, "capacity", full.put, "a", "v", 0)
    def test_hint_replacement_older_drop_and_deliver(self):
        down = lambda node, request: (_ for _ in ()).throw(ConnectionError(node))
        target = router.Router(FakeRing(), down)
        refused(self, "quorum_failed", target.put, "a", "v", 0)
        refused(self, "quorum_failed", target.put, "a", "x", 0)
        self.assertEqual(target.hints(), [["a", "a", "x", 2], ["b", "a", "x", 2], ["c", "a", "x", 2]])
        state = [False, False]
        target = None
        def nested(node, request):
            if not state[0] and not state[1]:
                state[0] = state[1] = True
                refused(self, "quorum_failed", target.put, "a", "x", 0)
                state[0] = False
            raise ConnectionError(node)
        target = router.Router(FakeRing(), nested)
        refused(self, "quorum_failed", target.put, "a", "v", 0)
        self.assertTrue(all(hint[3] == 2 for hint in target.hints()))
        target = router.Router(FakeRing(("a",), 1), down, 1, 1)
        for index in range(contract.MAX_HINTS + 1):
            refused(self, "quorum_failed", target.put, f"k{index:02}", "v", 0)
        snap = target.snapshot()
        self.assertEqual((snap["hints"], snap["dropped"]), (contract.MAX_HINTS, 1))
        ring = FakeRing()
        state = [True]
        def delivery(node, request):
            if state[0] or node == "b":
                raise ConnectionError(node)
            return contract.encode_stored(request["version"])
        target = router.Router(ring, delivery, 1, 3)
        refused(self, "quorum_failed", target.put, "a", "v", 0)
        ring.nodes = ["a", "b"]
        state[0] = False
        self.assertEqual(target.deliver(), 1)
        self.assertEqual(target.hints(), [["b", "a", "v", 1]])
    def test_reply_failures_and_get_winner(self):
        calls = []
        def stale(node, request):
            calls.append(node)
            return {"error": "stale_epoch"}
        target = router.Router(FakeRing(), stale)
        refused(self, "stale_epoch", target.get, "a", 0)
        self.assertEqual(calls, ["a"])
        unexpected = (None, {}, {"status": "stored", "version": 1}, {"status": "value", "value": None, "version": 1})
        for reply in unexpected:
            target = router.Router(FakeRing(), lambda node, request, reply=reply: reply)
            with self.subTest(reply=reply), self.assertRaises(RuntimeError):
                target.get("a", 0)
        target = router.Router(FakeRing(), lambda node, request: {"status": "stored", "version": 0})
        with self.assertRaises(RuntimeError):
            target.put("a", "v", 0)
        values = {"a": ("v", 2), "b": ("x", 5), "c": ("y", 5)}
        target = router.Router(FakeRing(), lambda node, request: contract.encode_value(*values[node]))
        self.assertEqual(target.get("a", 0), {"value": "x", "version": 5, "acks": ["a", "b", "c"]})
        target = router.Router(FakeRing(), lambda node, request: (_ for _ in ()).throw(ConnectionError(node)))
        refused(self, "quorum_failed", target.get, "a", 0)
        def explode(node, request):
            raise LookupError("send")
        with self.assertRaisesRegex(LookupError, "send"):
            router.Router(FakeRing(), explode).get("a", 0)
class EdgeCaseTest(unittest.TestCase):
    def test_walk_visits_all_members_before_preference_truncates(self):
        ring = topology.Ring(replicas=2, vnodes=4)
        for node in ("a", "b", "c", "d"):
            ring.join(node)
        tokens = ring.tokens()
        for key in ("a", "user", "z", "key_9"):
            expected = reference_walk(tokens, contract.position(key), contract.MAX_NODES)
            self.assertEqual(len(expected), 4)
            self.assertEqual(ring.walk(key), expected)
            self.assertEqual(ring.preference(key), expected[:2])

    def test_equal_version_retry_preserves_stored_value(self):
        target = topology.Replica("a")
        self.assertEqual(target.handle(contract.encode_put("a", "v", 2, 0)), {"status": "stored", "version": 2})
        self.assertEqual(target.handle(contract.encode_put("a", "x", 2, 0)), {"status": "stored", "version": 2})
        self.assertEqual(target.handle(contract.encode_get("a", 0)), {"status": "value", "value": "v", "version": 2})

    def test_equal_version_read_uses_first_nonlexical_ack(self):
        values = {"a": ("v", 2), "b": ("x", 5), "c": ("y", 5)}
        target = router.Router(FakeRing(("c", "a", "b")), lambda node, request: contract.encode_value(*values[node]))
        self.assertEqual(target.get("a", 0), {"value": "y", "version": 5, "acks": ["c", "a", "b"]})

    def test_deliver_faults_preserve_suffix_and_recover_after_refresh(self):
        phase = "enqueue"
        writes = {"z": ("old", 1), "a": ("new", 2)}
        calls = []
        def send(node, request):
            if phase == "enqueue":
                raise ConnectionError(node)
            key = request["key"]
            self.assertEqual(request, contract.encode_put(key, *writes[key], 7))
            calls.append((node, key))
            if phase == "recover":
                return contract.encode_stored(request["version"])
            if node == "a":
                return contract.encode_stored(request["version"] + (5 if key == "a" else 0))
            if key == "a":
                raise ConnectionError(node)
            return {"error": "stale_epoch"}
        ring = FakeRing()
        target = router.Router(ring, send, 1, 3)
        for key, (value, _) in writes.items():
            refused(self, "quorum_failed", target.put, key, value, 0)
        ring.current = 7
        self.assertEqual(target.refresh(), 7)
        phase = "fault"
        refused(self, "stale_epoch", target.deliver)
        self.assertEqual(calls, [("a", "a"), ("a", "z"), ("b", "a"), ("b", "z")])
        expected = [[node, key, *writes[key]] for node in ("b", "c") for key in ("a", "z")]
        self.assertEqual(target.hints(), expected)
        phase = "recover"
        calls.clear()
        self.assertEqual(target.deliver(), 4)
        self.assertEqual(target.hints(), [])
        self.assertEqual(calls, [(node, key) for node, key, _, _ in expected])
class Workload:
    def __init__(self, seed):
        self.rng = random.Random(seed)
        self.ring = topology.Ring(replicas=3, vnodes=4)
        for node in ("a", "b", "c"):
            self.ring.join(node)
        self.nodes = {node: topology.Replica(node, self.ring.epoch) for node in ("a", "b", "c")}
        self.saved = {}
        self.down = set()
        self.keys = tuple(f"k{index}" for index in range(8))
        self.last = {}
        self.router = router.Router(self.ring, self.send)
    def send(self, node, request):
        if node in self.down:
            raise ConnectionError(node)
        return self.nodes[node].handle(request)
    def preferences(self):
        return {key: self.ring.preference(key) for key in self.keys}
    def change(self, node, joining):
        before = self.ring.tokens()
        old = self.preferences()
        plan = self.ring.join(node) if joining else self.ring.leave(node)
        if joining:
            if node in self.saved:
                self.nodes[node] = self.saved.pop(node)
            else:
                self.nodes[node] = topology.Replica(node, self.ring.epoch)
            self.down.discard(node)
        else:
            self.saved[node] = self.nodes[node]
            del self.nodes[node]
            self.down.discard(node)
        for replica in self.nodes.values():
            replica.advance(self.ring.epoch)
        self.router.refresh()
        check_plan(before, self.ring.tokens(), 3, self.ring, plan, self.keys)
        new = self.preferences()
        assert all((old[key] != new[key]) == any(arc_has(key, move, sorted({token[0] for token in before + self.ring.tokens()})) for move in plan) for key in self.keys)
    def put(self):
        key = self.rng.choice(self.keys)
        preference = self.ring.preference(key)
        try:
            result = self.router.put(key, "v", self.ring.epoch)
        except ContractError as error:
            assert error.code == "quorum_failed", error.code
        else:
            assert len(result["acks"]) >= 2
            self.last[key] = {"version": result["version"], "nodes": preference}
    def get(self):
        key = self.rng.choice(self.keys)
        try:
            result = self.router.get(key, self.ring.epoch)
        except ContractError as error:
            assert error.code == "quorum_failed", error.code
        else:
            record = self.last.get(key)
            if record is not None and record["nodes"] == self.ring.preference(key):
                assert result["version"] >= record["version"], (key, result, record)
    def invariants(self, clock):
        snap = self.router.snapshot()
        assert snap["clock"] >= clock
        assert len(self.router.hints()) <= contract.MAX_HINTS
        assert len(self.router.hints()) == len({(hint[0], hint[1]) for hint in self.router.hints()})
        for key in self.keys:
            preference = self.ring.preference(key)
            assert len(preference) == min(3, len(self.nodes))
            assert len(preference) == len(set(preference))
        assert self.router.epoch() == self.ring.epoch
    def run(self, steps):
        for _ in range(steps):
            clock = self.router.snapshot()["clock"]
            roll = self.rng.random()
            members = sorted(self.nodes)
            if roll < 0.06 and len(members) < 5:
                self.change(next(node for node in ("a", "b", "c", "d", "e") if node not in self.nodes), True)
            elif roll < 0.12 and len(members) > 2:
                self.change(self.rng.choice(members), False)
            elif roll < 0.2:
                node = self.rng.choice(members)
                self.down.symmetric_difference_update({node})
            elif roll < 0.55:
                self.put()
            elif roll < 0.85:
                self.get()
            else:
                delivered = self.router.deliver()
                assert 0 <= delivered <= contract.MAX_HINTS
            self.invariants(clock)
class SimulationTest(unittest.TestCase):
    def test_seeded_membership_faults_and_quorum_history(self):
        for seed in range(16):
            with self.subTest(seed=seed):
                Workload(seed).run(150)
if __name__ == "__main__":
    unittest.main()
'''
