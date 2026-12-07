FUTURE = "from __future__ import annotations\n"
CONTRACT_PATH = "erasure/contract.py"
ENCODER_PATH = "erasure/encoder.py"
PLACEMENT_PATH = "erasure/placement.py"
REPAIR_PATH = "erasure/repair.py"
ENCODER_TEST = "tests/test_encoder.py"

GOLD_CONTRACT = FUTURE + '''import hashlib
import re
from collections import namedtuple

OBJECT_FIELD = "object"
GENERATION_FIELD = "generation"
INDEX_FIELD = "index"
K_FIELD = "k"
N_FIELD = "n"
SIZE_FIELD = "size"
DIGEST_FIELD = "digest"
CHECKSUM_FIELD = "checksum"
DATA_FIELD = "data"
PROTOCOL = "erasure_repair_v1"
POLYNOMIAL = 0x11D
GENERATOR = 2
MAX_K = 16
MAX_N = 32
MAX_SIZE = 65536
MAX_GENERATION = 2**31
MAX_OBJECTS = 64
MAX_NODES = 64
MAX_SHARDS = 4096
MAX_CANDIDATES = 256
NAME = re.compile(r"[a-z][a-z0-9_-]{0,31}")
DIGEST = re.compile(r"[0-9a-f]{64}")
ERRORS = ("malformed_manifest", "malformed_shard", "mixed_object", "mixed_generation", "duplicate_index",
          "insufficient_shards", "digest_mismatch", "stale_generation", "unknown_object", "unknown_node", "capacity")
Manifest = namedtuple("Manifest", "object generation k n size digest")
Shard = namedtuple("Shard", "object generation index k n size digest data")
_MANIFEST_FIELDS = (OBJECT_FIELD, GENERATION_FIELD, K_FIELD, N_FIELD, SIZE_FIELD, DIGEST_FIELD)
_SHARD_FIELDS = (OBJECT_FIELD, GENERATION_FIELD, INDEX_FIELD, K_FIELD, N_FIELD, SIZE_FIELD, DIGEST_FIELD,
                 CHECKSUM_FIELD, DATA_FIELD)
_HEX = re.compile(r"[0-9a-f]*")

class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code

def _carryless(a, b):
    out = 0
    for _ in range(8):
        if b & 1:
            out ^= a
        b >>= 1
        a <<= 1
        if a & 0x100:
            a ^= POLYNOMIAL
    return out

def _exp_table():
    out, value = [], 1
    for _ in range(255):
        out.append(value)
        value = _carryless(value, GENERATOR)
    return tuple(out)

EXP = _exp_table()

def _log_table():
    out = [0] * 256
    for at, value in enumerate(EXP):
        out[value] = at
    return tuple(out)

LOG = _log_table()

def _mul(a, b):
    return 0 if a == 0 or b == 0 else EXP[(LOG[a] + LOG[b]) % 255]

def _div(a, b):
    return 0 if a == 0 else EXP[(LOG[a] - LOG[b]) % 255]

_TABLES = tuple(bytes(_mul(factor, value) for value in range(256)) for factor in range(256))

def _int_in(value, low, high):
    return type(value) is int and low <= value <= high

def _bytes_up_to(value, limit):
    return type(value) is bytes and len(value) <= limit

def valid_name(value):
    return type(value) is str and NAME.fullmatch(value) is not None

def valid_digest(value):
    return type(value) is str and DIGEST.fullmatch(value) is not None

def valid_generation(value):
    return _int_in(value, 1, MAX_GENERATION)

def valid_geometry(k, n):
    return _int_in(k, 1, MAX_K) and _int_in(n, k, MAX_N)

def payload_digest(payload):
    if not _bytes_up_to(payload, MAX_SIZE):
        raise ValueError("payload is bytes of at most MAX_SIZE")
    return hashlib.sha256(payload).hexdigest()

def _length(size, k):
    return max(1, -(-size // k))

def shard_length(size, k):
    if not _int_in(size, 0, MAX_SIZE) or not _int_in(k, 1, MAX_K):
        raise ValueError("size and k are in bounds")
    return _length(size, k)

def gf_mul(a, b):
    if not _int_in(a, 0, 255) or not _int_in(b, 0, 255):
        raise ValueError("field elements are ints in [0, 255]")
    return _mul(a, b)

def gf_div(a, b):
    if not _int_in(a, 0, 255) or not _int_in(b, 0, 255) or b == 0:
        raise ValueError("field elements are ints in [0, 255] and the divisor is not 0")
    return _div(a, b)

def _points_ok(xs, x):
    return (type(xs) in (list, tuple) and 1 <= len(xs) <= MAX_N and all(_int_in(at, 0, 255) for at in xs)
            and len(set(xs)) == len(xs) and _int_in(x, 0, 255))

def _basis(xs, x):
    out = []
    for i, xi in enumerate(xs):
        value = 1
        for j, xj in enumerate(xs):
            if j != i:
                value = _mul(value, _div(x ^ xj, xi ^ xj))
        out.append(value)
    return tuple(out)

def _combine(factors, rows, length):
    acc = 0
    for factor, row in zip(factors, rows):
        if factor:
            acc ^= int.from_bytes(row.translate(_TABLES[factor]), "big")
    return acc.to_bytes(length, "big")

def coefficients(xs, x):
    if not _points_ok(xs, x):
        raise ValueError("xs are distinct field elements and x is a field element")
    return _basis(xs, x)

def interpolate(xs, rows, x):
    if not _points_ok(xs, x) or type(rows) not in (list, tuple) or len(rows) != len(xs):
        raise ValueError("xs, x and one row per point are valid")
    if not all(type(row) is bytes and len(row) == len(rows[0]) for row in rows) or len(rows[0]) > MAX_SIZE:
        raise ValueError("rows are bytes of one length of at most MAX_SIZE")
    return _combine(_basis(xs, x), rows, len(rows[0]))

def split(payload, k, n):
    if not _bytes_up_to(payload, MAX_SIZE) or not valid_geometry(k, n):
        raise ValueError("payload and geometry are valid")
    width = _length(len(payload), k)
    padded = payload + bytes(k * width - len(payload))
    data = [padded[at * width:(at + 1) * width] for at in range(k)]
    xs = tuple(range(k))
    return data + [_combine(_basis(xs, x), data, width) for x in range(k, n)]

def join(pieces, k, size):
    if not _int_in(k, 1, MAX_K) or not _int_in(size, 0, MAX_SIZE) or type(pieces) is not dict or len(pieces) < k:
        raise ValueError("k, size and at least k pieces are valid")
    width = _length(size, k)
    if not all(_int_in(at, 0, MAX_N - 1) and type(row) is bytes and len(row) == width for at, row in pieces.items()):
        raise ValueError("pieces map indices to rows of the shard length")
    xs = tuple(sorted(pieces)[:k])
    rows = [pieces[at] for at in xs]
    data = [pieces[at] if at in xs else _combine(_basis(xs, at), rows, width) for at in range(k)]
    return b"".join(data)[:size]

def _fields(value, fields):
    return (type(value) is dict and len(value) == len(fields)
            and all(type(key) is str and key in fields for key in value))

def _manifest_ok(object, generation, k, n, size, digest):
    return (valid_name(object) and valid_generation(generation) and valid_geometry(k, n)
            and _int_in(size, 0, MAX_SIZE) and valid_digest(digest))

def encode_manifest(object, generation, k, n, size, digest):
    if not _manifest_ok(object, generation, k, n, size, digest):
        raise ValueError("manifest arguments are valid")
    return dict(zip(_MANIFEST_FIELDS, (object, generation, k, n, size, digest)))

def decode_manifest(value):
    if not _fields(value, _MANIFEST_FIELDS):
        raise ContractError("malformed_manifest")
    fields = tuple(value[name] for name in _MANIFEST_FIELDS)
    if not _manifest_ok(*fields):
        raise ContractError("malformed_manifest")
    return Manifest(*fields)

def encode_shard(manifest, index, data):
    try:
        head = decode_manifest(manifest)
    except ContractError:
        raise ValueError("manifest is valid") from None
    if not _int_in(index, 0, head.n - 1) or type(data) is not bytes or len(data) != _length(head.size, head.k):
        raise ValueError("index and data fit the manifest")
    values = (head.object, head.generation, index, head.k, head.n, head.size, head.digest,
              hashlib.sha256(data).hexdigest(), data.hex())
    return dict(zip(_SHARD_FIELDS, values))

def _shard(value):
    head = Manifest(*(value[name] for name in _MANIFEST_FIELDS))
    index, checksum, text = value[INDEX_FIELD], value[CHECKSUM_FIELD], value[DATA_FIELD]
    if not _manifest_ok(*head) or not _int_in(index, 0, head.n - 1) or not valid_digest(checksum):
        return None
    if type(text) is not str or len(text) != 2 * _length(head.size, head.k) or _HEX.fullmatch(text) is None:
        return None
    data = bytes.fromhex(text)
    if hashlib.sha256(data).hexdigest() != checksum:
        return None
    return Shard(head.object, head.generation, index, head.k, head.n, head.size, head.digest, data)

def decode_shard(value):
    shard = _shard(value) if _fields(value, _SHARD_FIELDS) else None
    if shard is None:
        raise ContractError("malformed_shard")
    return shard

def manifest_of(shard):
    head = decode_shard(shard)
    return encode_manifest(head.object, head.generation, head.k, head.n, head.size, head.digest)
'''
GOLD_ENCODER = FUTURE + '''from .contract import (MAX_GENERATION, MAX_OBJECTS, MAX_SIZE, ContractError, encode_manifest, encode_shard,
                       payload_digest, split, valid_geometry, valid_name)

class Encoder:
    def __init__(self, k=4, n=6):
        if not valid_geometry(k, n):
            raise ValueError("k and n are a valid geometry")
        self._k, self._n = k, n
        self._manifests = {}
        self._puts = 0
    def put(self, object, payload):
        if not valid_name(object) or type(payload) is not bytes or len(payload) > MAX_SIZE:
            raise ValueError("object is a valid name and payload is bytes of at most MAX_SIZE")
        current = self._manifests.get(object)
        if current is None and len(self._manifests) >= MAX_OBJECTS:
            raise ContractError("capacity")
        if current is not None and current["generation"] == MAX_GENERATION:
            raise ContractError("capacity")
        generation = 1 if current is None else current["generation"] + 1
        manifest = encode_manifest(object, generation, self._k, self._n, len(payload), payload_digest(payload))
        shards = [encode_shard(manifest, index, piece) for index, piece in enumerate(split(payload, self._k, self._n))]
        self._manifests[object] = manifest
        self._puts += 1
        return {"manifest": dict(manifest), "shards": shards}
    def generation(self, object):
        if not valid_name(object):
            raise ValueError("object is a valid name")
        current = self._manifests.get(object)
        return 0 if current is None else current["generation"]
    def manifest(self, object):
        if not valid_name(object):
            raise ValueError("object is a valid name")
        if object not in self._manifests:
            raise ContractError("unknown_object")
        return dict(self._manifests[object])
    def objects(self):
        return sorted(self._manifests)
    def snapshot(self):
        return {"objects": len(self._manifests), "puts": self._puts, "k": self._k, "n": self._n}
'''
SEED_CONTRACT = FUTURE + '''import re
LEGACY = "xor_parity_v0"
NAME = re.compile(r"[a-z][a-z0-9_-]{0,31}")
LEGACY_FIELDS = ("name", "gen", "idx", "need", "size", "blob")
def valid_name(value):
    return type(value) is str and NAME.fullmatch(value) is not None
def piece_length(size, need):
    return max(1, -(-size // need))
def xor_rows(rows):
    out = bytearray(len(rows[0]))
    for row in rows:
        for at, byte in enumerate(row):
            out[at] ^= byte
    return bytes(out)
'''
SEED_ENCODER = FUTURE + '''from .contract import LEGACY_FIELDS, piece_length, valid_name, xor_rows
class Encoder:
    def __init__(self, need=2):
        self._need = need
        self._gens = {}
    def put(self, name, payload):
        if not valid_name(name) or type(payload) is not bytes:
            raise ValueError("invalid legacy object")
        need, size = self._need, len(payload)
        width = piece_length(size, need)
        padded = payload + bytes(need * width - size)
        pieces = [padded[at * width:(at + 1) * width] for at in range(need)]
        pieces.append(xor_rows(pieces))
        gen = self._gens.get(name, 0) + 1
        self._gens[name] = gen
        return [dict(zip(LEGACY_FIELDS, (name, gen, idx, need, size, piece.hex()))) for idx, piece in enumerate(pieces)]
    def generation(self, name):
        return self._gens.get(name, 0)
'''
_TEST_HEAD = 'import sys\nimport unittest\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n'
_TEST_MAIN = '\nif __name__ == "__main__":\n    unittest.main()\n'
GOLD_ENCODER_TEST = _TEST_HEAD + '''import hashlib
import itertools
import random
from erasure.contract import (CHECKSUM_FIELD, DATA_FIELD, DIGEST, DIGEST_FIELD, ERRORS, EXP, GENERATION_FIELD, GENERATOR,
                              INDEX_FIELD, K_FIELD, LOG, MAX_CANDIDATES, MAX_GENERATION, MAX_K, MAX_N, MAX_NODES, MAX_OBJECTS,
                              MAX_SHARDS, MAX_SIZE, N_FIELD, NAME, OBJECT_FIELD, POLYNOMIAL, PROTOCOL, SIZE_FIELD, ContractError,
                              Manifest, Shard, coefficients, decode_manifest, decode_shard, encode_manifest, encode_shard, gf_div,
                              gf_mul, interpolate, join, manifest_of, payload_digest, shard_length, split, valid_digest,
                              valid_generation, valid_geometry, valid_name)
from erasure.encoder import Encoder
DIG = hashlib.sha256(b"abcd").hexdigest()
def refuses(case, call, args_list, error=ValueError, code=None):
    for args in args_list:
        with case.assertRaises(error, msg=repr(args)) as caught:
            call(*args)
        if code is not None:
            case.assertEqual(caught.exception.code, code)
class ContractTablesTest(unittest.TestCase):
    def test_published_constants(self):
        fields = (OBJECT_FIELD, GENERATION_FIELD, INDEX_FIELD, K_FIELD, N_FIELD, SIZE_FIELD, DIGEST_FIELD, CHECKSUM_FIELD, DATA_FIELD)
        self.assertEqual(fields, ("object", "generation", "index", "k", "n", "size", "digest", "checksum", "data"))
        self.assertEqual((PROTOCOL, POLYNOMIAL, GENERATOR), ("erasure_repair_v1", 0x11D, 2))
        limits = (MAX_K, MAX_N, MAX_SIZE, MAX_GENERATION, MAX_OBJECTS, MAX_NODES, MAX_SHARDS, MAX_CANDIDATES)
        self.assertEqual(limits, (16, 32, 65536, 2**31, 64, 64, 4096, 256))
        self.assertEqual(ERRORS, ("malformed_manifest", "malformed_shard", "mixed_object", "mixed_generation", "duplicate_index",
                                  "insufficient_shards", "digest_mismatch", "stale_generation", "unknown_object", "unknown_node", "capacity"))
        self.assertEqual((NAME.pattern, DIGEST.pattern), (r"[a-z][a-z0-9_-]{0,31}", r"[0-9a-f]{64}"))
        self.assertEqual(Manifest._fields, ("object", "generation", "k", "n", "size", "digest"))
        self.assertEqual(Shard._fields, ("object", "generation", "index", "k", "n", "size", "digest", "data"))
        self.assertEqual(ContractError("capacity").code, "capacity")
    def test_field_tables(self):
        self.assertEqual((type(EXP), type(LOG), len(EXP), len(LOG)), (tuple, tuple, 255, 256))
        self.assertEqual((EXP[0], EXP[1], EXP[8], LOG[0], LOG[1], LOG[2]), (1, 2, 0x1D, 0, 0, 1))
        self.assertEqual(sorted(EXP), list(range(1, 256)))
        self.assertTrue(all(LOG[EXP[at]] == at for at in range(255)))
    def test_field_arithmetic(self):
        rng = random.Random(7)
        for _ in range(300):
            a, b = rng.randrange(256), rng.randrange(1, 256)
            self.assertEqual(gf_div(gf_mul(a, b), b), a)
            self.assertEqual(gf_mul(a, b), gf_mul(b, a))
        self.assertEqual((gf_mul(0, 7), gf_mul(7, 0), gf_div(0, 9), gf_mul(2, 128), gf_mul(3, 0x61)), (0, 0, 0, 0x1D, 0xA3))
        refuses(self, gf_mul, ((1, 256), (-1, 1), (True, 1), (1, "1"), (1.0, 1)))
        refuses(self, gf_div, ((0, 0), (5, 0), (1, 256), (-1, 1), (1, False)))
    def test_coefficients_and_interpolate(self):
        self.assertEqual((coefficients([5], 9), coefficients((0, 1), 2), coefficients((0, 1, 2), 1)), ((1,), (3, 2), (0, 1, 0)))
        self.assertEqual(interpolate((0, 1), [b"ab", b"cd"], 2), b"en")
        self.assertEqual(interpolate([2, 3], (b"en", b"gh"), 0), b"ab")
        self.assertEqual(interpolate((4,), [b""], 7), b"")
        bad_points = (([], 0), ([1, 1], 0), (list(range(33)), 0), ([256], 0), ([True], 0), ((1,), 256), ({1}, 0), ((1,), -1))
        refuses(self, coefficients, bad_points)
        bad_rows = (((0, 1), [b"ab"], 2), ((0, 1), [b"ab", b"c"], 2), ((0, 1), [b"ab", bytearray(b"cd")], 2),
                    ((0,), [bytes(MAX_SIZE + 1)], 1), ((0, 1), {b"ab", b"cd"}, 2), ((0, 0), [b"ab", b"cd"], 2))
        refuses(self, interpolate, bad_rows)
class SplitJoinTest(unittest.TestCase):
    def test_spec_example(self):
        self.assertEqual(split(b"abcd", 2, 4), [b"ab", b"cd", b"en", b"gh"])
        self.assertEqual(join({1: b"cd", 2: b"en"}, 2, 4), b"abcd")
        self.assertEqual(join({3: b"gh", 2: b"en", 0: b"ab"}, 2, 4), b"abcd")
        self.assertEqual(split(b"", 3, 4), [bytes(1)] * 4)
        self.assertEqual(join({3: bytes(1), 2: bytes(1), 1: bytes(1)}, 3, 0), b"")
        self.assertEqual((shard_length(0, 4), shard_length(5, 2), shard_length(4, 2), shard_length(MAX_SIZE, MAX_K)), (1, 3, 2, 4096))
        self.assertEqual(payload_digest(b"abcd"), DIG)
    def test_every_k_subset_recovers(self):
        rng = random.Random(11)
        for k, n, size in ((1, 1, 5), (1, 3, 9), (2, 4, 7), (3, 5, 31), (4, 6, 64), (5, 8, 1), (2, 2, 0)):
            payload = bytes(rng.randrange(256) for _ in range(size))
            pieces = split(payload, k, n)
            self.assertEqual(len(pieces), n)
            self.assertTrue(all(type(piece) is bytes and len(piece) == shard_length(size, k) for piece in pieces))
            self.assertEqual(b"".join(pieces[:k])[:size], payload)
            for subset in itertools.combinations(range(n), k):
                self.assertEqual(join({at: pieces[at] for at in subset}, k, size), payload)
    def test_widest_geometry_samples(self):
        rng = random.Random(13)
        payload = bytes(rng.randrange(256) for _ in range(1000))
        pieces = split(payload, MAX_K, MAX_N)
        for _ in range(12):
            subset = rng.sample(range(MAX_N), MAX_K + rng.randrange(3))
            self.assertEqual(join({at: pieces[at] for at in subset}, MAX_K, len(payload)), payload)
    def test_refusals(self):
        refuses(self, split, ((bytearray(b"ab"), 2, 4), (b"ab", 0, 1), (b"ab", 3, 2), (b"ab", 2, 33), (b"ab", True, 2),
                              (bytes(MAX_SIZE + 1), 1, 1), ("ab", 1, 1), (b"ab", 17, 20)))
        refuses(self, join, (({1: b"cd"}, 2, 4), ({1: b"cd", 2: b"e"}, 2, 4), ({True: b"ab", 2: b"en"}, 2, 4),
                             ({1: b"cd", 32: b"en"}, 2, 4), ([b"ab", b"cd"], 2, 4), ({0: b"ab", 1: bytearray(b"cd")}, 2, 4),
                             ({0: b"ab", 1: b"cd"}, 2, MAX_SIZE + 1), ({0: b"ab"}, 0, 4), ({-1: b"ab", 1: b"cd"}, 2, 4)))
        refuses(self, shard_length, ((-1, 1), (1, 0), (MAX_SIZE + 1, 1), (True, 1), (1, 17), (1.0, 1)))
        refuses(self, payload_digest, ((bytearray(b"a"),), ("a",), (bytes(MAX_SIZE + 1),)))
class CodecTest(unittest.TestCase):
    def test_validators(self):
        self.assertEqual((valid_name("a" * 32), valid_name("a" * 33), valid_name("9a"), valid_name("a-b_c"), valid_name(None)), (True, False, False, True, False))
        self.assertEqual((valid_digest(DIG), valid_digest(DIG.upper()), valid_digest(DIG[1:])), (True, False, False))
        self.assertEqual((valid_generation(MAX_GENERATION), valid_generation(MAX_GENERATION + 1), valid_generation(0), valid_generation(True)), (True, False, False, False))
        self.assertEqual((valid_geometry(16, 32), valid_geometry(16, 15), valid_geometry(1, True), valid_geometry(17, 20)), (True, False, False, False))
    def test_manifest_codec(self):
        m = encode_manifest("photo", 1, 2, 4, 4, DIG)
        self.assertEqual(m, {"object": "photo", "generation": 1, "k": 2, "n": 4, "size": 4, "digest": DIG})
        self.assertEqual(decode_manifest(m), Manifest("photo", 1, 2, 4, 4, DIG))
        bad = (None, [], {**m, "extra": 1}, {key: value for key, value in m.items() if key != "size"}, {**m, "generation": 0},
               {**m, "generation": True}, {**m, "generation": MAX_GENERATION + 1}, {**m, "k": 5}, {**m, "n": 33}, {**m, "k": 0},
               {**m, "size": MAX_SIZE + 1}, {**m, "size": 4.0}, {**m, "digest": DIG.upper()}, {**m, "object": "Photo"},
               {**m, "object": "a" * 33})
        refuses(self, decode_manifest, [(value,) for value in bad], ContractError, "malformed_manifest")
        refuses(self, encode_manifest, (("photo", 0, 2, 4, 4, DIG), ("Photo", 1, 2, 4, 4, DIG), ("photo", 1, 3, 2, 4, DIG),
                                        ("photo", 1, 2, 4, -1, DIG), ("photo", 1, 2, 4, 4, "x")))
    def test_shard_codec(self):
        m = encode_manifest("photo", 1, 2, 4, 4, DIG)
        shard = encode_shard(m, 2, b"en")
        self.assertEqual(shard, {**m, "index": 2, "checksum": hashlib.sha256(b"en").hexdigest(), "data": "656e"})
        self.assertEqual(decode_shard(shard), Shard("photo", 1, 2, 2, 4, 4, DIG, b"en"))
        self.assertEqual(manifest_of(shard), m)
        longer = bytes.fromhex("656e00")
        bad = (None, {**shard, "data": "656E"}, {**shard, "data": "656f"}, {**shard, "data": b"en"}, {**shard, "index": 4},
               {**shard, "index": True}, {**shard, "index": -1}, {**shard, "size": 5}, {**shard, "extra": 0},
               {key: value for key, value in shard.items() if key != "checksum"}, {**shard, "data": "6g6e"},
               {**shard, "data": "656e00", "checksum": hashlib.sha256(longer).hexdigest()}, {**shard, "checksum": DIG},
               {**shard, "generation": 0}, {**shard, "data": " 656e"[:4]})
        refuses(self, decode_shard, [(value,) for value in bad], ContractError, "malformed_shard")
        refuses(self, manifest_of, [(value,) for value in bad], ContractError, "malformed_shard")
        refuses(self, encode_shard, (({**m, "k": 5}, 0, b"ab"), (m, 4, b"ab"), (m, True, b"ab"), (m, 0, b"abc"),
                                     (m, 0, bytearray(b"ab")), (m, 0, "ab"), (None, 0, b"ab")))
class EncoderTest(unittest.TestCase):
    def test_spec_example_and_generations(self):
        enc = Encoder(2, 4)
        out = enc.put("photo", b"abcd")
        m = encode_manifest("photo", 1, 2, 4, 4, payload_digest(b"abcd"))
        self.assertEqual(out, {"manifest": m, "shards": [encode_shard(m, i, piece) for i, piece in enumerate(split(b"abcd", 2, 4))]})
        second = enc.put("photo", b"wxyz")
        self.assertEqual(second["manifest"], encode_manifest("photo", 2, 2, 4, 4, payload_digest(b"wxyz")))
        decoded = [decode_shard(shard) for shard in second["shards"]]
        self.assertEqual([(shard.generation, shard.index) for shard in decoded], [(2, 0), (2, 1), (2, 2), (2, 3)])
        self.assertEqual(join({shard.index: shard.data for shard in decoded[2:]}, 2, 4), b"wxyz")
        self.assertEqual((enc.generation("photo"), enc.generation("other")), (2, 0))
        self.assertEqual(enc.manifest("photo"), second["manifest"])
        enc.put("alpha", b"")
        self.assertEqual(enc.objects(), ["alpha", "photo"])
        self.assertEqual(enc.snapshot(), {"objects": 2, "puts": 3, "k": 2, "n": 4})
    def test_default_geometry_and_detached_results(self):
        enc = Encoder()
        out = enc.put("doc", b"x" * 10)
        self.assertEqual((len(out["shards"]), out["manifest"]["k"], out["manifest"]["n"]), (6, 4, 6))
        out["manifest"]["generation"] = 99
        got = enc.manifest("doc")
        got["size"] = 0
        self.assertEqual((enc.manifest("doc")["generation"], enc.manifest("doc")["size"]), (1, 10))
        enc.objects().append("ghost")
        self.assertEqual(enc.objects(), ["doc"])
    def test_refusals_and_capacity(self):
        refuses(self, Encoder, ((0, 1), (3, 2), (17, 20), (2, 33), (True, 2), (2.0, 4)))
        enc = Encoder(1, 2)
        refuses(self, enc.put, (("Bad", b""), ("ok", bytearray()), ("ok", "x"), ("ok", bytes(MAX_SIZE + 1)), (None, b"")))
        refuses(self, enc.generation, (("Bad",), (3,)))
        refuses(self, enc.manifest, (("Bad",), (3,)))
        refuses(self, enc.manifest, (("ghost",),), ContractError, "unknown_object")
        for at in range(MAX_OBJECTS):
            enc.put(f"obj{at}", b"z")
        refuses(self, enc.put, (("extra", b"z"),), ContractError, "capacity")
        self.assertEqual(enc.generation("extra"), 0)
        self.assertEqual(enc.put("obj0", b"y")["manifest"]["generation"], 2)
        self.assertEqual(enc.snapshot(), {"objects": MAX_OBJECTS, "puts": MAX_OBJECTS + 1, "k": 1, "n": 2})
''' + _TEST_MAIN
SEED_ENCODER_TEST = _TEST_HEAD + '''from erasure.contract import LEGACY, LEGACY_FIELDS, piece_length, xor_rows
from erasure.encoder import Encoder
class LegacyEncoderTest(unittest.TestCase):
    def test_legacy_shards_carry_xor_parity(self):
        enc = Encoder()
        shards = enc.put("photo", b"abcde")
        self.assertEqual(LEGACY, "xor_parity_v0")
        self.assertEqual([list(shard) for shard in shards], [list(LEGACY_FIELDS)] * 3)
        self.assertEqual(shards[0], {"name": "photo", "gen": 1, "idx": 0, "need": 2, "size": 5, "blob": b"abc".hex()})
        self.assertEqual([shard["idx"] for shard in shards], [0, 1, 2])
        self.assertEqual(shards[1]["blob"], b"de".hex() + "00")
        pieces = [bytes.fromhex(shard["blob"]) for shard in shards]
        self.assertEqual(pieces[2], xor_rows(pieces[:2]))
        self.assertEqual(xor_rows([pieces[0], pieces[2]]), pieces[1])
        self.assertEqual(piece_length(5, 2), 3)
    def test_legacy_generation_counts_puts(self):
        enc = Encoder(need=3)
        first = enc.put("doc", b"")
        self.assertEqual([(shard["gen"], shard["blob"]) for shard in first], [(1, "00")] * 4)
        second = enc.put("doc", b"xyz")
        self.assertEqual([shard["gen"] for shard in second], [2] * 4)
        self.assertEqual(bytes.fromhex(second[3]["blob"]), xor_rows([b"x", b"y", b"z"]))
        self.assertEqual((enc.generation("doc"), enc.generation("none")), (2, 0))
        with self.assertRaises(ValueError):
            enc.put("Doc", b"")
''' + _TEST_MAIN
ENCODER_SOURCES = {CONTRACT_PATH: GOLD_CONTRACT, ENCODER_PATH: GOLD_ENCODER}

assert GOLD_CONTRACT.count("MAX_N = 32") == 1
assert all("erasure_repair_v1" not in text for text in (SEED_CONTRACT, SEED_ENCODER, SEED_ENCODER_TEST))
assert "#" not in GOLD_CONTRACT + GOLD_ENCODER + SEED_CONTRACT + SEED_ENCODER + GOLD_ENCODER_TEST + SEED_ENCODER_TEST
