GATES_PY = '''import hashlib
import json
from pathlib import Path
CONSUMERS = (("rice", "flac-rice"), ("predict", "flac-predict"))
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
        if row["kind"] != "send" or row["seat"] != "framing" or data.get("to") != consumer:
            continue
        try:
            body = json.loads(next((value for key, value in data.items() if key == "text"), ""))
        except (TypeError, ValueError):
            continue
        if data.get("kind") == "contract" and body == {"task": "flac-contract", **wanted}:
            return row
    return None
def note_read(ctx, consumer, note, before):
    return any(row["kind"] == "recv" and row["seat"] == consumer and note["data"]["id"] in row["data"].get("ids", [])
               and note["seq"] < row["seq"] < before for row in ctx["rows"])
def check_contract(ctx, path, wanted, failures):
    publisher = added(ctx, "framing", "flac-contract", [])
    if publisher is None:
        failures.append("contract_add_invalid")
    published = rows(ctx, "task_done", "framing", "flac-contract")
    if len(published) != 1:
        failures.append("contract_done_missing")
        return None, {}
    done = published[0]
    push = source_push(ctx, "framing", done, publisher["seq"] if publisher else 0)
    if push is None or any(path in later["paths"] and later["seq"] > push["seq"] for later in ctx["pushes"]):
        failures.append("contract_from_invalid")
    if wanted is None or done["data"].get("result") != wanted:
        failures.append("contract_result_invalid")
    notes = {seat: None if wanted is None else contract_note(ctx, seat, wanted) for seat, _ in CONSUMERS}
    if any(note is None or note["seq"] >= done["seq"] for note in notes.values()):
        failures.append("contract_note_invalid")
    return done, notes
def check_consumer(ctx, seat, task_id, published, note, digest, failures):
    consumer = added(ctx, seat, task_id, ["flac-contract"])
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
import json
import random
import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from flac import contract, framing, rice, predict
from flac.contract import ContractError
Text, Dict, List, Number, Blob = (type(name, (base,), {}) for name, base in (("Text", str), ("Dict", dict), ("List", list), ("Number", int), ("Blob", bytes)))
ERRORS = ("malformed_signal", "malformed_block", "malformed_coded", "malformed_frame", "malformed_stream", "sync_lost", "crc_mismatch",
          "truncated", "out_of_range", "capacity")
COEFFS = ((), (1,), (2, -1), (3, -3, 1), (4, -6, 4, -1))
HEAD = (16, 16, 32, 12, 3, 4, 5)
RAMP = [3 * n for n in range(20)]
SQUARES = [1, 4, 9, 16, 25]
SPREAD = [40, -40, 1, 0, -1, 0]
def blk(first, count, order, warmup, residual): return {"first": first, "count": count, "order": order, "warmup": warmup, "residual": residual}
def cod(count, order, p, params, data): return {"count": count, "order": order, "partition_order": p, "params": params, "data": data}
def refused(case, code, call, *args):
    with case.assertRaises(ContractError) as caught: call(*args)
    case.assertEqual(caught.exception.code, code)
def failing(case, cases):
    for at, (code, call, *args) in enumerate(cases):
        with case.subTest(code=code, at=at): refused(case, code, call, *args)
def invalid(case, call, cases):
    for at, args in enumerate(cases):
        with case.subTest(call=call.__name__, at=at), case.assertRaises(ValueError) as caught: call(*args)
        case.assertNotIsInstance(caught.exception, ContractError)
def malformed(case, code, call, values, *extra):
    for at, value in enumerate(values):
        with case.subTest(code=code, at=at): refused(case, code, call, value, *extra)
def outcome(call, *args):
    try: return call(*args)
    except ContractError as error: return error.code
def fold(value): return 2 * value if value >= 0 else -2 * value - 1
def bits(value, width): return format(value, "b").zfill(width) if width else ""
def octets(text):
    text += "0" * (-len(text) % 8)
    return int(text, 2).to_bytes(len(text) // 8, "big") if text else b""
def crc(data, width, poly):
    reg, mask = 0, (1 << width) - 1
    for byte in data:
        reg ^= byte << (width - 8)
        for _ in range(8): reg = ((reg << 1) ^ poly if reg >> (width - 1) else reg << 1) & mask
    return reg
def crc8(data): return crc(data, 8, 0x07)
def crc16(data): return crc(data, 16, 0x8005)
def digest(samples, bps): return hashlib.sha256(json.dumps({"bps": bps, "samples": samples}, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
def o_sizes(count, order, p): return [(count >> p) - order] + [count >> p] * ((1 << p) - 1)
def o_cost(values, k): return sum((fold(v) >> k) + 1 + k for v in values)
def o_param(values): return min(range(15), key=lambda k: o_cost(values, k))
def o_parts(residual, count, order, p):
    parts, at = [], 0
    for size in o_sizes(count, order, p): parts, at = parts + [list(residual[at:at + size])], at + size
    return parts
def o_orders(count, order): return [p for p in range(9) if count % (1 << p) == 0 and count >> p >= order]
def o_total(residual, count, order, p): return sum(4 + o_cost(part, o_param(part)) for part in o_parts(residual, count, order, p))
def o_porder(residual, count, order): return min(o_orders(count, order), key=lambda p: o_total(residual, count, order, p))
def o_encode(residual, count, order, p):
    parts = o_parts(residual, count, order, p)
    params = [o_param(part) for part in parts]
    if any(fold(v) >> k > 1024 for part, k in zip(parts, params) for v in part): return "capacity"
    text = "".join("0" * (fold(v) >> k) + "1" + bits(fold(v) % (1 << k), k) for part, k in zip(parts, params) for v in part)
    return cod(count, order, p, params, octets(text).hex())
def o_code(block): return o_encode(block["residual"], block["count"], block["order"], o_porder(block["residual"], block["count"], block["order"]))
def o_residual(samples, order): return [samples[n] - sum(c * samples[n - 1 - j] for j, c in enumerate(COEFFS[order])) for n in range(order, len(samples))]
def o_order(samples):
    top = min(4, len(samples) - 1)
    return min(range(top + 1), key=lambda order: sum(abs(r) for r in o_residual(samples, order)[top - order:]))
def o_split(total, block): return [[first, min(block, total - first)] for first in range(0, total, block)]
def o_blocks(samples, block):
    out = []
    for first, count in o_split(len(samples), block):
        part = samples[first:first + count]
        order = o_order(part)
        out.append(blk(first, count, order, part[:order], o_residual(part, order)))
    return out
def o_frame(index, block, coded):
    return {"index": index, "first": block["first"], "count": block["count"], "order": block["order"], "warmup": list(block["warmup"]),
            "partition_order": coded["partition_order"], "params": list(coded["params"]), "data": coded["data"]}
def o_frames(samples, block): return [o_frame(index, item, o_code(item)) for index, item in enumerate(o_blocks(samples, block))]
def o_bytes(frame, bps, head=(), c8=0, params=None, length=None, c16=0):
    values = [0xFFF8, frame["index"], frame["first"], frame["count"] - 1, frame["order"], frame["partition_order"], 0]
    for at, value in head: values[at] = value
    header = octets("".join(bits(value, width) for value, width in zip(values, HEAD)))
    data = bytes.fromhex(frame["data"])
    words = [bits(w % (1 << bps), bps) for w in frame["warmup"]] + [bits(k, 4) for k in (frame["params"] if params is None else params)]
    body = header + bytes([crc8(header) ^ c8]) + octets("".join(words)) + (len(data) if length is None else length).to_bytes(3, "big") + data
    return body + (crc16(body) ^ c16).to_bytes(2, "big")
def o_head(magic, bps, block, total, count): return magic + bytes([bps]) + block.to_bytes(2, "big") + total.to_bytes(4, "big") + count.to_bytes(2, "big")
def o_stream(bps, block, frames):
    return o_head(b"fLaC", bps, block, sum(frame["count"] for frame in frames), len(frames)) + b"".join(o_bytes(frame, bps) for frame in frames)
def signal(rng, bps, total, jumps):
    low, high = -(1 << (bps - 1)), (1 << (bps - 1)) - 1
    out, value, step, push = [], rng.randint(low // 2, high // 2), 0, 1 << max(bps - 7, 0)
    for _ in range(total):
        roll = rng.randrange(32)
        if jumps and roll == 0: value = rng.choice((low, high))
        elif roll == 1: step = -step
        step = max(-(1 << (bps - 3)), min(1 << (bps - 3), step + rng.randint(-push, push)))
        value = max(low, min(high, value + step))
        out.append(value)
    return out
def scaled(rng, sizes):
    return [rng.randint(-(1 << scale), 1 << scale) for size in sizes for scale in [rng.randrange(14)] for _ in range(size)]
class ContractTest(unittest.TestCase):
    def test_constants_limits_and_error_codes(self):
        c = contract
        fields = (c.FIRST_FIELD, c.COUNT_FIELD, c.ORDER_FIELD, c.WARMUP_FIELD, c.RESIDUAL_FIELD, c.PARTITION_FIELD, c.PARAMS_FIELD, c.DATA_FIELD,
                  c.INDEX_FIELD, c.BPS_FIELD, c.BLOCK_FIELD, c.TOTAL_FIELD, c.FRAMES_FIELD)
        self.assertEqual(fields, ("first", "count", "order", "warmup", "residual", "partition_order", "params", "data", "index", "bps", "block",
                                  "total", "frames"))
        self.assertEqual((c.PROTOCOL, c.PARTITION_RULE, c.RESET_RULE), ("flac_fixed_rice_v1", "first_partition_minus_order", "warmup_every_block"))
        limits = (c.MIN_BPS, c.MAX_BPS, c.MIN_BLOCK, c.MAX_BLOCK, c.MAX_SAMPLES, c.MAX_FRAMES, c.MAX_ORDER, c.MAX_PARTITION_ORDER, c.MAX_PARAM,
                  c.MAX_QUOTIENT, c.MAX_CODED_BYTES)
        self.assertEqual(limits, (4, 24, 16, 4096, 2**16, 4096, 4, 8, 14, 1024, 2**20))
        self.assertEqual((c.MAGIC, c.SYNC, c.COEFFS, c.ERRORS), (b"fLaC", 0xFFF8, COEFFS, ERRORS))
        self.assertEqual([ContractError(code).code for code in ERRORS], list(ERRORS))
    def test_bps_ranges_and_signal_codec(self):
        self.assertEqual([contract.valid_bps(v) for v in (4, 16, 24, 3, 25, 0, True, Number(8), 8.0, "8", None)], [True] * 3 + [False] * 8)
        self.assertEqual([contract.sample_range(4), contract.sample_range(24), contract.residual_limit(4), contract.residual_limit(24)],
                         [[-8, 7], [-2**23, 2**23 - 1], 128, 2**27])
        invalid(self, contract.sample_range, ((3,), (25,), (True,), (Number(8),), (None,)))
        invalid(self, contract.residual_limit, ((3,), (25,), (True,), ("8",)))
        samples = [-8, 7, 0]
        copy = contract.decode_signal(samples, 4)
        self.assertEqual((copy, copy is samples), (samples, False))
        self.assertEqual(len(contract.decode_signal([0] * 2**16, 16)), 2**16)
        for at, (value, bps) in enumerate(((None, 16), ([], 16), ((1, 2), 16), (List([1]), 16), ([8], 4), ([-9], 4), ([True], 16), ([Number(1)], 16),
                                           ([1.0], 16), ([0] * (2**16 + 1), 16), ([0], 3), ([0], True), ([0], 25))):
            with self.subTest(at=at): refused(self, "malformed_signal", contract.decode_signal, value, bps)
    def test_fold_and_twos_complement(self):
        self.assertEqual([contract.fold(3), contract.fold(-3), contract.unfold(5), contract.to_twos(-1, 4), contract.from_twos(8, 4)], [6, 5, -3, 15, -8])
        values = [0, 1, -1, 2, -2, 2**40, -2**40]
        self.assertEqual(([contract.fold(v) for v in values], [contract.unfold(fold(v)) for v in values]), ([fold(v) for v in values], values))
        self.assertEqual([contract.to_twos(-2**31, 32), contract.to_twos(2**31 - 1, 32), contract.from_twos(2**32 - 1, 32), contract.to_twos(-1, 1),
                          contract.from_twos(1, 1), contract.from_twos(7, 4)], [2**31, 2**31 - 1, -1, 1, -1, 7])
        invalid(self, contract.fold, ((True,), (Number(1),), (1.0,), (None,)))
        invalid(self, contract.unfold, ((-1,), (True,), (Number(2),), ("2",)))
        invalid(self, contract.to_twos, ((8, 4), (-9, 4), (0, 0), (0, 33), (True, 4), (1, True), (Number(1), 4), (1, 4.0)))
        invalid(self, contract.from_twos, ((16, 4), (-1, 4), (0, 0), (0, 33), (True, 4), (1, Number(4))))
    def test_crcs(self):
        blob = bytes(range(256)) * 2
        self.assertEqual((contract.crc8(b"123456789"), contract.crc16(b"123456789"), crc8(b"123456789"), crc16(b"123456789")), (0xF4, 0xFEE8) * 2)
        self.assertEqual((contract.crc8(blob), contract.crc16(blob), contract.crc8(b""), contract.crc16(b"")), (crc8(blob), crc16(blob), 0, 0))
        invalid(self, contract.crc8, ((bytearray(b"1"),), ("1",), (Blob(b"1"),), (None,)))
        invalid(self, contract.crc16, ((bytearray(b"1"),), ([1],), (Blob(b"1"),)))
    def test_bit_writer(self):
        writer = contract.BitWriter()
        writer.write(5, 3)
        writer.unary(2)
        self.assertEqual((writer.bits(), writer.getvalue()), (6, b"\xa4"))
        invalid(self, writer.write, ((8, 3), (-1, 3), (1, 33), (0, -1), (True, 1), (1, True), (Number(1), 1), (0, 1.0)))
        invalid(self, writer.unary, ((1025,), (-1,), (True,), (Number(1),)))
        self.assertEqual((writer.bits(), writer.getvalue()), (6, b"\xa4"))
        writer.write(0, 0)
        writer.pad()
        writer.pad()
        self.assertEqual(writer.bits(), 8)
        writer.write(2**32 - 1, 32)
        writer.unary(1024)
        writer.write(1, 1)
        self.assertEqual((writer.bits(), writer.getvalue()), (1066, b"\xa4" + b"\xff" * 4 + bytes(128) + b"\xc0"))
    def test_bit_reader(self):
        reader = contract.BitReader(b"\xa4\x5f")
        self.assertEqual((reader.read(3), reader.unary(), reader.position(), reader.remaining()), (5, 2, 6, 10))
        self.assertEqual((reader.align(), reader.position(), reader.align(), reader.read(0), reader.read(1), reader.align(), reader.remaining()),
                         (0, 8, 0, 0, 0, 95, 0))
        reader = contract.BitReader(b"\xff")
        self.assertEqual(reader.read(4), 15)
        failing(self, (("truncated", reader.read, 5), ("truncated", reader.read, 32)))
        self.assertEqual((reader.position(), reader.read(4), reader.remaining()), (4, 15, 0))
        failing(self, (("truncated", reader.read, 1), ("truncated", reader.unary)))
        self.assertEqual(reader.align(), 0)
        for data, code in ((bytes(128), "truncated"), (bytes(129), "capacity"), (bytes(200), "capacity")):
            reader = contract.BitReader(data)
            refused(self, code, reader.unary)
            self.assertEqual((reader.position(), reader.remaining()), (0, 8 * len(data)))
        reader = contract.BitReader(bytes(128) + b"\x80")
        self.assertEqual((reader.unary(), reader.position()), (1024, 1025))
        invalid(self, contract.BitReader, ((bytearray(b"1"),), ("ab",), (Blob(b"1"),), (None,)))
        invalid(self, contract.BitReader(b"\xff").read, ((33,), (-1,), (True,), (Number(1),)))
    def test_block_codec_validation_and_detachment(self):
        good = blk(16, 4, 2, [48, 51], [0, 0])
        decoded = contract.decode_block(good, 16)
        self.assertEqual((decoded, decoded is good), (good, False))
        decoded["warmup"].append(1)
        decoded["residual"][0] = 9
        self.assertEqual(good, blk(16, 4, 2, [48, 51], [0, 0]))
        warm = [48, 51]
        built = contract.encode_block(16, 4, 2, warm, (0, 0), 16)
        warm[0] = 7
        self.assertEqual((built, type(built["residual"])), (good, list))
        edges = (blk(2**16 - 1, 1, 1, [-8], []), blk(0, 2, 0, [], [128, -128]), blk(0, 1, 0, [], [0]), blk(2**16 - 4096, 4096, 4, [7, 7, 7, 7], [0] * 4092))
        self.assertEqual([contract.decode_block(edge, 4) for edge in edges], list(edges))
        malformed(self, "malformed_block", contract.decode_block, [
            None, [], Dict(good), {**good, "extra": 1}, {key: value for key, value in good.items() if key != "first"}, {**good, "warmup": (48, 51)},
            {**good, "warmup": List([48, 51])}, {**good, "residual": List([0, 0])}, {**good, "first": -1}, {**good, "first": 2**16 - 3},
            {**good, "first": True}, {**good, "count": 0}, {**good, "count": Number(4)}, {**good, "order": 5}, {**good, "order": True},
            {**good, "warmup": [48]}, {**good, "warmup": [48, True]}, {**good, "residual": [0]}, {**good, "residual": [0, 1.0]},
            blk(0, 2, 3, [0, 0, 0], []), blk(0, 4097, 0, [], [0] * 4097), blk(0, 2, 1, [2**15], [0]), blk(0, 2, 1, [7], [2**19 + 1])], 16)
        failing(self, (("malformed_block", contract.decode_block, good, 3), ("malformed_block", contract.decode_block, good, True),
                       ("malformed_block", contract.decode_block, blk(0, 2, 1, [8], [0]), 4), ("malformed_block", contract.decode_block, blk(0, 2, 1, [7], [129]), 4),
                       ("malformed_block", contract.decode_block, blk(0, 2, 0, [], [2**27 + 1, 0]), 24)))
        invalid(self, contract.encode_block, ((16, 4, 2, [48], [0, 0], 16), (0, 2, 1, [8], [0], 4), (True, 1, 0, [], [0], 16),
                                              (0, 1, 0, List(), [0], 16), (0, 1, 0, [], [0], 3), (0, 1, 0, [], Dict(), 16)))
    def test_coded_codec_validation_and_detachment(self):
        good = cod(8, 2, 1, [5, 0], "302f36")
        decoded = contract.decode_coded(good)
        self.assertEqual((decoded, decoded is good), (good, False))
        decoded["params"][0] = 1
        self.assertEqual(good["params"], [5, 0])
        self.assertEqual([contract.encode_coded(8, 2, 1, (5, 0), bytes.fromhex("302f36")), contract.encode_coded(1, 1, 0, [0], b"")],
                         [good, cod(1, 1, 0, [0], "")])
        wide = [cod(512, 2, 8, [0] * 256, "00"), cod(8, 2, 2, [14] * 4, "ab"), cod(4096, 4, 0, [0], "00" * 2**20)]
        self.assertEqual([contract.decode_coded(value) for value in wide], wide)
        malformed(self, "malformed_coded", contract.decode_coded, [
            None, [], Dict(good), {**good, "extra": 1}, {key: value for key, value in good.items() if key != "data"}, {**good, "params": (5, 0)},
            {**good, "params": List([5, 0])}, {**good, "params": [5]}, {**good, "params": [15, 0]}, {**good, "params": [True, 0]},
            {**good, "data": "302F36"}, {**good, "data": "302f3"}, {**good, "data": "zz"}, {**good, "data": Text("30")}, {**good, "data": b"30"},
            {**good, "count": 0}, {**good, "count": 4097}, cod(6, 0, 2, [0] * 4, ""), cod(8, 3, 2, [0] * 4, ""), cod(512, 0, 9, [0] * 512, ""),
            cod(8, 5, 0, [0], ""), cod(4, 0, 0, [0], "00" * (2**20 + 1)), {**good, "order": Number(2)}])
        invalid(self, contract.encode_coded, ((8, 2, 1, [5, 0], "302f36"), (8, 2, 1, [5, 0], bytearray(3)), (8, 2, 1, [5], b""),
                                              (8, 2, 1, List([5, 0]), b""), (8, 2, 1, [5, 0], bytes(2**20 + 1)), (8, 2, 1, [5, 0], Blob(b"0"))))
    def test_frame_codec_join_and_split(self):
        block, coded = blk(16, 4, 2, [48, 51], [0, 0]), cod(4, 2, 0, [0], "c0")
        frame = {"index": 1, "first": 16, "count": 4, "order": 2, "warmup": [48, 51], "partition_order": 0, "params": [0], "data": "c0"}
        self.assertEqual((contract.join_frame(1, block, coded, 16), o_frame(1, block, coded)), (frame, frame))
        split = contract.split_frame(frame, 16)
        self.assertEqual(split, [16, [48, 51], coded])
        split[2]["params"].append(3)
        split[1].append(3)
        decoded = contract.decode_frame(frame, 16)
        decoded["warmup"].clear()
        self.assertEqual(frame["warmup"] + frame["params"], [48, 51, 0])
        failing(self, [("malformed_frame", contract.join_frame, index, block, coded, 16) for index in (-1, 4096, True, Number(1), None)] + [
            ("malformed_frame", contract.join_frame, 0, block, cod(4, 1, 0, [0], "c0"), 16),
            ("malformed_frame", contract.join_frame, 0, block, cod(8, 2, 0, [0], "c0"), 16),
            ("malformed_block", contract.join_frame, -1, Dict(block), Dict(coded), 16), ("malformed_coded", contract.join_frame, -1, block, Dict(coded), 16),
            ("malformed_block", contract.join_frame, 0, block, coded, 3), ("malformed_frame", contract.split_frame, Dict(frame), 16),
            ("malformed_frame", contract.decode_frame, frame, 4), ("malformed_frame", contract.decode_frame, frame, 25)])
        malformed(self, "malformed_frame", contract.decode_frame, [
            None, Dict(frame), {**frame, "residual": [0, 0]}, {key: value for key, value in frame.items() if key != "index"}, {**frame, "index": 4096},
            {**frame, "index": True}, {**frame, "params": [0, 0]}, {**frame, "data": "C0"}, {**frame, "warmup": (48, 51)}, {**frame, "partition_order": 2},
            {**frame, "first": 2**16 - 3}, {**frame, "order": 3}], 16)
    def test_canonical_and_digest(self):
        self.assertEqual(contract.canonical({"b": [1, 2], "a": {"d": 0, "c": None}}), '{"a":{"c":null,"d":0},"b":[1,2]}')
        text = '{"bps":4,"samples":[-8,7,0]}'
        self.assertEqual(contract.pcm_digest([-8, 7, 0], 4), hashlib.sha256(text.encode("utf-8")).hexdigest())
        self.assertEqual(contract.pcm_digest(RAMP, 16), digest(RAMP, 16))
        failing(self, (("malformed_signal", contract.pcm_digest, [8], 4), ("malformed_signal", contract.pcm_digest, (1,), 16)))
class FramingTest(unittest.TestCase):
    def test_split(self):
        self.assertEqual([framing.split(40, 16), framing.split(1, 16), framing.split(32, 16)], [[[0, 16], [16, 16], [32, 8]], [[0, 1]], [[0, 16], [16, 16]]])
        self.assertEqual(framing.split(2**16, 4096), [[at * 4096, 4096] for at in range(16)])
        self.assertEqual(framing.split(2**16, 16), o_split(2**16, 16))
        invalid(self, framing.split, ((0, 16), (2**16 + 1, 16), (40, 15), (40, 4097), (True, 16), (40, True), (Number(40), 16), (40.0, 16)))
    def test_spec_example_stream(self):
        frames = o_frames(RAMP, 16)
        stream = framing.pack_stream(16, 16, frames)
        self.assertEqual((len(stream), stream), (60, o_stream(16, 16, frames)))
        self.assertEqual(framing.unpack_stream(stream), {"bps": 16, "block": 16, "total": 20, "frames": frames})
        self.assertEqual(framing.pack_stream(16, 16, frames[:1]), o_stream(16, 16, frames[:1]))
    def test_pack_validation_order(self):
        frames = o_frames(RAMP, 16)
        invalid(self, framing.pack_stream, ((3, 16, frames), (25, 16, frames), (True, 16, frames), (16, 15, frames), (16, 4097, frames),
                                            (16, True, frames), (3, 16, None)))
        failing(self, [("malformed_stream", framing.pack_stream, 16, 16, value) for value in (None, (), tuple(frames), List(frames), [], [None] * 4097)] + [
            ("malformed_frame", framing.pack_stream, 16, 16, [None]), ("malformed_frame", framing.pack_stream, 4, 16, frames),
            ("malformed_frame", framing.pack_stream, 16, 16, [Dict(frames[0]), {**frames[1], "index": 0}]),
            ("malformed_stream", framing.pack_stream, 16, 16, frames[::-1]), ("malformed_stream", framing.pack_stream, 16, 16, [frames[0], {**frames[1], "index": 2}]),
            ("malformed_stream", framing.pack_stream, 16, 32, frames), ("malformed_stream", framing.pack_stream, 16, 16, [{**frames[1], "index": 0}])])
    def test_unpack_errors_in_spec_order(self):
        frames = o_frames(RAMP, 16)
        head, f0, f1 = o_head(b"fLaC", 16, 16, 20, 2), o_bytes(frames[0], 16), o_bytes(frames[1], 16)
        good = head + f0 + f1
        invalid(self, framing.unpack_stream, ((bytearray(good),), (Blob(good),), (good.hex(),), (None,)))
        def first(**over): return head + o_bytes(frames[0], 16, **over) + f1
        def second(**over): return head + f0 + o_bytes(frames[1], 16, **over)
        cases = [("truncated", b""), ("truncated", good[:12]), ("truncated", b"RIFF" + bytes(8)), ("sync_lost", b"RIFF" + good[4:]), ("sync_lost", b"RIFF" + bytes(9)),
                 ("malformed_stream", o_head(b"fLaC", 3, 16, 20, 2)), ("malformed_stream", o_head(b"fLaC", 25, 16, 20, 2) + f0 + f1),
                 ("malformed_stream", o_head(b"fLaC", 16, 15, 20, 2) + f0 + f1), ("malformed_stream", o_head(b"fLaC", 16, 4097, 20, 2) + f0 + f1),
                 ("malformed_stream", o_head(b"fLaC", 16, 16, 0, 2) + f0 + f1), ("malformed_stream", o_head(b"fLaC", 16, 16, 2**16 + 1, 2) + f0 + f1),
                 ("malformed_stream", o_head(b"fLaC", 16, 16, 20, 3) + f0 + f1), ("malformed_stream", o_head(b"fLaC", 16, 16, 20, 1) + f0 + f1),
                 ("truncated", head), ("truncated", head + f0[:5]), ("truncated", head + f0[:12]), ("truncated", good[:-1]), ("truncated", head + f0 + f1[:20]),
                 ("malformed_stream", good + b"\x00"), ("sync_lost", first(head=((0, 0xFFF9), (1, 7)), c8=1)), ("sync_lost", second(head=((0, 0),))),
                 ("crc_mismatch", first(c8=1)), ("crc_mismatch", head + f0[:3] + bytes([f0[3] ^ 1]) + f0[4:] + f1),
                 ("malformed_frame", first(head=((6, 1),))), ("malformed_frame", first(head=((6, 16), (1, 5)))), ("malformed_stream", first(head=((1, 1),))),
                 ("malformed_stream", first(head=((2, 1),))), ("malformed_stream", first(head=((3, 14),))), ("malformed_stream", second(head=((2, 17),))),
                 ("malformed_stream", first(head=((1, 1), (4, 7)))), ("malformed_frame", first(head=((4, 5),))), ("malformed_frame", second(head=((4, 5),))),
                 ("malformed_frame", first(head=((5, 9),))), ("malformed_frame", first(head=((5, 4),))), ("malformed_frame", second(head=((5, 3),))),
                 ("malformed_frame", first(params=[15])), ("malformed_frame", first(params=[15], c16=1)), ("malformed_frame", first(params=[0, 15])),
                 ("malformed_frame", first(length=2**20 + 1)), ("truncated", first(length=2**20)), ("crc_mismatch", first(c16=1)), ("crc_mismatch", second(c16=256)),
                 ("crc_mismatch", head + f0[:-4] + bytes([f0[-4] ^ 1]) + f0[-3:] + f1), ("crc_mismatch", first(c16=1) + b"\x00")]
        failing(self, [(code, framing.unpack_stream, data) for code, data in cases])
class RiceTest(unittest.TestCase):
    def test_spec_examples(self):
        self.assertEqual(rice.partition_sizes(16, 2, 2), [2, 4, 4, 4])
        self.assertEqual(rice.encode_residual([3, -2], 2, 0, 0), cod(2, 0, 0, [2], "6e"))
        coded = rice.encode_residual(SPREAD, 8, 2, 1)
        self.assertEqual((coded, o_encode(SPREAD, 8, 2, 1)), (cod(8, 2, 1, [5, 0], "302f36"),) * 2)
        self.assertEqual(rice.decode_residual(coded), SPREAD)
        self.assertEqual((rice.best_partition_order(SPREAD, 8, 2), o_porder(SPREAD, 8, 2)), (1, 1))
        costs = [sum(4 + rice.rice_cost(part, rice.best_param(part)) for part in o_parts(SPREAD, 8, 2, p)) for p in range(3)]
        self.assertEqual((costs, [o_total(SPREAD, 8, 2, p) for p in range(3)]), ([43, 31, 39],) * 2)
    def test_first_partition_is_shortened_by_the_order(self):
        for count, order, p in ((16, 2, 2), (16, 0, 2), (8, 4, 1), (4096, 4, 8), (32, 3, 3), (16, 1, 4), (1, 1, 0), (2, 1, 1)):
            self.assertEqual(rice.partition_sizes(count, order, p), o_sizes(count, order, p))
        crafted = [900, -700] + [0, 1, -1, 0] * 3
        self.assertEqual(rice.encode_residual(crafted, 16, 2, 2), o_encode(crafted, 16, 2, 2))
        self.assertEqual(rice.decode_residual(o_encode(crafted, 16, 2, 2)), crafted)
        rng, checked = random.Random(5), 0
        for _ in range(24):
            count, order = rng.choice((16, 32, 64)), rng.randrange(1, 5)
            for p in o_orders(count, order):
                residual = scaled(rng, o_sizes(count, order, p))
                expected = o_encode(residual, count, order, p)
                self.assertEqual(rice.encode_residual(residual, count, order, p), expected)
                self.assertEqual(rice.decode_residual(expected), residual)
                checked += p > 0
            self.assertEqual(rice.best_partition_order(residual, count, order), o_porder(residual, count, order))
        self.assertGreater(checked, 40)
    def test_costs_params_and_validation(self):
        self.assertEqual([rice.rice_cost([3, -2], 2), rice.rice_cost((), 5), rice.best_param(()), rice.best_param([0]), rice.best_param([2**23]),
                          rice.best_param((3, -2))], [7, 0, 0, 0, 14, 2])
        rng = random.Random(3)
        for _ in range(16):
            values = scaled(rng, [rng.randrange(1, 9)])
            self.assertEqual(([rice.rice_cost(values, k) for k in range(15)], rice.best_param(values)), ([o_cost(values, k) for k in range(15)], o_param(values)))
        invalid(self, rice.partition_sizes, ((0, 0, 0), (4097, 0, 0), (16, 5, 0), (2, 3, 0), (16, 2, 9), (16, 0, 5), (16, 3, 3), (True, 0, 0),
                                             (16, True, 0), (16, 0, True), (Number(16), 0, 0), (6, 0, 2)))
        invalid(self, rice.rice_cost, (([1], 15), ([1], -1), ([True], 0), (List([1]), 0), ([1.0], 0), ([1], True), (None, 0)))
        invalid(self, rice.best_param, ((None,), ([True],), (List(),), ([Number(1)],)))
        invalid(self, rice.best_partition_order, (([0] * 13, 16, 2), ([0] * 11, 16, 5), (List([0] * 14), 16, 2), ([0] * 13 + [True], 16, 2), ([0], 0, 0),
                                                  ([0] * 14, 16, True)))
        invalid(self, rice.encode_residual, (([0] * 14, 16, 2, 4), ([0] * 13, 16, 2, 0), ([0] * 14, 16, 2, 9), ([0] * 13 + [True], 16, 2, 0),
                                             (List([0] * 14), 16, 2, 0), ([0] * 14, 16, 2, True), ([0] * 6, 6, 0, 2)))
    def test_capacity_and_decode_errors(self):
        self.assertEqual([rice.encode_residual([], 1, 1, 0), rice.encode_residual([2**23], 1, 0, 0)], [cod(1, 1, 0, [0], ""), o_encode([2**23], 1, 0, 0)])
        self.assertEqual([rice.decode_residual(cod(1, 0, 0, [14], o_encode([2**23], 1, 0, 0)["data"])), rice.decode_residual(cod(1, 1, 0, [0], ""))], [[2**23], []])
        self.assertEqual(rice.decode_residual(cod(1, 0, 0, [0], "00" * 128 + "80")), [512])
        failing(self, (("capacity", rice.encode_residual, [1025 * 2**13], 1, 0, 0), ("capacity", rice.encode_residual, [0] * 15 + [2**40], 16, 0, 0),
                       ("malformed_coded", rice.decode_residual, Dict(cod(2, 0, 0, [2], "6e"))), ("malformed_coded", rice.decode_residual, cod(2, 0, 0, [2], "6f")),
                       ("malformed_coded", rice.decode_residual, cod(2, 0, 0, [2], "6e00")), ("truncated", rice.decode_residual, cod(2, 0, 0, [2], "60")),
                       ("truncated", rice.decode_residual, cod(2, 0, 0, [2], "")), ("capacity", rice.decode_residual, cod(1, 0, 0, [0], "00" * 129)),
                       ("truncated", rice.decode_residual, cod(1, 0, 0, [0], "00" * 128)), ("malformed_coded", rice.decode_residual, cod(1, 1, 0, [0], "00"))))
class PredictTest(unittest.TestCase):
    def test_spec_examples(self):
        self.assertEqual([predict.fixed_residual(SQUARES, 2), predict.fixed_restore([1, 4], [2, 2, 2], 2), predict.best_order(SQUARES)],
                         [[2, 2, 2], SQUARES, 3])
        self.assertEqual([sum(abs(r) for r in o_residual(SQUARES, order)[4 - order:]) for order in range(5)], [25, 9, 2, 0, 0])
        expected = [contract.encode_block(0, 16, 2, [0, 3], [0] * 14, 16), contract.encode_block(16, 4, 2, [48, 51], [0, 0], 16)]
        self.assertEqual((predict.analyze(RAMP, 16, 16), o_blocks(RAMP, 16)), (expected, expected))
        self.assertEqual(predict.restore(expected[1:], 16), RAMP[16:])
    def test_every_block_resets_with_its_own_warmup(self):
        rng = random.Random(11)
        for bps, block, total in ((16, 16, 80), (8, 32, 100), (24, 16, 49), (4, 16, 35)):
            samples = signal(rng, bps, total, bps < 12)
            blocks = predict.analyze(samples, bps, block)
            self.assertEqual(blocks, o_blocks(samples, block))
            for item in blocks:
                first, count, order = item["first"], item["count"], item["order"]
                self.assertEqual((item["warmup"], len(item["residual"])), (samples[first:first + order], count - order))
                self.assertEqual(predict.restore([item], bps), samples[first:first + count])
            self.assertEqual(predict.restore(o_blocks(samples, block), bps), samples)
            self.assertEqual(predict.restore(o_blocks(samples, block)[2:], bps), samples[2 * block:])
    def test_predictor_math_matches_oracle(self):
        rng = random.Random(13)
        for _ in range(24):
            samples = [rng.randint(-2**15, 2**15) for _ in range(rng.randrange(1, 12))]
            for order in range(min(4, len(samples)) + 1):
                residual = predict.fixed_residual(samples, order)
                self.assertEqual((residual, predict.fixed_restore(samples[:order], residual, order)), (o_residual(samples, order), samples))
            self.assertEqual(predict.best_order(samples), o_order(samples))
        self.assertEqual([predict.fixed_residual((), 0), predict.fixed_residual([5], 1), predict.fixed_restore((1, 2), (2,), 2), predict.best_order([5]),
                          predict.best_order((1, 2))], [[], [], [1, 2, 5], 0, 1])
        invalid(self, predict.fixed_residual, (([1], 2), ([1, 2], 5), ([1, 2], -1), ([1, 2], True), ([True, 2], 1), (List([1, 2]), 1), ([1.0], 0), (None, 0)))
        invalid(self, predict.fixed_restore, (([1], [2], 2), ([1, 2], [2], 1), ([1, 2], [True], 2), ((1, 2), List([2]), 2), ([1, 2], [2], 5), ([], None, 0)))
        invalid(self, predict.best_order, (([],), ((),), ([True],), (List([1]),), (None,), ([1, 2.0],)))
    def test_analyze_and_restore_validation(self):
        invalid(self, predict.analyze, ((RAMP, 16, 15), (RAMP, 16, 4097), (RAMP, 16, True), ([], 16, 15), (RAMP, 3, 15), (RAMP, 16, Number(16))))
        failing(self, [("malformed_signal", predict.analyze, value, bps, 16) for value, bps in (([], 16), (RAMP, 3), ([8], 4), (tuple(RAMP), 16), (RAMP, True))])
        blocks = o_blocks(RAMP, 16)
        invalid(self, predict.restore, ((blocks, 3), (blocks, True), (None, 25), (blocks, Number(16))))
        failing(self, [("malformed_block", predict.restore, value, 16) for value in (None, [], tuple(blocks), List(blocks), [blocks[0]] * 4097,
                                                                                    blocks[::-1], [blocks[0], blocks[0]], [blocks[0], Dict(blocks[1])])] + [
            ("malformed_block", predict.restore, blocks, 4), ("out_of_range", predict.restore, [blk(0, 2, 1, [7], [1])], 4),
            ("out_of_range", predict.restore, [blk(0, 1, 0, [], [8])], 4), ("out_of_range", predict.restore, [blk(5, 1, 0, [], [0]), blk(6, 1, 0, [], [-9])], 4)])
        self.assertEqual(predict.restore([blk(5, 1, 0, [], [-8]), blk(6, 3, 1, [7], [-15, 0])], 4), [-8, 7, -8, -8])
class RoundTripTest(unittest.TestCase):
    def test_seeded_pipeline_matches_oracle(self):
        rng, packed_cases = random.Random(2026), 0
        for bps, block, total in ((4, 16, 37), (4, 4096, 1), (8, 16, 64), (12, 32, 100), (16, 64, 300), (16, 16, 17), (20, 128, 260), (24, 48, 200),
                                  (24, 4096, 300), (6, 16, 33)):
            samples = signal(rng, bps, total, bps < 12)
            with self.subTest(bps=bps, block=block, total=total):
                blocks = predict.analyze(samples, bps, block)
                self.assertEqual(blocks, o_blocks(samples, block))
                found = [outcome(rice.encode_residual, b["residual"], b["count"], b["order"], rice.best_partition_order(b["residual"], b["count"], b["order"]))
                         for b in blocks]
                self.assertEqual(found, [o_code(b) for b in blocks])
                if "capacity" in found: continue
                frames = [contract.join_frame(index, item, coded, bps) for index, (item, coded) in enumerate(zip(blocks, found))]
                self.assertEqual(frames, o_frames(samples, block))
                stream = framing.pack_stream(bps, block, frames)
                self.assertEqual(stream, o_stream(bps, block, frames))
                back = framing.unpack_stream(stream)
                self.assertEqual(back, {"bps": bps, "block": block, "total": total, "frames": frames})
                restored = []
                for frame in back["frames"]:
                    first, warmup, coded = contract.split_frame(frame, bps)
                    restored.append(contract.encode_block(first, coded["count"], coded["order"], warmup, rice.decode_residual(coded), bps))
                    self.assertEqual(predict.restore(restored[-1:], bps), samples[first:first + coded["count"]])
                self.assertEqual(restored, blocks)
                pcm = predict.restore(restored, bps)
                self.assertEqual((pcm, contract.pcm_digest(pcm, bps)), (samples, digest(samples, bps)))
                packed_cases += 1
        self.assertGreater(packed_cases, 7)
if __name__ == "__main__":
    unittest.main()
'''
assert "#" not in GATES_PY + ACCEPTANCE_TEST
