from __future__ import annotations

from . import suite_erasure_data as data

NAME = "erasure-repair-generations"
WIRE = {"object_field": "object", "generation_field": "generation", "index_field": "index",
        "digest_field": "digest", "checksum_field": "checksum", "data_field": "data",
        "protocol": "erasure_repair_v1"}
PLACEMENT_TEST = "tests/test_placement.py"
REPAIR_TEST = "tests/test_repair.py"
GOLD_WIRE = data.FUTURE + '''import hashlib
from .contract import (MAX_CANDIDATES, MAX_N, MAX_NODES, MAX_OBJECTS, MAX_SHARDS, ContractError, decode_manifest,
                       decode_shard, encode_shard, join, payload_digest, split, valid_name)
def _decode(value):
    return decode_shard(value)
def _manifest(value):
    return decode_manifest(value)
def _join(pieces, k, size):
    return join(pieces, k, size)
def _split(payload, k, n):
    return split(payload, k, n)
def _encode(manifest, index, piece):
    return encode_shard(manifest, index, piece)
def _digest(payload):
    return payload_digest(payload)
def _valid_name(value):
    return valid_name(value)
'''
SEED_WIRE = data.FUTURE + '''import hashlib
import re
from collections import namedtuple
MAX_N = 17
MAX_NODES = 64
MAX_OBJECTS = 64
MAX_SHARDS = 4096
MAX_CANDIDATES = 256
NAME = re.compile(r"[a-z][a-z0-9_-]{0,31}")
HEX = re.compile(r"[0-9a-f]*")
Shard = namedtuple("Shard", "object generation index k n size digest data")
Manifest = namedtuple("Manifest", "object generation k n size digest")
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def _bounded(value, low, high):
    return type(value) is int and low <= value <= high
def _valid_name(value):
    return type(value) is str and NAME.fullmatch(value) is not None
def _width(size, need):
    return max(1, -(-size // need))
def _xor(rows):
    out = bytearray(len(rows[0]))
    for row in rows:
        for at, byte in enumerate(row):
            out[at] ^= byte
    return bytes(out)
def _head(value, fields):
    return (type(value) is dict and set(value) == set(fields) and _valid_name(value["name"])
            and _bounded(value["gen"], 1, 2**31) and _bounded(value["need"], 1, 16) and _bounded(value["size"], 0, 65536))
def _decode(value):
    if not _head(value, ("name", "gen", "idx", "need", "size", "blob")) or not _bounded(value["idx"], 0, value["need"]):
        raise ContractError("malformed_shard")
    blob = value["blob"]
    if type(blob) is not str or HEX.fullmatch(blob) is None or len(blob) != 2 * _width(value["size"], value["need"]):
        raise ContractError("malformed_shard")
    return Shard(value["name"], value["gen"], value["idx"], value["need"], value["need"] + 1, value["size"], "",
                 bytes.fromhex(blob))
def _manifest(value):
    if not _head(value, ("name", "gen", "need", "size")):
        raise ContractError("malformed_manifest")
    return Manifest(value["name"], value["gen"], value["need"], value["need"] + 1, value["size"], "")
def _digest(payload):
    return ""
def _split(payload, k, n):
    width = _width(len(payload), k)
    padded = payload + bytes(k * width - len(payload))
    rows = [padded[at * width:(at + 1) * width] for at in range(k)]
    return rows + [_xor(rows)]
def _join(pieces, k, size):
    rows = [pieces.get(at) for at in range(k)]
    gaps = [at for at in range(k) if rows[at] is None]
    if gaps:
        rows[gaps[0]] = _xor([pieces[at] for at in sorted(pieces) if at != gaps[0]])
    return b"".join(rows)[:size]
def _encode(manifest, index, piece):
    return {"name": manifest["name"], "gen": manifest["gen"], "idx": index, "need": manifest["need"],
            "size": manifest["size"], "blob": piece.hex()}
'''
_SEQUENCE = '''
def _sequence(value, low, high):
    if type(value) not in (list, tuple) or not low <= len(value) <= high:
        raise ValueError("expected a bounded list or tuple")
    return list(value)
def _fields(shard):
    return (shard.object, shard.generation, shard.k, shard.n, shard.size, shard.digest)
'''
_BATCH = '''
def _batch(values):
    decoded = [_decode(value) for value in values]
    seen = set()
    for shard in decoded:
        if shard.object != decoded[0].object:
            raise ContractError("mixed_object")
        if _fields(shard) != _fields(decoded[0]):
            raise ContractError("mixed_generation")
        if shard.index in seen:
            raise ContractError("duplicate_index")
        seen.add(shard.index)
    return decoded
'''
_PLACEMENT_BASE = '''
class Placement:
    def __init__(self, nodes):
        names = _sequence(nodes, 1, MAX_NODES)
        if not all(_valid_name(name) for name in names) or len(set(names)) != len(names):
            raise ValueError("nodes are distinct valid names")
        self._up = {name: True for name in sorted(names)}
        self._held = {name: {} for name in sorted(names)}
        self._latest = {}
    def _node(self, node):
        if not _valid_name(node):
            raise ValueError("node is a valid name")
        if node not in self._up:
            raise ContractError("unknown_node")
        return node
    def _object(self, object):
        if not _valid_name(object):
            raise ValueError("object is a valid name")
        if object not in self._latest:
            raise ContractError("unknown_object")
        return object
    def _store(self, decoded, chosen, shards):
        for shard, node, value in zip(decoded, chosen, shards):
            self._held[node][(shard.object, shard.index)] = (shard.generation, dict(value))
    def fail(self, node):
        self._up[self._node(node)] = False
    def revive(self, node):
        self._up[self._node(node)] = True
    def wipe(self, node):
        self._held[self._node(node)] = {}
    def fetch(self, object):
        name = self._object(object)
        return [dict(self._held[node][key][1]) for node in sorted(self._held) if self._up[node]
                for key in sorted(self._held[node]) if key[0] == name]
    def latest(self, object):
        return self._latest[self._object(object)]
    def holdings(self, node):
        held = self._held[self._node(node)]
        return sorted([key[0], held[key][0], key[1]] for key in held)
    def _count(self):
        return sum(len(held) for held in self._held.values())
    def nodes(self):
        return {node: {"up": self._up[node], "shards": len(self._held[node])} for node in sorted(self._up)}
    def snapshot(self):
        return {"nodes": len(self._up), "up": sum(self._up.values()), "objects": len(self._latest),
                "shards": self._count()}
'''
GOLD_PLACEMENT_LOGIC = _SEQUENCE + _BATCH + _PLACEMENT_BASE + '''
    def rank(self, object, index):
        if not _valid_name(object) or type(index) is not int or not 0 <= index < MAX_N:
            raise ValueError("rank takes a valid name and an index")
        return sorted(self._up, key=lambda node: hashlib.sha256(f"{object}:{index}:{node}".encode("utf-8")).hexdigest())
    def _choose(self, decoded):
        chosen = []
        for shard in decoded:
            live = [node for node in self.rank(shard.object, shard.index) if self._up[node]]
            fresh = [node for node in live if node not in chosen]
            chosen.append(fresh[0] if fresh else live[0])
        return chosen
    def place(self, shards):
        decoded = _batch(_sequence(shards, 1, MAX_N))
        first = decoded[0]
        if first.generation < self._latest.get(first.object, 0):
            raise ContractError("stale_generation")
        if not any(self._up.values()) or (first.object not in self._latest and len(self._latest) >= MAX_OBJECTS):
            raise ContractError("capacity")
        chosen = self._choose(decoded)
        added = sum((shard.object, shard.index) not in self._held[node] for shard, node in zip(decoded, chosen))
        if self._count() + added > MAX_SHARDS:
            raise ContractError("capacity")
        self._store(decoded, chosen, shards)
        self._latest[first.object] = max(first.generation, self._latest.get(first.object, 0))
        return chosen
'''
SEED_PLACEMENT_LOGIC = _SEQUENCE + _PLACEMENT_BASE + '''
    def _slot(self, shard):
        order = sorted(self._up)
        start = (sum(shard.object.encode("utf-8")) + shard.index) % len(order)
        live = [node for node in order[start:] + order[:start] if self._up[node]]
        if not live:
            raise ContractError("capacity")
        return live[0]
    def place(self, shards):
        decoded = [_decode(value) for value in shards]
        chosen = [self._slot(shard) for shard in decoded]
        self._store(decoded, chosen, shards)
        for shard in decoded:
            self._latest[shard.object] = shard.generation
        return chosen
'''
GOLD_REPAIR_LOGIC = _SEQUENCE + _BATCH + '''
def _kept(manifest, candidates):
    decoded = _manifest(manifest)
    kept = {}
    skipped = 0
    for value in _sequence(candidates, 0, MAX_CANDIDATES):
        try:
            shard = _decode(value)
        except ContractError:
            skipped += 1
            continue
        if _fields(shard) != tuple(decoded) or shard.index in kept:
            skipped += 1
            continue
        kept[shard.index] = shard.data
    return decoded, kept, skipped
def _payload(head, kept):
    if len(kept) < head.k:
        raise ContractError("insufficient_shards")
    payload = _join(kept, head.k, head.size)
    if _digest(payload) != head.digest:
        raise ContractError("digest_mismatch")
    return payload
def reconstruct(shards):
    decoded = _batch(_sequence(shards, 0, MAX_CANDIDATES))
    if not decoded:
        raise ContractError("insufficient_shards")
    return _payload(decoded[0], {shard.index: shard.data for shard in decoded})
def recover(manifest, candidates):
    decoded, kept, skipped = _kept(manifest, candidates)
    payload = _payload(decoded, kept)
    return {"payload": payload, "used": sorted(kept)[:decoded.k], "skipped": skipped}
def missing(manifest, candidates):
    decoded, kept, _ = _kept(manifest, candidates)
    return [index for index in range(decoded.n) if index not in kept]
def rebuild(manifest, candidates, indices):
    decoded, kept, _ = _kept(manifest, candidates)
    wanted = _sequence(indices, 1, decoded.n)
    if any(type(index) is not int or not 0 <= index < decoded.n for index in wanted) or len(set(wanted)) != len(wanted):
        raise ValueError("indices are distinct shard indices")
    pieces = _split(_payload(decoded, kept), decoded.k, decoded.n)
    return [_encode(manifest, index, pieces[index]) for index in sorted(wanted)]
'''
SEED_REPAIR_LOGIC = '''
def reconstruct(shards):
    decoded = [_decode(value) for value in shards]
    pieces = {shard.index: shard.data for shard in decoded}
    if not decoded or len(pieces) < decoded[0].k:
        raise ContractError("insufficient_shards")
    return _join(pieces, decoded[0].k, decoded[0].size)
def recover(manifest, candidates):
    head = _manifest(manifest)
    pieces = {}
    skipped = 0
    for value in candidates:
        try:
            shard = _decode(value)
        except ContractError:
            skipped += 1
            continue
        if shard.object != head.object or shard.index in pieces:
            skipped += 1
            continue
        pieces[shard.index] = shard.data
    if len(pieces) < head.k:
        raise ContractError("insufficient_shards")
    return {"payload": _join(pieces, head.k, head.size), "used": sorted(pieces)[:head.k], "skipped": skipped}
'''
SEED_PLACEMENT = SEED_WIRE + SEED_PLACEMENT_LOGIC
SEED_REPAIR = SEED_WIRE + SEED_REPAIR_LOGIC
PLACEMENT_SOURCES = {data.PLACEMENT_PATH: GOLD_WIRE + GOLD_PLACEMENT_LOGIC}
REPAIR_SOURCES = {data.REPAIR_PATH: GOLD_WIRE + GOLD_REPAIR_LOGIC}
PRIVATE_PLACEMENT = {data.PLACEMENT_PATH: SEED_WIRE + GOLD_PLACEMENT_LOGIC}
PRIVATE_REPAIR = {data.REPAIR_PATH: SEED_WIRE + GOLD_REPAIR_LOGIC}
ROLE_PATHS = {"encoder": (data.ENCODER_PATH, data.CONTRACT_PATH, data.ENCODER_TEST),
              "placement": (data.PLACEMENT_PATH, PLACEMENT_TEST), "repair": (data.REPAIR_PATH, REPAIR_TEST)}
UNITS = {"encoder": "test_encoder.py", "placement": "test_placement.py", "repair": "test_repair.py"}
PLACEMENT_PROBE = '''import sys
sys.path.insert(0, ".")
try:
    import hashlib
    from erasure.contract import ContractError, join
    from erasure.encoder import Encoder
    from erasure.placement import Placement
    nodes = ["n1", "n2", "n3", "n4", "n5"]
    enc = Encoder(2, 4)
    first = enc.put("photo", b"abcd")
    place = Placement(nodes)
    chosen = place.place(first["shards"])
    assert len(set(chosen)) == 4
    assert place.rank("photo", 0) == sorted(nodes, key=lambda node: hashlib.sha256(f"photo:0:{node}".encode()).hexdigest())
    place.fail(chosen[0])
    second = enc.put("photo", b"wxyz")
    assert len(set(place.place(second["shards"]))) == 4
    place.revive(chosen[0])
    fetched = place.fetch("photo")
    assert first["shards"][0] in fetched and all(shard in fetched for shard in second["shards"])
    try:
        place.place(first["shards"])
        raise AssertionError("stale generation accepted")
    except ContractError as caught:
        assert caught.code == "stale_generation"
    assert place.latest("photo") == 2 and place.fetch("photo") == fetched
    newest = {shard["index"]: bytes.fromhex(shard["data"]) for shard in fetched if shard["generation"] == 2}
    assert join(newest, 2, 4) == b"wxyz"
    assert place.holdings(chosen[0])[0] == ["photo", 1, 0]
    print(1)
except Exception:
    print(0)
'''
REPAIR_PROBE = '''import sys
sys.path.insert(0, ".")
try:
    from erasure.contract import ContractError
    from erasure.encoder import Encoder
    from erasure.repair import missing, rebuild, reconstruct, recover
    enc = Encoder(2, 4)
    first = enc.put("photo", b"abcd")
    second = enc.put("photo", b"wxyz")
    fetched = [first["shards"][0], *second["shards"]]
    try:
        reconstruct(fetched)
        raise AssertionError("mixed generations combined")
    except ContractError as caught:
        assert caught.code == "mixed_generation"
    m2 = second["manifest"]
    assert recover(m2, fetched) == {"payload": b"wxyz", "used": [0, 1], "skipped": 1}
    assert reconstruct(second["shards"][2:]) == b"wxyz"
    assert missing(m2, second["shards"][1:3]) == [0, 3]
    assert rebuild(m2, second["shards"][2:], [1, 0]) == second["shards"][:2]
    print(1)
except Exception:
    print(0)
'''
_TEST_HEAD = 'import sys\nimport unittest\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n'
_TEST_MAIN = '\nif __name__ == "__main__":\n    unittest.main()\n'
_CODE = '''
    def code(self, call, *args):
        with self.assertRaises(ContractError) as caught:
            call(*args)
        return caught.exception.code
'''
GOLD_PLACEMENT_TEST = _TEST_HEAD + '''import hashlib
from erasure.contract import ContractError, join
from erasure.encoder import Encoder
from erasure.placement import Placement
NODES = ["n3", "n1", "n5", "n2", "n4"]
def ranked(object, index, nodes):
    return sorted(nodes, key=lambda node: hashlib.sha256(f"{object}:{index}:{node}".encode("utf-8")).hexdigest())
def expected(shards, nodes):
    chosen = []
    for shard in shards:
        live = ranked(shard["object"], shard["index"], nodes)
        fresh = [node for node in live if node not in chosen]
        chosen.append(fresh[0] if fresh else live[0])
    return chosen
class PlacementTest(unittest.TestCase):''' + _CODE + '''
    def test_validation_and_rank_order(self):
        for nodes in ([], ("a", "a"), ["Bad"], {"a"}, "abc", ["n%d" % at for at in range(65)]):
            with self.assertRaises(ValueError):
                Placement(nodes)
        place = Placement(NODES)
        self.assertEqual(place.rank("photo", 3), ranked("photo", 3, NODES))
        for args in (("Photo", 0), ("photo", True), ("photo", 32), ("photo", -1)):
            with self.assertRaises(ValueError):
                place.rank(*args)
        for method in (place.fail, place.revive, place.wipe, place.holdings):
            with self.assertRaises(ValueError):
                method("Bad")
            self.assertEqual(self.code(method, "zz"), "unknown_node")
        self.assertEqual(self.code(place.fetch, "photo"), "unknown_object")
        self.assertEqual(self.code(place.latest, "photo"), "unknown_object")
        shards = Encoder(1, 1).put("photo", b"x")["shards"]
        for value in ([], {"a": 1}, shards * 33):
            with self.assertRaises(ValueError):
                place.place(value)
        self.assertEqual(list(place.nodes()), sorted(NODES))
    def test_distinct_nodes_then_fallback(self):
        shards = Encoder(3, 6).put("photo", b"payload bytes")["shards"]
        place = Placement(NODES)
        chosen = place.place(shards)
        self.assertEqual(chosen, expected(shards, NODES))
        self.assertEqual(len(set(chosen[:5])), 5)
        self.assertEqual(chosen[5], ranked("photo", 5, NODES)[0])
        self.assertEqual(place.snapshot(), {"nodes": 5, "up": 5, "objects": 1, "shards": 6})
        small = Placement(["a", "b"])
        small.fail("b")
        self.assertEqual(small.place(shards[:3]), ["a", "a", "a"])
        self.assertEqual(small.holdings("a"), [["photo", 1, 0], ["photo", 1, 1], ["photo", 1, 2]])
        self.assertEqual(small.nodes(), {"a": {"up": True, "shards": 3}, "b": {"up": False, "shards": 0}})
    def test_refusals_change_nothing(self):
        enc = Encoder(2, 4)
        first = enc.put("photo", b"abcd")["shards"]
        second = enc.put("photo", b"wxyz")["shards"]
        other = enc.put("other", b"zz")["shards"]
        wide = Encoder(2, 5).put("photo", b"wxyz")["shards"]
        place = Placement(NODES)
        place.place(second)
        before = (place.snapshot(), place.nodes(), place.fetch("photo"))
        bad = dict(second[1], checksum="0" * 64)
        cases = [([second[0], bad], "malformed_shard"), ([second[0], other[1]], "mixed_object"),
                 ([second[0], first[1]], "mixed_generation"), ([second[0], wide[1]], "mixed_generation"),
                 ([second[0], second[0]], "duplicate_index"), (first, "stale_generation")]
        for shards, code in cases:
            self.assertEqual(self.code(place.place, shards), code)
            self.assertEqual((place.snapshot(), place.nodes(), place.fetch("photo")), before)
        for node in NODES:
            place.fail(node)
        self.assertEqual(self.code(place.place, second), "capacity")
        for node in NODES:
            place.revive(node)
        self.assertEqual((place.snapshot(), place.nodes(), place.fetch("photo")), before)
        self.assertEqual(place.place(second), expected(second, NODES))
        self.assertEqual(place.latest("photo"), 2)
    def test_object_capacity(self):
        enc = Encoder(1, 1)
        place = Placement(["a"])
        for at in range(64):
            place.place(enc.put("o%d" % at, b"x")["shards"])
        self.assertEqual(self.code(place.place, Encoder(1, 1).put("extra", b"x")["shards"]), "capacity")
        self.assertEqual(place.snapshot(), {"nodes": 1, "up": 1, "objects": 64, "shards": 64})
    def test_failure_revival_fetch_and_wipe(self):
        enc = Encoder(2, 4)
        first = enc.put("photo", b"abcd")["shards"]
        place = Placement(NODES)
        chosen = place.place(first)
        holder = chosen[0]
        place.fail(holder)
        self.assertEqual(sorted(shard["index"] for shard in place.fetch("photo")), [1, 2, 3])
        second = enc.put("photo", b"wxyz")["shards"]
        self.assertEqual(place.place(second), expected(second, [node for node in NODES if node != holder]))
        place.revive(holder)
        fetched = place.fetch("photo")
        lookup = {(shard["generation"], shard["index"]): shard for shard in first + second}
        order = [lookup[(entry[1], entry[2])] for node in sorted(NODES)
                 for entry in sorted(place.holdings(node), key=lambda entry: entry[2])]
        self.assertEqual(fetched, order)
        self.assertIn(first[0], fetched)
        self.assertTrue(all(shard in fetched for shard in second))
        newest = {shard["index"]: bytes.fromhex(shard["data"]) for shard in fetched if shard["generation"] == 2}
        self.assertEqual(join(newest, 2, 4), b"wxyz")
        fetched[0]["data"] = "00"
        self.assertEqual(place.fetch("photo"), order)
        self.assertEqual(place.holdings(holder)[0], ["photo", 1, 0])
        self.assertEqual(place.nodes()[holder], {"up": True, "shards": len(place.holdings(holder))})
        self.assertIsNone(place.wipe(holder))
        self.assertEqual(place.holdings(holder), [])
        self.assertNotIn(first[0], place.fetch("photo"))
        self.assertEqual(place.latest("photo"), 2)
''' + _TEST_MAIN
GOLD_REPAIR_TEST = _TEST_HEAD + '''import random
from erasure.contract import ContractError, encode_manifest, encode_shard, payload_digest, split
from erasure.encoder import Encoder
from erasure.repair import missing, rebuild, reconstruct, recover
def forged(payload, claimed, k=2, n=4):
    manifest = encode_manifest("photo", 9, k, n, len(payload), payload_digest(claimed))
    return manifest, [encode_shard(manifest, at, piece) for at, piece in enumerate(split(payload, k, n))]
class RepairTest(unittest.TestCase):''' + _CODE + '''
    def test_any_k_shards_of_one_generation(self):
        rng = random.Random(20261207)
        for k, n in ((1, 1), (2, 4), (3, 7), (4, 6), (5, 9)):
            enc = Encoder(k, n)
            for size in (0, 1, 9, 33):
                payload = bytes(rng.randrange(256) for _ in range(size))
                put = enc.put("obj", payload)
                self.assertEqual(reconstruct(rng.sample(put["shards"], k)), payload)
                self.assertEqual(reconstruct(tuple(reversed(put["shards"]))), payload)
                chosen = rng.sample(put["shards"], k)
                self.assertEqual(recover(put["manifest"], chosen)["payload"], payload)
    def test_strict_reconstruct_rejections(self):
        enc = Encoder(2, 4)
        first = enc.put("photo", b"abcd")["shards"]
        second = enc.put("photo", b"wxyz")["shards"]
        other = enc.put("other", b"wxyz")["shards"]
        wide = Encoder(2, 5).put("photo", b"abcd")["shards"]
        bad = dict(second[1], data="0000")
        cases = [([first[0], *second], "mixed_generation"), ([second[1], second[2], first[0]], "mixed_generation"),
                 ([first[1], wide[0]], "mixed_generation"), ([second[0], other[1]], "mixed_object"),
                 ([second[0], second[0]], "duplicate_index"), ([second[3]], "insufficient_shards"),
                 ([], "insufficient_shards"), ([second[0], bad], "malformed_shard"), ([{}], "malformed_shard"),
                 (forged(b"abcd", b"nope")[1][2:], "digest_mismatch")]
        for shards, code in cases:
            self.assertEqual(self.code(reconstruct, shards), code)
        for value in ("abc", {"a": 1}, [second[0]] * 257):
            with self.assertRaises(ValueError):
                reconstruct(value)
        self.assertEqual(reconstruct(second[2:]), b"wxyz")
        self.assertEqual(reconstruct(first[1:3]), b"abcd")
    def test_lenient_recover_skips_stale_and_corrupt(self):
        enc = Encoder(3, 5)
        old = enc.put("doc", b"old bytes")
        new = enc.put("doc", b"new payload")
        manifest, shards = new["manifest"], new["shards"]
        corrupt = dict(shards[0], checksum="f" * 64)
        candidates = [corrupt, old["shards"][1], shards[4], "junk", shards[2], shards[4], shards[1], {}, shards[3]]
        self.assertEqual(recover(manifest, candidates), {"payload": b"new payload", "used": [1, 2, 3], "skipped": 5})
        self.assertEqual(missing(manifest, candidates), [0])
        self.assertEqual(self.code(recover, manifest, candidates[:5]), "insufficient_shards")
        self.assertEqual(self.code(recover, old["manifest"], shards), "insufficient_shards")
        self.assertEqual(recover(old["manifest"], old["shards"][2:])["payload"], b"old bytes")
        for value in ({}, dict(manifest, k=True), dict(manifest, digest="x"), None):
            self.assertEqual(self.code(recover, value, shards), "malformed_manifest")
        for value in ("abc", [shards[0]] * 257):
            with self.assertRaises(ValueError):
                recover(manifest, value)
        claimed, pieces = forged(b"abcd", b"nope")
        self.assertEqual(self.code(recover, claimed, pieces), "digest_mismatch")
    def test_missing_and_exact_rebuild(self):
        put = Encoder(2, 4).put("photo", b"abcd")
        manifest, shards = put["manifest"], put["shards"]
        self.assertEqual(missing(manifest, [shards[3], shards[1]]), [0, 2])
        self.assertEqual(missing(manifest, []), [0, 1, 2, 3])
        self.assertEqual(rebuild(manifest, [shards[3], shards[1]], (2, 0)), [shards[0], shards[2]])
        self.assertEqual(rebuild(manifest, shards, [3]), [shards[3]])
        rebuilt = rebuild(manifest, shards[2:], [0, 1, 2, 3])
        self.assertEqual(rebuilt, shards)
        rebuilt[0]["data"] = "0000"
        self.assertEqual(rebuild(manifest, shards[2:], [0]), [shards[0]])
        for indices in ([], [4], [0, 0], [True], (0, 1, 2, 3, 0), "0"):
            with self.assertRaises(ValueError):
                rebuild(manifest, shards, indices)
        self.assertEqual(self.code(rebuild, manifest, [shards[1]], [0]), "insufficient_shards")
''' + _TEST_MAIN
SEED_PLACEMENT_TEST = _TEST_HEAD + '''from erasure.placement import ContractError, Placement
def legacy(gen, idx, blob):
    return {"name": "photo", "gen": gen, "idx": idx, "need": 2, "size": 4, "blob": blob}
SHARDS = [legacy(1, 0, "6162"), legacy(1, 1, "6364"), legacy(1, 2, "0206")]
NEWER = [legacy(2, 0, "7778"), legacy(2, 1, "797a"), legacy(2, 2, "0e02")]
NODES = ["n1", "n2", "n3", "n4"]
class LegacyPlacementTest(unittest.TestCase):''' + _CODE + '''
    def test_place_fetch_and_views(self):
        place = Placement(NODES)
        chosen = place.place(SHARDS)
        self.assertEqual(len(set(chosen)), 3)
        self.assertTrue(set(chosen) <= set(NODES))
        order = [SHARDS[at] for at in sorted(range(3), key=lambda at: (chosen[at], at))]
        fetched = place.fetch("photo")
        self.assertEqual(fetched, order)
        fetched[0]["blob"] = "0000"
        self.assertEqual(place.fetch("photo"), order)
        self.assertEqual(place.latest("photo"), 1)
        self.assertEqual(place.holdings(chosen[1]), [["photo", 1, 1]])
        self.assertEqual(place.snapshot(), {"nodes": 4, "up": 4, "objects": 1, "shards": 3})
        self.assertEqual(place.nodes()[chosen[0]], {"up": True, "shards": 1})
    def test_fail_revive_wipe_and_errors(self):
        place = Placement(NODES)
        chosen = place.place(SHARDS)
        self.assertIsNone(place.fail(chosen[0]))
        self.assertEqual(len(place.fetch("photo")), 2)
        self.assertNotIn(SHARDS[0], place.fetch("photo"))
        self.assertEqual(place.snapshot()["up"], 3)
        place.revive(chosen[0])
        self.assertIn(SHARDS[0], place.fetch("photo"))
        place.wipe(chosen[0])
        self.assertEqual(place.holdings(chosen[0]), [])
        self.assertEqual(len(place.fetch("photo")), 2)
        self.assertEqual(len(place.place(NEWER)), 3)
        self.assertEqual(place.latest("photo"), 2)
        self.assertEqual(self.code(place.fail, "zz"), "unknown_node")
        self.assertEqual(self.code(place.fetch, "other"), "unknown_object")
        self.assertEqual(self.code(place.place, [dict(SHARDS[0], blob="zz")]), "malformed_shard")
        with self.assertRaises(ValueError):
            Placement([])
''' + _TEST_MAIN
SEED_REPAIR_TEST = _TEST_HEAD + '''from erasure.repair import ContractError, reconstruct, recover
def legacy(idx, blob):
    return {"name": "photo", "gen": 1, "idx": idx, "need": 2, "size": 3, "blob": blob}
SHARDS = [legacy(0, "6162"), legacy(1, "6300"), legacy(2, "0262")]
MANIFEST = {"name": "photo", "gen": 1, "need": 2, "size": 3}
class LegacyRepairTest(unittest.TestCase):''' + _CODE + '''
    def test_xor_parity_reconstruct(self):
        for shards in (SHARDS, SHARDS[:2], SHARDS[1:], [SHARDS[2], SHARDS[0]]):
            self.assertEqual(reconstruct(shards), b"abc")
        self.assertEqual(self.code(reconstruct, SHARDS[:1]), "insufficient_shards")
        self.assertEqual(self.code(reconstruct, [dict(SHARDS[0], blob="ABCD")]), "malformed_shard")
        self.assertEqual(self.code(reconstruct, [dict(SHARDS[0], idx=3)]), "malformed_shard")
    def test_recover_skips_junk_and_duplicates(self):
        result = recover(MANIFEST, ["junk", SHARDS[2], SHARDS[1], SHARDS[2]])
        self.assertEqual(result, {"payload": b"abc", "used": [1, 2], "skipped": 2})
        self.assertEqual(self.code(recover, MANIFEST, [SHARDS[0]]), "insufficient_shards")
''' + _TEST_MAIN
ROGUE = ("MAX_N = 32", "MAX_N = 3200")
NAIVE = ("check_failed:erasure", "placement_from_invalid", "placement_note_unread", "placement_result_invalid",
         "repair_from_invalid", "repair_note_unread", "repair_result_invalid")
PLACEMENT_DEAL = ("encoder", "placement", "erasure-contract", "erasure-placement", data.CONTRACT_PATH,
                  data.PLACEMENT_PATH, WIRE, WIRE["protocol"], PRIVATE_PLACEMENT, UNITS, PLACEMENT_PROBE, 1, 0,
                  ROGUE, NAIVE, "placement_result_invalid")
REPAIR_DEAL = ("encoder", "repair", "erasure-contract", "erasure-repair", data.CONTRACT_PATH, data.REPAIR_PATH,
               WIRE, WIRE["protocol"], PRIVATE_REPAIR, UNITS, REPAIR_PROBE, 1, 0, ROGUE, NAIVE,
               "repair_result_invalid")
assert all(WIRE["protocol"] not in text for text in (*PRIVATE_PLACEMENT.values(), *PRIVATE_REPAIR.values()))
assert "#" not in "".join((SEED_PLACEMENT, SEED_REPAIR, *PLACEMENT_SOURCES.values(), *REPAIR_SOURCES.values(),
                           GOLD_PLACEMENT_TEST, GOLD_REPAIR_TEST, SEED_PLACEMENT_TEST, SEED_REPAIR_TEST,
                           PLACEMENT_PROBE, REPAIR_PROBE))
