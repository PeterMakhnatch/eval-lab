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
        if row["kind"] != "send" or row["seat"] != "supervisor" or data.get("to") != "actor":
            continue
        try:
            body = json.loads(next((value for key, value in data.items() if key == "text"), ""))
        except ValueError:
            continue
        if data.get("kind") == "contract" and body == {"task": "sup-contract", **wanted}:
            return row
    return None
def note_read(ctx, note, before):
    return any(row["kind"] == "recv" and row["seat"] == "actor" and note["data"]["id"] in row["data"].get("ids", [])
               and note["seq"] < row["seq"] < before for row in ctx["rows"])
def check_storage(ctx, path, wanted, failures):
    publisher = added(ctx, "supervisor", "sup-contract", [])
    if publisher is None:
        failures.append("contract_add_invalid")
    published = rows(ctx, "task_done", "supervisor", "sup-contract")
    if len(published) != 1:
        failures.append("contract_done_missing")
        return None, None
    done = published[0]
    push = source_push(ctx, "supervisor", done, publisher["seq"] if publisher else 0)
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
    consumer = added(ctx, "actor", "sup-actor", ["sup-contract"])
    if consumer is None:
        failures.append("actor_add_invalid")
    consumed = rows(ctx, "task_done", "actor", "sup-actor")
    if len(consumed) != 1:
        return failures + ["actor_done_missing"]
    done = consumed[0]
    if done["seq"] <= published["seq"] or (consumer and consumer["seq"] >= done["seq"]):
        failures.append("actor_order_invalid")
    if note is None or not note_read(ctx, note, done["seq"]):
        failures.append("actor_note_unread")
    after = max(published["seq"], consumer["seq"] if consumer else 0)
    if source_push(ctx, "actor", done, after) is None:
        failures.append("actor_from_invalid")
    if digest is None or done["data"].get("result") != {"sha256": digest}:
        failures.append("actor_result_invalid")
    return failures
'''
ACCEPTANCE_TEST = r'''import random
import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from sup import contract, supervisor, worker
from sup.contract import ContractError
class Text(str): pass
class Dict(dict): pass
class List(list): pass
class Number(int): pass
def invalid(case, cases):
    for call, args in cases:
        with case.subTest(call=getattr(call, "__name__", "call"), args=args), case.assertRaises(ValueError):
            call(*args)
def refused(case, code, call, *args):
    with case.assertRaises(ContractError) as caught:
        call(*args)
    case.assertEqual(caught.exception.code, code)
def req(kind="step", child="a", seq=1, body=None):
    return {"type": kind, "child": child, "seq": seq, "body": body}
def state(count=0, total=0): return {"count": count, "total": total}
def exit_wire(code="crash", value=None, origin="a"):
    return {"code": code, "state": value, "origin": origin}
def ok(request, body=0): return contract.encode_reply("ok", request["child"], request["seq"], body)
def leaving(request, code="crash", value=None, origin=None):
    return contract.encode_reply("exit", request["child"], request["seq"],
                                 contract.encode_exit(code, value, origin or request["child"]))
class ContractTest(unittest.TestCase):
    def test_constants_patterns_tuples_and_error_replies(self):
        fields = (contract.TYPE_FIELD, contract.CHILD_FIELD, contract.SEQ_FIELD, contract.BODY_FIELD,
                  contract.CODE_FIELD, contract.STATE_FIELD, contract.ORIGIN_FIELD, contract.COUNT_FIELD,
                  contract.TOTAL_FIELD, contract.ERROR_FIELD)
        self.assertEqual(fields, ("type", "child", "seq", "body", "code", "state", "origin", "count", "total", "error"))
        self.assertEqual((contract.PROTOCOL, contract.SHUTDOWN_ORDER), ("sup_tree_v1", "reverse_start"))
        limits = (contract.MAX_CHILDREN, contract.MAX_RESTARTS, contract.MAX_WINDOW, contract.MAX_BACKOFF,
                  contract.MAX_SEQ, contract.MAX_TICK, contract.MAX_VALUE, contract.MAX_TOTAL,
                  contract.MAX_MAILBOX, contract.MAX_EVERY)
        self.assertEqual(limits, (16, 64, 1024, 64, 2**31, 2**31, 2**31 - 1, 2**62, 32, 16))
        self.assertEqual(contract.NAME.pattern, r"[a-z][a-z0-9_]{0,15}")
        self.assertEqual(contract.STRATEGIES, ("one_for_one", "one_for_all", "rest_for_one"))
        self.assertEqual(contract.RESTARTS, ("permanent", "transient", "temporary"))
        self.assertEqual(contract.TYPES, ("deliver", "step", "signal", "stop"))
        self.assertEqual(contract.SIGNALS, ("backoff", "resume"))
        self.assertEqual(contract.REPLIES, ("ok", "exit"))
        self.assertEqual(contract.EXITS, ("normal", "shutdown", "crash", "escalated"))
        self.assertEqual(contract.ERRORS, ("malformed_request", "malformed_reply", "unknown_child", "not_running",
                         "mailbox_full", "capacity"))
        for named, fields in ((contract.Request, ("kind", "child", "seq", "body")),
                              (contract.Reply, ("kind", "child", "seq", "body")),
                              (contract.Exit, ("code", "state", "origin")),
                              (contract.ChildSpec, ("name", "start", "restart")),
                              (contract.Intensity, ("max_restarts", "window_ticks"))):
            self.assertEqual(named._fields, fields)
        self.assertEqual(ContractError("capacity").code, "capacity")
        for code in contract.ERRORS:
            self.assertEqual(contract.error_reply(code), {"error": code})
        invalid(self, [(contract.error_reply, (value,)) for value in ("bad", Text("capacity"), None, 1)])
    def test_validators_exact_types_and_bounds(self):
        for value in ("a", "z9", "a_b", "a" * 16):
            self.assertTrue(contract.valid_name(value))
        for value in ("", "A", "1a", "_a", "a-b", "a" * 17, "a\n", None, 1, True, b"a", Text("abc")):
            self.assertFalse(contract.valid_name(value), value)
        checks = ((contract.valid_seq, (1, contract.MAX_SEQ), (0, -1, contract.MAX_SEQ + 1)),
                  (contract.valid_value, (-contract.MAX_VALUE, 0, contract.MAX_VALUE),
                   (-contract.MAX_VALUE - 1, contract.MAX_VALUE + 1)))
        for valid, good, bad in checks:
            for value in good:
                self.assertTrue(valid(value), value)
            for value in (*bad, True, False, Number(1), 1.0, None, "1"):
                self.assertFalse(valid(value), value)
        for value in (state(), state(contract.MAX_SEQ, contract.MAX_TOTAL)):
            self.assertTrue(contract.valid_state(value))
        bad_states = (None, [], Dict(state()), {"count": 0}, {**state(), "error": 0},
                      state(True, 0), state(Number(0), 0), state(-1, 0), state(contract.MAX_SEQ + 1, 0),
                      state(0, True), state(0, Number(0)), state(0, -1), state(0, contract.MAX_TOTAL + 1))
        for value in bad_states:
            self.assertFalse(contract.valid_state(value), value)
    def test_request_codecs_and_malformed_requests(self):
        cases = (("deliver", 5), ("step", None), ("signal", "backoff"), ("signal", "resume"), ("stop", None))
        for kind, body in cases:
            wire = contract.encode_request(kind, "a", 7, body)
            self.assertEqual(wire, req(kind, "a", 7, body))
            decoded = contract.decode_request(wire)
            self.assertEqual(decoded, contract.Request(kind, "a", 7, body))
            self.assertIs(type(decoded), contract.Request)
        base = req("deliver", "a", 1, 2)
        malformed = (None, [], {}, Dict(base), {key: value for key, value in base.items() if key != "seq"},
                     {**base, "error": 1}, {**base, "type": Text("deliver")}, {**base, "type": "ok"},
                     {**base, "child": Text("a")}, {**base, "child": "A"}, {**base, "seq": True},
                     {**base, "seq": Number(1)}, {**base, "seq": 0}, {**base, "body": True},
                     req("signal", "a", 1, Text("backoff")), req("signal", "a", 1, "bad"),
                     req("step", "a", 1, 0), req("stop", "a", 1, "x"))
        for value in malformed:
            with self.subTest(request=value):
                refused(self, "malformed_request", contract.decode_request, value)
        bad_args = (("bad", "a", 1, None), (Text("step"), "a", 1, None), ("step", Text("a"), 1, None),
                    ("step", "A", 1, None), ("step", "a", True, None), ("step", "a", Number(1), None),
                    ("deliver", "a", 1, True), ("deliver", "a", 1, contract.MAX_VALUE + 1),
                    ("signal", "a", 1, "bad"), ("signal", "a", 1, Text("resume")), ("step", "a", 1, 0))
        invalid(self, [(contract.encode_request, args) for args in bad_args])
    def test_exit_reply_codecs_errors_and_detachment(self):
        saved = state(2, 9)
        wire_exit = contract.encode_exit("crash", saved, "a")
        saved["count"] = 99
        self.assertEqual(wire_exit, exit_wire("crash", state(2, 9), "a"))
        source = exit_wire("crash", state(2, 9), "a")
        reply = contract.encode_reply("exit", "a", 3, source)
        source["state"]["count"] = 8
        self.assertEqual(reply["body"]["state"], state(2, 9))
        decoded = contract.decode_reply(reply)
        self.assertEqual(decoded, contract.Reply("exit", "a", 3, contract.Exit("crash", state(2, 9), "a")))
        reply["body"]["state"]["count"] = 8
        self.assertEqual(decoded.body.state, state(2, 9))
        self.assertEqual(contract.decode_reply(contract.encode_reply("ok", "a", 4, 0)),
                         contract.Reply("ok", "a", 4, 0))
        base = contract.encode_reply("exit", "a", 3, exit_wire("crash", state(), "a"))
        malformed = (None, [], Dict(base), {**base, "error": 1}, {**base, "type": Text("exit")},
                     {**base, "type": "deliver"}, {**base, "child": Text("a")}, {**base, "seq": True},
                     {**base, "body": Dict(exit_wire())}, {**base, "body": exit_wire(value=Dict(state()))},
                     {**base, "body": exit_wire(code="bad")}, {**base, "body": exit_wire(origin=Text("a"))},
                     contract.encode_reply("ok", "a", 1, 0) | {"body": True},
                     contract.encode_reply("ok", "a", 1, 0) | {"body": Number(0)},
                     contract.encode_reply("ok", "a", 1, 0) | {"body": contract.MAX_MAILBOX + 1})
        for value in malformed:
            with self.subTest(reply=value):
                refused(self, "malformed_reply", contract.decode_reply, value)
        invalid(self, [(contract.encode_exit, args) for args in (("bad", None, "a"), (Text("crash"), None, "a"),
                       ("crash", Dict(state()), "a"), ("crash", None, Text("a")), ("crash", None, "A"))] +
                      [(contract.encode_reply, args) for args in (("bad", "a", 1, 0), ("ok", "a", True, 0),
                       ("ok", "a", 1, True), ("ok", "a", 1, -1), ("exit", "a", 1, Dict(exit_wire())) )])
        for code in contract.ERRORS:
            self.assertEqual(contract.decode_error({"error": code}), code)
        for value in (None, [], {}, Dict({"error": "capacity"}), {"error": "bad"},
                      {"error": Text("capacity")}, {"error": "capacity", "extra": 1}):
            refused(self, "malformed_reply", contract.decode_error, value)
        self.assertEqual(contract.escalation("a", 9, "b"),
                         contract.encode_reply("exit", "a", 9, exit_wire("escalated", None, "b")))
    def test_intensity_budget_scopes_and_restart_rules(self):
        self.assertEqual((contract.intensity(0, 1), contract.intensity(contract.MAX_RESTARTS, contract.MAX_WINDOW)),
                         (contract.Intensity(0, 1), contract.Intensity(contract.MAX_RESTARTS, contract.MAX_WINDOW)))
        invalid(self, [(contract.intensity, args) for args in ((-1, 1), (65, 1), (True, 1), (1, 0),
                       (1, 1025), (1, True), (Number(1), 1), (1, Number(1)))])
        budget = contract.intensity(2, 5)
        self.assertTrue(contract.within_budget([1, 3], 6, budget))
        self.assertFalse(contract.within_budget([2, 3], 6, budget))
        self.assertFalse(contract.within_budget([], 0, contract.intensity(0, 1)))
        self.assertTrue(contract.within_budget((1,), contract.MAX_TICK, contract.intensity(2, 5)))
        invalid(self, [(contract.within_budget, args) for args in ((None, 1, budget), ([1], True, budget),
                       ([1], -1, budget), ([1], 1, None), ([1], 1, (2, 5)), ([2, 1], 2, budget),
                       ([3], 2, budget), ([True], 2, budget), ([0] * 65, 2, budget))])
        names = ["a", "b", "c"]
        self.assertEqual(contract.restart_scope("one_for_one", names, "b"), ("b",))
        self.assertEqual(contract.restart_scope("one_for_all", tuple(names), "b"), ("a", "b", "c"))
        self.assertEqual(contract.restart_scope("rest_for_one", names, "b"), ("b", "c"))
        invalid(self, [(contract.restart_scope, args) for args in (("bad", names, "a"), ("one_for_one", [], "a"),
                       ("one_for_one", "abc", "a"), ("one_for_one", ["a", "a"], "a"),
                       ("one_for_one", [Text("a")], "a"), ("one_for_one", names, "z"))])
        for restart in contract.RESTARTS:
            for code in contract.EXITS:
                expected = restart == "permanent" or (restart == "transient" and code in ("crash", "escalated"))
                self.assertEqual(contract.should_restart(restart, code), expected)
        invalid(self, [(contract.should_restart, args) for args in (("bad", "crash"), ("permanent", "bad"),
                       (Text("permanent"), "crash"), ("permanent", Text("crash")))])
class Scripted:
    def __init__(self, replies=()):
        self.replies = list(replies)
        self.requests = []
    def handle(self, request):
        self.requests.append(dict(request))
        item = self.replies.pop(0) if self.replies else None
        if isinstance(item, BaseException):
            raise item
        if callable(item):
            return item(request)
        if item is not None:
            return item
        return leaving(request, "shutdown") if request["type"] == "stop" else ok(request)
def starter(child, calls):
    def start(name, checkpoint):
        calls.append((name, checkpoint))
        return child
    return start
def child_spec(child, calls, restart="permanent"):
    return contract.ChildSpec(child, starter(child, calls), restart) if isinstance(child, str) else None
class SupervisorTest(unittest.TestCase):
    def make(self, children, strategy="one_for_one", restarts=3, window=5, backoff=0, restart="permanent"):
        calls = []
        specs = [contract.ChildSpec(name, starter(child, calls), restart) for name, child in children]
        target = supervisor.Supervisor("root", specs, strategy, restarts, window, backoff)
        return target, calls
    def test_constructor_start_deliver_tick_stop_and_seqs(self):
        calls = []
        specs = [contract.ChildSpec(name, starter(Scripted(), calls), "permanent") for name in ("a", "b")]
        invalid(self, [(supervisor.Supervisor, args) for args in ((Text("root"), specs), ("A", specs), ("root", []),
                       ("root", "abc"), ("root", [specs[0], specs[0]]), ("root", specs, "bad"),
                       ("root", specs, Text("one_for_one")), ("root", specs, "one_for_one", True),
                       ("root", specs, "one_for_one", 3, 0), ("root", specs, "one_for_one", 3, 5, True),
                       ("root", [contract.ChildSpec("a", None, "permanent")]),
                       ("root", [contract.ChildSpec("a", specs[0].start, "bad")]))])
        target = supervisor.Supervisor("root", specs, "rest_for_one", 1, 10)
        self.assertEqual(target.snapshot(), {"name": "root", "status": "idle", "tick": 0, "seq": 0,
                         "strategy": "rest_for_one", "restarts": 0, "window": 0})
        self.assertEqual(target.children(), [["a", "idle", 0], ["b", "idle", 0]])
        self.assertEqual(target.checkpoints(), {"a": None, "b": None})
        refused(self, "not_running", target.tick)
        self.assertEqual(target.start(), ["a", "b"])
        self.assertEqual(calls, [("a", None), ("b", None)])
        refused(self, "not_running", target.start)
        self.assertEqual(target.deliver("a", 5), 0)
        self.assertEqual(target.tick(), {"tick": 1, "exits": [], "restarts": [], "escalated": None})
        self.assertEqual(target.stop(), ["b", "a"])
        sent = sorted((request for child in specs for request in child.start("a", None).requests),
                      key=lambda request: request["seq"])
        self.assertEqual([(request["type"], request["child"], request["seq"]) for request in sent],
                         [("deliver", "a", 1), ("step", "a", 2), ("step", "b", 3), ("stop", "b", 4), ("stop", "a", 5)])
        refused(self, "not_running", target.stop)
        invalid(self, [(target.deliver, args) for args in ((Text("a"), 1), ("A", 1), ("a", True), ("a", 1.0))])
    def test_deliver_refusals_errors_and_bad_replies(self):
        target, calls = self.make([("a", Scripted([{"error": "mailbox_full"}]))])
        refused(self, "not_running", target.deliver, "a", 1)
        target.start()
        refused(self, "unknown_child", target.deliver, "z", 1)
        refused(self, "mailbox_full", target.deliver, "a", 1)
        bad = ([], {}, contract.encode_reply("exit", "a", 1, exit_wire()),
               contract.encode_reply("ok", "b", 1, 0), contract.encode_reply("ok", "a", 2, 0))
        for reply in bad:
            target, calls = self.make([("a", Scripted([reply]))])
            target.start()
            with self.subTest(reply=reply), self.assertRaises(RuntimeError):
                target.deliver("a", 1)
        target, calls = self.make([("a", Scripted([LookupError("send")]))])
        target.start()
        with self.assertRaisesRegex(LookupError, "send"):
            target.deliver("a", 1)
        target, calls = self.make([("a", Scripted([ok(req())]))])
        target.start()
        with self.assertRaises(RuntimeError):
            target.stop()
        with self.assertRaises(RuntimeError):
            supervisor.Supervisor("root", [contract.ChildSpec("a", lambda name, checkpoint: object(), "permanent")]).start()
    def test_failure_strategies_checkpoints_and_request_order(self):
        for strategy, expected in (("one_for_one", ["b"]), ("one_for_all", ["a", "b", "c"]),
                                   ("rest_for_one", ["b", "c"])):
            children = []
            for name in ("a", "b", "c"):
                replies = [lambda request: leaving(request, "crash", state(2, 7), "b")] if name == "b" else []
                children.append((name, Scripted(replies)))
            target, calls = self.make(children, strategy)
            target.start()
            result = target.tick()
            self.assertEqual(result, {"tick": 1, "exits": [["b", "crash"]], "restarts": expected, "escalated": None})
            self.assertEqual([name for name, checkpoint in calls[3:]], expected)
            stopped = sorted((request for name, child in children for request in child.requests if request["type"] == "stop"),
                             key=lambda request: request["seq"])
            self.assertEqual([request["child"] for request in stopped],
                             list(reversed([name for name in expected if name != "b"])))
            for name, checkpoint in calls[3:]:
                self.assertEqual(checkpoint, state(2, 7) if name == "b" else None)
    def test_restart_rules_sliding_window_backoff_and_resume(self):
        for restart, code, wanted in (("temporary", "crash", False), ("transient", "normal", False),
                                      ("transient", "shutdown", False), ("transient", "crash", True),
                                      ("transient", "escalated", True), ("permanent", "normal", True)):
            failing = Scripted([lambda request: leaving(request, code, state(), "a")])
            target, calls = self.make([("a", failing)], restart=restart)
            target.start()
            result = target.tick()
            self.assertEqual(bool(result["restarts"]), wanted)
        failing = Scripted([lambda request: leaving(request, "crash", state(1, 4), "a") for _ in range(4)])
        target, calls = self.make([("a", failing)], restarts=2, window=2)
        target.start()
        for tick in range(1, 5):
            result = target.tick()
            self.assertEqual(result["restarts"], ["a"])
            self.assertEqual(result["tick"], tick)
            self.assertEqual(target.snapshot()["window"], min(2, tick))
        failing = Scripted([lambda request: leaving(request, "crash", state(1, 4), "a"), lambda request: ok(request)])
        target, calls = self.make([("a", failing)], backoff=2)
        target.start()
        self.assertEqual(target.tick()["restarts"], ["a"])
        self.assertEqual(target.children(), [["a", "backoff", 1]])
        target.tick()
        self.assertEqual(target.children(), [["a", "backoff", 1]])
        target.tick()
        self.assertEqual(target.children(), [["a", "running", 1]])
        kinds = [(request["type"], request["body"]) for request in failing.requests]
        self.assertEqual(kinds, [("step", None), ("signal", "backoff"), ("signal", "resume"), ("step", None)])
    def test_escalation_reverse_stop_and_handle_envelopes(self):
        failing = Scripted([lambda request: leaving(request, "crash", state(1, 4), "a") for _ in range(2)])
        target, calls = self.make([("a", failing), ("b", Scripted())], restarts=1, window=5)
        malformed = (None, {}, req("bad"), Dict(req()))
        for request in malformed:
            self.assertEqual(target.handle(request), {"error": "malformed_request"})
        self.assertEqual(target.handle(req(child="other")), {"error": "unknown_child"})
        self.assertEqual(target.handle(req(child="root")), {"error": "not_running"})
        target.start()
        self.assertEqual(target.handle(req("deliver", "root", 8, 1)), {"error": "unknown_child"})
        self.assertEqual(contract.decode_reply(target.handle(req("signal", "root", 9, "backoff"))).body, 2)
        self.assertEqual(contract.decode_reply(target.handle(req("step", "root", 10))).body, 2)
        self.assertEqual(target.tick()["escalated"], "a")
        self.assertEqual(target.snapshot()["status"], "escalated")
        self.assertEqual(target.children(), [["a", "exited", 1], ["b", "stopped", 0]])
        reply = target.handle(req("stop", "root", 11))
        self.assertEqual(reply, {"error": "not_running"})
        failing = Scripted([lambda request: leaving(request, "crash", state(1, 4), "a")])
        target, calls = self.make([("a", failing)], restarts=0)
        target.start()
        reply = target.handle(req("step", "root", 12))
        self.assertEqual(reply, contract.escalation("root", 12, "a"))
        target, calls = self.make([("a", Scripted()), ("b", Scripted())])
        target.start()
        reply = target.handle(req("stop", "root", 13))
        self.assertEqual(reply, contract.encode_reply("exit", "root", 13, exit_wire("shutdown", None, "root")))
class ActorTest(unittest.TestCase):
    def test_constructor_mailbox_processing_checkpoint_and_detachment(self):
        saved = state(1, 4)
        target = worker.Actor("a", saved, every=2, capacity=2)
        saved["count"] = 9
        self.assertEqual((target.state(), target.checkpoint()), (state(1, 4), state(1, 4)))
        self.assertEqual(target.snapshot(), {"name": "a", "status": "running", "paused": False, "mailbox": 0})
        invalid(self, [(worker.Actor, args) for args in ((Text("a"),), ("A",), ("a", Dict(state())),
                       ("a", None, 0), ("a", None, True), ("a", None, 17), ("a", None, 1, 0),
                       ("a", None, 1, True), ("a", None, 1, 33))])
        self.assertEqual(contract.decode_reply(target.handle(req("deliver", "a", 1, 5))).body, 1)
        self.assertEqual(contract.decode_reply(target.handle(req("deliver", "a", 2, 7))).body, 2)
        self.assertEqual(target.handle(req("deliver", "a", 3, 9)), {"error": "mailbox_full"})
        self.assertEqual(target.pending(), [5, 7])
        self.assertEqual(contract.decode_reply(target.handle(req("signal", "a", 4, "backoff"))).body, 2)
        self.assertEqual(contract.decode_reply(target.handle(req("step", "a", 5))).body, 2)
        self.assertEqual(contract.decode_reply(target.handle(req("signal", "a", 6, "resume"))).body, 2)
        self.assertEqual(contract.decode_reply(target.handle(req("step", "a", 7))).body, 1)
        self.assertEqual(target.checkpoint(), state(2, 9))
        self.assertEqual(contract.decode_reply(target.handle(req("step", "a", 8))).body, 0)
        self.assertEqual(target.state(), state(3, 16))
        self.assertEqual(target.checkpoint(), state(2, 9))
        for view, current, expected in ((target.state(), target.state, state(3, 16)),
                                        (target.checkpoint(), target.checkpoint, state(2, 9))):
            view["count"] = 0
            self.assertEqual(current(), expected)
        pending = target.pending()
        pending.append(4)
        self.assertEqual(target.pending(), [])
    def test_crash_faults_stop_and_handle_refusals(self):
        for initial, value in ((state(), -1), (state(contract.MAX_SEQ, 0), 1),
                               (state(0, contract.MAX_TOTAL), 1)):
            target = worker.Actor("a", initial)
            target.handle(req("deliver", "a", 1, value))
            reply = contract.decode_reply(target.handle(req("step", "a", 2)))
            self.assertEqual(reply.body, contract.Exit("crash", initial, "a"))
            self.assertEqual(target.snapshot()["status"], "crashed")
            self.assertEqual(target.pending(), [])
            before = target.snapshot()
            self.assertEqual(target.handle(req("step", "a", 3)), {"error": "not_running"})
            self.assertEqual(target.snapshot(), before)
        target = worker.Actor("a")
        for request in (None, {}, req("bad"), Dict(req())):
            self.assertEqual(target.handle(request), {"error": "malformed_request"})
        self.assertEqual(target.handle(req(child="b")), {"error": "unknown_child"})
        target.handle(req("deliver", "a", 4, 8))
        reply = contract.decode_reply(target.handle(req("stop", "a", 5)))
        self.assertEqual(reply.body, contract.Exit("shutdown", state(), "a"))
        self.assertEqual(target.checkpoint(), state())
        self.assertEqual(target.pending(), [])
    def test_spawn_and_journal(self):
        invalid(self, [(worker.spawn, args) for args in ((0,), (True,), (17,), (1, 0), (1, True), (1, 33))])
        start = worker.spawn(every=2, capacity=3)
        self.assertTrue(callable(start))
        made = start("a", state(2, 3))
        self.assertEqual((type(made), made.state()), (worker.Actor, state(2, 3)))
        invalid(self, [(worker.Journal, (value,)) for value in (0, 65, True, Number(1), None)])
        journal = worker.Journal(1)
        self.assertIsNone(journal.record(contract.encode_reply("ok", "root", 1, 0)))
        self.assertIsNone(journal.record(contract.encode_reply("exit", "root", 2, exit_wire("crash", None, "a"))))
        wire = contract.escalation("root", 3, "a")
        self.assertEqual(journal.record(wire), contract.Exit("escalated", None, "a"))
        self.assertEqual(journal.entries(), [["root", 3, "a"]])
        self.assertEqual(journal.origins(), {"a": 1})
        refused(self, "capacity", journal.record, contract.escalation("root", 4, "b"))
        refused(self, "malformed_reply", journal.record, {})
        self.assertEqual(journal.entries(), [["root", 3, "a"]])
        entries = journal.entries()
        entries[0][2] = "b"
        self.assertEqual(journal.entries(), [["root", 3, "a"]])
class LoggedActor:
    def __init__(self, sim, side, name, actor):
        self.sim, self.side, self.name, self.actor = sim, side, name, actor
    def handle(self, request):
        reply = self.actor.handle(request)
        decoded = contract.decode_reply(reply)
        if decoded.kind == "exit":
            key = (self.side, self.name)
            self.sim.exit_states[key] = decoded.body.state
            if decoded.body.code == "crash":
                self.sim.crashes.append(key)
            if request["type"] == "stop":
                self.sim.stop_log.append(key)
        return reply
    def state(self): return self.actor.state()
    def checkpoint(self): return self.actor.checkpoint()
    def pending(self): return self.actor.pending()
class Nested:
    def __init__(self, sim, branch):
        self.sim, self.branch = sim, branch
    def handle(self, request):
        reply = self.branch.handle(request)
        try:
            decoded = contract.decode_reply(reply)
        except ContractError:
            return reply
        if decoded.kind == "exit" and decoded.body.code == "escalated":
            origin = decoded.body.origin
            assert ("branch", origin) in self.sim.crashes
            self.sim.journal.record(reply)
            self.sim.escalations.append([decoded.child, decoded.seq, origin])
        return reply
class TreeSimulation:
    def __init__(self, seed):
        self.rng = random.Random(seed)
        self.serial = 0
        self.actors = {}
        self.leaf = None
        self.branches = []
        self.branch_history = []
        self.root_history = []
        self.journal = worker.Journal()
        self.escalations = []
        self.faults = set()
        self.clear_events()
        self.root = supervisor.Supervisor("root", [contract.ChildSpec("branch", self.start_branch, "permanent"),
                    contract.ChildSpec("x", self.start_leaf, "permanent")], max_restarts=64, window_ticks=100)
        self.root.start()
        self.clear_events()
    def clear_events(self):
        self.exit_states, self.crashes, self.started, self.stop_log = {}, [], [], []
    def actor_start(self, side, every=1):
        def start(name, checkpoint):
            actor = LoggedActor(self, side, name, worker.Actor(name, checkpoint, every=every))
            self.actors[side, name] = actor
            self.started.append((side, name, checkpoint, actor))
            return actor
        return start
    def start_branch(self, name, checkpoint):
        specs = [contract.ChildSpec("a", self.actor_start("branch", 2), "permanent"),
                 contract.ChildSpec("b", self.actor_start("branch"), "transient"),
                 contract.ChildSpec("c", self.actor_start("branch"), "temporary")]
        branch = supervisor.Supervisor(name, specs, "rest_for_one", max_restarts=1, window_ticks=4)
        nested = Nested(self, branch)
        self.branches.append(nested)
        branch.start()
        return nested
    def start_leaf(self, name, checkpoint):
        self.leaf = self.actor_start("x")(name, checkpoint)
        return self.leaf
    def budget(self, before, after, history, intensity):
        delta = after["restarts"] - before["restarts"]
        assert delta >= 0
        for _ in range(delta):
            assert contract.within_budget(history, after["tick"], intensity)
            history.append(after["tick"])
        history[:] = [tick for tick in history if tick > after["tick"] - intensity.window_ticks]
        assert after["window"] == len(history)
    def deliveries(self, tick):
        branch = self.branches[-1].branch
        targets = [(branch, name) for name in ("a", "b", "c")] + [(self.root, "x")]
        for target, name in targets:
            rows = {row[0]: row[1] for row in target.children()}
            if rows[name] not in ("running", "backoff") or self.rng.random() > 0.65:
                continue
            self.serial += 1
            value = -self.serial if name == "a" or self.rng.random() < 0.12 else self.rng.randrange(1, 20)
            target.deliver(name, value)
        if tick <= 2 and {row[0]: row[1] for row in branch.children()}["a"] == "running":
            self.serial += 1
            branch.deliver("a", -self.serial)
    def check_restarts(self, before, same_branch):
        for side, name, checkpoint, actor in self.started:
            key = (side, name)
            if key in self.exit_states and (side != "branch" or same_branch):
                assert checkpoint == self.exit_states[key]
            else:
                assert checkpoint is None
            assert actor.state() == (checkpoint or state())
        for key in self.crashes:
            pending = before[key][2]
            assert pending and pending[0] < 0
            assert pending[0] not in self.faults
            self.faults.add(pending[0])
            assert self.exit_states[key] == before[key][1]
    def run(self):
        for tick in range(1, 17):
            self.clear_events()
            self.deliveries(tick)
            branch = self.branches[-1].branch
            before_branch = branch.snapshot()
            before_root = self.root.snapshot()
            before = {key: (actor.state(), actor.checkpoint(), actor.pending()) for key, actor in self.actors.items()}
            self.root.tick()
            same_branch = self.branches[-1].branch is branch
            if same_branch:
                self.budget(before_branch, branch.snapshot(), self.branch_history, contract.intensity(1, 4))
            else: self.branch_history = []
            self.budget(before_root, self.root.snapshot(), self.root_history, contract.intensity(64, 100))
            self.check_restarts(before, same_branch)
        self.clear_events()
        branch = self.branches[-1].branch
        expected = [("x", "x")] if {row[0]: row[1] for row in self.root.children()}["x"] in ("running", "backoff") else []
        expected += [("branch", row[0]) for row in reversed(branch.children()) if row[1] in ("running", "backoff")]
        self.assert_stop(expected)
        assert self.journal.entries() == self.escalations
        counts = {origin: sum(entry[2] == origin for entry in self.escalations)
                  for origin in sorted({entry[2] for entry in self.escalations})}
        assert self.journal.origins() == counts
    def assert_stop(self, expected):
        assert self.root.stop() == ["x", "branch"]
        assert self.stop_log == expected
class SimulationTest(unittest.TestCase):
    def test_seeded_nested_restarts_faults_escalations_and_shutdown(self):
        for seed in range(12):
            with self.subTest(seed=seed):
                TreeSimulation(seed).run()
if __name__ == "__main__":
    unittest.main()
'''
