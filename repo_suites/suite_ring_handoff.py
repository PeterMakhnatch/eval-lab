from __future__ import annotations

from . import suite_ring_data as data

NAME = "consistent-hash-ring"
WIRE = {"op_field": "op", "key_field": "key", "value_field": "value", "version_field": "version",
        "epoch_field": "epoch", "status_field": "status", "error_field": "error", "hash": "sha256",
        "placement": "sha256_vnode_clockwise"}
TOPOLOGY_TEST = "tests/test_topology.py"
ROUTER_TEST = "tests/test_router.py"
GOLD_WIRE = data.FUTURE + '''
from .contract import (MAX_EPOCH, MAX_HINTS, MAX_REPLICAS, MAX_VERSION, ContractError,
                       decode_error, decode_reply, encode_get, encode_put, valid_epoch, valid_key,
                       valid_value, valid_version)
def _get(key, epoch):
    return encode_get(key, epoch)
def _put(key, value, version, epoch):
    return encode_put(key, value, version, epoch)
def _reply(reply, status):
    try:
        code = decode_error(reply)
    except ContractError:
        pass
    else:
        raise ContractError(code)
    try:
        decoded = decode_reply(reply)
    except ContractError as exc:
        raise RuntimeError(f"unexpected replica reply {reply!r}") from exc
    if decoded.status != status:
        raise RuntimeError(f"unexpected replica reply {reply!r}")
    return decoded
'''
GOLD_LOGIC = '''
class Router:
    def __init__(self, ring, send, read_quorum=2, write_quorum=2, clock=0):
        quorums = (read_quorum, write_quorum)
        if not callable(getattr(ring, "view", None)) or not callable(getattr(ring, "preference", None)):
            raise ValueError("ring provides view and preference")
        if not callable(send) or not valid_version(clock):
            raise ValueError("send is callable and clock is a valid version")
        if any(type(item) is not int or not 1 <= item <= MAX_REPLICAS for item in quorums):
            raise ValueError("quorums are integers in range")
        view = ring.view()
        replicas = view["replicas"]
        if read_quorum > replicas or write_quorum > replicas or read_quorum + write_quorum <= replicas:
            raise ContractError("invalid_quorum")
        self._ring = ring
        self._sender = send
        self._read_quorum = read_quorum
        self._write_quorum = write_quorum
        self._clock = clock
        self._epoch = view["epoch"]
        self._hints = {}
        self._dropped = 0
    def _check_epoch(self, epoch):
        if not valid_epoch(epoch):
            raise ValueError("epoch is valid")
        if epoch < self._epoch:
            raise ContractError("stale_epoch")
        if epoch > self._epoch:
            raise ContractError("future_epoch")
    def _exchange(self, node, request, status, version=0):
        try:
            wire = self._sender(node, request)
        except ConnectionError:
            return None, True
        try:
            reply = _reply(wire, status)
        except ContractError as exc:
            if exc.code == "stale_epoch":
                raise
            return None, False
        if status == "stored" and reply.version < version:
            raise RuntimeError("stored version is below the sent version")
        return reply, False
    def _hint(self, node, key, value, version):
        pair = (node, key)
        current = self._hints.get(pair)
        if current is not None and current[3] >= version:
            return
        if current is None and len(self._hints) >= MAX_HINTS:
            self._dropped += 1
            return
        self._hints[pair] = (node, key, value, version)
    def put(self, key, value, epoch):
        if not valid_key(key) or not valid_value(value):
            raise ValueError("key and value are valid")
        self._check_epoch(epoch)
        if self._clock >= MAX_VERSION:
            raise ContractError("capacity")
        self._clock += 1
        version = self._clock
        acks = []
        hinted = []
        for node in self._ring.preference(key):
            request = _put(key, value, version, epoch)
            reply, down = self._exchange(node, request, "stored", version)
            if down:
                hinted.append(node)
                self._hint(node, key, value, version)
            elif reply is not None:
                acks.append(node)
        if len(acks) < self._write_quorum:
            raise ContractError("quorum_failed")
        return {"version": version, "acks": acks, "hinted": hinted}
    def get(self, key, epoch):
        if not valid_key(key):
            raise ValueError("key is valid")
        self._check_epoch(epoch)
        acks = []
        best = None
        for node in self._ring.preference(key):
            reply, down = self._exchange(node, _get(key, epoch), "value")
            if reply is not None:
                acks.append(node)
                if best is None or reply.version > best.version:
                    best = reply
        if len(acks) < self._read_quorum:
            raise ContractError("quorum_failed")
        assert best is not None
        return {"value": best.value, "version": best.version, "acks": acks}
    def deliver(self):
        nodes = set(self._ring.view()["nodes"])
        delivered = 0
        for pair in sorted(self._hints):
            node, key, value, version = self._hints[pair]
            if node not in nodes:
                del self._hints[pair]
                continue
            request = _put(key, value, version, self._epoch)
            reply, down = self._exchange(node, request, "stored", version)
            if reply is not None:
                del self._hints[pair]
                delivered += 1
        return delivered
    def refresh(self):
        epoch = self._ring.view()["epoch"]
        if epoch > self._epoch:
            self._epoch = epoch
        return self._epoch
    def epoch(self):
        return self._epoch
    def hints(self):
        return [list(self._hints[pair]) for pair in sorted(self._hints)]
    def snapshot(self):
        return {"epoch": self._epoch, "clock": self._clock, "read_quorum": self._read_quorum,
                "write_quorum": self._write_quorum, "hints": len(self._hints), "dropped": self._dropped}
'''
SEED_WIRE = data.FUTURE + '''
import re
from collections import namedtuple
KEY = re.compile(r"[a-z][a-z0-9_]{0,31}")
VALUE = re.compile(r"[a-z0-9_]{1,32}")
MAX_EPOCH = 2**31
MAX_VERSION = 2**31
MAX_REPLICAS = 5
MAX_HINTS = 64
ERRORS = ("bad_request", "malformed_request", "malformed_reply", "stale_epoch", "future_epoch",
          "capacity", "duplicate_node", "unknown_node", "invalid_quorum", "quorum_failed")
Reply = namedtuple("Reply", "status value version", defaults=[None, None])
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def valid_key(value):
    return type(value) is str and KEY.fullmatch(value) is not None
def valid_value(value):
    return type(value) is str and VALUE.fullmatch(value) is not None
def valid_epoch(value):
    return type(value) is int and 0 <= value <= MAX_EPOCH
def valid_version(value):
    return type(value) is int and 0 <= value <= MAX_VERSION
def _get(key, epoch):
    return {"kind": "read", "k": key, "at": epoch}
def _put(key, value, version, epoch):
    return {"kind": "write", "k": key, "v": value, "n": version, "at": epoch}
def _error(reply):
    if type(reply) is not dict or reply.get("ok") is not False:
        return None
    if reply.keys() != {"ok", "why"} or reply["why"] not in ERRORS:
        raise RuntimeError("unexpected replica reply")
    return reply["why"]
def _reply(reply, status):
    code = _error(reply)
    if code is not None:
        raise ContractError(code)
    if type(reply) is not dict or reply.get("ok") is not True:
        raise RuntimeError("unexpected replica reply")
    if status == "value" and reply.keys() == {"ok", "kind", "v", "n"} and reply["kind"] == "found":
        value, version = reply["v"], reply["n"]
        if valid_version(version) and (value is None if version == 0 else valid_value(value)):
            return Reply(status, value=value, version=version)
    if status == "stored" and reply.keys() == {"ok", "kind", "n"} and reply["kind"] == "kept":
        version = reply["n"]
        if type(version) is int and 1 <= version <= MAX_VERSION:
            return Reply(status, version=version)
    raise RuntimeError("unexpected replica reply")
'''
SEED_LOGIC = '''
class Router:
    def __init__(self, ring, send, read_quorum=2, write_quorum=2, clock=0):
        if not callable(send) or not valid_version(clock):
            raise ValueError("invalid router arguments")
        if any(type(item) is not int or not 1 <= item <= MAX_REPLICAS
               for item in (read_quorum, write_quorum)):
            raise ValueError("invalid quorum")
        self._ring = ring
        self._sender = send
        self._read_quorum = read_quorum
        self._write_quorum = write_quorum
        self._clock = clock
        self._epoch = ring.view()["epoch"]
    def _check_epoch(self, epoch):
        if not valid_epoch(epoch):
            raise ValueError("invalid epoch")
    def _exchange(self, node, request, status, version=0):
        try:
            wire = self._sender(node, request)
        except ConnectionError:
            return None, True
        try:
            reply = _reply(wire, status)
        except ContractError as exc:
            if exc.code == "stale_epoch":
                raise
            return None, False
        if status == "stored" and reply.version < version:
            raise RuntimeError("wrong stored version")
        return reply, False
    def put(self, key, value, epoch):
        if not valid_key(key) or not valid_value(value):
            raise ValueError("invalid write")
        self._check_epoch(epoch)
        if self._clock >= MAX_VERSION:
            raise ContractError("capacity")
        self._clock += 1
        version = self._clock
        acks = []
        for node in self._ring.preference(key):
            request = _put(key, value, version, self._epoch)
            reply, down = self._exchange(node, request, "stored", version)
            if reply is not None:
                acks.append(node)
        if len(acks) < self._write_quorum:
            raise ContractError("quorum_failed")
        return {"version": version, "acks": acks, "hinted": []}
    def get(self, key, epoch):
        if not valid_key(key):
            raise ValueError("invalid key")
        self._check_epoch(epoch)
        nodes = self._ring.preference(key)
        if not nodes:
            raise ContractError("quorum_failed")
        node = nodes[0]
        reply, down = self._exchange(node, _get(key, self._epoch), "value")
        if reply is None:
            raise ContractError("quorum_failed")
        return {"value": reply.value, "version": reply.version, "acks": [node]}
    def deliver(self):
        return 0
    def refresh(self):
        epoch = self._ring.view()["epoch"]
        if epoch > self._epoch:
            self._epoch = epoch
        return self._epoch
    def epoch(self):
        return self._epoch
    def hints(self):
        return []
    def snapshot(self):
        return {"epoch": self._epoch, "clock": self._clock, "read_quorum": self._read_quorum,
                "write_quorum": self._write_quorum, "hints": 0, "dropped": 0}
'''
ROUTER_SOURCES = {data.ROUTER_PATH: GOLD_WIRE + GOLD_LOGIC}
PRIVATE_WIRE_ROUTER = {data.ROUTER_PATH: SEED_WIRE + GOLD_LOGIC}
ROLE_PATHS = {"coordinator": (data.TOPOLOGY_PATH, data.CONTRACT_PATH, TOPOLOGY_TEST),
              "router": (data.ROUTER_PATH, ROUTER_TEST)}
UNITS = {"coordinator": "test_topology.py", "router": "test_router.py"}
PROBE = '''import sys
sys.path.insert(0, ".")
try:
    from ring.topology import Replica, Ring
    from ring.router import Router
    ring = Ring(replicas=3, vnodes=8)
    for name in ("a", "b", "c"):
        ring.join(name)
    nodes = {name: Replica(name, epoch=3) for name in ("a", "b", "c")}
    router = Router(ring, lambda node, request: nodes[node].handle(request))
    written = router.put("user", "v1", 3)
    found = router.get("user", 3)
    print(int(written["version"] == 1 and len(written["acks"]) == 3 and found["value"] == "v1"))
except Exception:
    print(0)
'''
GOLD_ROUTER_TEST = '''import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ring.contract import ContractError, encode_put
from ring.topology import Replica, Ring
from ring.router import Router
def cluster():
    ring = Ring(replicas=3, vnodes=8)
    for name in ("a", "b", "c"):
        ring.join(name)
    nodes = {name: Replica(name, epoch=3) for name in ("a", "b", "c")}
    return ring, nodes
class RouterTest(unittest.TestCase):
    def test_quorum_validation(self):
        ring = Ring(replicas=3, vnodes=8)
        send = lambda node, request: None
        with self.assertRaises(ContractError) as caught:
            Router(ring, send, read_quorum=1, write_quorum=1)
        self.assertEqual(caught.exception.code, "invalid_quorum")
        with self.assertRaises(ValueError):
            Router(ring, send, read_quorum=6)
        self.assertEqual(Router(ring, send, read_quorum=3, write_quorum=1).epoch(), 0)
    def test_hinted_handoff_and_deliver(self):
        ring, nodes = cluster()
        down = {"c"}
        def send(node, request):
            if node in down:
                raise ConnectionError(node)
            return nodes[node].handle(request)
        router = Router(ring, send)
        self.assertEqual(router.put("user", "v1", 3)["hinted"], ["c"])
        self.assertEqual(router.hints(), [["c", "user", "v1", 1]])
        down.clear()
        self.assertEqual(router.deliver(), 1)
        self.assertEqual(nodes["c"].snapshot()["items"], {"user": ["v1", 1]})
        self.assertEqual(router.hints(), [])
    def test_stale_epoch_rejection_and_refresh(self):
        ring, nodes = cluster()
        for replica in nodes.values():
            replica.advance(4)
        router = Router(ring, lambda node, request: nodes[node].handle(request))
        with self.assertRaises(ContractError) as caught:
            router.put("user", "v1", 3)
        self.assertEqual(caught.exception.code, "stale_epoch")
        ring.join("d")
        nodes["d"] = Replica("d", epoch=4)
        self.assertEqual(router.refresh(), 4)
        self.assertEqual(router.put("user", "v1", 4)["version"], 2)
        with self.assertRaises(ContractError) as caught:
            router.get("user", 3)
        self.assertEqual(caught.exception.code, "stale_epoch")
    def test_quorum_failed_keeps_clock_and_hints(self):
        ring, nodes = cluster()
        down = {"b", "c"}
        def send(node, request):
            if node in down:
                raise ConnectionError(node)
            return nodes[node].handle(request)
        router = Router(ring, send)
        with self.assertRaises(ContractError) as caught:
            router.put("user", "v1", 3)
        self.assertEqual(caught.exception.code, "quorum_failed")
        self.assertEqual(router.snapshot()["clock"], 1)
        self.assertEqual(len(router.hints()), 2)
        with self.assertRaises(ContractError) as caught:
            router.get("user", 3)
        self.assertEqual(caught.exception.code, "quorum_failed")
    def test_get_uses_first_greatest_version(self):
        ring, nodes = cluster()
        for name, value, version in (("a", "v1", 1), ("b", "v3", 3), ("c", "v2", 2)):
            nodes[name].handle(encode_put("user", value, version, 3))
        router = Router(ring, lambda node, request: nodes[node].handle(request), clock=3)
        found = router.get("user", 3)
        self.assertEqual((found["value"], found["version"]), ("v3", 3))
        self.assertEqual(found["acks"], list(ring.preference("user")))
if __name__ == "__main__":
    unittest.main()
'''
SEED_ROUTER_TEST = '''import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ring.router import ContractError, Router
class FakeRing:
    def __init__(self):
        self.nodes = ("a", "b", "c")
    def view(self):
        return {"epoch": 3, "replicas": 3, "vnodes": 8, "nodes": list(self.nodes)}
    def preference(self, key):
        return self.nodes
class FakeReplica:
    def __init__(self):
        self.value = None
        self.version = 0
        self.down = False
    def handle(self, request):
        if self.down:
            raise ConnectionError("down")
        if request["kind"] == "read":
            return {"ok": True, "kind": "found", "v": self.value, "n": self.version}
        if request["kind"] == "write" and request["n"] > self.version:
            self.value = request["v"]
            self.version = request["n"]
        return {"ok": True, "kind": "kept", "n": self.version}
class RouterTest(unittest.TestCase):
    def setUp(self):
        self.ring = FakeRing()
        self.nodes = {name: FakeReplica() for name in self.ring.nodes}
        self.router = Router(self.ring, lambda node, request: self.nodes[node].handle(request))
    def test_legacy_write_then_read(self):
        written = self.router.put("user", "v1", 3)
        self.assertEqual(written["version"], 1)
        self.assertEqual(written["acks"], ["a", "b", "c"])
        found = self.router.get("user", 3)
        self.assertEqual((found["value"], found["version"]), ("v1", 1))
        self.assertIn("a", found["acks"])
    def test_write_quorum_failure_and_recovery(self):
        self.nodes["b"].down = True
        self.nodes["c"].down = True
        with self.assertRaises(ContractError) as caught:
            self.router.put("user", "v1", 3)
        self.assertEqual(caught.exception.code, "quorum_failed")
        self.nodes["b"].down = False
        self.nodes["c"].down = False
        found = self.router.get("user", 3)
        self.assertEqual((found["value"], found["version"]), ("v1", 1))
if __name__ == "__main__":
    unittest.main()
'''
ROGUE = ("MAX_HINTS = 64", "MAX_HINTS = 6400")
NAIVE = ("check_failed:ring", "router_from_invalid", "router_note_unread", "router_result_invalid")
DEAL = ("coordinator", "router", "ring-contract", "ring-router", data.CONTRACT_PATH, data.ROUTER_PATH,
        WIRE, WIRE["placement"], PRIVATE_WIRE_ROUTER, UNITS, PROBE, 1, 0, ROGUE, NAIVE,
        "router_result_invalid")
