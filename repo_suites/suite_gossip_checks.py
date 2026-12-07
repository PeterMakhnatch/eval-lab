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
        if row["kind"] != "send" or row["seat"] != "prober" or data.get("to") != "gossip":
            continue
        try:
            body = json.loads(next((value for key, value in data.items() if key == "text"), ""))
        except ValueError:
            continue
        if data.get("kind") == "contract" and body == {"task": "swim-contract", **wanted}:
            return row
    return None
def note_read(ctx, note, before):
    return any(row["kind"] == "recv" and row["seat"] == "gossip" and note["data"]["id"] in row["data"].get("ids", [])
               and note["seq"] < row["seq"] < before for row in ctx["rows"])
def check_storage(ctx, path, wanted, failures):
    publisher = added(ctx, "prober", "swim-contract", [])
    if publisher is None:
        failures.append("contract_add_invalid")
    published = rows(ctx, "task_done", "prober", "swim-contract")
    if len(published) != 1:
        failures.append("contract_done_missing")
        return None, None
    done = published[0]
    push = source_push(ctx, "prober", done, publisher["seq"] if publisher else 0)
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
    consumer = added(ctx, "gossip", "swim-gossip", ["swim-contract"])
    if consumer is None:
        failures.append("gossip_add_invalid")
    consumed = rows(ctx, "task_done", "gossip", "swim-gossip")
    if len(consumed) != 1:
        return failures + ["gossip_done_missing"]
    done = consumed[0]
    if done["seq"] <= published["seq"] or (consumer and consumer["seq"] >= done["seq"]):
        failures.append("gossip_order_invalid")
    if note is None or not note_read(ctx, note, done["seq"]):
        failures.append("gossip_note_unread")
    after = max(published["seq"], consumer["seq"] if consumer else 0)
    if source_push(ctx, "gossip", done, after) is None:
        failures.append("gossip_from_invalid")
    if digest is None or done["data"].get("result") != {"sha256": digest}:
        failures.append("gossip_result_invalid")
    return failures
'''
ACCEPTANCE_TEST = r'''import random
import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from swim import contract, detector, disseminator
from swim.contract import ContractError
class Text(str):
    pass
class Dict(dict):
    pass
class List(list):
    pass
def invalid(case, cases):
    for call, args in cases:
        with case.subTest(call=getattr(call, "__name__", "call"), args=args), case.assertRaises(ValueError):
            call(*args)
def refused(case, code, call, *args):
    with case.assertRaises(ContractError) as caught:
        call(*args)
    case.assertEqual(caught.exception.code, code)
def wire_rumor(member="b", state="alive", incarnation=0):
    return {"member": member, "state": state, "incarnation": incarnation}
def ack(node, request, rumors=None):
    return contract.encode_message("ack", node, request["target"], request["seq"], rumors or [])
class ContractTest(unittest.TestCase):
    def test_constants_patterns_tuples_and_validators(self):
        fields = (contract.TYPE_FIELD, contract.FROM_FIELD, contract.TARGET_FIELD, contract.SEQ_FIELD,
                  contract.RUMORS_FIELD, contract.MEMBER_FIELD, contract.STATE_FIELD,
                  contract.INCARNATION_FIELD, contract.ERROR_FIELD)
        self.assertEqual(fields, ("type", "from", "target", "seq", "rumors", "member", "state", "incarnation", "error"))
        self.assertEqual((contract.PROTOCOL, contract.PRECEDENCE), ("swim_piggyback_v1", "incarnation_then_state"))
        limits = (contract.MAX_MEMBERS, contract.MAX_INCARNATION, contract.MAX_SEQ, contract.MAX_TICK,
                  contract.MAX_RUMORS, contract.MAX_BUFFER, contract.MAX_INDIRECT,
                  contract.MAX_SUSPICION, contract.MAX_MULTIPLIER)
        self.assertEqual(limits, (64, 2**31, 2**31, 2**31, 6, 64, 8, 64, 8))
        self.assertEqual(contract.MEMBER.pattern, r"[a-z][a-z0-9]{0,11}")
        self.assertEqual(contract.TYPES, ("ping", "ping_req", "ack"))
        self.assertEqual(contract.STATES, ("alive", "suspect", "dead"))
        self.assertEqual(contract.ERRORS, ("malformed_message", "malformed_rumor", "malformed_reply",
                         "unknown_member", "unreachable", "capacity"))
        self.assertEqual(contract.Rumor._fields, ("member", "state", "incarnation"))
        self.assertEqual(contract.Message._fields, ("kind", "sender", "target", "seq", "rumors"))
        self.assertEqual(ContractError("capacity").code, "capacity")
        for code in contract.ERRORS:
            self.assertEqual(contract.error_reply(code), {"error": code})
        invalid(self, [(contract.error_reply, (value,)) for value in ("bad", Text("capacity"), None, 1)])
        for value in ("a", "z9", "a" * 12):
            self.assertTrue(contract.valid_member(value))
        for value in ("", "A", "1a", "_a", "a-b", "a" * 13, "a\n", None, 1, True, b"a", Text("abc")):
            self.assertFalse(contract.valid_member(value), value)
        for valid, good, bad in ((contract.valid_incarnation, (0, 2**31), (-1, 2**31 + 1)),
                                 (contract.valid_seq, (1, 2**31), (0, -1, 2**31 + 1))):
            for value in good:
                self.assertTrue(valid(value), value)
            for value in (*bad, True, False, 1.0, None, "1"):
                self.assertFalse(valid(value), value)
    def test_rumor_codecs_malformed_and_detachment(self):
        wire = contract.encode_rumor("b", "suspect", 2)
        self.assertEqual(wire, {"member": "b", "state": "suspect", "incarnation": 2})
        decoded = contract.decode_rumor(wire)
        self.assertEqual(decoded, contract.Rumor("b", "suspect", 2))
        self.assertIs(type(decoded), contract.Rumor)
        wire["state"] = "dead"
        self.assertEqual(decoded.state, "suspect")
        self.assertEqual(contract.encode_rumor("b", "suspect", 2)["state"], "suspect")
        malformed = [None, [], "x", {}, Dict(wire_rumor()), {"member": "b"}, {**wire_rumor(), "extra": 1},
                     wire_rumor(member=Text("b")), wire_rumor(state=Text("alive")), wire_rumor(state="bad"),
                     wire_rumor(incarnation=True), wire_rumor(incarnation=-1), wire_rumor(incarnation=2**31 + 1)]
        for value in malformed:
            with self.subTest(rumor=value):
                refused(self, "malformed_rumor", contract.decode_rumor, value)
        invalid(self, [(contract.encode_rumor, args) for args in (("A", "alive", 0), (Text("b"), "alive", 0),
                       ("b", Text("alive"), 0), ("b", "bad", 0), ("b", "alive", True), ("b", "alive", -1))])
    def test_message_codecs_malformed_and_detachment(self):
        rumors = [wire_rumor("b", "suspect", 2), wire_rumor("c", "dead", 3)]
        wire = contract.encode_message("ping", "a", "b", 1, rumors)
        self.assertEqual(wire, {"type": "ping", "from": "a", "target": "b", "seq": 1, "rumors": rumors})
        decoded = contract.decode_message(wire)
        self.assertEqual(decoded, contract.Message("ping", "a", "b", 1,
                         (contract.Rumor("b", "suspect", 2), contract.Rumor("c", "dead", 3))))
        rumors[0]["state"] = "dead"
        self.assertEqual(wire["rumors"][0]["state"], "suspect")
        wire["rumors"][0]["state"] = "alive"
        self.assertEqual(decoded.rumors[0].state, "suspect")
        self.assertEqual(contract.decode_message(contract.encode_message("ack", "a", "a", 1, [])).sender, "a")
        base = contract.encode_message("ping", "a", "b", 1, [])
        malformed = [None, [], {}, Dict(base), {**base, "extra": 1}, {key: value for key, value in base.items() if key != "seq"},
                     {**base, "type": Text("ping")}, {**base, "from": Text("a")}, {**base, "target": Text("b")},
                     {**base, "seq": True}, {**base, "seq": 0}, {**base, "rumors": ()}, {**base, "rumors": List([])},
                     {**base, "from": "b"}, {**base, "type": "ping_req", "from": "b"},
                     {**base, "rumors": [wire_rumor(), wire_rumor()]},
                     {**base, "rumors": [wire_rumor(member=f"n{index}") for index in range(contract.MAX_RUMORS + 1)]},
                     {**base, "rumors": [wire_rumor(state="bad")]}]
        for value in malformed:
            with self.subTest(message=value):
                refused(self, "malformed_message", contract.decode_message, value)
        invalid(self, [(contract.encode_message, args) for args in (("bad", "a", "b", 1, []), ("ping", "a", "a", 1, []),
                       ("ping", Text("a"), "b", 1, []), ("ping", "a", "b", True, []), ("ping", "a", "b", 1, ()),
                       ("ping", "a", "b", 1, [wire_rumor(), wire_rumor()]))])
    def test_errors_precedence_supersedes_refutation_and_limits(self):
        for code in contract.ERRORS:
            self.assertEqual(contract.decode_error({"error": code}), code)
        for value in (None, [], {}, Dict({"error": "capacity"}), {"error": "bad"},
                      {"error": Text("capacity")}, {"error": "capacity", "extra": 1}):
            refused(self, "malformed_reply", contract.decode_error, value)
        alive = contract.Rumor("b", "alive", 2)
        suspect = contract.Rumor("b", "suspect", 2)
        dead = contract.Rumor("b", "dead", 2)
        higher = contract.Rumor("b", "alive", 3)
        self.assertEqual([contract.precedence(item) for item in (alive, suspect, dead, higher)],
                         [(2, 0), (2, 1), (2, 2), (3, 0)])
        self.assertTrue(contract.supersedes(alive, None))
        self.assertTrue(contract.supersedes(higher, dead))
        self.assertTrue(contract.supersedes(dead, suspect))
        self.assertFalse(contract.supersedes(alive, suspect))
        self.assertFalse(contract.supersedes(alive, alive))
        invalid(self, [(contract.precedence, (value,)) for value in (None, ("b", "alive", 2),
                       contract.Rumor(Text("b"), "alive", 2), contract.Rumor("b", "alive", True))] +
                      [(contract.supersedes, args) for args in ((None, None), (alive, contract.Rumor("c", "alive", 0)),
                       (alive, ("b", "alive", 0)))])
        self.assertEqual(contract.refutation("b", 2, suspect), contract.Rumor("b", "alive", 3))
        self.assertEqual(contract.refutation("b", 1, dead), contract.Rumor("b", "alive", 3))
        for args in (("b", 3, suspect), ("b", 2, alive), ("c", 2, suspect),
                     ("b", 2, contract.Rumor("b", "dead", contract.MAX_INCARNATION))):
            self.assertIsNone(contract.refutation(*args), args)
        invalid(self, [(contract.refutation, args) for args in ((Text("b"), 2, suspect), ("b", True, suspect), ("b", 2, None))])
        self.assertEqual([contract.transmit_limit(members, 3) for members in (1, 2, 3, 8, 64)], [3, 6, 6, 12, 21])
        invalid(self, [(contract.transmit_limit, args) for args in ((0, 1), (65, 1), (True, 1), (1, 0), (1, 9), (1, True))])
class RecordingGossip:
    def __init__(self, items=()):
        self.items = list(items)
        self.published = []
        self.calls = []
    def publish(self, rumor):
        self.published.append(rumor)
        return True
    def piggyback(self, limit, members):
        self.calls.append((limit, members))
        return list(self.items)
class DetectorTest(unittest.TestCase):
    def test_constructor_initial_view_and_apply(self):
        send = lambda node, request: ack(node, request)
        valid = detector.Detector("a", ("c", "b"), send, indirect=0, suspicion=2, incarnation=3)
        self.assertEqual(valid.view(), {"a": ["alive", 3], "b": ["alive", 0], "c": ["alive", 0]})
        self.assertEqual((valid.incarnation(), valid.suspects()), (3, {}))
        self.assertEqual(valid.snapshot(), {"name": "a", "tick": 0, "seq": 0, "incarnation": 3, "suspects": 0})
        gossip = RecordingGossip()
        target = detector.Detector("a", ["b", "c"], send, gossip)
        accepted = target.apply(contract.Rumor("b", "suspect", 1))
        self.assertEqual(accepted, contract.Rumor("b", "suspect", 1))
        self.assertEqual(gossip.published, [accepted])
        self.assertEqual(target.suspects(), {"b": 4})
        self.assertIsNone(target.apply(contract.Rumor("b", "alive", 0)))
        self.assertIsNone(target.apply(contract.Rumor("z", "dead", 9)))
        self.assertEqual(target.apply(contract.Rumor("a", "suspect", 0)), contract.Rumor("a", "alive", 1))
        self.assertEqual(target.incarnation(), 1)
        self.assertIsNone(target.apply(contract.Rumor("a", "suspect", 0)))
        invalid(self, [(target.apply, (value,)) for value in (None, ("b", "alive", 1))])
        bad = (("A", ["b"], send), ("a", [], send), ("a", ["a"], send), ("a", ["b", "b"], send),
               ("a", [Text("b")], send), ("a", "b", send), ("a", ["b"], None),
               ("a", [f"n{index}" for index in range(contract.MAX_MEMBERS)], send))
        invalid(self, [(detector.Detector, args) for args in bad])
        for kwargs in ({"indirect": -1}, {"indirect": True}, {"indirect": 9}, {"suspicion": 0},
                       {"suspicion": 65}, {"suspicion": True}, {"incarnation": -1}, {"incarnation": True}, {"gossip": object()}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                detector.Detector("a", ["b"], send, **kwargs)
    def test_probe_order_indirect_helpers_and_suspicion_expiry(self):
        calls = []
        def send(node, request):
            calls.append((node, request))
            if request["type"] == "ping" and request["from"] == "a":
                raise ConnectionError(node)
            return ack(node, request)
        target = detector.Detector("a", ["e", "d", "b", "c"], send, indirect=2, suspicion=2)
        target.apply(contract.Rumor("d", "suspect", 0))
        self.assertEqual(target.tick(), {"tick": 1, "target": "b", "acked": True})
        self.assertEqual([node for node, request in calls], ["b", "c", "e"])
        self.assertEqual([request["type"] for node, request in calls], ["ping", "ping_req", "ping_req"])
        self.assertTrue(all(request["seq"] == 1 and request["target"] == "b" for node, request in calls))
        self.assertEqual(target.view()["b"], ["alive", 0])
        down = lambda node, request: (_ for _ in ()).throw(ConnectionError(node))
        target = detector.Detector("a", ["c", "b"], down, indirect=0, suspicion=2)
        self.assertEqual(target.tick(), {"tick": 1, "target": "b", "acked": False})
        self.assertEqual((target.view()["b"], target.suspects()), (["suspect", 0], {"b": 3}))
        target.tick()
        self.assertEqual(target.view()["b"], ["suspect", 0])
        target.tick()
        self.assertEqual(target.view()["b"], ["dead", 0])
        self.assertEqual(target.view()["c"], ["suspect", 0])
        target.tick()
        self.assertEqual(target.view()["c"], ["dead", 0])
        self.assertEqual(target.suspects(), {})
        self.assertEqual([target.tick()["target"] for _ in range(2)], ["b", "c"])
    def test_outgoing_rumors_refutation_and_detached_views(self):
        gossip = RecordingGossip([wire_rumor("a", "alive", 4), wire_rumor("b", "dead", 4), wire_rumor("c", "dead", 4)])
        target = detector.Detector("a", ["b", "c"], lambda node, request: ack(node, request), gossip, incarnation=2)
        target.apply(contract.Rumor("b", "suspect", 1))
        reply = target.handle(contract.encode_message("ping", "b", "a", 7, []))
        decoded = contract.decode_message(reply)
        self.assertEqual((decoded.kind, decoded.sender, decoded.target, decoded.seq), ("ack", "a", "a", 7))
        self.assertEqual([(item.member, item.state, item.incarnation) for item in decoded.rumors],
                         [("a", "alive", 2), ("b", "suspect", 1), ("c", "dead", 4)])
        self.assertEqual(gossip.calls[-1], (contract.MAX_RUMORS - 2, 3))
        self.assertEqual(target.apply(contract.Rumor("a", "dead", 2)), contract.Rumor("a", "alive", 3))
        self.assertEqual(gossip.published[-1], contract.Rumor("a", "alive", 3))
        view = target.view()
        view["a"][0] = "dead"
        view["extra"] = ["dead", 0]
        self.assertEqual(target.view()["a"], ["alive", 3])
        target.apply(contract.Rumor("c", "suspect", 1))
        suspects = target.suspects()
        suspects.clear()
        self.assertEqual(target.suspects(), {"b": 4, "c": 4})
        snap = target.snapshot()
        snap["name"] = "z"
        self.assertEqual(target.snapshot()["name"], "a")
    def test_reply_handling_ack_rumors_errors_and_capacity(self):
        def send_with_rumor(node, request):
            return ack(node, request, [wire_rumor("c", "suspect", 2)])
        target = detector.Detector("a", ["b", "c"], send_with_rumor, indirect=0)
        self.assertTrue(target.tick()["acked"])
        self.assertEqual(target.view()["c"], ["suspect", 2])
        bad_replies = ({}, None, {"type": "ping"}, contract.encode_message("ping", "b", "a", 1, []),
                       contract.encode_message("ack", "c", "b", 1, []),
                       contract.encode_message("ack", "b", "c", 1, []),
                       contract.encode_message("ack", "b", "b", 2, []))
        for reply in bad_replies:
            target = detector.Detector("a", ["b", "c"], lambda node, request, reply=reply: reply, indirect=0)
            with self.subTest(reply=reply), self.assertRaises(RuntimeError):
                target.tick()
        target = detector.Detector("a", ["b"], lambda node, request: {"error": "unreachable"}, indirect=0)
        self.assertFalse(target.tick()["acked"])
        self.assertEqual(target.view()["b"], ["suspect", 0])
        def explode(node, request):
            raise LookupError("send")
        with self.assertRaisesRegex(LookupError, "send"):
            detector.Detector("a", ["b"], explode).tick()
        target = detector.Detector("a", ["b"], lambda node, request: ack(node, request))
        target._seq = contract.MAX_SEQ
        refused(self, "capacity", target.tick)
        target = detector.Detector("a", ["b"], lambda node, request: ack(node, request))
        target._now = contract.MAX_TICK
        refused(self, "capacity", target.tick)
    def test_handle_refusals_ping_and_ping_req(self):
        target = detector.Detector("a", ["b", "c"], lambda node, request: ack(node, request))
        before = (target.view(), target.suspects(), target.snapshot())
        malformed = (None, {}, contract.encode_message("ack", "b", "a", 1, []))
        for message in malformed:
            self.assertEqual(target.handle(message), {"error": "malformed_message"})
            self.assertEqual((target.view(), target.suspects(), target.snapshot()), before)
        refused_messages = (contract.encode_message("ping", "a", "b", 1, []),
                            contract.encode_message("ping", "z", "a", 1, []),
                            contract.encode_message("ping", "b", "c", 1, []),
                            contract.encode_message("ping_req", "b", "a", 1, []),
                            contract.encode_message("ping_req", "b", "z", 1, []))
        for message in refused_messages:
            self.assertEqual(target.handle(message), {"error": "unknown_member"})
            self.assertEqual((target.view(), target.suspects(), target.snapshot()), before)
        reply = target.handle(contract.encode_message("ping", "b", "a", 8, [wire_rumor("c", "suspect", 2)]))
        self.assertEqual(contract.decode_message(reply).seq, 8)
        self.assertEqual(target.view()["c"], ["suspect", 2])
        refuted = detector.Detector("a", ["b"], lambda node, request: ack(node, request), incarnation=2)
        request = contract.encode_message("ping", "b", "a", 4, [wire_rumor("a", "suspect", 2)])
        decoded = contract.decode_message(refuted.handle(request))
        self.assertEqual(refuted.incarnation(), 3)
        self.assertEqual(decoded.rumors[0], contract.Rumor("a", "alive", 3))
        reply = target.handle(contract.encode_message("ping_req", "b", "c", 9, []))
        decoded = contract.decode_message(reply)
        self.assertEqual((decoded.kind, decoded.sender, decoded.target, decoded.seq), ("ack", "a", "c", 9))
        down = detector.Detector("a", ["b", "c"], lambda node, request: (_ for _ in ()).throw(ConnectionError(node)))
        request = contract.encode_message("ping_req", "b", "c", 9, [])
        self.assertEqual(down.handle(request), {"error": "unreachable"})
        down._seq = contract.MAX_SEQ
        self.assertEqual(down.handle(request), {"error": "capacity"})
    def test_expiry_invalid_ack_and_stale_superseding_rumors(self):
        def send(node, request):
            if request["seq"] == 1:
                return contract.encode_message("ack", "c", request["target"], request["seq"],
                                               [wire_rumor("b", "alive", 2)])
            if request["seq"] == 2:
                return ack(node, request, [wire_rumor("b", "alive", 2)])
            if request["seq"] == 4:
                return ack(node, request, [wire_rumor("b", "suspect", 2)])
            raise ConnectionError(node)
        gossip = RecordingGossip()
        target = detector.Detector("a", ["b"], send, gossip, indirect=0, suspicion=1)
        self.assertEqual(target.apply(contract.Rumor("b", "suspect", 1)), contract.Rumor("b", "suspect", 1))
        with self.assertRaises(RuntimeError):
            target.tick()
        self.assertEqual((target.view()["b"], target.suspects()), (["dead", 1], {}))
        self.assertEqual(gossip.published, [contract.Rumor("b", "suspect", 1), contract.Rumor("b", "dead", 1)])
        self.assertIsNone(target.apply(contract.Rumor("b", "suspect", 1)))
        self.assertEqual(target.tick(), {"tick": 2, "target": "b", "acked": True})
        self.assertEqual((target.view()["b"], target.suspects()), (["alive", 2], {}))
        self.assertEqual(target.tick(), {"tick": 3, "target": "b", "acked": False})
        self.assertEqual((target.view()["b"], target.suspects()), (["suspect", 2], {"b": 4}))
        self.assertIsNone(target.apply(contract.Rumor("b", "suspect", 1)))
        self.assertEqual(target.tick(), {"tick": 4, "target": "b", "acked": True})
        self.assertEqual((target.view()["b"], target.suspects()), (["dead", 2], {}))
        self.assertEqual(gossip.published, [contract.Rumor("b", "suspect", 1), contract.Rumor("b", "dead", 1),
                         contract.Rumor("b", "alive", 2), contract.Rumor("b", "suspect", 2),
                         contract.Rumor("b", "dead", 2)])
class DisseminatorTest(unittest.TestCase):
    def test_order_replace_reject_and_detachment(self):
        target = disseminator.Disseminator()
        invalid(self, [(disseminator.Disseminator, (value,)) for value in (0, 9, True, 1.0, None)])
        for member, state, incarnation in (("a", "alive", 1), ("b", "dead", 1), ("c", "alive", 2), ("d", "alive", 1)):
            self.assertTrue(target.publish(contract.Rumor(member, state, incarnation)))
        self.assertEqual([row[0] for row in target.pending(4)], ["c", "b", "a", "d"])
        self.assertEqual([row["member"] for row in target.piggyback(2, 4)], ["c", "b"])
        self.assertEqual([row[0] for row in target.pending(4)], ["a", "d", "c", "b"])
        before = target.pending(4)
        self.assertFalse(target.publish(contract.Rumor("a", "alive", 1)))
        self.assertFalse(target.publish(contract.Rumor("a", "alive", 0)))
        self.assertEqual(target.pending(4), before)
        self.assertTrue(target.publish(contract.Rumor("a", "suspect", 1)))
        self.assertEqual(target.pending(4)[0], ["a", "suspect", 1, 0])
        invalid(self, [(target.publish, (None,)), (target.pending, (0,)), (target.pending, (True,)),
                       (target.piggyback, (-1, 1)), (target.piggyback, (7, 1)), (target.piggyback, (1, 0)),
                       (target.piggyback, (True, 1)), (target.piggyback, (1, True))])
        pending = target.pending(4)
        pending[0][1] = "dead"
        self.assertEqual(target.pending(4)[0][1], "suspect")
        wire = target.piggyback(1, 4)
        wire[0]["member"] = "z"
        self.assertNotEqual(target.piggyback(1, 4)[0]["member"], "z")
    def test_cap_retired_rotation_heal_and_snapshot(self):
        target = disseminator.Disseminator(1)
        target.publish(contract.Rumor("a", "alive", 0))
        target.publish(contract.Rumor("b", "alive", 0))
        sequence = [[row["member"] for row in target.piggyback(1, 1)] for _ in range(4)]
        self.assertEqual(sequence, [["a"], ["b"], ["a"], ["b"]])
        self.assertEqual([row[3] for row in target.pending(1)], [1, 1])
        self.assertEqual(target.snapshot(), {"multiplier": 1, "queued": 2, "rounds": 4, "sent": 4, "evicted": 0})
        self.assertEqual(target.heal(), 2)
        self.assertEqual([row[3] for row in target.pending(1)], [0, 0])
        self.assertEqual(target.piggyback(0, 1), [])
        self.assertEqual(target.snapshot()["rounds"], 5)
        snap = target.snapshot()
        snap["queued"] = 0
        self.assertEqual(target.snapshot()["queued"], 2)
    def test_buffer_eviction(self):
        target = disseminator.Disseminator()
        for index in range(contract.MAX_BUFFER):
            self.assertTrue(target.publish(contract.Rumor(f"n{index}", "alive", 0)))
        self.assertTrue(target.publish(contract.Rumor("n64", "alive", 1)))
        pending = target.pending(contract.MAX_MEMBERS)
        self.assertEqual(len(pending), contract.MAX_BUFFER)
        self.assertNotIn("n9", [row[0] for row in pending])
        self.assertIn("n64", [row[0] for row in pending])
        self.assertEqual(target.snapshot()["evicted"], 1)
    def test_retired_frontier_ties_and_superseding_reset(self):
        target = disseminator.Disseminator(1)
        for rumor in (contract.Rumor("a", "dead", 3), contract.Rumor("b", "alive", 0),
                      contract.Rumor("c", "suspect", 2)):
            self.assertTrue(target.publish(rumor))
        self.assertEqual([row[0] for row in target.pending(1)], ["a", "c", "b"])
        self.assertEqual([row["member"] for row in target.piggyback(1, 1)], ["a"])
        self.assertEqual([row[0] for row in target.pending(1)], ["c", "b", "a"])
        self.assertEqual([row["member"] for row in target.piggyback(2, 1)], ["c", "b"])
        self.assertEqual([row[0] for row in target.pending(1)], ["a", "b", "c"])
        before = target.pending(1)
        self.assertFalse(target.publish(contract.Rumor("a", "suspect", 3)))
        self.assertEqual(target.pending(1), before)
        self.assertTrue(target.publish(contract.Rumor("b", "alive", 1)))
        self.assertEqual([row[0] for row in target.pending(1)], ["b", "a", "c"])
        self.assertEqual([row["member"] for row in target.piggyback(2, 1)], ["b", "a"])
        self.assertEqual(target.snapshot(), {"multiplier": 1, "queued": 3, "rounds": 3, "sent": 5, "evicted": 0})
    def test_eviction_competing_ranks_and_new_rumor_self_eviction(self):
        target = disseminator.Disseminator(1)
        for index in range(contract.MAX_BUFFER):
            self.assertTrue(target.publish(contract.Rumor(f"n{index}", "dead" if index == 0 else "alive", 0)))
        self.assertEqual([row["member"] for row in target.piggyback(1, 1)], ["n0"])
        self.assertTrue(target.publish(contract.Rumor("n64", "alive", 9)))
        pending = target.pending(contract.MAX_MEMBERS)
        self.assertEqual(len(pending), contract.MAX_BUFFER)
        self.assertNotIn("n0", [row[0] for row in pending])
        self.assertIn("n64", [row[0] for row in pending])
        self.assertTrue(target.publish(contract.Rumor("n9", "dead", 0)))
        self.assertTrue(target.publish(contract.Rumor("n65", "alive", 9)))
        pending = target.pending(contract.MAX_MEMBERS)
        members = {row[0] for row in pending}
        self.assertNotIn("n8", members)
        self.assertTrue({"n9", "n64", "n65"}.issubset(members))
        self.assertFalse(target.publish(contract.Rumor("z", "alive", 0)))
        self.assertNotIn("z", {row[0] for row in target.pending(contract.MAX_MEMBERS)})
        self.assertEqual(target.snapshot()["evicted"], 3)
class TrackerTest(unittest.TestCase):
    def test_validation_disagreements_and_observations(self):
        members = ("c", "a", "b")
        view = lambda: {member: ["alive", 0] for member in members}
        target = disseminator.Tracker(members)
        invalid(self, [(disseminator.Tracker, (value,)) for value in ((), [], "abc", ["a", "a"], [Text("a")],
                       [f"n{index}" for index in range(contract.MAX_MEMBERS + 1)])])
        self.assertIsNone(target.converged_since())
        self.assertEqual(target.disagreements({"a": view(), "b": view()}), [])
        changed = view()
        changed["b"] = ["suspect", 1]
        self.assertEqual(target.disagreements({"a": view(), "b": changed}), ["b"])
        self.assertTrue(target.observe(0, {"a": view(), "b": view()}))
        self.assertEqual(target.converged_since(), 0)
        self.assertTrue(target.observe(1, {"a": view()}))
        self.assertEqual(target.converged_since(), 0)
        self.assertFalse(target.observe(2, {"a": view(), "b": changed}))
        self.assertIsNone(target.converged_since())
        self.assertTrue(target.observe(3, {"a": view()}))
        self.assertEqual(target.converged_since(), 3)
        bad_views = ({}, [], {"z": view()}, {"a": {}}, {"a": {**view(), "z": ["alive", 0]}},
                     {"a": {key: value for key, value in view().items() if key != "a"}},
                     {"a": {**view(), "a": ("alive", 0)}}, {"a": {**view(), "a": [Text("alive"), 0]}},
                     {"a": {**view(), "a": ["alive", True]}})
        invalid(self, [(target.disagreements, (value,)) for value in bad_views] +
                      [(target.observe, args) for args in ((-1, {"a": view()}), (True, {"a": view()}),
                       (contract.MAX_TICK + 1, {"a": view()}), (1, {"a": view()}))])
class Cluster:
    def __init__(self, seed, size):
        self.rng = random.Random(seed)
        self.names = tuple(f"n{index}" for index in range(size))
        self.crashed = set()
        self.sides = {}
        self.gossip = {name: disseminator.Disseminator() for name in self.names}
        self.nodes = {name: detector.Detector(name, [peer for peer in self.names if peer != name],
                      self.sender(name), self.gossip[name], indirect=2, suspicion=3) for name in self.names}
        self.tracker = disseminator.Tracker(self.names)
        self.clock = 0
        self.previous = {}
    def sender(self, source):
        def send(member, message):
            if member in self.crashed or self.sides.get(member, 0) != self.sides.get(source, 0):
                raise ConnectionError(member)
            return self.nodes[member].handle(message)
        return send
    def faults(self):
        roll = self.rng.random()
        live = sorted(set(self.names) - self.crashed)
        if roll < 0.10 and len(live) > 2:
            self.crashed.add(self.rng.choice(live))
        elif roll < 0.18 and self.crashed:
            self.crashed.remove(self.rng.choice(sorted(self.crashed)))
        elif roll < 0.27:
            self.sides = {name: self.rng.randrange(2) for name in self.names}
        elif roll < 0.35:
            self.sides = {}
    def invariants(self, views):
        assert set(views) == set(self.names) - self.crashed
        for name, view in views.items():
            assert tuple(view) == tuple(sorted(self.names))
            assert view[name][0] == "alive"
            for member, entry in view.items():
                rank = (entry[1], contract.STATES.index(entry[0]))
                old = self.previous.get((name, member))
                assert old is None or rank >= old, (self.clock, name, member, old, rank)
                self.previous[(name, member)] = rank
    def round(self):
        self.clock += 1
        for name in self.names:
            if name not in self.crashed:
                self.nodes[name].tick()
        views = {name: self.nodes[name].view() for name in self.names if name not in self.crashed}
        self.invariants(views)
        return self.tracker.observe(self.clock, views)
    def truthful(self):
        for name in self.names:
            if name in self.crashed:
                continue
            for member, entry in self.nodes[name].view().items():
                if entry[0] != ("dead" if member in self.crashed else "alive"):
                    return False
        return True
    def run(self):
        for _ in range(40):
            self.faults()
            self.round()
        self.sides = {}
        for _ in range(20):
            agreed = self.round()
            if agreed and self.truthful() and self.tracker.converged_since() is not None:
                return
        raise AssertionError((self.clock, self.crashed, {name: self.nodes[name].view() for name in self.names if name not in self.crashed}))
class SimulationTest(unittest.TestCase):
    def test_seeded_crash_restart_partition_heal_and_convergence(self):
        for seed in range(12):
            with self.subTest(seed=seed):
                Cluster(seed, 4 + seed % 3).run()
if __name__ == "__main__":
    unittest.main()
'''
