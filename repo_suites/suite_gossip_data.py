FUTURE = "from __future__ import annotations\n"

GOLD_CONTRACT = FUTURE + '''
import re
from collections import namedtuple

TYPE_FIELD = "type"
FROM_FIELD = "from"
TARGET_FIELD = "target"
SEQ_FIELD = "seq"
RUMORS_FIELD = "rumors"
MEMBER_FIELD = "member"
STATE_FIELD = "state"
INCARNATION_FIELD = "incarnation"
ERROR_FIELD = "error"
PROTOCOL = "swim_piggyback_v1"
PRECEDENCE = "incarnation_then_state"
MAX_MEMBERS = 64
MAX_INCARNATION = 2**31
MAX_SEQ = 2**31
MAX_TICK = 2**31
MAX_RUMORS = 6
MAX_BUFFER = 64
MAX_INDIRECT = 8
MAX_SUSPICION = 64
MAX_MULTIPLIER = 8
MEMBER = re.compile(r"[a-z][a-z0-9]{0,11}")
TYPES = ("ping", "ping_req", "ack")
STATES = ("alive", "suspect", "dead")
ERRORS = ("malformed_message", "malformed_rumor", "malformed_reply", "unknown_member", "unreachable",
          "capacity")
Rumor = namedtuple("Rumor", "member state incarnation")
Message = namedtuple("Message", "kind sender target seq rumors")
_RUMOR_FIELDS = (MEMBER_FIELD, STATE_FIELD, INCARNATION_FIELD)
_MESSAGE_FIELDS = (TYPE_FIELD, FROM_FIELD, TARGET_FIELD, SEQ_FIELD, RUMORS_FIELD)

class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code

def error_reply(code):
    if type(code) is not str or code not in ERRORS:
        raise ValueError("error code is in ERRORS")
    return {ERROR_FIELD: code}

def valid_member(value):
    return type(value) is str and MEMBER.fullmatch(value) is not None

def valid_incarnation(value):
    return type(value) is int and 0 <= value <= MAX_INCARNATION

def valid_seq(value):
    return type(value) is int and 1 <= value <= MAX_SEQ

def _fields(members, fields):
    return (type(members) is dict and len(members) == len(fields)
            and all(type(key) is str and key in fields for key in members))

def _rumor(value):
    if not _fields(value, _RUMOR_FIELDS):
        return None
    member, state, incarnation = value[MEMBER_FIELD], value[STATE_FIELD], value[INCARNATION_FIELD]
    if not valid_member(member) or type(state) is not str or state not in STATES:
        return None
    if not valid_incarnation(incarnation):
        return None
    return Rumor(member, state, incarnation)

def encode_rumor(member, state, incarnation):
    encoded = {MEMBER_FIELD: member, STATE_FIELD: state, INCARNATION_FIELD: incarnation}
    if _rumor(encoded) is None:
        raise ValueError("invalid rumor arguments")
    return encoded

def decode_rumor(value):
    decoded = _rumor(value)
    if decoded is None:
        raise ContractError("malformed_rumor")
    return decoded

def _rumors(values):
    if type(values) is not list or len(values) > MAX_RUMORS:
        return None
    decoded = tuple(_rumor(value) for value in values)
    if any(rumor is None for rumor in decoded):
        return None
    if len({rumor.member for rumor in decoded}) != len(decoded):
        return None
    return decoded

def _message(value):
    if not _fields(value, _MESSAGE_FIELDS):
        return None
    kind, sender, target = value[TYPE_FIELD], value[FROM_FIELD], value[TARGET_FIELD]
    if type(kind) is not str or kind not in TYPES or not valid_member(sender) or not valid_member(target):
        return None
    if not valid_seq(value[SEQ_FIELD]) or (kind != "ack" and sender == target):
        return None
    rumors = _rumors(value[RUMORS_FIELD])
    if rumors is None:
        return None
    return Message(kind, sender, target, value[SEQ_FIELD], rumors)

def encode_message(kind, sender, target, seq, rumors):
    if type(rumors) is not list:
        raise ValueError("rumors is a list")
    copied = [dict(rumor) if type(rumor) is dict else rumor for rumor in rumors]
    wire = {TYPE_FIELD: kind, FROM_FIELD: sender, TARGET_FIELD: target, SEQ_FIELD: seq, RUMORS_FIELD: copied}
    if _message(wire) is None:
        raise ValueError("invalid message arguments")
    return wire

def decode_message(value):
    decoded = _message(value)
    if decoded is None:
        raise ContractError("malformed_message")
    return decoded

def decode_error(reply):
    if not _fields(reply, (ERROR_FIELD,)):
        raise ContractError("malformed_reply")
    code = reply[ERROR_FIELD]
    if type(code) is not str or code not in ERRORS:
        raise ContractError("malformed_reply")
    return code

def precedence(rumor):
    if type(rumor) is not Rumor or _rumor(dict(zip(_RUMOR_FIELDS, rumor))) is None:
        raise ValueError("value is a valid Rumor")
    return (rumor.incarnation, STATES.index(rumor.state))

def supersedes(new, old):
    rank = precedence(new)
    if old is None:
        return True
    other = precedence(old)
    if new.member != old.member:
        raise ValueError("rumors name the same member")
    return rank > other

def refutation(member, incarnation, rumor):
    if not valid_member(member) or not valid_incarnation(incarnation):
        raise ValueError("invalid refutation arguments")
    precedence(rumor)
    if rumor.member != member or rumor.state == "alive" or rumor.incarnation < incarnation:
        return None
    if rumor.incarnation >= MAX_INCARNATION:
        return None
    return Rumor(member, "alive", rumor.incarnation + 1)

def transmit_limit(members, multiplier):
    if type(members) is not int or not 1 <= members <= MAX_MEMBERS:
        raise ValueError("members is an int in range")
    if type(multiplier) is not int or not 1 <= multiplier <= MAX_MULTIPLIER:
        raise ValueError("multiplier is an int in range")
    return multiplier * members.bit_length()
'''

GOLD_DETECTOR = FUTURE + '''
from .contract import (MAX_INDIRECT, MAX_MEMBERS, MAX_RUMORS, MAX_SEQ, MAX_SUSPICION, MAX_TICK, ContractError,
                       Rumor, decode_error, decode_message, decode_rumor, encode_message, encode_rumor,
                       error_reply, precedence, refutation, supersedes, valid_incarnation, valid_member)

def _bounded(value, low, high):
    return type(value) is int and low <= value <= high

def _gossip(value):
    return value is None or (callable(getattr(value, "publish", None))
                             and callable(getattr(value, "piggyback", None)))

class Detector:
    def __init__(self, name, peers, send, gossip=None, indirect=3, suspicion=4, incarnation=0):
        if not valid_member(name) or not valid_incarnation(incarnation) or not callable(send):
            raise ValueError("invalid detector arguments")
        if type(peers) not in (list, tuple) or not 1 <= len(peers) < MAX_MEMBERS:
            raise ValueError("peers is a non-empty list or tuple")
        if not all(valid_member(peer) for peer in peers) or len(set(peers)) != len(peers) or name in peers:
            raise ValueError("peers are distinct valid members other than the name")
        if not _gossip(gossip) or not _bounded(indirect, 0, MAX_INDIRECT):
            raise ValueError("invalid gossip or indirect count")
        if not _bounded(suspicion, 1, MAX_SUSPICION):
            raise ValueError("invalid suspicion timeout")
        self.name = name
        self._order = tuple(sorted(peers))
        self._send = send
        self._gossip = gossip
        self._indirect = indirect
        self._suspicion = suspicion
        self._table = {member: Rumor(member, "alive", 0) for member in self._order}
        self._table[name] = Rumor(name, "alive", incarnation)
        self._deadlines = {}
        self._now = 0
        self._seq = 0
        self._cursor = 0

    def apply(self, rumor):
        precedence(rumor)
        if rumor.member == self.name:
            accepted = refutation(self.name, self._table[self.name].incarnation, rumor)
        elif rumor.member in self._table and supersedes(rumor, self._table[rumor.member]):
            accepted = rumor
        else:
            accepted = None
        if accepted is None:
            return None
        self._table[accepted.member] = accepted
        if accepted.state == "suspect":
            self._deadlines[accepted.member] = self._now + self._suspicion
        else:
            self._deadlines.pop(accepted.member, None)
        if self._gossip is not None:
            self._gossip.publish(accepted)
        return accepted

    def _rumors(self, recipient):
        head = [self._table[self.name]]
        if self._table[recipient].state != "alive":
            head.append(self._table[recipient])
        rumors = [encode_rumor(*rumor) for rumor in head]
        if self._gossip is None:
            return rumors
        named = {rumor.member for rumor in head}
        for item in self._gossip.piggyback(MAX_RUMORS - len(head), len(self._table)):
            if decode_rumor(item).member not in named:
                rumors.append(item)
        return rumors

    def _message(self, kind, recipient, target, seq):
        return encode_message(kind, self.name, target, seq, self._rumors(recipient))

    def _receive(self, message):
        for rumor in message.rumors:
            self.apply(rumor)

    def _exchange(self, node, request, target, seq):
        try:
            reply = self._send(node, request)
        except ConnectionError:
            return False
        try:
            decode_error(reply)
        except ContractError:
            pass
        else:
            return False
        try:
            message = decode_message(reply)
        except ContractError as exc:
            raise RuntimeError(f"unexpected reply {reply!r}") from exc
        if (message.kind, message.sender, message.target, message.seq) != ("ack", node, target, seq):
            raise RuntimeError(f"unexpected ack {reply!r}")
        self._receive(message)
        return True

    def _helpers(self, target):
        start = self._order.index(target)
        rotation = self._order[start + 1:] + self._order[:start]
        return [member for member in rotation if self._table[member].state == "alive"][:self._indirect]

    def _expire(self):
        for member in sorted(self._deadlines):
            if self._deadlines[member] <= self._now:
                self.apply(Rumor(member, "dead", self._table[member].incarnation))

    def tick(self):
        if self._now >= MAX_TICK or self._seq >= MAX_SEQ:
            raise ContractError("capacity")
        self._now += 1
        self._expire()
        target = self._order[self._cursor]
        self._cursor = (self._cursor + 1) % len(self._order)
        self._seq += 1
        seq = self._seq
        acked = self._exchange(target, self._message("ping", target, target, seq), target, seq)
        if not acked:
            for helper in self._helpers(target):
                request = self._message("ping_req", helper, target, seq)
                acked = self._exchange(helper, request, target, seq) or acked
        current = self._table[target]
        if not acked and current.state == "alive":
            self.apply(Rumor(target, "suspect", current.incarnation))
        return {"tick": self._now, "target": target, "acked": acked}

    def _admit(self, message):
        decoded = decode_message(message)
        if decoded.kind == "ack":
            raise ContractError("malformed_message")
        if decoded.sender == self.name or decoded.sender not in self._table:
            raise ContractError("unknown_member")
        if decoded.kind == "ping" and decoded.target != self.name:
            raise ContractError("unknown_member")
        if decoded.kind == "ping_req" and (decoded.target == self.name or decoded.target not in self._table):
            raise ContractError("unknown_member")
        return decoded

    def handle(self, message):
        try:
            decoded = self._admit(message)
        except ContractError as exc:
            return error_reply(exc.code)
        self._receive(decoded)
        if decoded.kind == "ping":
            return self._message("ack", decoded.sender, self.name, decoded.seq)
        if self._seq >= MAX_SEQ:
            return error_reply("capacity")
        self._seq += 1
        seq, target = self._seq, decoded.target
        if not self._exchange(target, self._message("ping", target, target, seq), target, seq):
            return error_reply("unreachable")
        return self._message("ack", decoded.sender, target, decoded.seq)

    def view(self):
        return {member: [self._table[member].state, self._table[member].incarnation]
                for member in sorted(self._table)}

    def incarnation(self):
        return self._table[self.name].incarnation

    def suspects(self):
        return {member: self._deadlines[member] for member in sorted(self._deadlines)}

    def snapshot(self):
        return {"name": self.name, "tick": self._now, "seq": self._seq,
                "incarnation": self._table[self.name].incarnation, "suspects": len(self._deadlines)}
'''

CONTRACT_PATH = "swim/contract.py"
DETECTOR_PATH = "swim/detector.py"
DISSEMINATOR_PATH = "swim/disseminator.py"
DETECTOR_SOURCES = {CONTRACT_PATH: GOLD_CONTRACT, DETECTOR_PATH: GOLD_DETECTOR}

SEED_CONTRACT = FUTURE + '''
import re

MEMBER = re.compile(r"[a-z][a-z0-9]{0,11}")

def valid_member(value):
    return type(value) is str and MEMBER.fullmatch(value) is not None

def bad(reason):
    return {"ok": False, "why": reason}
'''

SEED_DETECTOR = FUTURE + '''
from .contract import bad, valid_member

class Detector:
    def __init__(self, name, peers, send, gossip=None, indirect=0, suspicion=1, incarnation=0):
        if not valid_member(name) or not callable(send):
            raise ValueError("invalid detector arguments")
        if type(peers) not in (list, tuple) or not peers:
            raise ValueError("peers is a non-empty list or tuple")
        if not all(valid_member(peer) for peer in peers) or len(set(peers)) != len(peers) or name in peers:
            raise ValueError("peers are distinct valid members other than the name")
        self.name = name
        self._order = tuple(sorted(peers))
        self._send = send
        self._states = {member: "alive" for member in self._order + (name,)}
        self._now = 0
        self._seq = 0
        self._cursor = 0

    def tick(self):
        self._now += 1
        target = self._order[self._cursor]
        self._cursor = (self._cursor + 1) % len(self._order)
        self._seq += 1
        seq = self._seq
        request = {"kind": "ping", "src": self.name, "dst": target, "n": seq}
        try:
            reply = self._send(target, request)
        except ConnectionError:
            reply = None
        acked = (type(reply) is dict and reply.get("kind") == "ack"
                 and reply.get("src") == target and reply.get("dst") == target and reply.get("n") == seq)
        if not acked:
            self._states[target] = "dead"
        return {"tick": self._now, "target": target, "acked": acked}

    def handle(self, message):
        if type(message) is not dict or set(message) != {"kind", "src", "dst", "n"}:
            return bad("bad_message")
        if message["kind"] != "ping" or not valid_member(message["src"]) or not valid_member(message["dst"]):
            return bad("bad_message")
        if type(message["n"]) is not int or message["n"] < 1:
            return bad("bad_message")
        if message["src"] == self.name or message["src"] not in self._states or message["dst"] != self.name:
            return bad("unknown_member")
        return {"kind": "ack", "src": self.name, "dst": self.name, "n": message["n"]}

    def view(self):
        return {member: self._states[member] for member in sorted(self._states)}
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
GOLD_DETECTOR_TEST = _TEST_HEAD + '''from swim.contract import (ContractError, Message, Rumor, decode_error, decode_message, decode_rumor,
                           encode_message, encode_rumor, error_reply, precedence, refutation, supersedes)
from swim.detector import Detector
class DetectorTest(unittest.TestCase):
    def test_exact_codecs_and_malformed_rejection(self):
        wire = encode_rumor("b", "suspect", 2)
        self.assertEqual(wire, {"member": "b", "state": "suspect", "incarnation": 2})
        message = encode_message("ping", "a", "b", 7, [wire])
        expected = {"type": "ping", "from": "a", "target": "b", "seq": 7, "rumors": [wire]}
        self.assertEqual(message, expected)
        self.assertEqual(decode_message(message), Message("ping", "a", "b", 7, (Rumor("b", "suspect", 2),)))
        with self.assertRaises(ContractError) as caught:
            decode_message(dict(message, extra=0))
        self.assertEqual(caught.exception.code, "malformed_message")
        with self.assertRaises(ContractError):
            decode_rumor({"member": "b", "state": "alive", "incarnation": True})
        with self.assertRaises(ValueError):
            encode_message("ping", "a", "b", 7, [wire, wire])
        self.assertEqual(decode_error(error_reply("unreachable")), "unreachable")

    def test_precedence_supersedes_and_self_refutation(self):
        alive, suspect, dead = Rumor("b", "alive", 0), Rumor("b", "suspect", 0), Rumor("b", "dead", 0)
        self.assertEqual(precedence(dead), (0, 2))
        self.assertTrue(supersedes(suspect, alive))
        self.assertTrue(supersedes(Rumor("b", "alive", 1), dead))
        self.assertFalse(supersedes(alive, suspect))
        with self.assertRaises(ValueError):
            supersedes(alive, Rumor("c", "alive", 0))
        self.assertEqual(refutation("b", 0, suspect), Rumor("b", "alive", 1))
        self.assertIsNone(refutation("b", 1, suspect))
        node = Detector("a", ["b"], lambda member, message: None)
        self.assertEqual(node.apply(Rumor("a", "suspect", 0)), Rumor("a", "alive", 1))
        self.assertEqual(node.incarnation(), 1)
        self.assertIsNone(node.apply(Rumor("a", "suspect", 0)))
        self.assertEqual(node.suspects(), {})

    def test_direct_ack(self):
        nodes = {}
        def send(member, message):
            return nodes[member].handle(message)
        nodes["a"] = Detector("a", ["b"], send, indirect=0)
        nodes["b"] = Detector("b", ["a"], send, indirect=0)
        self.assertEqual(nodes["a"].tick(), {"tick": 1, "target": "b", "acked": True})
        self.assertEqual(nodes["a"].view()["b"], ["alive", 0])
        self.assertEqual(nodes["b"].snapshot()["seq"], 0)

    def test_indirect_ping_req_ack_via_helper(self):
        nodes, calls = {}, []
        def sender(source):
            def send(member, message):
                if source == "a" and member == "b":
                    raise ConnectionError(member)
                calls.append((source, member, message["type"]))
                return nodes[member].handle(message)
            return send
        for name in ("a", "b", "c"):
            peers = [peer for peer in ("a", "b", "c") if peer != name]
            nodes[name] = Detector(name, peers, sender(name), indirect=1, suspicion=2)
        self.assertEqual(nodes["a"].tick(), {"tick": 1, "target": "b", "acked": True})
        self.assertEqual(calls, [("a", "c", "ping_req"), ("c", "b", "ping")])
        self.assertEqual(nodes["a"].view()["b"], ["alive", 0])

    def test_suspicion_then_dead_after_deadline(self):
        def unreachable(member, message):
            raise ConnectionError(member)
        node = Detector("a", ["b"], unreachable, indirect=0, suspicion=2)
        self.assertEqual(node.tick(), {"tick": 1, "target": "b", "acked": False})
        self.assertEqual(node.view()["b"], ["suspect", 0])
        self.assertEqual(node.suspects(), {"b": 3})
        node.tick()
        self.assertEqual(node.view()["b"], ["suspect", 0])
        node.tick()
        self.assertEqual(node.view()["b"], ["dead", 0])
        self.assertEqual(node.suspects(), {})

    def test_handle_refusals_change_nothing(self):
        node = Detector("a", ["b", "c"], lambda member, message: None)
        before = node.snapshot()
        requests = [
            ({}, "malformed_message"),
            (encode_message("ack", "b", "a", 1, []), "malformed_message"),
            (encode_message("ping", "z", "a", 1, []), "unknown_member"),
            (encode_message("ping", "b", "c", 1, []), "unknown_member"),
            (encode_message("ping_req", "b", "a", 1, []), "unknown_member"),
            (encode_message("ping_req", "b", "z", 1, []), "unknown_member"),
        ]
        for request, code in requests:
            self.assertEqual(node.handle(request), error_reply(code))
        self.assertEqual(node.snapshot(), before)
''' + _TEST_MAIN

SEED_DETECTOR_TEST = _TEST_HEAD + '''from swim.detector import Detector
class LegacyDetectorTest(unittest.TestCase):
    def test_legacy_private_wire_and_direct_ack(self):
        nodes, calls = {}, []
        def send(member, message):
            calls.append(message)
            return nodes[member].handle(message)
        nodes["a"] = Detector("a", ["b"], send)
        nodes["b"] = Detector("b", ["a"], send)
        self.assertEqual(nodes["a"].tick(), {"tick": 1, "target": "b", "acked": True})
        self.assertEqual(calls, [{"kind": "ping", "src": "a", "dst": "b", "n": 1}])
        self.assertEqual(nodes["a"].view(), {"a": "alive", "b": "alive"})

    def test_one_failed_ping_marks_peer_down(self):
        def unreachable(member, message):
            raise ConnectionError(member)
        node = Detector("a", ["b"], unreachable)
        self.assertEqual(node.tick(), {"tick": 1, "target": "b", "acked": False})
        self.assertEqual(node.view(), {"a": "alive", "b": "dead"})

    def test_legacy_handle_reply_and_refusals(self):
        node = Detector("a", ["b"], lambda member, message: None)
        ping = {"kind": "ping", "src": "b", "dst": "a", "n": 4}
        self.assertEqual(node.handle(ping), {"kind": "ack", "src": "a", "dst": "a", "n": 4})
        unknown = {"kind": "ping", "src": "z", "dst": "a", "n": 1}
        self.assertEqual(node.handle(unknown), {"ok": False, "why": "unknown_member"})
        self.assertEqual(node.handle({"kind": "ack"}), {"ok": False, "why": "bad_message"})
''' + _TEST_MAIN
