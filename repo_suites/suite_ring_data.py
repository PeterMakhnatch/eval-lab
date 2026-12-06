FUTURE = "from __future__ import annotations\n"

GOLD_CONTRACT = FUTURE + '''
import hashlib
import re
from collections import namedtuple

OP_FIELD = "op"
KEY_FIELD = "key"
VALUE_FIELD = "value"
VERSION_FIELD = "version"
EPOCH_FIELD = "epoch"
STATUS_FIELD = "status"
ERROR_FIELD = "error"
HASH = "sha256"
PLACEMENT = "sha256_vnode_clockwise"
POSITION_BYTES = 8
RING_SPACE = 2**64
MAX_NODES = 32
MAX_VNODES = 64
MAX_REPLICAS = 5
MAX_EPOCH = 2**31
MAX_VERSION = 2**31
MAX_KEYS = 4_096
MAX_HINTS = 64
NODE = re.compile(r"[a-z][a-z0-9]{0,11}")
KEY = re.compile(r"[a-z][a-z0-9_]{0,31}")
VALUE = re.compile(r"[a-z0-9_]{1,32}")
OPS = ("get", "put")
STATUSES = ("value", "stored")
ERRORS = ("malformed_request", "malformed_reply", "stale_epoch", "future_epoch", "capacity",
          "duplicate_node", "unknown_node", "invalid_quorum", "quorum_failed")
Request = namedtuple("Request", "op key value version epoch")
Reply = namedtuple("Reply", "status value version")
_REQUEST_FIELDS = {
    "get": (OP_FIELD, KEY_FIELD, EPOCH_FIELD),
    "put": (OP_FIELD, KEY_FIELD, VALUE_FIELD, VERSION_FIELD, EPOCH_FIELD),
}
_REPLY_FIELDS = {
    "value": (STATUS_FIELD, VALUE_FIELD, VERSION_FIELD),
    "stored": (STATUS_FIELD, VERSION_FIELD),
}


class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def error_reply(code):
    if type(code) is not str or code not in ERRORS:
        raise ValueError("error code is in ERRORS")
    return {ERROR_FIELD: code}


def valid_node(value):
    return type(value) is str and NODE.fullmatch(value) is not None


def valid_key(value):
    return type(value) is str and KEY.fullmatch(value) is not None


def valid_value(value):
    return type(value) is str and VALUE.fullmatch(value) is not None


def valid_epoch(value):
    return type(value) is int and 0 <= value <= MAX_EPOCH


def valid_version(value):
    return type(value) is int and 0 <= value <= MAX_VERSION


def position(text):
    if type(text) is not str:
        raise ValueError("position text is a string")
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    return int.from_bytes(digest[:POSITION_BYTES], "big")


def vnode_position(node, index):
    if not valid_node(node) or type(index) is not int or not 0 <= index < MAX_VNODES:
        raise ValueError("invalid vnode arguments")
    return position(node + "#" + str(index))


def _fields(members, fields):
    return (type(members) is dict and len(members) == len(fields)
            and all(type(key) is str and key in fields for key in members))


def encode_get(key, epoch):
    if not valid_key(key) or not valid_epoch(epoch):
        raise ValueError("invalid get request arguments")
    return {OP_FIELD: "get", KEY_FIELD: key, EPOCH_FIELD: epoch}


def encode_put(key, value, version, epoch):
    if not valid_key(key) or not valid_value(value) or not valid_epoch(epoch):
        raise ValueError("invalid put request arguments")
    if type(version) is not int or not 1 <= version <= MAX_VERSION:
        raise ValueError("invalid put request arguments")
    return {OP_FIELD: "put", KEY_FIELD: key, VALUE_FIELD: value,
            VERSION_FIELD: version, EPOCH_FIELD: epoch}


def _request(request):
    if type(request) is not dict:
        return None
    op = request.get(OP_FIELD)
    if type(op) is not str or op not in OPS or not _fields(request, _REQUEST_FIELDS[op]):
        return None
    if not valid_key(request[KEY_FIELD]) or not valid_epoch(request[EPOCH_FIELD]):
        return None
    value = request.get(VALUE_FIELD)
    version = request.get(VERSION_FIELD)
    if op == "put":
        if not valid_value(value) or type(version) is not int:
            return None
        if not 1 <= version <= MAX_VERSION:
            return None
    return Request(op, request[KEY_FIELD], value, version, request[EPOCH_FIELD])


def decode_request(request):
    decoded = _request(request)
    if decoded is None:
        raise ContractError("malformed_request")
    return decoded


def _reply(reply):
    if type(reply) is not dict:
        return None
    status = reply.get(STATUS_FIELD)
    if type(status) is not str or status not in STATUSES:
        return None
    if not _fields(reply, _REPLY_FIELDS[status]):
        return None
    version = reply[VERSION_FIELD]
    if status == "stored":
        if type(version) is not int or not 1 <= version <= MAX_VERSION:
            return None
        return Reply(status, None, version)
    value = reply[VALUE_FIELD]
    if not valid_version(version) or (version == 0) != (value is None):
        return None
    if version and not valid_value(value):
        return None
    return Reply(status, value, version)


def _encoded(reply):
    if _reply(reply) is None:
        raise ValueError("invalid reply arguments")
    return reply


def encode_value(value, version):
    return _encoded({STATUS_FIELD: "value", VALUE_FIELD: value, VERSION_FIELD: version})


def encode_stored(version):
    return _encoded({STATUS_FIELD: "stored", VERSION_FIELD: version})


def decode_reply(reply):
    decoded = _reply(reply)
    if decoded is None:
        raise ContractError("malformed_reply")
    return decoded


def decode_error(reply):
    if not _fields(reply, (ERROR_FIELD,)):
        raise ContractError("malformed_reply")
    code = reply[ERROR_FIELD]
    if type(code) is not str or code not in ERRORS:
        raise ContractError("malformed_reply")
    return code
'''

GOLD_TOPOLOGY = FUTURE + '''
from bisect import bisect_left
from collections import namedtuple
from .contract import (MAX_EPOCH, MAX_KEYS, MAX_NODES, MAX_REPLICAS, MAX_VNODES, ContractError,
                       decode_request, encode_stored, encode_value, error_reply, position, valid_epoch,
                       valid_key, valid_node, vnode_position)

Move = namedtuple("Move", "start end gained lost")


def _tokens(nodes, vnodes):
    assert len(nodes) <= MAX_NODES and 1 <= vnodes <= MAX_VNODES
    return sorted([vnode_position(node, index), node] for node in nodes for index in range(vnodes))


def _walk(tokens, start):
    assert len(tokens) <= MAX_NODES * MAX_VNODES
    if not tokens:
        return ()
    first = bisect_left(tokens, [start, ""])
    result = []
    seen = set()
    for offset in range(len(tokens)):
        node = tokens[(first + offset) % len(tokens)][1]
        if node not in seen:
            seen.add(node)
            result.append(node)
    return tuple(result)


class Ring:
    def __init__(self, replicas=3, vnodes=16):
        if type(replicas) is not int or not 1 <= replicas <= MAX_REPLICAS:
            raise ValueError("invalid replica count")
        if type(vnodes) is not int or not 1 <= vnodes <= MAX_VNODES:
            raise ValueError("invalid vnode count")
        self.epoch = 0
        self._replicas = replicas
        self._vnodes = vnodes
        self._nodes = set()
        self._tokens = []

    def tokens(self):
        return [list(token) for token in self._tokens]

    def walk(self, key):
        if not valid_key(key):
            raise ValueError("invalid key")
        return _walk(self._tokens, position(key))

    def preference(self, key):
        return self.walk(key)[:self._replicas]

    def view(self):
        return {"epoch": self.epoch, "replicas": self._replicas, "vnodes": self._vnodes,
                "nodes": sorted(self._nodes)}

    def _movement(self, old_tokens, new_tokens):
        points = sorted({token[0] for token in old_tokens + new_tokens})
        assert len(points) <= 2 * MAX_NODES * MAX_VNODES
        plan = []
        for index, end in enumerate(points):
            start = points[index - 1]
            old = _walk(old_tokens, end)[:self._replicas]
            new = _walk(new_tokens, end)[:self._replicas]
            gained = tuple(sorted(set(new) - set(old)))
            lost = tuple(sorted(set(old) - set(new)))
            if gained or lost:
                plan.append(Move(start, end, gained, lost))
        return tuple(plan)

    def join(self, node):
        if not valid_node(node):
            raise ValueError("invalid node")
        if node in self._nodes:
            raise ContractError("duplicate_node")
        if len(self._nodes) >= MAX_NODES or self.epoch >= MAX_EPOCH:
            raise ContractError("capacity")
        after = self._nodes | {node}
        after_tokens = _tokens(after, self._vnodes)
        plan = self._movement(self._tokens, after_tokens)
        self._nodes = after
        self._tokens = after_tokens
        self.epoch += 1
        return plan

    def leave(self, node):
        if not valid_node(node):
            raise ValueError("invalid node")
        if node not in self._nodes:
            raise ContractError("unknown_node")
        if self.epoch >= MAX_EPOCH:
            raise ContractError("capacity")
        after = self._nodes - {node}
        after_tokens = _tokens(after, self._vnodes)
        plan = self._movement(self._tokens, after_tokens)
        self._nodes = after
        self._tokens = after_tokens
        self.epoch += 1
        return plan


class Replica:
    def __init__(self, name, epoch=0):
        if not valid_node(name) or not valid_epoch(epoch):
            raise ValueError("invalid replica arguments")
        self.name = name
        self.epoch = epoch
        self._items = {}

    def advance(self, epoch):
        if not valid_epoch(epoch) or epoch < self.epoch:
            raise ValueError("invalid replica epoch")
        self.epoch = epoch

    def handle(self, request):
        try:
            decoded = decode_request(request)
            if decoded.epoch < self.epoch:
                raise ContractError("stale_epoch")
            if decoded.epoch > self.epoch:
                raise ContractError("future_epoch")
            if decoded.op == "get":
                value, version = self._items.get(decoded.key, (None, 0))
                return encode_value(value, version)
            previous = self._items.get(decoded.key)
            if previous is None and len(self._items) >= MAX_KEYS:
                raise ContractError("capacity")
            if previous is None or decoded.version > previous[1]:
                self._items[decoded.key] = (decoded.value, decoded.version)
            return encode_stored(self._items[decoded.key][1])
        except ContractError as exc:
            return error_reply(exc.code)

    def snapshot(self):
        return {"name": self.name, "epoch": self.epoch,
                "items": {key: list(self._items[key]) for key in sorted(self._items)}}
'''

SEED_CONTRACT = FUTURE + '''
import re

NODE = re.compile(r"[a-z][a-z0-9]{0,11}")
KEY = re.compile(r"[a-z][a-z0-9_]{0,31}")
VALUE = re.compile(r"[a-z0-9_]{1,32}")


def valid_node(value):
    return type(value) is str and NODE.fullmatch(value) is not None


def valid_key(value):
    return type(value) is str and KEY.fullmatch(value) is not None


def valid_value(value):
    return type(value) is str and VALUE.fullmatch(value) is not None


def bad(reason):
    return {"ok": False, "why": reason}
'''

SEED_TOPOLOGY = FUTURE + '''
import hashlib
from bisect import bisect_left
from collections import namedtuple
from .contract import bad, valid_key, valid_node, valid_value

Move = namedtuple("Move", "start end gained lost")
MAX_NODES = 32
MAX_VNODES = 64
MAX_REPLICAS = 5
MAX_KEYS = 4_096
MAX_VERSION = 2**31


def position(text):
    if type(text) is not str:
        raise ValueError("position text is a string")
    return int.from_bytes(hashlib.md5(text.encode("utf-8")).digest()[:8], "big")


def vnode_position(node, index):
    if not valid_node(node) or type(index) is not int or not 0 <= index < MAX_VNODES:
        raise ValueError("invalid vnode arguments")
    return position(node + "#" + str(index))


def _tokens(nodes, vnodes):
    return sorted([vnode_position(node, index), node] for node in nodes for index in range(vnodes))


def _walk(tokens, start):
    if not tokens:
        return ()
    positions = [token[0] for token in tokens]
    first = bisect_left(positions, start)
    return tuple(tokens[(first + offset) % len(tokens)][1] for offset in range(len(tokens)))


class Ring:
    def __init__(self, replicas=3, vnodes=16):
        if type(replicas) is not int or not 1 <= replicas <= MAX_REPLICAS:
            raise ValueError("invalid replica count")
        if type(vnodes) is not int or not 1 <= vnodes <= MAX_VNODES:
            raise ValueError("invalid vnode count")
        self._replicas = replicas
        self._vnodes = vnodes
        self._nodes = set()

    def tokens(self):
        return _tokens(self._nodes, self._vnodes)

    def walk(self, key):
        if not valid_key(key):
            raise ValueError("invalid key")
        return _walk(self.tokens(), position(key))

    def preference(self, key):
        return self.walk(key)[:self._replicas]

    def view(self):
        return {"replicas": self._replicas, "vnodes": self._vnodes, "nodes": sorted(self._nodes)}

    def _reshuffle(self, before, after):
        old_tokens = _tokens(before, self._vnodes)
        new_tokens = _tokens(after, self._vnodes)
        points = sorted({token[0] for token in old_tokens + new_tokens})
        plan = []
        for index, end in enumerate(points):
            old = _walk(old_tokens, end)[:self._replicas]
            new = _walk(new_tokens, end)[:self._replicas]
            gained = tuple(sorted(set(new) - set(old)))
            lost = tuple(sorted(set(old) - set(new)))
            plan.append(Move(points[index - 1], end, gained, lost))
        return tuple(plan)

    def join(self, node):
        if not valid_node(node):
            raise ValueError("invalid node")
        if node in self._nodes or len(self._nodes) >= MAX_NODES:
            return ()
        after = self._nodes | {node}
        plan = self._reshuffle(self._nodes, after)
        self._nodes = after
        return plan

    def leave(self, node):
        if not valid_node(node):
            raise ValueError("invalid node")
        if node not in self._nodes:
            return ()
        after = self._nodes - {node}
        plan = self._reshuffle(self._nodes, after)
        self._nodes = after
        return plan


class Replica:
    def __init__(self, name, epoch=0):
        if not valid_node(name) or type(epoch) is not int or epoch < 0:
            raise ValueError("invalid replica arguments")
        self.name = name
        self._items = {}

    def advance(self, epoch):
        if type(epoch) is not int or epoch < 0:
            raise ValueError("invalid replica epoch")

    def handle(self, request):
        if type(request) is not dict:
            return bad("bad_request")
        kind = request.get("kind")
        if kind == "read" and set(request) == {"kind", "k", "at"}:
            if not valid_key(request["k"]):
                return bad("bad_request")
            value, version = self._items.get(request["k"], (None, 0))
            return {"ok": True, "kind": "found", "v": value, "n": version}
        if kind == "write" and set(request) == {"kind", "k", "v", "n", "at"}:
            return self._write(request)
        return bad("bad_request")

    def _write(self, request):
        version = request["n"]
        if not valid_key(request["k"]) or not valid_value(request["v"]):
            return bad("bad_request")
        if type(version) is not int or not 1 <= version <= MAX_VERSION:
            return bad("bad_request")
        previous = self._items.get(request["k"])
        if previous is None and len(self._items) >= MAX_KEYS:
            return bad("capacity")
        if previous is None or version > previous[1]:
            self._items[request["k"]] = (request["v"], version)
        return {"ok": True, "kind": "kept", "n": self._items[request["k"]][1]}

    def snapshot(self):
        return {"name": self.name,
                "items": {key: list(self._items[key]) for key in sorted(self._items)}}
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
GOLD_TOPOLOGY_TEST = _TEST_HEAD + '''import hashlib
from ring.contract import (ContractError, encode_get, encode_put, encode_stored, encode_value,
                           error_reply, position, vnode_position)
from ring.topology import Replica, Ring
class TopologyTest(unittest.TestCase):
    def test_sha256_positions_and_exact_codecs(self):
        expected = int.from_bytes(hashlib.sha256(b"a#0").digest()[:8], "big")
        self.assertEqual(vnode_position("a", 0), expected)
        self.assertEqual(position("user"), int.from_bytes(hashlib.sha256(b"user").digest()[:8], "big"))
        self.assertEqual(encode_get("user", 3), {"op": "get", "key": "user", "epoch": 3})
        with self.assertRaises(ValueError):
            encode_put("user", "v1", True, 3)
    def test_preference_has_distinct_nodes(self):
        ring = Ring(replicas=3, vnodes=8)
        for node in ("a", "b", "c"):
            ring.join(node)
        for key in ("user", "alpha", "beta", "gamma", "delta"):
            preference = ring.preference(key)
            self.assertEqual(len(preference), 3)
            self.assertEqual(len(set(preference)), 3)
            self.assertEqual(preference, ring.walk(key))
    def test_join_plan_only_gains_new_node(self):
        ring = Ring(replicas=2, vnodes=8)
        ring.join("a")
        ring.join("b")
        plan = ring.join("c")
        self.assertEqual(ring.epoch, 3)
        self.assertTrue(plan)
        for move in plan:
            self.assertEqual(move.gained, ("c",))
            self.assertLessEqual(len(move.lost), 1)
    def test_leave_plan_only_loses_departing_node(self):
        ring = Ring(replicas=2, vnodes=8)
        for node in ("a", "b", "c"):
            ring.join(node)
        plan = ring.leave("b")
        self.assertEqual(ring.epoch, 4)
        self.assertTrue(plan)
        for move in plan:
            self.assertLessEqual(len(move.gained), 1)
            self.assertEqual(move.lost, ("b",))
    def test_replica_epochs_and_last_writer_wins(self):
        replica = Replica("a", epoch=3)
        self.assertEqual(replica.handle(encode_get("user", 2)), error_reply("stale_epoch"))
        self.assertEqual(replica.handle(encode_get("user", 4)), error_reply("future_epoch"))
        self.assertEqual(replica.handle(encode_put("user", "v2", 2, 3)), encode_stored(2))
        self.assertEqual(replica.handle(encode_put("user", "v1", 1, 3)), encode_stored(2))
        self.assertEqual(replica.handle(encode_get("user", 3)), encode_value("v2", 2))
        replica.advance(4)
        self.assertEqual(replica.handle(encode_get("user", 3)), error_reply("stale_epoch"))
''' + _TEST_MAIN

SEED_TOPOLOGY_TEST = _TEST_HEAD + '''import hashlib
from ring.topology import Replica, Ring, position
class LegacyTopologyTest(unittest.TestCase):
    def test_md5_and_repeated_preference_nodes(self):
        expected = int.from_bytes(hashlib.md5(b"user").digest()[:8], "big")
        self.assertEqual(position("user"), expected)
        ring = Ring(replicas=3, vnodes=4)
        ring.join("a")
        self.assertEqual(ring.preference("user"), ("a", "a", "a"))
    def test_legacy_replica_wire_ignores_epochs(self):
        replica = Replica("a", epoch=7)
        request = {"kind": "write", "k": "user", "v": "v1", "n": 1, "at": 0}
        self.assertEqual(replica.handle(request), {"ok": True, "kind": "kept", "n": 1})
        replica.advance(99)
        read = {"kind": "read", "k": "user", "at": 0}
        self.assertEqual(replica.handle(read), {"ok": True, "kind": "found", "v": "v1", "n": 1})
    def test_join_returns_whole_ring_reshuffle(self):
        ring = Ring(replicas=1, vnodes=4)
        ring.join("a")
        plan = ring.join("b")
        self.assertEqual(len(plan), 8)
        self.assertTrue(any(not move.gained and not move.lost for move in plan))
''' + _TEST_MAIN

CONTRACT_PATH = "ring/contract.py"
TOPOLOGY_PATH = "ring/topology.py"
ROUTER_PATH = "ring/router.py"
TOPOLOGY_SOURCES = {CONTRACT_PATH: GOLD_CONTRACT, TOPOLOGY_PATH: GOLD_TOPOLOGY}
