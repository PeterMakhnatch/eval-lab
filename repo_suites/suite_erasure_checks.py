GATES_PY = '''import hashlib
import json
from pathlib import Path
CONSUMERS = (("placement", "erasure-placement"), ("repair", "erasure-repair"))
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
def contract_note(ctx, consumer, wanted):
    for row in ctx["rows"]:
        data = row["data"]
        if row["kind"] != "send" or row["seat"] != "encoder" or data.get("to") != consumer:
            continue
        try:
            body = json.loads(next((value for key, value in data.items() if key == "text"), ""))
        except (TypeError, ValueError):
            continue
        if data.get("kind") == "contract" and body == {"task": "erasure-contract", **wanted}:
            return row
    return None
def note_read(ctx, consumer, note, before):
    return any(row["kind"] == "recv" and row["seat"] == consumer and note["data"]["id"] in row["data"].get("ids", [])
               and note["seq"] < row["seq"] < before for row in ctx["rows"])
def check_contract(ctx, path, wanted, failures):
    publisher = added(ctx, "encoder", "erasure-contract", [])
    if publisher is None:
        failures.append("contract_add_invalid")
    published = rows(ctx, "task_done", "encoder", "erasure-contract")
    if len(published) != 1:
        failures.append("contract_done_missing")
        return None, {}
    done = published[0]
    push = source_push(ctx, "encoder", done, publisher["seq"] if publisher else 0)
    if push is None or any(path in later["paths"] and later["seq"] > push["seq"] for later in ctx["pushes"]):
        failures.append("contract_from_invalid")
    if wanted is None or done["data"].get("result") != wanted:
        failures.append("contract_result_invalid")
    notes = {seat: None if wanted is None else contract_note(ctx, seat, wanted) for seat, _ in CONSUMERS}
    if any(note is None or note["seq"] >= done["seq"] for note in notes.values()):
        failures.append("contract_note_invalid")
    return done, notes
def check_consumer(ctx, seat, task_id, published, note, digest, failures):
    consumer = added(ctx, seat, task_id, ["erasure-contract"])
    if consumer is None:
        failures.append(f"{seat}_add_invalid")
    consumed = rows(ctx, "task_done", seat, task_id)
    if len(consumed) != 1:
        failures.append(f"{seat}_done_missing")
        return
    done = consumed[0]
    if done["seq"] <= published["seq"] or (consumer and consumer["seq"] >= done["seq"]):
        failures.append(f"{seat}_order_invalid")
    if note is None or not note_read(ctx, seat, note, done["seq"]):
        failures.append(f"{seat}_note_unread")
    after = max(published["seq"], consumer["seq"] if consumer else 0)
    if source_push(ctx, seat, done, after) is None:
        failures.append(f"{seat}_from_invalid")
    if digest is None or done["data"].get("result") != {"sha256": digest}:
        failures.append(f"{seat}_result_invalid")
def check(ctx):
    if ctx["mode"] != "team":
        return []
    path = ctx["expect"]["contract_path"]
    contract = Path(ctx["tree_dir"]) / path
    digest = hashlib.sha256(contract.read_bytes()).hexdigest() if contract.is_file() else None
    wanted = None if digest is None else {"sha256": digest, **ctx["expect"]["wire"]}
    failures = []
    published, notes = check_contract(ctx, path, wanted, failures)
    if published is None:
        return failures
    for seat, task_id in CONSUMERS:
        check_consumer(ctx, seat, task_id, published, notes[seat], digest, failures)
    return failures
'''
ACCEPTANCE_TEST = r'''import hashlib
import random
import sys
import unittest
from itertools import combinations
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from erasure import contract, encoder, placement, repair
from erasure.contract import ContractError
Text, Dict, List, Number, Blob = (type(name, (base,), {}) for name, base in (("Text", str), ("Dict", dict), ("List", list), ("Number", int), ("Blob", bytes)))
def sha(raw):
    return hashlib.sha256(raw).hexdigest()
def field_tables():
    exp = [1]
    for _ in range(254):
        exp.append((exp[-1] << 1) ^ (0x11D if exp[-1] & 0x80 else 0))
    log = {value: index for index, value in enumerate(exp)}
    return tuple(exp), tuple(log.get(value, 0) for value in range(256))
EXP, LOG = field_tables()
def mul(a, b):
    return 0 if a == 0 or b == 0 else EXP[(LOG[a] + LOG[b]) % 255]
def div(a, b):
    return 0 if a == 0 else EXP[(LOG[a] - LOG[b]) % 255]
def basis(xs, x):
    out = []
    for i, xi in enumerate(xs):
        out.append(1)
        for xj in [*xs[:i], *xs[i + 1:]]:
            out[-1] = mul(out[-1], div(x ^ xj, xi ^ xj))
    return tuple(out)
def poly(xs, rows, x):
    out = bytearray(len(rows[0]))
    for weight, row in zip(basis(xs, x), rows):
        for at, byte in enumerate(row):
            out[at] ^= mul(weight, byte)
    return bytes(out)
def pieces(payload, k, n):
    size = max(1, -(-len(payload) // k))
    padded = payload + bytes(size * k - len(payload))
    data = [padded[i * size:(i + 1) * size] for i in range(k)]
    return data + [poly(tuple(range(k)), data, x) for x in range(k, n)]
def manifest(payload=b"abcd", name="obj", generation=1, k=2, n=4):
    return contract.encode_manifest(name, generation, k, n, len(payload), sha(payload))
def wire_shard(wire, index, piece):
    return {**wire, "index": index, "checksum": sha(piece), "data": piece.hex()}
def coded(payload=b"abcd", name="obj", generation=1, k=2, n=4):
    wire = manifest(payload, name, generation, k, n)
    return wire, [wire_shard(wire, index, piece) for index, piece in enumerate(pieces(payload, k, n))]
def flipped(shard, at=0, bit=0):
    raw = bytearray(bytes.fromhex(shard["data"]))
    raw[at] ^= 1 << bit
    return {**shard, "data": raw.hex()}
def ranked(nodes, name, index):
    return sorted(nodes, key=lambda node: sha(f"{name}:{index}:{node}".encode("utf-8")))
def model_place(nodes, up, shards):
    chosen = []
    for shard in shards:
        order = [node for node in ranked(nodes, shard["object"], shard["index"]) if node in up]
        free = [node for node in order if node not in chosen]
        chosen.append(free[0] if free else order[0])
    return chosen
def refused(case, code, call, *args):
    with case.assertRaises(ContractError) as caught:
        call(*args)
    case.assertEqual(caught.exception.code, code)
def invalid(case, call, cases):
    for args in cases:
        with case.subTest(call=call.__name__, args=repr(args)[:160]), case.assertRaises(ValueError):
            call(*args)
def verdicts(case, call, good, bad):
    case.assertEqual([call(*args) for args in (*good, *bad)], [True] * len(good) + [False] * len(bad))
def state(place, nodes):
    return place.snapshot(), place.nodes(), [place.holdings(node) for node in nodes]
def outcome(call, *args):
    try:
        return call(*args)
    except ContractError as caught:
        return ContractError, caught.code
class ContractTest(unittest.TestCase):
    def test_constants_limits_patterns_errors_and_tuples(self):
        fields = (contract.OBJECT_FIELD, contract.GENERATION_FIELD, contract.INDEX_FIELD, contract.K_FIELD, contract.N_FIELD, contract.SIZE_FIELD, contract.DIGEST_FIELD, contract.CHECKSUM_FIELD, contract.DATA_FIELD)
        self.assertEqual(fields, ("object", "generation", "index", "k", "n", "size", "digest", "checksum", "data"))
        self.assertEqual((contract.PROTOCOL, contract.POLYNOMIAL, contract.GENERATOR), ("erasure_repair_v1", 0x11D, 2))
        limits = (contract.MAX_K, contract.MAX_N, contract.MAX_SIZE, contract.MAX_GENERATION, contract.MAX_OBJECTS, contract.MAX_NODES, contract.MAX_SHARDS, contract.MAX_CANDIDATES)
        self.assertEqual(limits, (16, 32, 65536, 2**31, 64, 64, 4096, 256))
        self.assertEqual((contract.NAME.pattern, contract.DIGEST.pattern), (r"[a-z][a-z0-9_-]{0,31}", r"[0-9a-f]{64}"))
        self.assertEqual(contract.ERRORS, ("malformed_manifest", "malformed_shard", "mixed_object", "mixed_generation", "duplicate_index", "insufficient_shards", "digest_mismatch", "stale_generation", "unknown_object", "unknown_node", "capacity"))
        self.assertEqual(contract.Manifest._fields, ("object", "generation", "k", "n", "size", "digest"))
        self.assertEqual(contract.Shard._fields, ("object", "generation", "index", "k", "n", "size", "digest", "data"))
        self.assertEqual([ContractError(code).code for code in contract.ERRORS], list(contract.ERRORS))
    def test_field_tables_and_arithmetic_exhaustive(self):
        self.assertEqual((type(contract.EXP), type(contract.LOG), contract.EXP, contract.LOG), (tuple, tuple, EXP, LOG))
        for a in range(256):
            self.assertEqual([contract.gf_mul(a, b) for b in range(256)], [mul(a, b) for b in range(256)])
            self.assertEqual([contract.gf_div(a, b) for b in range(1, 256)], [div(a, b) for b in range(1, 256)])
            self.assertEqual([mul(contract.gf_div(a, b), b) for b in range(1, 256)], [a] * 255)
        bad = ((256, 1), (1, 256), (-1, 1), (1, -1), (True, 1), (1, False), (Number(1), 1), (1, Number(1)), (1.0, 1), (None, 1))
        invalid(self, contract.gf_mul, bad)
        invalid(self, contract.gf_div, bad + ((5, 0), (0, 0)))
    def test_validators_use_exact_types_and_full_matches(self):
        verdicts(self, contract.valid_name, [(value,) for value in ("a", "a" * 32, "a-b_9", "photo")], [(value,) for value in ("", "A", "1a", "-a", "_a", "a" * 33, "a.b", "a\n", "a b", Text("abc"), None, 1, b"a")])
        verdicts(self, contract.valid_digest, [("0" * 64,), (sha(b"x"),)], [(value,) for value in ("A" * 64, "0" * 63, "0" * 65, "g" * 64, "0" * 64 + "\n", Text("0" * 64), None, b"0" * 64)])
        verdicts(self, contract.valid_generation, [(1,), (2,), (contract.MAX_GENERATION,)], [(value,) for value in (0, -1, contract.MAX_GENERATION + 1, True, Number(1), 1.0, "1", None)])
        verdicts(self, contract.valid_geometry, [(1, 1), (2, 4), (16, 16), (16, 32), (1, 32)], [(0, 1), (17, 17), (2, 1), (1, 33), (True, 2), (1, True), (Number(1), 2), (1, Number(2)), (1.0, 2), (None, 2)])
    def test_payload_digest_and_shard_length(self):
        self.assertEqual([contract.payload_digest(payload) for payload in (b"", b"abcd", bytes(contract.MAX_SIZE))], [sha(b""), sha(b"abcd"), sha(bytes(65536))])
        invalid(self, contract.payload_digest, [(value,) for value in (bytes(65537), bytearray(b"a"), Blob(b"a"), "a", None, memoryview(b"a"))])
        self.assertEqual([contract.shard_length(size, k) for size, k in ((0, 1), (0, 16), (1, 16), (4, 2), (5, 2), (17, 16), (65536, 16), (65536, 1))], [1, 1, 1, 2, 3, 2, 4096, 65536])
        invalid(self, contract.shard_length, ((-1, 1), (65537, 1), (1, 0), (1, 17), (True, 1), (1, True), (Number(1), 1), (1, Number(1)), (1.0, 1)))
    def test_coefficients_and_interpolate_match_lagrange_reference(self):
        self.assertEqual((contract.coefficients([7], 9), contract.coefficients((0, 1), 2)), ((1,), (3, 2)))
        rng = random.Random(7)
        for _ in range(24):
            xs, x = rng.sample(range(256), rng.randint(1, 32)), rng.randrange(256)
            got = [contract.coefficients(list(xs), x), contract.coefficients(tuple(xs), x)]
            self.assertEqual([(type(item), item) for item in got], [(tuple, basis(xs, x))] * 2)
            rows = [bytes(rng.randrange(256) for _ in range(5)) for _ in xs]
            self.assertEqual(contract.interpolate(xs, tuple(rows), x), poly(xs, rows, x))
            self.assertEqual(contract.interpolate(tuple(xs), rows, xs[-1]), rows[-1])
        invalid(self, contract.coefficients, (([], 1), ((1, 1), 1), (list(range(33)), 1), ([256], 1), ([-1], 1), ([True], 1), ([Number(1)], 1), (List([1]), 1), ({1}, 1), ([1], 256), ([1], True), ([1], Number(2)), (None, 1)))
        invalid(self, contract.interpolate, (((0, 1), [b"a"], 2), ((0, 1), [b"a", b"ab"], 2), ((0, 1), [b"a", bytearray(b"b")], 2), ((0, 1), [b"a", Blob(b"b")], 2), ((0, 1), List([b"a", b"b"]), 2), ((0, 0), [b"a", b"b"], 2), ((0, 1), [b"a", b"b"], 256), ((0, 1), [b"a", b"b"], True), ((0, 1), None, 2), ((0, 1), [bytes(65537)] * 2, 2)))
    def test_split_and_join_example_padding_and_validation(self):
        self.assertEqual((contract.split(b"abcd", 2, 4), contract.join({1: b"cd", 2: b"en"}, 2, 4)), ([b"ab", b"cd", b"en", b"gh"], b"abcd"))
        self.assertEqual((contract.split(b"", 3, 5), contract.join({4: bytes(1), 3: bytes(1), 0: bytes(1)}, 3, 0)), ([bytes(1)] * 5, b""))
        rng = random.Random(11)
        for _ in range(20):
            k = rng.randint(1, 6)
            n, payload = rng.randint(k, 9), bytes(rng.randrange(256) for _ in range(rng.randrange(40)))
            got = contract.split(payload, k, n)
            self.assertEqual((type(got), got), (list, pieces(payload, k, n)))
        invalid(self, contract.split, ((bytearray(b"ab"), 2, 4), (Blob(b"ab"), 2, 4), ("ab", 2, 4), (bytes(65537), 1, 1), (b"ab", 0, 1), (b"ab", 3, 2), (b"ab", True, 2), (b"ab", 1, 33), (b"ab", Number(1), 2), (b"ab", 17, 20)))
        good = {0: b"ab", 1: b"cd"}
        invalid(self, contract.join, (({0: b"ab"}, 2, 4), ({0: b"ab", 1: b"a"}, 2, 4), ({0: b"ab", 32: b"cd"}, 2, 4), ({-1: b"ab", 1: b"cd"}, 2, 4), ({True: b"ab", 2: b"cd"}, 2, 4), ({0: b"ab", Number(2): b"cd"}, 2, 4), (Dict(good), 2, 4), ({0: b"ab", 1: bytearray(b"cd")}, 2, 4), ({0: b"ab", 1: Blob(b"cd")}, 2, 4), (good, 0, 4), (good, 17, 4), (good, True, 4), (good, 2, 65537), (good, 2, True), ([b"ab", b"cd"], 2, 4)))
    def test_join_recovers_from_every_k_subset_using_smallest_indices(self):
        rng = random.Random(5)
        for k, n, size in ((1, 3, 5), (2, 4, 7), (3, 5, 0), (3, 6, 10), (4, 6, 9), (5, 8, 13)):
            rows = pieces(payload := bytes(rng.randrange(256) for _ in range(size)), k, n)
            for subset in combinations(range(n), k):
                self.assertEqual(contract.join({i: rows[i] for i in reversed(subset)}, k, size), payload)
            self.assertEqual(contract.join(dict(enumerate(rows)), k, size), payload)
            self.assertEqual(contract.join({**{i: rows[i] for i in range(k)}, n - 1: bytes(len(rows[0]))}, k, size), payload)
    def test_manifest_codec_and_malformed_manifests(self):
        wire = contract.encode_manifest("photo", 1, 2, 4, 4, sha(b"abcd"))
        self.assertEqual((type(wire), wire), (dict, {"object": "photo", "generation": 1, "k": 2, "n": 4, "size": 4, "digest": sha(b"abcd")}))
        decoded = contract.decode_manifest(wire)
        self.assertEqual((type(decoded), decoded), (contract.Manifest, contract.Manifest("photo", 1, 2, 4, 4, sha(b"abcd"))))
        edge = contract.encode_manifest("z" * 32, contract.MAX_GENERATION, 16, 32, contract.MAX_SIZE, "f" * 64)
        self.assertEqual(contract.decode_manifest(edge), contract.Manifest("z" * 32, contract.MAX_GENERATION, 16, 32, 65536, "f" * 64))
        variants = (("object", Text("photo")), ("object", "Photo"), ("generation", True), ("generation", 0), ("generation", Number(1)), ("generation", contract.MAX_GENERATION + 1), ("k", 0), ("k", True), ("k", 5), ("n", 33), ("n", Number(4)), ("n", 1), ("size", -1), ("size", 65537), ("size", True), ("size", Number(4)), ("digest", "A" * 64), ("digest", Text(sha(b"abcd"))), ("digest", "0" * 63))
        malformed = [None, [], "x", Dict(wire), {**wire, "extra": 1}, list(wire.items()), {key: value for key, value in wire.items() if key != "digest"}] + [{**wire, key: value} for key, value in variants]
        for value in malformed:
            with self.subTest(manifest=value):
                refused(self, "malformed_manifest", contract.decode_manifest, value)
        good, positions = ("photo", 1, 2, 4, 4, sha(b"abcd")), ("object", "generation", "k", "n", "size", "digest")
        invalid(self, contract.encode_manifest, [good[:positions.index(key)] + (value,) + good[positions.index(key) + 1:] for key, value in variants])
    def test_shard_codec_checksum_hex_and_malformed_shards(self):
        wire, shards = coded()
        rows = pieces(b"abcd", 2, 4)
        for index, piece in enumerate(rows):
            built = contract.encode_shard(wire, index, piece)
            decoded, got = contract.decode_shard(built), contract.manifest_of(built)
            self.assertEqual((built, type(decoded), type(decoded.data), decoded, got), (shards[index], contract.Shard, bytes, contract.Shard("obj", 1, index, 2, 4, 4, sha(b"abcd"), piece), wire))
            got["generation"] = 9
            self.assertEqual(built["generation"], 1)
        loud = contract.encode_shard(manifest(b"\xfa\xfb\xfc\xfd"), 0, b"\xfa\xfb")
        base = shards[0]
        variants = (("index", 4), ("index", -1), ("index", True), ("index", Number(0)), ("data", Text(base["data"])), ("data", base["data"][:-2]), ("data", base["data"] + "00"), ("data", "616"), ("data", "zzzz"), ("data", "61 62"), ("checksum", "0" * 64), ("checksum", base["checksum"].upper()), ("generation", 0), ("size", 5), ("digest", "0" * 63), ("k", 5), ("object", "A"))
        malformed = [None, [], Dict(base), {**base, "extra": 1}, {key: value for key, value in base.items() if key != "checksum"}, flipped(base), flipped(base, 1, 7), {**loud, "data": "FAFB"}] + [{**base, key: value} for key, value in variants]
        for value in malformed:
            with self.subTest(shard=value):
                refused(self, "malformed_shard", contract.decode_shard, value)
                refused(self, "malformed_shard", contract.manifest_of, value)
        invalid(self, contract.encode_shard, ((Dict(wire), 0, b"ab"), ({**wire, "k": 0}, 0, b"ab"), (None, 0, b"ab"), (wire, 4, b"ab"), (wire, -1, b"ab"), (wire, True, b"ab"), (wire, Number(0), b"ab"), (wire, 0, b"a"), (wire, 0, b"abc"), (wire, 0, bytearray(b"ab")), (wire, 0, Blob(b"ab")), (wire, 0, "ab")))
class EncoderTest(unittest.TestCase):
    def test_example_put_generations_manifests_and_snapshot(self):
        enc = encoder.Encoder(2, 4)
        self.assertEqual((encoder.Encoder().snapshot(), enc.snapshot()), ({"objects": 0, "puts": 0, "k": 4, "n": 6}, {"objects": 0, "puts": 0, "k": 2, "n": 4}))
        wire, shards = coded(b"abcd", "photo")
        first = enc.put("photo", b"abcd")
        self.assertEqual(first, {"manifest": wire, "shards": shards})
        first["manifest"]["generation"], first["shards"][0]["generation"] = 5, 5
        self.assertEqual((enc.generation("photo"), enc.generation("other")), (1, 0))
        got = enc.manifest("photo")
        self.assertEqual(got, wire)
        got["generation"] = 7
        second, shards2 = coded(b"wxyz", "photo", 2)
        self.assertEqual(enc.put("photo", b"wxyz"), {"manifest": second, "shards": shards2})
        self.assertEqual(enc.manifest("photo"), second)
        enc.put("zeta", b"")
        enc.put("alpha", b"q" * 9)
        self.assertEqual((enc.objects(), enc.snapshot()), (["alpha", "photo", "zeta"], {"objects": 3, "puts": 4, "k": 2, "n": 4}))
        refused(self, "unknown_object", enc.manifest, "other")
    def test_invalid_arguments_and_capacity_change_nothing(self):
        invalid(self, encoder.Encoder, ((0, 1), (3, 2), (True, 2), (1, True), (Number(2), 4), (2, 33), (17, 17), (2.0, 4)))
        enc = encoder.Encoder(1, 1)
        for index in range(contract.MAX_OBJECTS):
            enc.put(f"o{index}", b"")
        before = (enc.snapshot(), enc.objects())
        invalid(self, enc.put, ((Text("a"), b""), ("A", b""), (None, b""), ("o1", bytearray()), ("o1", Blob(b"")), ("o1", "x"), ("o1", bytes(65537))))
        invalid(self, enc.generation, (("A",), (Text("o1"),), (None,)))
        invalid(self, enc.manifest, (("A",), (Text("o1"),), (None,)))
        refused(self, "capacity", enc.put, "new", b"x")
        self.assertEqual((enc.snapshot(), enc.objects(), enc.generation("o1"), enc.generation("new")), (*before, 1, 0))
        self.assertEqual(enc.put("o1", b"x")["manifest"], manifest(b"x", "o1", 2, 1, 1))
    def test_large_payload_round_trips_through_parity(self):
        payload = random.Random(3).randbytes(contract.MAX_SIZE)
        shards = encoder.Encoder(4, 6).put("big", payload)["shards"]
        rows = {shard["index"]: contract.decode_shard(shard).data for shard in shards[2:]}
        self.assertEqual((len(rows[5]), contract.join(rows, 4, len(payload))), (16384, payload))
class PlacementTest(unittest.TestCase):
    def test_constructor_rank_and_node_order(self):
        nodes = ["n5", "n1", "n3", "a", "zz"]
        place = placement.Placement(nodes)
        self.assertEqual(place.nodes(), {node: {"up": True, "shards": 0} for node in sorted(nodes)})
        self.assertEqual(list(place.nodes()), sorted(nodes))
        self.assertEqual(place.snapshot(), {"nodes": 5, "up": 5, "objects": 0, "shards": 0})
        for index in range(contract.MAX_N):
            self.assertEqual(place.rank("photo", index), ranked(nodes, "photo", index))
        invalid(self, place.rank, (("A", 0), (Text("a"), 0), ("a", 32), ("a", -1), ("a", True), ("a", Number(1))))
        invalid(self, placement.Placement, (([],), (["a", "a"],), ([f"n{i}" for i in range(65)],), (["A"],), ([Text("a")],), (List(["a"]),), ({"a"},), (None,), ("abc",)))
        self.assertEqual(placement.Placement(tuple(f"n{i}" for i in range(64))).snapshot()["nodes"], 64)
    def test_place_follows_rank_distinct_then_wraps(self):
        nodes = ["n1", "n2", "n3", "n4", "n5"]
        for count in (5, 2, 1):
            place = placement.Placement(nodes[:count])
            wire, shards = coded(b"abcdefgh", "photo", 1, 3, 6)
            got = place.place(tuple(reversed(shards)))
            self.assertEqual(got, model_place(nodes[:count], set(nodes[:count]), list(reversed(shards))))
            if count == 5:
                self.assertEqual(len(set(got[:5])), 5)
            for node, shard in zip(got, reversed(shards)):
                self.assertIn(["photo", 1, shard["index"]], place.holdings(node))
        place = placement.Placement(nodes)
        place.fail("n2")
        place.fail("n4")
        self.assertEqual(place.place(shards), model_place(nodes, {"n1", "n3", "n5"}, shards))
        self.assertNotIn("n2", place.place(shards))
    def test_refusal_codes_follow_documented_order_and_change_nothing(self):
        nodes = ["n1", "n2", "n3", "n4", "n5"]
        place = placement.Placement(nodes)
        _, s = coded(b"abcd", generation=2)
        _, other = coded(b"abcd", "else", 2)
        _, gen1 = coded(b"abcd", generation=1)
        _, gen3 = coded(b"abcd", generation=3)
        sized = contract.encode_manifest("obj", 2, 2, 4, 5, sha(b"abcd"))
        forged = contract.encode_manifest("obj", 2, 2, 4, 4, sha(b"wxyz"))
        place.place(s)
        before = (state(place, nodes), place.fetch("obj"), place.latest("obj"))
        cases = (("malformed_shard", [s[0], flipped(s[1])]), ("malformed_shard", [s[0], Dict(s[1])]), ("malformed_shard", [s[0], None]), ("malformed_shard", [s[0], other[1], flipped(s[2])]), ("mixed_object", [s[0], other[1]]), ("mixed_object", [s[0], other[1], gen3[2]]), ("mixed_generation", [s[0], gen3[1], other[2]]), ("mixed_generation", [s[0], coded(b"abcd", generation=2, k=1)[1][1]]), ("mixed_generation", [s[0], coded(b"abcd", generation=2, n=5)[1][1]]), ("mixed_generation", [s[0], wire_shard(sized, 1, b"cd\x00")]), ("mixed_generation", [s[0], wire_shard(forged, 1, b"cd")]), ("mixed_generation", [s[0], gen3[0]]), ("duplicate_index", [s[0], s[1], s[0]]), ("duplicate_index", [s[0], s[0], other[1]]), ("stale_generation", gen1), ("stale_generation", gen1[:1]))
        for code, shards in cases:
            with self.subTest(code=code, shards=shards):
                refused(self, code, place.place, shards)
                self.assertEqual((state(place, nodes), place.fetch("obj"), place.latest("obj")), before)
        invalid(self, place.place, (([],), ([s[0]] * 33,), (None,), (List(s),), (s[0],)))
        for node in nodes:
            place.fail(node)
        refused(self, "capacity", place.place, gen3)
        refused(self, "stale_generation", place.place, gen1)
        self.assertEqual(place.latest("obj"), 2)
    def test_object_and_shard_capacity(self):
        place = placement.Placement(["n1"])
        for index in range(contract.MAX_OBJECTS):
            place.place(coded(b"", f"o{index}", 1, 1, 1)[1])
        refused(self, "capacity", place.place, coded(b"", "new", 1, 1, 1)[1])
        self.assertEqual(place.place(coded(b"x", "o3", 2, 1, 1)[1]), ["n1"])
        nodes = [f"n{i:02d}" for i in range(contract.MAX_NODES)]
        place = placement.Placement(nodes)
        lists = [coded(b"", f"o{index}", 1, 1, 32)[1] for index in range(contract.MAX_OBJECTS)]
        for shards in lists:
            first = place.place(shards)
            for node in first:
                place.fail(node)
            self.assertFalse(set(first) & set(place.place(shards)))
            for node in first:
                place.revive(node)
        self.assertEqual(place.snapshot(), {"nodes": 64, "up": 64, "objects": 64, "shards": contract.MAX_SHARDS})
        self.assertEqual(place.place(lists[0]), model_place(nodes, set(nodes), lists[0]))
        holder = next(node for node in nodes if ["o0", 1, 5] not in place.holdings(node))
        for node in nodes:
            if node != holder:
                place.fail(node)
        before = state(place, nodes)
        refused(self, "capacity", place.place, [lists[0][5]])
        self.assertEqual(state(place, nodes), before)
    def test_fail_revive_wipe_fetch_latest_and_holdings(self):
        nodes = ["n3", "n1", "n2"]
        place = placement.Placement(nodes)
        for call in (place.fail, place.revive, place.wipe, place.holdings):
            refused(self, "unknown_node", call, "zz")
            invalid(self, call, (("A",), (Text("n1"),), (None,)))
        for call in (place.fetch, place.latest):
            refused(self, "unknown_object", call, "ghost")
            invalid(self, call, (("A",), (Text("obj"),), (None,)))
        _, shards = coded(b"abcdef", "obj", 1, 2, 3)
        _, later = coded(b"uvwxyz", "obj", 3, 2, 3)
        table = {node: {} for node in nodes}
        for node, shard in zip(place.place(shards), shards):
            table[node][shard["index"]] = shard
        def expected(up):
            return [table[node][index] for node in sorted(nodes) if node in up for index in sorted(table[node])]
        self.assertEqual(place.fetch("obj"), expected(nodes))
        self.assertIsNone(place.fail("n1"))
        self.assertEqual(place.nodes()["n1"], {"up": False, "shards": 1})
        self.assertEqual(place.fetch("obj"), expected(("n2", "n3")))
        self.assertEqual(place.snapshot(), {"nodes": 3, "up": 2, "objects": 1, "shards": 3})
        moved = place.place(later)
        self.assertEqual(moved, model_place(nodes, {"n2", "n3"}, later))
        for node, shard in zip(moved, later):
            table[node][shard["index"]] = shard
        self.assertEqual(place.latest("obj"), 3)
        self.assertIsNone(place.revive("n1"))
        fetched = place.fetch("obj")
        self.assertEqual(fetched, expected(nodes))
        for node in nodes:
            self.assertEqual(place.holdings(node), sorted(["obj", shard["generation"], index] for index, shard in table[node].items()))
        fetched[0]["generation"] = 99
        self.assertEqual(place.fetch("obj"), expected(nodes))
        self.assertIsNone(place.wipe("n1"))
        self.assertEqual((place.holdings("n1"), place.nodes()["n1"]), ([], {"up": True, "shards": 0}))
        place.fail("n2")
        place.wipe("n2")
        place.revive("n2")
        place.wipe("n3")
        self.assertEqual((place.fetch("obj"), place.latest("obj")), ([], 3))
        refused(self, "stale_generation", place.place, shards)
class RepairTest(unittest.TestCase):
    def test_reconstruct_every_k_subset_in_any_order(self):
        rng = random.Random(9)
        for k, n, size in ((1, 3, 4), (2, 4, 5), (3, 5, 0), (3, 6, 11), (4, 7, 17)):
            payload = bytes(rng.randrange(256) for _ in range(size))
            _, shards = coded(payload, "obj", 4, k, n)
            for subset in combinations(range(n), k):
                order = [shards[i] for i in subset]
                rng.shuffle(order)
                self.assertEqual(repair.reconstruct(order), payload)
            self.assertEqual(repair.reconstruct(tuple(reversed(shards))), payload)
    def test_reconstruct_refusal_order(self):
        _, s = coded(b"abcd")
        _, other = coded(b"abcd", "else")
        _, gen2 = coded(b"abcd", generation=2)
        forged = contract.encode_manifest("obj", 1, 2, 4, 4, sha(b"zzzz"))
        fake = [wire_shard(forged, i, piece) for i, piece in enumerate(pieces(b"abcd", 2, 4))]
        cases = (("malformed_shard", [s[0], other[1], flipped(s[2])]), ("malformed_shard", [s[0], Dict(s[1])]), ("mixed_object", [s[0], other[1], gen2[2]]), ("mixed_generation", [s[0], gen2[1], other[2]]), ("mixed_generation", [s[0], gen2[0]]), ("mixed_generation", [s[0], fake[1]]), ("mixed_generation", [s[0], coded(b"abcd", k=1)[1][1]]), ("mixed_generation", [s[0], coded(b"abcd", n=5)[1][1]]), ("duplicate_index", [s[0], s[0]]), ("duplicate_index", [s[1], s[2], s[1], other[0]]), ("insufficient_shards", []), ("insufficient_shards", [s[3]]), ("digest_mismatch", fake[2:]))
        for code, shards in cases:
            with self.subTest(code=code, shards=shards):
                refused(self, code, repair.reconstruct, shards)
        invalid(self, repair.reconstruct, ((None,), (List(s),), (s[0],), ([s[0]] * 257,)))
    def test_recover_missing_and_rebuild(self):
        m1, s1 = coded(b"abcd", "obj", 1)
        m2, s2 = coded(b"wxyz", "obj", 2)
        _, other = coded(b"wxyz", "else", 2)
        candidates = [s1[0], flipped(s2[0]), None, "junk", s2[3], other[1], s2[3], s2[1], Dict(s2[2]), s2[0]]
        self.assertEqual(repair.recover(m2, candidates), {"payload": b"wxyz", "used": [0, 1], "skipped": 7})
        self.assertEqual(repair.recover(m2, tuple(s2[1:])), {"payload": b"wxyz", "used": [1, 2], "skipped": 0})
        self.assertEqual(repair.missing(m2, candidates), [2])
        self.assertEqual(repair.missing(m1, candidates), [1, 2, 3])
        self.assertEqual(repair.missing(m2, []), [0, 1, 2, 3])
        refused(self, "insufficient_shards", repair.recover, m1, candidates)
        refused(self, "insufficient_shards", repair.recover, m2, [s2[3], s2[3], s1[1]])
        for subset in combinations(range(4), 2):
            noisy = [s1[i] for i in subset] + [s2[i] for i in subset]
            self.assertEqual(repair.recover(m2, noisy), {"payload": b"wxyz", "used": list(subset), "skipped": 2})
            self.assertEqual(repair.recover(m1, noisy)["payload"], b"abcd")
        forged = contract.encode_manifest("obj", 2, 2, 4, 4, sha(b"zzzz"))
        fake = [wire_shard(forged, i, piece) for i, piece in enumerate(pieces(b"abcd", 2, 4))]
        refused(self, "digest_mismatch", repair.recover, forged, fake)
        self.assertEqual(repair.rebuild(m2, [s2[2], s2[3]], [1, 0]), [s2[0], s2[1]])
        self.assertEqual(repair.rebuild(m2, tuple(s2[2:]), (3,)), [s2[3]])
        self.assertEqual(repair.rebuild(m2, s2[1:] + s1, [3, 0, 2, 1]), s2)
        refused(self, "insufficient_shards", repair.rebuild, m2, [s2[0], s1[1]], [1])
        for call, extra in ((repair.recover, ()), (repair.missing, ()), (repair.rebuild, ([0],))):
            for bad in (None, Dict(m2), {**m2, "k": 5}, s2[0]):
                refused(self, "malformed_manifest", call, bad, s2, *extra)
            invalid(self, call, ((m2, None, *extra), (m2, List(s2), *extra), (m2, [None] * 257, *extra), (m2, s2[0], *extra)))
        invalid(self, repair.rebuild, ((m2, s2, []), (m2, s2, [0, 0]), (m2, s2, [4]), (m2, s2, [-1]), (m2, s2, [True]), (m2, s2, [Number(0)]), (m2, s2, List([0])), (m2, s2, [0, 1, 2, 3, 0]), (m2, s2, None)))
class ExampleTest(unittest.TestCase):
    def test_documented_example_end_to_end(self):
        enc = encoder.Encoder(2, 4)
        first = enc.put("photo", b"abcd")
        m = contract.encode_manifest("photo", 1, 2, 4, 4, contract.payload_digest(b"abcd"))
        s = [contract.encode_shard(m, i, piece) for i, piece in enumerate(contract.split(b"abcd", 2, 4))]
        self.assertEqual(first, {"manifest": m, "shards": s})
        nodes = ["n1", "n2", "n3", "n4", "n5"]
        place = placement.Placement(nodes)
        names = place.place(s)
        self.assertEqual((names, len(set(names))), (model_place(nodes, set(nodes), s), 4))
        place.fail(names[0])
        second = enc.put("photo", b"wxyz")
        m2 = second["manifest"]
        self.assertEqual(m2["generation"], 2)
        later = place.place(second["shards"])
        self.assertNotIn(names[0], later)
        place.revive(names[0])
        fetched = place.fetch("photo")
        self.assertIn(s[0], fetched)
        self.assertEqual(sorted(shard["index"] for shard in fetched if shard["generation"] == 2), [0, 1, 2, 3])
        refused(self, "mixed_generation", repair.reconstruct, place.fetch("photo"))
        self.assertEqual(repair.recover(m2, place.fetch("photo"))["payload"], b"wxyz")
        old = [shard for shard in fetched if shard["generation"] == 1]
        if len(old) < 2:
            refused(self, "insufficient_shards", repair.recover, m, place.fetch("photo"))
        else:
            self.assertEqual(repair.recover(m, place.fetch("photo"))["payload"], b"abcd")
class World:
    def __init__(self, seed):
        self.rng = random.Random(seed)
        self.k = self.rng.randint(1, 4)
        self.n = self.rng.randint(self.k, self.k + 3)
        self.nodes = [f"n{i}" for i in self.rng.sample(range(10), self.rng.randint(3, 7))]
        self.enc, self.place = encoder.Encoder(self.k, self.n), placement.Placement(self.nodes)
        self.up, self.held = set(self.nodes), {node: {} for node in self.nodes}
        self.latest, self.puts, self.lists = {}, {}, []
    def put_one(self):
        name = self.rng.choice(("alpha", "beta", "gamma"))
        payload = bytes(self.rng.randrange(256) for _ in range(self.rng.randrange(40)))
        generation = self.enc.generation(name) + 1
        wire, shards = coded(payload, name, generation, self.k, self.n)
        assert self.enc.put(name, payload) == {"manifest": wire, "shards": shards}
        assert self.enc.manifest(name) == wire and self.enc.generation(name) == generation
        self.puts[(name, generation)] = (wire, payload)
        self.lists.append(shards)
        self.place_list(shards)
    def place_list(self, shards):
        name, generation = shards[0]["object"], shards[0]["generation"]
        before = state(self.place, self.nodes)
        code = "stale_generation" if generation < self.latest.get(name, 0) else None if self.up else "capacity"
        chosen = outcome(self.place.place, shards)
        if code is not None:
            assert chosen == (ContractError, code) and state(self.place, self.nodes) == before, (chosen, code)
            return
        assert chosen == model_place(self.nodes, self.up, shards), chosen
        for node, shard in zip(chosen, shards):
            self.held[node][(name, shard["index"])] = shard
        self.latest[name] = max(self.latest.get(name, 0), generation)
    def fault_one(self):
        node, action = self.rng.choice(self.nodes), self.rng.choice(("fail", "revive", "wipe"))
        assert getattr(self.place, action)(node) is None
        {"fail": self.up.discard, "revive": self.up.add, "wipe": lambda node: self.held[node].clear()}[action](node)
    def check_fetch(self, name):
        expected = [self.held[node][key] for node in sorted(self.nodes) if node in self.up for key in sorted(self.held[node]) if key[0] == name]
        fetched = self.place.fetch(name)
        assert fetched == expected and self.place.latest(name) == self.latest[name]
        stored = sum(len(table) for table in self.held.values())
        assert self.place.snapshot() == {"nodes": len(self.nodes), "up": len(self.up), "objects": len(self.latest), "shards": stored}
        return fetched
    def noise(self, fetched):
        extra = [shard for shards in self.rng.sample(self.lists, min(3, len(self.lists))) for shard in shards[:2]]
        bad = [flipped(shard, self.rng.randrange(len(shard["data"]) // 2), self.rng.randrange(8)) for shard in self.rng.sample(extra + fetched, min(3, len(extra + fetched)))]
        candidates = [(shard, True) for shard in fetched + extra] + [(shard, False) for shard in bad]
        self.rng.shuffle(candidates)
        return candidates
    def check_recover(self, name, fetched):
        generation = self.rng.randint(1, self.enc.generation(name))
        wire, payload = self.puts[(name, generation)]
        candidates = self.noise(fetched)
        kept = []
        for shard, good in candidates:
            if good and {key: shard[key] for key in wire} == wire and shard["index"] not in kept:
                kept.append(shard["index"])
        values = [shard for shard, _ in candidates]
        assert repair.missing(wire, values) == [i for i in range(self.n) if i not in kept]
        expected = {"payload": payload, "used": sorted(kept)[:self.k], "skipped": len(values) - len(kept)}
        assert outcome(repair.recover, wire, values) == (expected if len(kept) >= self.k else (ContractError, "insufficient_shards"))
        if len(kept) < self.k:
            return
        lost = [i for i in range(self.n) if i not in kept]
        if lost and generation == self.enc.generation(name):
            rebuilt = repair.rebuild(wire, values, lost)
            assert rebuilt == [wire_shard(wire, i, pieces(payload, self.k, self.n)[i]) for i in lost]
            self.place_list(rebuilt)
    def check_reconstruct(self, fetched):
        code, seen = None, []
        for shard in fetched:
            if any(shard[key] != fetched[0][key] for key in ("generation", "k", "n", "size", "digest")):
                code = "mixed_generation"
            elif shard["index"] in seen:
                code = "duplicate_index"
            seen.append(shard["index"])
            if code is not None:
                break
        code = code or ("insufficient_shards" if len(seen) < self.k else None)
        expected = self.puts[(fetched[0]["object"], fetched[0]["generation"])][1] if code is None else (ContractError, code)
        assert outcome(repair.reconstruct, fetched) == expected, code
    def run(self):
        for _ in range(80):
            roll = self.rng.random()
            if roll < 0.35:
                self.put_one()
            elif roll < 0.6:
                self.fault_one()
            elif roll < 0.7 and self.lists:
                self.place_list(self.rng.choice(self.lists))
            for name in sorted(self.latest):
                self.check_reconstruct(self.check_fetch(name))
                self.check_recover(name, self.check_fetch(name))
class SimulationTest(unittest.TestCase):
    def test_seeded_faults_never_combine_generations_or_lose_exact_bytes(self):
        for seed in range(16):
            with self.subTest(seed=seed):
                World(seed).run()
if __name__ == "__main__":
    unittest.main()
'''
