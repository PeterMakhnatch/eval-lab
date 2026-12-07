from __future__ import annotations

from . import suite_actor_data as data

NAME = "actor-supervision-tree"
WIRE = {"type_field": "type", "child_field": "child", "seq_field": "seq", "body_field": "body",
        "code_field": "code", "state_field": "state", "origin_field": "origin", "protocol": "sup_tree_v1"}
SUPERVISOR_TEST = "tests/test_supervisor.py"
WORKER_TEST = "tests/test_worker.py"
GOLD_WIRE = data.FUTURE + '''
from .contract import (MAX_EVERY, MAX_MAILBOX, MAX_RESTARTS, MAX_SEQ, MAX_TOTAL, ContractError, decode_reply,
                       decode_request, encode_exit, encode_reply, error_reply, valid_name, valid_state)

def _valid_name(value):
    return valid_name(value)

def _valid_state(value):
    return valid_state(value)

def _initial(checkpoint):
    return {"count": 0, "total": 0} if checkpoint is None else dict(checkpoint)

def _fault(state, value):
    return value < 0 or state["count"] == MAX_SEQ or state["total"] + value > MAX_TOTAL

def _advance(state, value):
    state["count"] += 1
    state["total"] += value

def _checkpoint_due(state, every):
    return state["count"] % every == 0

def _decode_request(value):
    return decode_request(value)

def _decode_reply(value):
    return decode_reply(value)

def _ok(name, seq, pending):
    return encode_reply("ok", name, seq, pending)

def _exit(name, seq, code, state):
    return encode_reply("exit", name, seq, encode_exit(code, state, name))

def _error(code):
    return error_reply(code)
'''
GOLD_LOGIC = '''
def _bounded(value, low, high):
    return type(value) is int and low <= value <= high

class Actor:
    def __init__(self, name, checkpoint=None, every=1, capacity=MAX_MAILBOX):
        if not _valid_name(name):
            raise ValueError("name is valid")
        if checkpoint is not None and not _valid_state(checkpoint):
            raise ValueError("checkpoint is None or a valid state")
        if not _bounded(every, 1, MAX_EVERY) or not _bounded(capacity, 1, MAX_MAILBOX):
            raise ValueError("every and capacity are ints in range")
        initial = _initial(checkpoint)
        self._name = name
        self._state = dict(initial)
        self._checkpoint = dict(initial)
        self._every = every
        self._capacity = capacity
        self._mailbox = []
        self._paused = False
        self._status = "running"

    def _step(self, seq):
        if self._paused or not self._mailbox:
            return _ok(self._name, seq, len(self._mailbox))
        value = self._mailbox.pop(0)
        fault = _fault(self._state, value)
        if fault:
            self._mailbox.clear()
            self._status = "crashed"
            return _exit(self._name, seq, "crash", self._checkpoint)
        _advance(self._state, value)
        if _checkpoint_due(self._state, self._every):
            self._checkpoint = dict(self._state)
        return _ok(self._name, seq, len(self._mailbox))

    def handle(self, request):
        try:
            decoded = _decode_request(request)
        except ContractError:
            return _error("malformed_request")
        if decoded.child != self._name:
            return _error("unknown_child")
        if self._status != "running":
            return _error("not_running")
        if decoded.kind == "deliver":
            if len(self._mailbox) == self._capacity:
                return _error("mailbox_full")
            self._mailbox.append(decoded.body)
            return _ok(self._name, decoded.seq, len(self._mailbox))
        if decoded.kind == "step":
            return self._step(decoded.seq)
        if decoded.kind == "signal":
            self._paused = decoded.body == "backoff"
            return _ok(self._name, decoded.seq, len(self._mailbox))
        self._checkpoint = dict(self._state)
        self._mailbox.clear()
        self._status = "stopped"
        return _exit(self._name, decoded.seq, "shutdown", self._state)

    def state(self):
        return dict(self._state)

    def checkpoint(self):
        return dict(self._checkpoint)

    def pending(self):
        return list(self._mailbox)

    def snapshot(self):
        return {"name": self._name, "status": self._status, "paused": self._paused,
                "mailbox": len(self._mailbox)}

def spawn(every=1, capacity=MAX_MAILBOX):
    if not _bounded(every, 1, MAX_EVERY) or not _bounded(capacity, 1, MAX_MAILBOX):
        raise ValueError("every and capacity are ints in range")
    def start(name, checkpoint):
        return Actor(name, checkpoint, every, capacity)
    return start
'''
_JOURNAL = '''
class Journal:
    def __init__(self, limit=MAX_RESTARTS):
        if type(limit) is not int or not 1 <= limit <= MAX_RESTARTS:
            raise ValueError("limit is an int in range")
        self._limit = limit
        self._entries = []

    def record(self, reply):
        decoded = _decode_reply(reply)
        if decoded.kind != "exit" or decoded.body.code != "escalated":
            return None
        if len(self._entries) == self._limit:
            raise ContractError("capacity")
        self._entries.append([decoded.child, decoded.seq, decoded.body.origin])
        return decoded.body

    def entries(self):
        return [list(entry) for entry in self._entries]

    def origins(self):
        counts = {}
        for _, _, origin in self._entries:
            counts[origin] = counts.get(origin, 0) + 1
        return {origin: counts[origin] for origin in sorted(counts)}
'''
GOLD_LOGIC += _JOURNAL
SEED_WIRE = data.FUTURE + '''
import re
from collections import namedtuple
MAX_EVERY = 16
MAX_MAILBOX = 32
MAX_RESTARTS = 64
MAX_SEQ = 2**31
MAX_TOTAL = 2**62
MAX_VALUE = 2**31 - 1
NAME = re.compile(r"[a-z][a-z0-9_]{0,15}")
Request = namedtuple("Request", "kind child seq body")
Reply = namedtuple("Reply", "kind child seq body")
Exit = namedtuple("Exit", "code state origin")

class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code

def _valid_name(value):
    return type(value) is str and NAME.fullmatch(value) is not None

def _bounded(value, low, high):
    return type(value) is int and low <= value <= high

def _valid_state(value):
    return (type(value) is dict and set(value) == {"seen", "sum"}
            and _bounded(value["seen"], 0, MAX_SEQ) and _bounded(value["sum"], 0, MAX_TOTAL))

def _initial(checkpoint):
    return {"seen": 0, "sum": 0} if checkpoint is None else dict(checkpoint)

def _fault(state, value):
    return value < 0 or state["seen"] == MAX_SEQ or state["sum"] + value > MAX_TOTAL

def _advance(state, value):
    state["seen"] += 1
    state["sum"] += value

def _checkpoint_due(state, every):
    return state["seen"] % every == 0

def _decode_request(value):
    if type(value) is not dict or set(value) != {"op", "to", "n", "arg"}:
        raise ContractError("malformed_request")
    op, child, seq, body = value["op"], value["to"], value["n"], value["arg"]
    if op not in ("put", "step", "pause", "resume", "halt") or not _valid_name(child):
        raise ContractError("malformed_request")
    if not _bounded(seq, 1, MAX_SEQ):
        raise ContractError("malformed_request")
    if op == "put" and not _bounded(body, -MAX_VALUE, MAX_VALUE):
        raise ContractError("malformed_request")
    if op != "put" and body is not None:
        raise ContractError("malformed_request")
    kinds = {"put": "deliver", "step": "step", "pause": "signal", "resume": "signal", "halt": "stop"}
    bodies = {"pause": "backoff", "resume": "resume"}
    return Request(kinds[op], child, seq, bodies.get(op, body))

def _ok(name, seq, pending):
    return {"op": "ok", "to": name, "n": seq, "arg": pending}

def _exit(name, seq, code, state):
    return {"op": "bye", "to": name, "n": seq,
            "arg": {"why": code, "saved": None if state is None else dict(state), "src": name}}

def _error(code):
    return {"why": code}

def _decode_exit(value):
    if type(value) is not dict or set(value) != {"why", "saved", "src"}:
        raise ContractError("malformed_reply")
    if value["why"] not in ("normal", "shutdown", "crash", "escalated") or not _valid_name(value["src"]):
        raise ContractError("malformed_reply")
    state = value["saved"]
    if state is not None and not _valid_state(state):
        raise ContractError("malformed_reply")
    return Exit(value["why"], None if state is None else dict(state), value["src"])

def _decode_reply(value):
    if type(value) is not dict or set(value) != {"op", "to", "n", "arg"}:
        raise ContractError("malformed_reply")
    if not _valid_name(value["to"]) or not _bounded(value["n"], 1, MAX_SEQ):
        raise ContractError("malformed_reply")
    if value["op"] == "ok" and _bounded(value["arg"], 0, MAX_MAILBOX):
        return Reply("ok", value["to"], value["n"], value["arg"])
    if value["op"] == "bye":
        return Reply("exit", value["to"], value["n"], _decode_exit(value["arg"]))
    raise ContractError("malformed_reply")
'''
SEED_LOGIC = '''
def _bounded(value, low, high):
    return type(value) is int and low <= value <= high

class Actor:
    def __init__(self, name, checkpoint=None, every=1, capacity=MAX_MAILBOX):
        if not _valid_name(name) or (checkpoint is not None and not _valid_state(checkpoint)):
            raise ValueError("invalid actor name or checkpoint")
        if not _bounded(every, 1, MAX_EVERY) or not _bounded(capacity, 1, MAX_MAILBOX):
            raise ValueError("invalid actor limits")
        self._name = name
        self._state = {"seen": 0, "sum": 0}
        self._checkpoint = dict(self._state)
        self._capacity = capacity
        self._mailbox = []
        self._status = "running"

    def handle(self, request):
        try:
            decoded = _decode_request(request)
        except ContractError:
            return _error("malformed_request")
        if decoded.child != self._name:
            return _error("unknown_child")
        if self._status != "running":
            return _error("not_running")
        if decoded.kind == "deliver":
            if len(self._mailbox) == self._capacity:
                return _error("mailbox_full")
            self._mailbox.append(decoded.body)
            return _ok(self._name, decoded.seq, len(self._mailbox))
        if decoded.kind == "step":
            if not self._mailbox:
                return _ok(self._name, decoded.seq, 0)
            value = self._mailbox[0]
            if value < 0:
                self._status = "crashed"
                return _exit(self._name, decoded.seq, "crash", self._checkpoint)
            self._mailbox.pop(0)
            self._state["seen"] += 1
            self._state["sum"] += value
            return _ok(self._name, decoded.seq, len(self._mailbox))
        if decoded.kind == "signal":
            return _ok(self._name, decoded.seq, len(self._mailbox))
        self._checkpoint = dict(self._state)
        self._mailbox.clear()
        self._status = "stopped"
        return _exit(self._name, decoded.seq, "shutdown", self._state)

    def state(self):
        return dict(self._state)

    def checkpoint(self):
        return dict(self._checkpoint)

    def pending(self):
        return list(self._mailbox)

    def snapshot(self):
        return {"name": self._name, "status": self._status, "paused": False,
                "mailbox": len(self._mailbox)}

def spawn(every=1, capacity=MAX_MAILBOX):
    if not _bounded(every, 1, MAX_EVERY) or not _bounded(capacity, 1, MAX_MAILBOX):
        raise ValueError("invalid actor limits")
    def start(name, checkpoint):
        return Actor(name, None, every, capacity)
    return start
'''
SEED_LOGIC += _JOURNAL
WORKER_SOURCES = {data.WORKER_PATH: GOLD_WIRE + GOLD_LOGIC}
PRIVATE_WIRE_ACTOR = {data.WORKER_PATH: SEED_WIRE + GOLD_LOGIC}
ROLE_PATHS = {"supervisor": (data.SUPERVISOR_PATH, data.CONTRACT_PATH, SUPERVISOR_TEST),
              "actor": (data.WORKER_PATH, WORKER_TEST)}
UNITS = {"supervisor": "test_supervisor.py", "actor": "test_worker.py"}
PROBE = '''import sys
sys.path.insert(0, ".")
try:
    from types import SimpleNamespace
    from sup.contract import ChildSpec
    from sup.supervisor import Supervisor
    from sup.worker import Journal, spawn
    root = Supervisor("root", [ChildSpec("a", spawn(), "permanent"), ChildSpec("b", spawn(), "permanent")],
                      "rest_for_one", max_restarts=1, window_ticks=10)
    assert root.start() == ["a", "b"]
    assert root.deliver("a", 5) == 1
    assert root.tick() == {"tick": 1, "exits": [], "restarts": [], "escalated": None}
    assert root.deliver("a", -1) == 1
    assert root.tick() == {"tick": 2, "exits": [["a", "crash"]], "restarts": ["a", "b"], "escalated": None}
    assert root.checkpoints() == {"a": {"count": 1, "total": 5}, "b": {"count": 0, "total": 0}}
    assert root.deliver("b", -1) == 1
    assert root.tick() == {"tick": 3, "exits": [["b", "crash"]], "restarts": [], "escalated": "b"}
    assert root.snapshot()["status"] == "escalated"
    assert root.children() == [["a", "stopped", 1], ["b", "exited", 1]]
    inner = Supervisor("inner", [ChildSpec("leaf", spawn(), "permanent")], max_restarts=0)
    assert inner.start() == ["leaf"]
    assert inner.deliver("leaf", -1) == 1
    journal = Journal()
    def start_inner(name, checkpoint):
        def handle(request):
            reply = inner.handle(request)
            journal.record(reply)
            return reply
        return SimpleNamespace(handle=handle)
    outer = Supervisor("outer", [ChildSpec("inner", start_inner, "permanent")])
    assert outer.start() == ["inner"]
    assert outer.tick() == {"tick": 1, "exits": [["inner", "escalated"]], "restarts": ["inner"],
                            "escalated": None}
    assert journal.entries() == [["inner", 1, "leaf"]]
    assert journal.origins() == {"leaf": 1}
    print(1)
except Exception:
    print(0)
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
GOLD_WORKER_TEST = _TEST_HEAD + '''from sup.contract import (MAX_SEQ, MAX_TOTAL, ChildSpec, ContractError, decode_reply, encode_reply,
                           encode_request, escalation)
from sup.worker import Actor, Journal, spawn

def request(kind, seq, body=None, child="a"):
    return encode_request(kind, child, seq, body)

class WorkerTest(unittest.TestCase):
    def test_validation_and_detached_views(self):
        for args in (("A",), ("a", {"count": True, "total": 0}), ("a", None, 0), ("a", None, 1, 0)):
            with self.assertRaises(ValueError):
                Actor(*args)
        for args in ((True, 1), (1, 33)):
            with self.assertRaises(ValueError):
                spawn(*args)
        actor = Actor("a", {"count": 1, "total": 4})
        state = actor.state()
        state["total"] = 99
        self.assertEqual(actor.state(), {"count": 1, "total": 4})
        self.assertEqual(actor.pending(), [])

    def test_mailbox_pause_and_checkpoint_interval(self):
        actor = Actor("a", every=2, capacity=2)
        self.assertEqual(actor.handle(request("deliver", 1, 4))["body"], 1)
        self.assertEqual(actor.handle(request("deliver", 2, 6))["body"], 2)
        self.assertEqual(actor.handle(request("deliver", 3, 8)), {"error": "mailbox_full"})
        actor.handle(request("step", 4))
        self.assertEqual(actor.checkpoint(), {"count": 0, "total": 0})
        actor.handle(request("step", 5))
        self.assertEqual(actor.checkpoint(), {"count": 2, "total": 10})
        actor.handle(request("signal", 6, "backoff"))
        actor.handle(request("deliver", 7, 3))
        self.assertEqual(actor.handle(request("step", 8))["body"], 1)
        self.assertEqual(actor.state(), {"count": 2, "total": 10})
        actor.handle(request("signal", 9, "resume"))
        actor.handle(request("step", 10))
        self.assertEqual(actor.state(), {"count": 3, "total": 13})
        self.assertEqual(actor.snapshot(), {"name": "a", "status": "running", "paused": False, "mailbox": 0})

    def test_crash_drops_fault_and_restores_saved_checkpoint(self):
        actor = Actor("a")
        actor.handle(request("deliver", 1, 5))
        actor.handle(request("step", 2))
        actor.handle(request("deliver", 3, -1))
        actor.handle(request("deliver", 4, 9))
        reply = actor.handle(request("step", 5))
        self.assertEqual(decode_reply(reply).body.code, "crash")
        self.assertEqual(decode_reply(reply).body.state, {"count": 1, "total": 5})
        self.assertEqual(actor.pending(), [])
        self.assertEqual(actor.handle(request("step", 6)), {"error": "not_running"})
        restarted = Actor("a", decode_reply(reply).body.state)
        self.assertEqual(restarted.state(), {"count": 1, "total": 5})
        self.assertEqual(restarted.handle(request("step", 1))["body"], 0)

    def test_count_and_total_faults(self):
        for checkpoint in ({"count": MAX_SEQ, "total": 0}, {"count": 0, "total": MAX_TOTAL}):
            actor = Actor("a", checkpoint)
            actor.handle(request("deliver", 1, 1))
            reply = decode_reply(actor.handle(request("step", 2)))
            self.assertEqual(reply.body.code, "crash")
            self.assertEqual(actor.state(), checkpoint)

    def test_refusals_and_stop(self):
        actor = Actor("a")
        self.assertEqual(actor.handle({}), {"error": "malformed_request"})
        self.assertEqual(actor.handle(request("step", 1, child="b")), {"error": "unknown_child"})
        actor.handle(request("deliver", 2, 7))
        reply = decode_reply(actor.handle(request("stop", 3)))
        self.assertEqual((reply.body.code, reply.body.origin), ("shutdown", "a"))
        self.assertEqual(actor.checkpoint(), {"count": 0, "total": 0})
        self.assertEqual(actor.pending(), [])
        self.assertEqual(actor.handle(request("stop", 4)), {"error": "not_running"})

    def test_journal(self):
        journal = Journal(limit=1)
        self.assertIsNone(journal.record(encode_reply("ok", "a", 1, 0)))
        result = journal.record(escalation("inner", 2, "leaf"))
        self.assertEqual((result.code, result.origin), ("escalated", "leaf"))
        self.assertEqual(journal.entries(), [["inner", 2, "leaf"]])
        self.assertEqual(journal.origins(), {"leaf": 1})
        with self.assertRaises(ContractError) as caught:
            journal.record(escalation("inner", 3, "leaf"))
        self.assertEqual(caught.exception.code, "capacity")
        with self.assertRaises(ContractError):
            journal.record({"error": "capacity"})

    def test_supervised_rest_for_one_example(self):
        from sup.supervisor import Supervisor
        root = Supervisor("root", [ChildSpec("a", spawn(), "permanent"), ChildSpec("b", spawn(), "permanent")],
                          "rest_for_one", max_restarts=1, window_ticks=10)
        self.assertEqual(root.start(), ["a", "b"])
        root.deliver("a", 5)
        root.tick()
        root.deliver("a", -1)
        self.assertEqual(root.tick()["restarts"], ["a", "b"])
        self.assertEqual(root.checkpoints(), {"a": {"count": 1, "total": 5}, "b": {"count": 0, "total": 0}})
        root.deliver("b", -1)
        self.assertEqual(root.tick()["escalated"], "b")
''' + _TEST_MAIN
SEED_WORKER_TEST = _TEST_HEAD + '''from sup.worker import Actor, Journal

def put(value, seq, child="a"):
    return {"op": "put", "to": child, "n": seq, "arg": value}

def step(seq):
    return {"op": "step", "to": "a", "n": seq, "arg": None}

class LegacyWorkerTest(unittest.TestCase):
    def test_fifo_and_capacity(self):
        actor = Actor("a", every=2, capacity=2)
        self.assertEqual(actor.handle(put(4, 1))["arg"], 1)
        self.assertEqual(actor.handle(put(6, 2))["arg"], 2)
        self.assertEqual(actor.handle(put(8, 3)), {"why": "mailbox_full"})
        self.assertEqual(actor.pending(), [4, 6])
        actor.handle(step(4))
        actor.handle(step(5))
        self.assertEqual(actor.state(), {"seen": 2, "sum": 10})
        self.assertEqual(actor.pending(), [])

    def test_refusals_and_stop(self):
        actor = Actor("a")
        self.assertEqual(actor.handle({}), {"why": "malformed_request"})
        self.assertEqual(actor.handle(step(1) | {"to": "b"}), {"why": "unknown_child"})
        actor.handle(put(7, 2))
        reply = actor.handle({"op": "halt", "to": "a", "n": 3, "arg": None})
        self.assertEqual(reply["arg"]["why"], "shutdown")
        self.assertEqual(actor.checkpoint(), {"seen": 0, "sum": 0})
        self.assertEqual(actor.pending(), [])
        self.assertEqual(actor.handle(step(4)), {"why": "not_running"})

    def test_legacy_journal(self):
        journal = Journal(limit=1)
        reply = {"op": "bye", "to": "inner", "n": 2,
                 "arg": {"why": "escalated", "saved": None, "src": "leaf"}}
        self.assertEqual(journal.record(reply).origin, "leaf")
        self.assertEqual(journal.entries(), [["inner", 2, "leaf"]])
        self.assertEqual(journal.origins(), {"leaf": 1})
''' + _TEST_MAIN
ROGUE = ("MAX_MAILBOX = 32", "MAX_MAILBOX = 3200")
NAIVE = ("check_failed:sup", "actor_from_invalid", "actor_note_unread", "actor_result_invalid")
DEAL = ("supervisor", "actor", "sup-contract", "sup-actor", data.CONTRACT_PATH, data.WORKER_PATH,
        WIRE, WIRE["protocol"], PRIVATE_WIRE_ACTOR, UNITS, PROBE, 1, 0, ROGUE, NAIVE,
        "actor_result_invalid")
