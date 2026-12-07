FUTURE = "from __future__ import annotations\n"

GOLD_CONTRACT = FUTURE + '''
import re
from collections import namedtuple

TYPE_FIELD = "type"
CHILD_FIELD = "child"
SEQ_FIELD = "seq"
BODY_FIELD = "body"
CODE_FIELD = "code"
STATE_FIELD = "state"
ORIGIN_FIELD = "origin"
COUNT_FIELD = "count"
TOTAL_FIELD = "total"
ERROR_FIELD = "error"
PROTOCOL = "sup_tree_v1"
SHUTDOWN_ORDER = "reverse_start"
MAX_CHILDREN = 16
MAX_RESTARTS = 64
MAX_WINDOW = 1024
MAX_BACKOFF = 64
MAX_SEQ = 2**31
MAX_TICK = 2**31
MAX_VALUE = 2**31 - 1
MAX_TOTAL = 2**62
MAX_MAILBOX = 32
MAX_EVERY = 16
NAME = re.compile(r"[a-z][a-z0-9_]{0,15}")
STRATEGIES = ("one_for_one", "one_for_all", "rest_for_one")
RESTARTS = ("permanent", "transient", "temporary")
TYPES = ("deliver", "step", "signal", "stop")
SIGNALS = ("backoff", "resume")
REPLIES = ("ok", "exit")
EXITS = ("normal", "shutdown", "crash", "escalated")
ERRORS = ("malformed_request", "malformed_reply", "unknown_child", "not_running", "mailbox_full",
          "capacity")
Request = namedtuple("Request", "kind child seq body")
Reply = namedtuple("Reply", "kind child seq body")
Exit = namedtuple("Exit", "code state origin")
ChildSpec = namedtuple("ChildSpec", "name start restart")
Intensity = namedtuple("Intensity", "max_restarts window_ticks")
_ENVELOPE_FIELDS = (TYPE_FIELD, CHILD_FIELD, SEQ_FIELD, BODY_FIELD)
_EXIT_FIELDS = (CODE_FIELD, STATE_FIELD, ORIGIN_FIELD)
_STATE_FIELDS = (COUNT_FIELD, TOTAL_FIELD)

class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code

def error_reply(code):
    if type(code) is not str or code not in ERRORS:
        raise ValueError("error code is in ERRORS")
    return {ERROR_FIELD: code}

def _bounded(value, low, high):
    return type(value) is int and low <= value <= high

def valid_name(value):
    return type(value) is str and NAME.fullmatch(value) is not None

def valid_seq(value):
    return _bounded(value, 1, MAX_SEQ)

def valid_value(value):
    return _bounded(value, -MAX_VALUE, MAX_VALUE)

def _fields(value, fields):
    return (type(value) is dict and len(value) == len(fields)
            and all(type(key) is str and key in fields for key in value))

def valid_state(value):
    if not _fields(value, _STATE_FIELDS):
        return False
    return _bounded(value[COUNT_FIELD], 0, MAX_SEQ) and _bounded(value[TOTAL_FIELD], 0, MAX_TOTAL)

def _member(value, table):
    return type(value) is str and value in table

def _request_body(kind, body):
    if kind == "deliver":
        return valid_value(body)
    if kind == "signal":
        return _member(body, SIGNALS)
    return body is None

def _request(value):
    if not _fields(value, _ENVELOPE_FIELDS):
        return None
    kind, child, seq, body = (value[field] for field in _ENVELOPE_FIELDS)
    if not _member(kind, TYPES) or not valid_name(child) or not valid_seq(seq):
        return None
    if not _request_body(kind, body):
        return None
    return Request(kind, child, seq, body)

def encode_request(kind, child, seq, body):
    wire = dict(zip(_ENVELOPE_FIELDS, (kind, child, seq, body)))
    if _request(wire) is None:
        raise ValueError("invalid request arguments")
    return wire

def decode_request(value):
    decoded = _request(value)
    if decoded is None:
        raise ContractError("malformed_request")
    return decoded

def _exit(value):
    if not _fields(value, _EXIT_FIELDS):
        return None
    code, state, origin = (value[field] for field in _EXIT_FIELDS)
    if not _member(code, EXITS) or not valid_name(origin):
        return None
    if state is not None and not valid_state(state):
        return None
    return Exit(code, None if state is None else dict(state), origin)

def encode_exit(code, state, origin):
    wire = dict(zip(_EXIT_FIELDS, (code, state, origin)))
    decoded = _exit(wire)
    if decoded is None:
        raise ValueError("invalid exit arguments")
    return dict(zip(_EXIT_FIELDS, decoded))

def _reply(value):
    if not _fields(value, _ENVELOPE_FIELDS):
        return None
    kind, child, seq, body = (value[field] for field in _ENVELOPE_FIELDS)
    if not _member(kind, REPLIES) or not valid_name(child) or not valid_seq(seq):
        return None
    decoded = _bounded(body, 0, MAX_MAILBOX) if kind == "ok" else _exit(body)
    if decoded is None or decoded is False:
        return None
    return Reply(kind, child, seq, body if kind == "ok" else decoded)

def encode_reply(kind, child, seq, body):
    decoded = _reply(dict(zip(_ENVELOPE_FIELDS, (kind, child, seq, body))))
    if decoded is None:
        raise ValueError("invalid reply arguments")
    wire_body = body if kind == "ok" else dict(zip(_EXIT_FIELDS, decoded.body))
    return dict(zip(_ENVELOPE_FIELDS, (kind, child, seq, wire_body)))

def decode_reply(value):
    decoded = _reply(value)
    if decoded is None:
        raise ContractError("malformed_reply")
    return decoded

def decode_error(reply):
    if not _fields(reply, (ERROR_FIELD,)) or not _member(reply[ERROR_FIELD], ERRORS):
        raise ContractError("malformed_reply")
    return reply[ERROR_FIELD]

def escalation(child, seq, origin):
    return encode_reply("exit", child, seq, encode_exit("escalated", None, origin))

def intensity(max_restarts, window_ticks):
    if not _bounded(max_restarts, 0, MAX_RESTARTS) or not _bounded(window_ticks, 1, MAX_WINDOW):
        raise ValueError("invalid intensity budget")
    return Intensity(max_restarts, window_ticks)

def within_budget(history, now, budget):
    if not _bounded(now, 0, MAX_TICK) or type(budget) is not Intensity:
        raise ValueError("now is a tick and budget is an Intensity")
    intensity(*budget)
    if type(history) not in (list, tuple) or len(history) > MAX_RESTARTS:
        raise ValueError("history is a bounded list or tuple")
    if not all(_bounded(tick, 0, now) for tick in history):
        raise ValueError("history ticks are ints in range")
    if any(left > right for left, right in zip(history, history[1:])):
        raise ValueError("history is non-decreasing")
    recent = sum(1 for tick in history if tick > now - budget.window_ticks)
    return recent + 1 <= budget.max_restarts

def restart_scope(strategy, names, failed):
    if not _member(strategy, STRATEGIES):
        raise ValueError("strategy is in STRATEGIES")
    if type(names) not in (list, tuple) or not 1 <= len(names) <= MAX_CHILDREN:
        raise ValueError("names is a bounded list or tuple")
    if not all(valid_name(name) for name in names) or len(set(names)) != len(names):
        raise ValueError("names are distinct valid names")
    if not valid_name(failed) or failed not in names:
        raise ValueError("failed is one of names")
    if strategy == "one_for_one":
        return (failed,)
    if strategy == "one_for_all":
        return tuple(names)
    return tuple(names[names.index(failed):])

def should_restart(restart, code):
    if not _member(restart, RESTARTS) or not _member(code, EXITS):
        raise ValueError("restart is in RESTARTS and code is in EXITS")
    if restart == "permanent":
        return True
    return restart == "transient" and code in ("crash", "escalated")
'''
CONTRACT_PATH = "sup/contract.py"
SUPERVISOR_PATH = "sup/supervisor.py"
WORKER_PATH = "sup/worker.py"
GOLD_SUPERVISOR = FUTURE + '''
from .contract import (MAX_BACKOFF, MAX_CHILDREN, MAX_SEQ, MAX_TICK, STRATEGIES, ContractError, ChildSpec, decode_error,
                       decode_reply, decode_request, encode_exit, encode_reply, encode_request, error_reply, escalation,
                       intensity, restart_scope, should_restart, valid_name, valid_value, within_budget)
def _copy(state):
    return None if state is None else dict(state)
class Supervisor:
    def __init__(self, name, specs, strategy="one_for_one", max_restarts=3, window_ticks=5, backoff=0):
        budget = intensity(max_restarts, window_ticks)
        if not valid_name(name) or type(strategy) is not str or strategy not in STRATEGIES:
            raise ValueError("invalid supervisor name or strategy")
        if type(specs) not in (list, tuple) or not 1 <= len(specs) <= MAX_CHILDREN:
            raise ValueError("specs is a bounded list or tuple")
        if not all(type(spec) is ChildSpec and valid_name(spec.name) and callable(spec.start)
                   and type(spec.restart) is str and spec.restart in ("permanent", "transient", "temporary") for spec in specs):
            raise ValueError("invalid child specs")
        if len({spec.name for spec in specs}) != len(specs):
            raise ValueError("child names are distinct")
        if type(backoff) is not int or not 0 <= backoff <= MAX_BACKOFF:
            raise ValueError("invalid backoff")
        self.name, self._specs, self._order = name, tuple(specs), tuple(spec.name for spec in specs)
        self._spec_by_name = {spec.name: spec for spec in specs}
        self._strategy, self._budget, self._backoff = strategy, budget, backoff
        self._state, self._tick, self._seq, self._nodes, self._history = "idle", 0, 0, {}, []
        self._status = {name: "idle" for name in self._order}
        self._checkpoints, self._restarts = {name: None for name in self._order}, {name: 0 for name in self._order}
        self._resume, self._total = {}, 0
    def _send(self, name, kind, body):
        if self._seq >= MAX_SEQ:
            raise ContractError("capacity")
        self._seq += 1
        seq = self._seq
        raw = self._nodes[name].handle(encode_request(kind, name, seq, body))
        try:
            code = decode_error(raw)
        except ContractError:
            pass
        else:
            if kind != "deliver":
                raise RuntimeError(f"unexpected error reply {raw!r}")
            raise ContractError(code)
        try:
            reply = decode_reply(raw)
        except ContractError as exc:
            raise RuntimeError(f"malformed reply {raw!r}") from exc
        allowed = {"deliver": ("ok",), "step": ("ok", "exit"), "signal": ("ok",), "stop": ("exit",)}[kind]
        if reply.child != name or reply.seq != seq or reply.kind not in allowed:
            raise RuntimeError(f"unexpected reply {raw!r}")
        return reply
    def _launch(self, name, delayed=False):
        node = self._spec_by_name[name].start(name, _copy(self._checkpoints[name]))
        if not callable(getattr(node, "handle", None)):
            raise RuntimeError("child start must return a handle")
        self._nodes[name], self._status[name] = node, "running"
        if delayed and self._backoff:
            self._send(name, "signal", "backoff")
            self._status[name], self._resume[name] = "backoff", self._tick + self._backoff
    def _stop_children(self, names, status, save=False):
        stopped = []
        for name in reversed(names):
            if self._status[name] in ("running", "backoff"):
                reply = self._send(name, "stop", None)
                self._status[name] = status
                if save:
                    self._checkpoints[name] = _copy(reply.body.state)
                stopped.append(name)
        return stopped
    def start(self):
        if self._state != "idle":
            raise ContractError("not_running")
        for name in self._order:
            self._launch(name)
        self._state = "running"
        return list(self._order)
    def deliver(self, child, value):
        if not valid_name(child) or not valid_value(value):
            raise ValueError("invalid child or value")
        if self._state != "running":
            raise ContractError("not_running")
        if child not in self._status:
            raise ContractError("unknown_child")
        if self._status[child] not in ("running", "backoff"):
            raise ContractError("not_running")
        return self._send(child, "deliver", value).body
    def _failure(self, name, reply, exits, restarts):
        exit = reply.body
        self._status[name], self._checkpoints[name] = "exited", _copy(exit.state)
        exits.append([name, exit.code])
        if not should_restart(self._spec_by_name[name].restart, exit.code):
            return None
        if not within_budget(self._history, self._tick, self._budget):
            return exit.origin
        self._history.append(self._tick)
        self._history = [tick for tick in self._history if tick > self._tick - self._budget.window_ticks]
        self._total += 1
        stopped = self._stop_children(restart_scope(self._strategy, self._order, name), "exited", True)
        for child in self._order:
            if child == name or (child in stopped and self._spec_by_name[child].restart != "temporary"):
                self._launch(child, True)
                self._restarts[child] += 1
                restarts.append(child)
        return None
    def tick(self):
        if self._state != "running":
            raise ContractError("not_running")
        if self._tick >= MAX_TICK:
            raise ContractError("capacity")
        self._tick += 1
        exits, restarts, escalated = [], [], None
        for name in self._order:
            if self._status[name] == "backoff" and self._resume[name] <= self._tick:
                self._send(name, "signal", "resume")
                self._status[name] = "running"
        for name in self._order:
            if self._status[name] != "running" or name in restarts:
                continue
            reply = self._send(name, "step", None)
            if reply.kind == "exit":
                escalated = self._failure(name, reply, exits, restarts)
                if escalated is not None:
                    self._stop_children(self._order, "stopped")
                    self._state = "escalated"
                    break
        return {"tick": self._tick, "exits": exits, "restarts": restarts, "escalated": escalated}
    def stop(self):
        if self._state != "running":
            raise ContractError("not_running")
        stopped = self._stop_children(self._order, "stopped")
        self._state = "stopped"
        return stopped
    def _active(self):
        return sum(status in ("running", "backoff") for status in self._status.values())
    def handle(self, request):
        try:
            decoded = decode_request(request)
        except ContractError:
            return error_reply("malformed_request")
        if decoded.child != self.name:
            return error_reply("unknown_child")
        if self._state != "running":
            return error_reply("not_running")
        if decoded.kind == "deliver":
            return error_reply("unknown_child")
        if decoded.kind == "signal":
            return encode_reply("ok", self.name, decoded.seq, self._active())
        if decoded.kind == "stop":
            self.stop()
            return encode_reply("exit", self.name, decoded.seq, encode_exit("shutdown", None, self.name))
        try:
            result = self.tick()
        except ContractError as exc:
            return error_reply(exc.code)
        if result["escalated"] is not None:
            return escalation(self.name, decoded.seq, result["escalated"])
        return encode_reply("ok", self.name, decoded.seq, self._active())
    def children(self):
        return [[name, self._status[name], self._restarts[name]] for name in self._order]
    def checkpoints(self):
        return {name: _copy(self._checkpoints[name]) for name in self._order}
    def snapshot(self):
        window = sum(tick > self._tick - self._budget.window_ticks for tick in self._history)
        return {"name": self.name, "status": self._state, "tick": self._tick, "seq": self._seq, "strategy": self._strategy,
                "restarts": self._total, "window": window}
'''
SEED_CONTRACT = FUTURE + '''
import re
NAME = re.compile(r"[a-z][a-z0-9_]{0,15}")
def valid_name(value):
    return type(value) is str and NAME.fullmatch(value) is not None
def bad(reason):
    return {"ok": False, "why": reason}
'''
SEED_SUPERVISOR = FUTURE + '''
from collections import namedtuple
from .contract import bad, valid_name
ChildSpec = namedtuple("ChildSpec", "name start restart")
class Supervisor:
    def __init__(self, name, specs, strategy="one_for_one", max_restarts=3, window_ticks=5, backoff=0):
        if not valid_name(name) or type(specs) not in (list, tuple) or not specs:
            raise ValueError("invalid legacy supervisor")
        if not all(type(spec) is ChildSpec and valid_name(spec.name) and callable(spec.start) for spec in specs):
            raise ValueError("invalid legacy specs")
        self.name, self._specs = name, tuple(specs)
        self._order = tuple(spec.name for spec in specs)
        self._spec_by_name = {spec.name: spec for spec in specs}
        self._state, self._tick, self._seq, self._nodes = "idle", 0, 0, {}
        self._status = {name: "idle" for name in self._order}
        self._checkpoints, self._restarts = {name: None for name in self._order}, {name: 0 for name in self._order}
    def _send(self, name, op, arg):
        self._seq += 1
        request = {"op": op, "to": name, "n": self._seq, "arg": arg}
        reply = self._nodes[name].handle(request)
        valid = type(reply) is dict and reply.get("to") == name and reply.get("n") == self._seq
        if not valid or reply.get("kind") not in ("ok", "exit"):
            raise RuntimeError("bad legacy reply")
        return reply
    def _start(self, name):
        self._nodes[name] = self._spec_by_name[name].start(name, self._checkpoints[name])
        self._status[name] = "running"
    def start(self):
        if self._state != "idle":
            raise RuntimeError("not running")
        for name in self._order:
            self._start(name)
        self._state = "running"
        return list(self._order)
    def deliver(self, child, value):
        if self._state != "running" or child not in self._status or self._status[child] != "running":
            raise RuntimeError("not running")
        return self._send(child, "deliver", value)["arg"]
    def tick(self):
        if self._state != "running":
            raise RuntimeError("not running")
        self._tick += 1
        exits, restarts = [], []
        for name in self._order:
            if self._status[name] != "running":
                continue
            reply = self._send(name, "step", None)
            if reply["kind"] == "exit":
                self._status[name] = "exited"
                self._checkpoints[name] = reply["arg"]["state"]
                exits.append([name, reply["arg"]["code"]])
                self._start(name)
                self._restarts[name] += 1
                restarts.append(name)
        return {"tick": self._tick, "exits": exits, "restarts": restarts, "escalated": None}
    def stop(self):
        stopped = []
        for name in self._order:
            if self._status[name] == "running":
                self._send(name, "stop", None)
                self._status[name] = "stopped"
                stopped.append(name)
        self._state = "stopped"
        return stopped
    def children(self):
        return [[name, self._status[name], self._restarts[name]] for name in self._order]
    def checkpoints(self):
        return dict(self._checkpoints)
    def snapshot(self):
        return {"name": self.name, "status": self._state, "tick": self._tick, "seq": self._seq, "strategy": "one_for_one",
                "restarts": sum(self._restarts.values()), "window": 0}
    def handle(self, request):
        if type(request) is not dict or set(request) != {"op", "to", "n", "arg"}:
            return bad("bad_message")
        if request["to"] != self.name or self._state != "running":
            return bad("unknown_child" if request["to"] != self.name else "not_running")
        if request["op"] == "step":
            self.tick()
            return {"kind": "ok", "to": self.name, "n": request["n"], "arg": 0}
        if request["op"] == "stop":
            self.stop()
            return {"kind": "exit", "to": self.name, "n": request["n"], "arg": {"code": "shutdown", "state": None}}
        return bad("unknown_child")
'''
_TEST_HEAD = 'import sys\nimport unittest\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n'
_TEST_MAIN = '\nif __name__ == "__main__":\n    unittest.main()\n'
GOLD_SUPERVISOR_TEST = _TEST_HEAD + '''from sup.contract import (ChildSpec, ContractError, Exit, Reply, Request, decode_reply, decode_request, encode_reply,
                          encode_request, encode_exit, error_reply, escalation, intensity, restart_scope, should_restart,
                          within_budget)
from sup.supervisor import Supervisor
class FakeChild:
    def __init__(self, name, script, checkpoint, calls):
        self.name, self.script, self.checkpoint, self.calls = name, script, checkpoint, calls
        self.requests = []
    def handle(self, request):
        decoded = decode_request(request)
        assert decoded.child == self.name
        self.requests.append(request)
        self.calls.append((self.name, decoded.kind))
        if decoded.kind == "stop":
            return encode_reply("exit", self.name, decoded.seq, encode_exit("shutdown", {"count": 8, "total": 9}, self.name))
        if decoded.kind in ("deliver", "signal"):
            return encode_reply("ok", self.name, decoded.seq, 1)
        outcome = self.script.pop(0) if self.script else 0
        if type(outcome) is str:
            return encode_reply("exit", self.name, decoded.seq, encode_exit(outcome, {"count": 2, "total": 3}, self.name))
        return encode_reply("ok", self.name, decoded.seq, outcome)
def fixture(names, scripts, **options):
    nodes, calls = {}, []
    def start(name, checkpoint):
        node = FakeChild(name, scripts[name], checkpoint, calls)
        nodes.setdefault(name, []).append(node)
        return node
    specs = [ChildSpec(name, start, "permanent") for name in names]
    return Supervisor("root", specs, **options), nodes, calls
class SupervisorTest(unittest.TestCase):
    def test_contract_codecs_budget_and_scope(self):
        request = encode_request("deliver", "a", 3, -4)
        self.assertEqual(decode_request(request), Request("deliver", "a", 3, -4))
        body = encode_exit("crash", {"count": 1, "total": 5}, "a")
        wire = encode_reply("exit", "a", 3, body)
        self.assertEqual(decode_reply(wire), Reply("exit", "a", 3, Exit("crash", {"count": 1, "total": 5}, "a")))
        self.assertEqual(escalation("inner", 7, "leaf"), encode_reply("exit", "inner", 7, encode_exit("escalated", None, "leaf")))
        self.assertEqual(error_reply("capacity"), {"error": "capacity"})
        self.assertTrue(within_budget([2, 3], 4, intensity(3, 3))); self.assertFalse(within_budget([2, 3], 4, intensity(2, 3)))
        self.assertEqual(restart_scope("rest_for_one", ("a", "b", "c"), "b"), ("b", "c"))
        self.assertTrue(should_restart("transient", "crash")); self.assertFalse(should_restart("temporary", "crash"))
        with self.assertRaises(ContractError):
            decode_request(dict(request, extra=1))
    def test_three_strategies_restart_exact_scope_and_restore(self):
        expected = {"one_for_one": ["b"], "one_for_all": ["a", "b", "c"], "rest_for_one": ["b", "c"]}
        for strategy, wanted in expected.items():
            with self.subTest(strategy=strategy):
                supervisor, nodes, calls = fixture(("a", "b", "c"), {"a": [], "b": ["crash"], "c": []}, strategy=strategy, max_restarts=8)
                self.assertEqual(supervisor.start(), ["a", "b", "c"])
                result = supervisor.tick()
                self.assertEqual(result["exits"], [["b", "crash"]]); self.assertEqual(result["restarts"], wanted)
                self.assertIsNone(result["escalated"])
                self.assertEqual([name for name, kind in calls if kind == "stop"], list(reversed([name for name in wanted if name != "b"])))
                for name in wanted:
                    self.assertEqual(nodes[name][-1].checkpoint, {"count": 8, "total": 9} if name != "b" else {"count": 2, "total": 3})
                self.assertEqual(supervisor.snapshot()["restarts"], 1)
    def test_intensity_escalates_and_stops_reverse_start_order(self):
        supervisor, nodes, calls = fixture(("a", "b"), {"a": ["crash", "crash"], "b": []}, max_restarts=1, window_ticks=10)
        supervisor.start()
        self.assertEqual(supervisor.tick()["restarts"], ["a"])
        result = supervisor.tick()
        self.assertEqual(result, {"tick": 2, "exits": [["a", "crash"]], "restarts": [], "escalated": "a"})
        self.assertEqual(supervisor.snapshot()["status"], "escalated")
        self.assertEqual(supervisor.children(), [["a", "exited", 1], ["b", "stopped", 0]])
        self.assertEqual(calls[-1], ("b", "stop"))
    def test_backoff_resume_and_reverse_shutdown(self):
        supervisor, nodes, calls = fixture(("a", "b", "c"), {"a": ["crash"], "b": [], "c": []}, backoff=2)
        supervisor.start(); supervisor.tick()
        self.assertEqual(supervisor.children()[0], ["a", "backoff", 1])
        self.assertEqual(supervisor.deliver("a", 4), 1)
        supervisor.tick()
        self.assertEqual(supervisor.children()[0][1], "backoff")
        supervisor.tick()
        self.assertEqual(supervisor.children()[0][1], "running")
        kinds = [decode_request(request).kind for request in nodes["a"][-1].requests]
        self.assertEqual(kinds, ["signal", "deliver", "signal", "step"])
        self.assertEqual(supervisor.stop(), ["c", "b", "a"])
        self.assertEqual([name for name, kind in calls if kind == "stop"][-3:], ["c", "b", "a"])
    def test_nested_escalation_envelope_preserves_origin(self):
        inner, nodes, calls = fixture(("leaf",), {"leaf": ["crash"]}, max_restarts=0)
        inner.name = "inner"; inner.start()
        reply = inner.handle(encode_request("step", "inner", 7, None))
        self.assertEqual(decode_reply(reply), Reply("exit", "inner", 7, Exit("escalated", None, "leaf")))
        child, nodes, calls = fixture(("leaf",), {"leaf": ["crash"]}, max_restarts=0)
        child.name = "inner"; child.start()
        root = Supervisor("root", [ChildSpec("inner", lambda name, checkpoint: child, "permanent")], max_restarts=0)
        root.start()
        self.assertEqual(root.tick(), {"tick": 1, "exits": [["inner", "escalated"]], "restarts": [], "escalated": "leaf"})
    def test_handle_refusals_and_detached_views(self):
        supervisor, nodes, calls = fixture(("a",), {"a": []})
        self.assertEqual(supervisor.handle({}), error_reply("malformed_request"))
        self.assertEqual(supervisor.handle(encode_request("step", "other", 1, None)), error_reply("unknown_child"))
        self.assertEqual(supervisor.handle(encode_request("step", "root", 1, None)), error_reply("not_running"))
        supervisor.start()
        self.assertEqual(supervisor.handle(encode_request("deliver", "root", 2, 1)), error_reply("unknown_child"))
        self.assertEqual(decode_reply(supervisor.handle(encode_request("signal", "root", 3, "backoff"))).body, 1)
        checkpoints = supervisor.checkpoints()
        checkpoints["a"] = {"count": 99, "total": 99}
        self.assertIsNone(supervisor.checkpoints()["a"])
        with self.assertRaises(ContractError) as caught:
            supervisor.deliver("missing", 1)
        self.assertEqual(caught.exception.code, "unknown_child")
''' + _TEST_MAIN
SEED_SUPERVISOR_TEST = _TEST_HEAD + '''from sup.supervisor import ChildSpec, Supervisor
class LegacyChild:
    def __init__(self, name, script, calls):
        self.name, self.script, self.calls = name, script, calls
    def handle(self, request):
        assert set(request) == {"op", "to", "n", "arg"} and request["to"] == self.name
        self.calls.append((self.name, request["op"]))
        if request["op"] == "step" and self.script:
            return {"kind": "exit", "to": self.name, "n": request["n"], "arg": self.script.pop(0)}
        kind = "exit" if request["op"] == "stop" else "ok"
        arg = {"code": "shutdown", "state": None} if kind == "exit" else 0
        return {"kind": kind, "to": self.name, "n": request["n"], "arg": arg}
class LegacySupervisorTest(unittest.TestCase):
    def test_legacy_wire_and_unbounded_one_for_one_restart(self):
        scripts, nodes, calls = {"a": [{"code": "crash", "state": {"n": 1}}]}, {}, []
        def start(name, checkpoint):
            node = LegacyChild(name, scripts[name], calls)
            nodes.setdefault(name, []).append(node)
            return node
        supervisor = Supervisor("root", [ChildSpec("a", start, "permanent")], strategy="one_for_all", max_restarts=0)
        self.assertEqual(supervisor.start(), ["a"])
        self.assertEqual(supervisor.tick(), {"tick": 1, "exits": [["a", "crash"]], "restarts": ["a"], "escalated": None})
        self.assertEqual(supervisor.checkpoints(), {"a": {"n": 1}})
        self.assertEqual(supervisor.children(), [["a", "running", 1]])
    def test_legacy_stop_uses_start_order(self):
        nodes, calls = {}, []
        def start(name, checkpoint):
            node = LegacyChild(name, [], calls)
            nodes[name] = node
            return node
        supervisor = Supervisor("root", [ChildSpec(name, start, "permanent") for name in ("a", "b", "c")])
        supervisor.start()
        self.assertEqual(supervisor.stop(), ["a", "b", "c"])
        self.assertEqual(calls[-3:], [("a", "stop"), ("b", "stop"), ("c", "stop")])
        self.assertEqual(supervisor.snapshot()["status"], "stopped")
''' + _TEST_MAIN
SUPERVISOR_SOURCES = {CONTRACT_PATH: GOLD_CONTRACT, SUPERVISOR_PATH: GOLD_SUPERVISOR}
