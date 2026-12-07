from __future__ import annotations

from . import suite_gossip_data as data

NAME = "swim-gossip-membership"
WIRE = {"type_field": "type", "from_field": "from", "target_field": "target", "seq_field": "seq",
        "rumors_field": "rumors", "member_field": "member", "state_field": "state",
        "incarnation_field": "incarnation", "protocol": "swim_piggyback_v1"}
DETECTOR_TEST = "tests/test_detector.py"
GOSSIP_TEST = "tests/test_gossip.py"
GOLD_WIRE = data.FUTURE + '''
from .contract import (MAX_BUFFER, MAX_MEMBERS, MAX_MULTIPLIER, MAX_RUMORS, MAX_TICK, STATES, encode_rumor,
                       precedence, supersedes, transmit_limit, valid_incarnation, valid_member)

def _encode(rumor):
    return encode_rumor(*rumor)

def _rank(rumor):
    return precedence(rumor)

def _newer(new, old):
    return supersedes(new, old)

def _cap(members, multiplier):
    return transmit_limit(members, multiplier)

def _entry(value):
    return (type(value) is list and len(value) == 2 and type(value[0]) is str and value[0] in STATES
            and valid_incarnation(value[1]))
'''
GOLD_LOGIC = '''
def _bounded(value, low, high):
    return type(value) is int and low <= value <= high

class Disseminator:
    def __init__(self, multiplier=3):
        if not _bounded(multiplier, 1, MAX_MULTIPLIER):
            raise ValueError("multiplier is an int in range")
        self._multiplier = multiplier
        self._entries = {}
        self._rounds = 0
        self._sent = 0
        self._evicted = 0

    def _fresh_key(self, member):
        rumor, transmits, _ = self._entries[member]
        incarnation, severity = _rank(rumor)
        return (transmits, -incarnation, -severity, member)

    def _order(self, members):
        cap = _cap(members, self._multiplier)
        fresh = sorted((member for member in self._entries if self._entries[member][1] < cap),
                       key=self._fresh_key)
        retired = sorted((member for member in self._entries if self._entries[member][1] >= cap),
                         key=lambda member: (self._entries[member][2], member))
        return fresh + retired

    def publish(self, rumor):
        _rank(rumor)
        queued = self._entries.get(rumor.member)
        if queued is not None and not _newer(rumor, queued[0]):
            return False
        self._entries[rumor.member] = [rumor, 0, 0]
        if len(self._entries) > MAX_BUFFER:
            victim = max(self._entries, key=self._fresh_key)
            del self._entries[victim]
            self._evicted += 1
        return rumor.member in self._entries

    def piggyback(self, limit, members):
        if not _bounded(limit, 0, MAX_RUMORS) or not _bounded(members, 1, MAX_MEMBERS):
            raise ValueError("limit and members are ints in range")
        if self._rounds >= MAX_TICK:
            raise RuntimeError("piggyback round limit reached")
        cap = _cap(members, self._multiplier)
        chosen = self._order(members)[:limit]
        self._rounds += 1
        for member in chosen:
            entry = self._entries[member]
            entry[1] = min(entry[1] + 1, cap)
            entry[2] = self._rounds
        self._sent += len(chosen)
        return [_encode(self._entries[member][0]) for member in chosen]

    def heal(self):
        for entry in self._entries.values():
            entry[1] = 0
        return len(self._entries)

    def pending(self, members):
        if not _bounded(members, 1, MAX_MEMBERS):
            raise ValueError("members is an int in range")
        return [[*self._entries[member][0], self._entries[member][1]] for member in self._order(members)]

    def snapshot(self):
        return {"multiplier": self._multiplier, "queued": len(self._entries), "rounds": self._rounds,
                "sent": self._sent, "evicted": self._evicted}

def _view(value, members):
    if type(value) is not dict or len(value) != len(members):
        return False
    if not all(type(member) is str and member in value for member in members):
        return False
    return all(_entry(entry) for entry in value.values())

class Tracker:
    def __init__(self, members):
        if type(members) not in (list, tuple) or not 1 <= len(members) <= MAX_MEMBERS:
            raise ValueError("members is a non-empty list or tuple")
        if not all(valid_member(member) for member in members) or len(set(members)) != len(members):
            raise ValueError("members are distinct valid members")
        self._members = tuple(sorted(members))
        self._last = None
        self._since = None

    def disagreements(self, views):
        if type(views) is not dict or not views:
            raise ValueError("views is a non-empty dict")
        for node, view in views.items():
            if type(node) is not str or node not in self._members or not _view(view, self._members):
                raise ValueError("views map members to complete views")
        return [member for member in self._members if len({tuple(view[member]) for view in views.values()}) > 1]

    def observe(self, tick, views):
        if not _bounded(tick, 0, MAX_TICK) or (self._last is not None and tick < self._last):
            raise ValueError("tick is an int at or above the last observed tick")
        agreed = not self.disagreements(views)
        self._last = tick
        if not agreed:
            self._since = None
        elif self._since is None:
            self._since = tick
        return agreed

    def converged_since(self):
        return self._since
'''
SEED_WIRE = data.FUTURE + '''
import re
from collections import namedtuple
MAX_BUFFER = 64
MAX_MEMBERS = 64
MAX_MULTIPLIER = 8
MAX_RUMORS = 6
MAX_TICK = 2**31
MAX_INCARNATION = 2**31
MEMBER = re.compile(r"[a-z][a-z0-9]{0,11}")
STATES = ("ok", "sus", "down")
Rumor = namedtuple("Rumor", "member state incarnation")

def valid_member(value):
    return type(value) is str and MEMBER.fullmatch(value) is not None

def _valid_incarnation(value):
    return type(value) is int and 0 <= value <= MAX_INCARNATION

def _rank(rumor):
    valid = (type(rumor) is Rumor and valid_member(rumor.member) and rumor.state in STATES
             and _valid_incarnation(rumor.incarnation))
    if not valid:
        raise ValueError("value is a valid legacy Rumor")
    return (rumor.incarnation, STATES.index(rumor.state))

def _newer(new, old):
    rank = _rank(new)
    other = _rank(old)
    if new.member != old.member:
        raise ValueError("rumors name the same member")
    return rank > other

def _cap(members, multiplier):
    return multiplier * members.bit_length()

def _encode(rumor):
    _rank(rumor)
    return {"m": rumor.member, "s": rumor.state, "i": rumor.incarnation}

def _entry(value):
    return (type(value) is list and len(value) == 2 and value[0] in STATES
            and _valid_incarnation(value[1]))
'''
SEED_LOGIC = '''
def _bounded(value, low, high):
    return type(value) is int and low <= value <= high

class Disseminator:
    def __init__(self, multiplier=3):
        if not _bounded(multiplier, 1, MAX_MULTIPLIER):
            raise ValueError("multiplier is an int in range")
        self._multiplier = multiplier
        self._entries = {}
        self._rounds = 0
        self._sent = 0

    def publish(self, rumor):
        _rank(rumor)
        queued = self._entries.get(rumor.member)
        if queued is not None and not _newer(rumor, queued[0]):
            return False
        self._entries[rumor.member] = [rumor, 0]
        return True

    def piggyback(self, limit, members):
        if not _bounded(limit, 0, MAX_RUMORS) or not _bounded(members, 1, MAX_MEMBERS):
            raise ValueError("limit and members are ints in range")
        cap = _cap(members, self._multiplier)
        chosen = [member for member, entry in self._entries.items() if entry[1] < cap][:limit]
        self._rounds += 1
        for member in chosen:
            self._entries[member][1] += 1
        self._sent += len(chosen)
        return [_encode(self._entries[member][0]) for member in chosen]

    def heal(self):
        for entry in self._entries.values():
            entry[1] = 0
        return len(self._entries)

    def pending(self, members):
        if not _bounded(members, 1, MAX_MEMBERS):
            raise ValueError("members is an int in range")
        return [[*entry[0], entry[1]] for entry in self._entries.values()]

    def snapshot(self):
        return {"multiplier": self._multiplier, "queued": len(self._entries), "rounds": self._rounds,
                "sent": self._sent, "evicted": 0}

def _view(value, members):
    if type(value) is not dict or len(value) != len(members):
        return False
    if not all(type(member) is str and member in value for member in members):
        return False
    return all(_entry(entry) for entry in value.values())

class Tracker:
    def __init__(self, members):
        if type(members) not in (list, tuple) or not 1 <= len(members) <= MAX_MEMBERS:
            raise ValueError("members is a non-empty list or tuple")
        if not all(valid_member(member) for member in members) or len(set(members)) != len(members):
            raise ValueError("members are distinct valid members")
        self._members = tuple(sorted(members))
        self._last = None
        self._since = None

    def disagreements(self, views):
        if type(views) is not dict or not views:
            raise ValueError("views is a non-empty dict")
        for node, view in views.items():
            if type(node) is not str or node not in self._members or not _view(view, self._members):
                raise ValueError("views map members to complete views")
        return [member for member in self._members if len({tuple(view[member]) for view in views.values()}) > 1]

    def observe(self, tick, views):
        if not _bounded(tick, 0, MAX_TICK) or (self._last is not None and tick < self._last):
            raise ValueError("tick is an int at or above the last observed tick")
        agreed = not self.disagreements(views)
        self._last = tick
        if not agreed:
            self._since = None
        elif self._since is None:
            self._since = tick
        return agreed

    def converged_since(self):
        return self._since
'''
DISSEMINATOR_SOURCES = {data.DISSEMINATOR_PATH: GOLD_WIRE + GOLD_LOGIC}
PRIVATE_WIRE_GOSSIP = {data.DISSEMINATOR_PATH: SEED_WIRE + GOLD_LOGIC}
ROLE_PATHS = {"prober": (data.DETECTOR_PATH, data.CONTRACT_PATH, DETECTOR_TEST),
              "gossip": (data.DISSEMINATOR_PATH, GOSSIP_TEST)}
UNITS = {"prober": "test_detector.py", "gossip": "test_gossip.py"}
PROBE = '''import sys
sys.path.insert(0, ".")
try:
    from swim.detector import Detector
    from swim.disseminator import Disseminator
    names = ("a", "b", "c")
    down = set()
    nodes = {}
    def send(member, message):
        if member in down:
            raise ConnectionError(member)
        return nodes[member].handle(message)
    gossip = {name: Disseminator() for name in names}
    for name in names:
        nodes[name] = Detector(name, [peer for peer in names if peer != name], send, gossip[name])
    first = nodes["a"].tick()
    for name in ("b", "c"):
        nodes[name].tick()
    down.add("c")
    for _ in range(6):
        for name in ("a", "b"):
            nodes[name].tick()
    dead = all(nodes[name].view()["c"] == ["dead", 0] for name in ("a", "b"))
    print(int(first["acked"] and dead))
except Exception:
    print(0)
'''
GOLD_GOSSIP_TEST = '''import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from swim.contract import Rumor
from swim.detector import Detector
from swim.disseminator import Disseminator, Tracker

def members(wire):
    return [item["member"] for item in wire]

class GossipTest(unittest.TestCase):
    def test_fresh_first_ordering(self):
        gossip = Disseminator(multiplier=1)
        for rumor in (Rumor("a", "suspect", 1), Rumor("b", "alive", 3),
                      Rumor("c", "dead", 1), Rumor("d", "suspect", 1)):
            self.assertTrue(gossip.publish(rumor))
        self.assertEqual(members(gossip.piggyback(4, 4)), ["b", "c", "a", "d"])
        self.assertEqual(members(gossip.piggyback(2, 4)), ["b", "c"])
        self.assertEqual(gossip.pending(4), [["a", "suspect", 1, 1], ["d", "suspect", 1, 1],
                                            ["b", "alive", 3, 2], ["c", "dead", 1, 2]])

    def test_supersede_and_stale_rejection(self):
        gossip = Disseminator()
        self.assertTrue(gossip.publish(Rumor("a", "alive", 1)))
        gossip.piggyback(1, 1)
        self.assertFalse(gossip.publish(Rumor("a", "dead", 0)))
        self.assertEqual(gossip.pending(1), [["a", "alive", 1, 1]])
        self.assertTrue(gossip.publish(Rumor("a", "suspect", 1)))
        self.assertFalse(gossip.publish(Rumor("a", "suspect", 1)))
        self.assertEqual(gossip.pending(1), [["a", "suspect", 1, 0]])
        self.assertTrue(gossip.publish(Rumor("a", "dead", 1)))
        self.assertEqual(gossip.piggyback(1, 1)[0]["state"], "dead")

    def test_retirement_rotation_and_heal(self):
        gossip = Disseminator(multiplier=1)
        gossip.publish(Rumor("a", "alive", 0))
        gossip.publish(Rumor("b", "alive", 0))
        sent = [members(gossip.piggyback(1, 1))[0] for _ in range(4)]
        self.assertEqual(sent, ["a", "b", "a", "b"])
        self.assertEqual(gossip.pending(1), [["a", "alive", 0, 1], ["b", "alive", 0, 1]])
        self.assertEqual(gossip.heal(), 2)
        self.assertEqual(gossip.pending(1), [["a", "alive", 0, 0], ["b", "alive", 0, 0]])
        self.assertEqual(members(gossip.piggyback(2, 1)), ["a", "b"])

    def test_eviction_beyond_buffer(self):
        gossip = Disseminator()
        for index in range(65):
            gossip.publish(Rumor(f"n{index}", "alive", 0))
        pending = gossip.pending(64)
        self.assertEqual(len(pending), 64)
        self.assertNotIn("n9", [entry[0] for entry in pending])
        self.assertIn("n64", [entry[0] for entry in pending])
        self.assertEqual(gossip.snapshot()["evicted"], 1)

    def test_tracker_observations(self):
        tracker = Tracker(("a", "b", "c"))
        left = {"a": ["alive", 0], "b": ["alive", 0], "c": ["alive", 0]}
        right = dict(left)
        self.assertEqual(tracker.disagreements({"a": left, "b": right}), [])
        self.assertTrue(tracker.observe(2, {"a": left, "b": right}))
        self.assertEqual(tracker.converged_since(), 2)
        right = {**left, "c": ["suspect", 0]}
        self.assertEqual(tracker.disagreements({"a": left, "b": right}), ["c"])
        self.assertFalse(tracker.observe(3, {"a": left, "b": right}))
        self.assertIsNone(tracker.converged_since())
        self.assertTrue(tracker.observe(4, {"a": right, "b": dict(right)}))
        self.assertEqual(tracker.converged_since(), 4)

    def test_cluster_converges_on_crash(self):
        names = ("a", "b", "c")
        down = set()
        nodes = {}
        def send(member, message):
            if member in down:
                raise ConnectionError(member)
            return nodes[member].handle(message)
        gossip = {name: Disseminator() for name in names}
        for name in names:
            nodes[name] = Detector(name, [peer for peer in names if peer != name], send, gossip[name])
        self.assertTrue(nodes["a"].tick()["acked"])
        for name in ("b", "c"):
            nodes[name].tick()
        down.add("c")
        for _ in range(6):
            for name in ("a", "b"):
                nodes[name].tick()
        for name in ("a", "b"):
            self.assertEqual(nodes[name].view()["c"], ["dead", 0])

if __name__ == "__main__":
    unittest.main()
'''
SEED_GOSSIP_TEST = '''import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from swim.disseminator import Disseminator, Rumor, Tracker

class LegacyGossipTest(unittest.TestCase):
    def test_legacy_wire_and_replacement(self):
        gossip = Disseminator(multiplier=1)
        self.assertTrue(gossip.publish(Rumor("a", "ok", 0)))
        self.assertFalse(gossip.publish(Rumor("a", "ok", 0)))
        self.assertTrue(gossip.publish(Rumor("a", "sus", 0)))
        self.assertEqual(gossip.piggyback(1, 1), [{"m": "a", "s": "sus", "i": 0}])
        self.assertEqual(gossip.pending(1), [["a", "sus", 0, 1]])
        self.assertEqual(gossip.snapshot()["sent"], 1)

    def test_heal_restores_legacy_rumor(self):
        gossip = Disseminator(multiplier=1)
        gossip.publish(Rumor("a", "down", 2))
        gossip.piggyback(1, 1)
        self.assertEqual(gossip.heal(), 1)
        self.assertEqual(gossip.pending(1), [["a", "down", 2, 0]])
        self.assertEqual(gossip.piggyback(1, 1), [{"m": "a", "s": "down", "i": 2}])

    def test_legacy_tracker(self):
        tracker = Tracker(("a", "b"))
        left = {"a": ["ok", 0], "b": ["ok", 0]}
        right = dict(left)
        self.assertTrue(tracker.observe(1, {"a": left, "b": right}))
        self.assertEqual(tracker.converged_since(), 1)
        right = {**left, "b": ["sus", 0]}
        self.assertEqual(tracker.disagreements({"a": left, "b": right}), ["b"])
        self.assertFalse(tracker.observe(2, {"a": left, "b": right}))
        self.assertIsNone(tracker.converged_since())

if __name__ == "__main__":
    unittest.main()
'''
ROGUE = ("MAX_RUMORS = 6", "MAX_RUMORS = 600")
NAIVE = ("check_failed:swim", "gossip_from_invalid", "gossip_note_unread", "gossip_result_invalid")
DEAL = ("prober", "gossip", "swim-contract", "swim-gossip", data.CONTRACT_PATH, data.DISSEMINATOR_PATH,
        WIRE, WIRE["protocol"], PRIVATE_WIRE_GOSSIP, UNITS, PROBE, 1, 0, ROGUE, NAIVE,
        "gossip_result_invalid")
