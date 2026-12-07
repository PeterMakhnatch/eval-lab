GATES_PY = '''import hashlib
import json
from pathlib import Path
CONSUMERS = (("overlap", "reasm-overlap"), ("window", "reasm-window"))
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
        if row["kind"] != "send" or row["seat"] != "order" or data.get("to") != consumer:
            continue
        try:
            body = json.loads(next((value for key, value in data.items() if key == "text"), ""))
        except (TypeError, ValueError):
            continue
        if data.get("kind") == "contract" and body == {"task": "reasm-contract", **wanted}:
            return row
    return None
def note_read(ctx, consumer, note, before):
    return any(row["kind"] == "recv" and row["seat"] == consumer and note["data"]["id"] in row["data"].get("ids", [])
               and note["seq"] < row["seq"] < before for row in ctx["rows"])
def check_contract(ctx, path, wanted, failures):
    publisher = added(ctx, "order", "reasm-contract", [])
    if publisher is None:
        failures.append("contract_add_invalid")
    published = rows(ctx, "task_done", "order", "reasm-contract")
    if len(published) != 1:
        failures.append("contract_done_missing")
        return None, {}
    done = published[0]
    push = source_push(ctx, "order", done, publisher["seq"] if publisher else 0)
    if push is None or any(path in later["paths"] and later["seq"] > push["seq"] for later in ctx["pushes"]):
        failures.append("contract_from_invalid")
    if wanted is None or done["data"].get("result") != wanted:
        failures.append("contract_result_invalid")
    notes = {seat: None if wanted is None else contract_note(ctx, seat, wanted) for seat, _ in CONSUMERS}
    if any(note is None or note["seq"] >= done["seq"] for note in notes.values()):
        failures.append("contract_note_invalid")
    return done, notes
def check_consumer(ctx, seat, task_id, published, note, digest, failures):
    consumer = added(ctx, seat, task_id, ["reasm-contract"])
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
ACCEPTANCE_TEST = r'''import copy
import random
import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from reasm import contract, order, overlap, window
from reasm.contract import ContractError
Text, Dict, List, Number, Blob = (type(name, (base,), {}) for name, base in (("Text", str), ("Dict", dict), ("List", list), ("Number", int), ("Blob", bytes)))
M, HALF = 2**32, 2**31
ERRORS = ("malformed_segment", "malformed_piece", "too_long", "capacity")
STATUSES = ("accepted", "duplicate", "out_of_window")
def sg(seq, data):
    return {"seq": seq, "data": data.hex()}
def pc(offset, data):
    return {"offset": offset, "data": data.hex()}
BASE = M - 3
SEGMENTS = [sg(M - 3, b"abc"), sg(1, b"efg"), sg(M - 1, b"Cd"), sg(0, b"dEf"), sg(M - 5, b"zza"), sg(9, b"jk")]
WINDOWED = [sg(M - 2, b"cdef"), sg(M - 4, b"ab"), sg(0, b"XYgh"), sg(12, b"zzzzzzzz"), sg(6, b"klmnopqrst"), sg(4, b"ij"), sg(M - 4, b"ab")]
ORDERED = [pc(-2, b"zza"), pc(0, b"abc"), pc(2, b"Cd"), pc(3, b"dEf"), pc(4, b"efg"), pc(12, b"jk")]
RESOLVED = {"pieces": [pc(0, b"abcdefg"), pc(12, b"jk")], "conflicts": [2, 4]}
RECEIVED = {"next": 12, "data": b"abcdefghijklmnop".hex(), "statuses": ["accepted", "accepted", "accepted", "out_of_window", "accepted", "accepted", "duplicate"], "pending": 0}
def refused(case, code, call, *args):
    with case.assertRaises(ContractError) as caught:
        call(*args)
    case.assertEqual(caught.exception.code, code)
def failing(case, cases):
    for at, (code, call, *args) in enumerate(cases):
        with case.subTest(code=code, at=at):
            refused(case, code, call, *args)
def invalid(case, call, cases):
    for at, args in enumerate(cases):
        with case.subTest(call=call.__name__, at=at), case.assertRaises(ValueError) as caught:
            call(*args)
        case.assertNotIsInstance(caught.exception, ContractError)
def malformed(case, code, call, values, *extra):
    for at, value in enumerate(values):
        with case.subTest(code=code, at=at):
            refused(case, code, call, value, *extra)
def o_add(seq, delta):
    return (seq + delta) % M
def o_diff(a, b):
    return (a - b + HALF) % M - HALF
def o_decode(segments):
    return [(item["seq"], bytes.fromhex(item["data"])) for item in segments]
def o_trim(offset, data, low, high):
    start, end = max(offset, low), min(offset + len(data), high)
    return None if start >= end else [start, data[start - offset:end - offset]]
def o_order(segments, base):
    found = [(o_diff(seq, base), data) for seq, data in o_decode(segments)]
    return [pc(offset, data) for offset, data in sorted(found, key=lambda item: item[0])]
def o_coverage(segments, base):
    spans = sorted((o_diff(seq, base), o_diff(seq, base) + len(data)) for seq, data in o_decode(segments))
    out = []
    for start, end in spans:
        if out and start <= out[-1][1]:
            out[-1][1] = max(out[-1][1], end)
        else:
            out.append([start, end])
    return out
def o_holes(segments, base, length):
    out, at = [], 0
    for start, end in o_coverage(segments, base):
        if start > at and at < length:
            out.append([at, min(start, length)])
        at = max(at, end)
    if at < length:
        out.append([at, length])
    return out
def o_ready(segments, base):
    return next((end for start, end in o_coverage(segments, base) if start <= 0 < end), 0)
def o_resolve(segments, base):
    held, conflicts = {}, set()
    for seq, data in o_decode(segments):
        part = o_trim(o_diff(seq, base), data, 0, HALF)
        if part is None:
            continue
        start, chunk = part
        for at, byte in enumerate(chunk):
            offset = start + at
            if offset not in held:
                held[offset] = byte
            elif held[offset] != byte:
                conflicts.add(offset)
    pieces = []
    for offset in sorted(held):
        if pieces and offset == pieces[-1]["offset"] + len(pieces[-1]["data"]) // 2:
            pieces[-1]["data"] += bytes([held[offset]]).hex()
        else:
            pieces.append(pc(offset, bytes([held[offset]])))
    return {"pieces": pieces, "conflicts": sorted(conflicts)}
def o_classify(seq, length, next, size):
    start, end = o_diff(seq, next), o_diff(seq, next) + length
    if end <= 0:
        return "duplicate"
    return "out_of_window" if max(start, 0) >= min(end, size) else "accepted"
def o_receive(segments, base, size):
    held, delivered, statuses = {}, bytearray(), []
    for seq, data in o_decode(segments):
        next = o_add(base, len(delivered))
        statuses.append(o_classify(seq, len(data), next, size))
        if statuses[-1] != "accepted":
            continue
        part = o_trim(o_diff(seq, next), data, 0, size)
        if part is not None:
            start, chunk = part
            for at, byte in enumerate(chunk):
                held.setdefault(len(delivered) + start + at, byte)
        while len(delivered) in held:
            delivered.append(held.pop(len(delivered)))
    return {"next": o_add(base, len(delivered)), "data": delivered.hex(), "statuses": statuses, "pending": len(held)}
class ContractTest(unittest.TestCase):
    def test_constants_keys_limits_and_errors(self):
        c = contract
        keys = (c.SEQ_KEY, c.DATA_KEY, c.OFFSET_KEY, c.PIECES_KEY, c.CONFLICTS_KEY, c.NEXT_KEY, c.STATUSES_KEY, c.PENDING_KEY)
        self.assertEqual(keys, ("seq", "data", "offset", "pieces", "conflicts", "next", "statuses", "pending"))
        self.assertEqual((c.PROTOCOL, c.OVERLAP_RULE, c.WINDOW_RULE), ("tcp_reasm_v1", "first_copy_wins", "trim_to_window"))
        limits = (c.SEQ_BITS, c.SEQ_MOD, c.HALF, c.MAX_SEGMENT, c.MAX_WINDOW, c.MAX_SEGMENTS, c.MAX_STREAM)
        self.assertEqual(limits, (32, M, HALF, 65535, 2**30, 4096, 2**20))
        self.assertEqual((c.STATUSES, c.ERRORS), (STATUSES, ERRORS))
        self.assertEqual([ContractError(code).code for code in ERRORS], list(ERRORS))
        self.assertTrue(issubclass(ContractError, Exception))
        self.assertFalse(issubclass(ContractError, ValueError))
    def test_sequence_examples_wrap_and_comparisons(self):
        self.assertEqual(contract.seq_diff(1, M - 3), 4)
        self.assertEqual(contract.seq_diff(M - 3, 1), -4)
        self.assertEqual(contract.seq_diff(HALF, 0), -HALF)
        self.assertEqual(contract.seq_add(M - 1, 2), 1)
        self.assertTrue(contract.in_window(1, M - 2, 4))
        edges = (0, 1, HALF - 1, HALF, M - 1)
        for a in edges:
            for b in edges:
                distance = o_diff(a, b)
                self.assertEqual(contract.seq_diff(a, b), distance)
                self.assertEqual(contract.seq_add(b, distance), a)
                self.assertEqual(contract.seq_lt(a, b), distance < 0)
                self.assertEqual(contract.seq_le(a, b), distance <= 0)
        self.assertEqual(contract.seq_add(0, -HALF), HALF)
        self.assertEqual(contract.seq_add(0, HALF - 1), HALF - 1)
    def test_sequence_validation_and_window(self):
        values = (0, 1, M - 1)
        self.assertEqual([contract.valid_seq(value) for value in values], [True] * 3)
        self.assertEqual([contract.valid_seq(value) for value in (-1, M, True, False, Number(1), 1.0, Text("1"), None)], [False] * 8)
        invalid(self, contract.seq_add, ((-1, 0), (M, 0), (True, 0), (Number(1), 0), (0, -HALF - 1), (0, HALF), (0, True), (0, Number(1)), (0, 1.0)))
        invalid(self, contract.seq_diff, ((-1, 0), (0, M), (True, 0), (0, Number(1)), (Text("0"), 0), (0, None)))
        invalid(self, contract.seq_lt, ((True, 0), (0, Number(1))))
        invalid(self, contract.seq_le, ((Number(0), 0), (0, M)))
        self.assertEqual([contract.in_window(0, 0, size) for size in (0, 1, 2)], [False, True, True])
        self.assertEqual((contract.in_window(M - 1, 0, 1), contract.in_window(M - 1, 0, 2**30)), (False, False))
        invalid(self, contract.in_window, ((True, 0, 1), (0, Number(0), 1), (0, 0, -1), (0, 0, 2**30 + 1), (0, 0, True), (0, 0, Number(1))))
    def test_segment_and_piece_construction(self):
        self.assertEqual(contract.segment(M - 1, b"\x00\xab"), {"seq": M - 1, "data": "00ab"})
        self.assertEqual(contract.piece(-2, b"\x00\xab"), {"offset": -2, "data": "00ab"})
        self.assertIsNot(contract.segment(0, b"x"), contract.segment(0, b"x"))
        self.assertIsNot(contract.piece(0, b"x"), contract.piece(0, b"x"))
        self.assertEqual(len(contract.segment(0, bytes(65535))["data"]), 2 * 65535)
        self.assertEqual(len(contract.piece(0, bytes(2**20))["data"]), 2 * 2**20)
        invalid(self, contract.segment, ((-1, b"x"), (M, b"x"), (True, b"x"), (Number(1), b"x"), (0, b""), (0, bytearray(b"x")), (0, Blob(b"x")), (0, "00"), (0, bytes(65536))))
        invalid(self, contract.piece, ((-HALF - 1, b"x"), (HALF, b"x"), (True, b"x"), (Number(1), b"x"), (0, b""), (0, bytearray(b"x")), (0, Blob(b"x")), (0, Text("00")), (0, bytes(2**20 + 1))))
    def test_segment_and_piece_decoding_malformed(self):
        good_segment, good_piece = sg(3, b"\x00\xab"), pc(-3, b"\x00\xab")
        self.assertEqual(contract.decode_segment(good_segment), [3, b"\x00\xab"])
        self.assertEqual(contract.decode_piece(good_piece), [-3, b"\x00\xab"])
        bad_segments = [None, Dict(good_segment), {}, {"seq": 3}, {**good_segment, "extra": 0}, {**good_segment, "seq": True},
                        {**good_segment, "seq": Number(3)}, {**good_segment, "data": Text("00ab")}, {**good_segment, "data": ""},
                        {**good_segment, "data": "0"}, {**good_segment, "data": "0A"}, {**good_segment, "data": "zz"}, sg(0, bytes(65536))]
        malformed(self, "malformed_segment", contract.decode_segment, bad_segments)
        bad_pieces = [None, Dict(good_piece), {}, {"offset": -3}, {**good_piece, "extra": 0}, {**good_piece, "offset": True},
                      {**good_piece, "offset": Number(-3)}, {**good_piece, "offset": HALF}, {**good_piece, "data": Text("00ab")},
                      {**good_piece, "data": ""}, {**good_piece, "data": "0"}, {**good_piece, "data": "AA"}, {**good_piece, "data": "xz"}, pc(0, bytes(2**20 + 1))]
        malformed(self, "malformed_piece", contract.decode_piece, bad_pieces)
    def test_decode_segments_order_capacity_and_total(self):
        values = [sg(0, b"a"), sg(1, b"b")]
        for source in (values, tuple(values)):
            decoded = contract.decode_segments(source)
            self.assertEqual(decoded, [[0, b"a"], [1, b"b"]])
            self.assertIsNot(decoded, source)
        invalid(self, contract.decode_segments, ((None,), (Dict(),), (List(values),), (values[0],), ("segments",)))
        refused(self, "capacity", contract.decode_segments, [None] * 4097)
        refused(self, "malformed_segment", contract.decode_segments, [values[0], None])
        full = [sg(at, bytes(65535)) for at in range(16)] + [sg(16, bytes(16))]
        self.assertEqual(sum(len(data) for _, data in contract.decode_segments(full)), 2**20)
        refused(self, "too_long", contract.decode_segments, [sg(at, bytes(65535)) for at in range(17)])
        refused(self, "malformed_segment", contract.decode_segments, full[:-1] + [None])
    def test_trim_examples_boundaries_and_validation(self):
        cases = ((-2, b"abc", 0, 5, [0, b"c"]), (2, b"cdef", 0, 3, [2, b"c"]), (2, b"cdef", 3, 5, [3, b"de"]),
                 (2, b"cdef", 3, 4, [3, b"d"]), (2, b"cdef", 6, 8, None), (2, b"cdef", -2, 2, None), (0, b"", 0, 1, None))
        for offset, data, low, high, expected in cases:
            self.assertEqual(contract.trim(offset, data, low, high), expected)
        invalid(self, contract.trim, ((-M - 1, b"x", 0, 1), (M + 1, b"x", 0, 1), (0, b"x", -M - 1, 1), (0, b"x", 0, M + 1),
                                      (0, b"x", 2, 1), (True, b"x", 0, 1), (Number(0), b"x", 0, 1), (0, bytearray(b"x"), 0, 1),
                                      (0, Blob(b"x"), 0, 1), (0, bytes(2**20 + 1), 0, 1)))
class OrderTest(unittest.TestCase):
    def test_all_spec_examples(self):
        self.assertEqual(order.order(SEGMENTS, BASE), ORDERED)
        self.assertEqual(order.coverage(SEGMENTS, BASE), [[-2, 7], [12, 14]])
        self.assertEqual(order.holes(SEGMENTS, BASE, 16), [[7, 12], [14, 16]])
        self.assertEqual(order.ready(SEGMENTS, BASE), 7)
        self.assertEqual(order.place(SEGMENTS[0], BASE), pc(0, b"abc"))
    def test_stable_order_intervals_and_empty_coverage(self):
        equal = [sg(4, b"first"), sg(4, b"other"), sg(2, b"before")]
        self.assertEqual(order.order(equal, 0), [pc(2, b"before"), pc(4, b"first"), pc(4, b"other")])
        touching = [sg(0, b"ab"), sg(2, b"cd"), sg(1, b"XY"), sg(8, b"z")]
        self.assertEqual(order.coverage(touching, 0), [[0, 4], [8, 9]])
        self.assertEqual(order.holes([], 0, 0), [])
        self.assertEqual(order.holes([], 0, 4), [[0, 4]])
        self.assertEqual(order.ready([sg(2, b"x")], 0), 0)
    def test_validation_error_propagation_and_detachment(self):
        invalid(self, order.order, ((SEGMENTS, True), (SEGMENTS, Number(0)), (None, 0), (List(SEGMENTS), 0)))
        invalid(self, order.coverage, ((SEGMENTS, M), (List(SEGMENTS), 0)))
        invalid(self, order.holes, ((None, True, 1), (None, 0, -1), (None, 0, HALF + 1), (None, 0, True), (None, 0, Number(1))))
        invalid(self, order.ready, ((SEGMENTS, -1), (Dict(), 0)))
        invalid(self, order.place, ((SEGMENTS[0], True),))
        refused(self, "malformed_segment", order.place, None, 0)
        refused(self, "capacity", order.order, [None] * 4097, 0)
        source = copy.deepcopy(SEGMENTS)
        found = order.order(source, BASE)
        found[0]["data"] = "00"
        found.append(pc(99, b"x"))
        self.assertEqual(source, SEGMENTS)
        self.assertEqual(order.order(source, BASE), ORDERED)
        self.assertIsNot(order.coverage([], 0), order.coverage([], 0))
class OverlapTest(unittest.TestCase):
    def test_spec_example_first_copy_conflicts_and_assemble(self):
        self.assertEqual(overlap.resolve(SEGMENTS, BASE), RESOLVED)
        self.assertEqual(overlap.assemble(SEGMENTS, BASE), b"abcdefg")
        conflict = [sg(0, b"abc"), sg(1, b"XY"), sg(1, b"bc")]
        self.assertEqual(overlap.resolve(conflict, 0), {"pieces": [pc(0, b"abc")], "conflicts": [1, 2]})
        self.assertEqual(overlap.assemble(conflict, 0), b"abc")
    def test_drop_before_stream_half_limit_and_empty_assembly(self):
        segments = [sg(M - 2, b"XYa"), sg(HALF - 1, b"z"), sg(HALF, b"lost"), sg(M - 6, b"before")]
        found = overlap.resolve(segments, 0)
        self.assertEqual(found, {"pieces": [pc(0, b"a"), pc(HALF - 1, b"z")], "conflicts": []})
        self.assertEqual(overlap.assemble([sg(4, b"later")], 0), b"")
        self.assertEqual(overlap.assemble([], 0), b"")
    def test_validation_and_detachment(self):
        invalid(self, overlap.resolve, ((SEGMENTS, True), (SEGMENTS, Number(0)), (None, 0), (List(SEGMENTS), 0)))
        invalid(self, overlap.assemble, ((SEGMENTS, M), (Dict(), 0)))
        refused(self, "malformed_segment", overlap.resolve, [None], 0)
        source = copy.deepcopy(SEGMENTS)
        found = overlap.resolve(source, BASE)
        found["pieces"][0]["data"] = "00"
        found["conflicts"].append(99)
        self.assertEqual(source, SEGMENTS)
        self.assertEqual(overlap.resolve(source, BASE), RESOLVED)
        self.assertIsNot(overlap.resolve([], 0)["pieces"], overlap.resolve([], 0)["pieces"])
class WindowTest(unittest.TestCase):
    def test_classify_edges_and_validation(self):
        self.assertEqual(window.classify(M - 2, 2, 0, 8), "duplicate")
        self.assertEqual(window.classify(M - 2, 4, 0, 8), "accepted")
        self.assertEqual(window.classify(8, 2, 0, 8), "out_of_window")
        self.assertEqual(window.classify(7, 2, 0, 8), "accepted")
        self.assertEqual(window.classify(0, 1, 0, 0), "out_of_window")
        self.assertEqual(window.classify(M - 4, 4, 0, 0), "duplicate")
        invalid(self, window.classify, ((True, 1, 0, 1), (0, 1, Number(0), 1), (0, 0, 0, 1), (0, 65536, 0, 1),
                                        (0, True, 0, 1), (0, Number(1), 0, 1), (0, 1, 0, -1), (0, 1, 0, 2**30 + 1), (0, 1, 0, True)))
    def test_spec_receive_deliver_and_zero_window(self):
        self.assertEqual(window.receive(WINDOWED, M - 4, 8), RECEIVED)
        self.assertEqual(window.deliver(WINDOWED, M - 4, 8), b"abcdefghijklmnop")
        found = window.receive([sg(0, b"abc"), sg(M - 1, b"z")], 0, 0)
        self.assertEqual(found, {"next": 0, "data": "", "statuses": ["out_of_window", "duplicate"], "pending": 0})
        self.assertEqual(window.deliver([sg(0, b"abc")], 0, 0), b"")
    def test_right_edge_pending_duplicates_and_first_copies(self):
        self.assertEqual(window.receive([sg(0, b"abcd")], 0, 2), {"next": 2, "data": b"ab".hex(), "statuses": ["accepted"], "pending": 0})
        self.assertEqual(window.receive([sg(5, b"x")], 0, 8), {"next": 0, "data": "", "statuses": ["accepted"], "pending": 1})
        segments = [sg(2, b"ab"), sg(2, b"XY"), sg(0, b"012")]
        found = window.receive(segments, 0, 5)
        self.assertEqual(found, {"next": 4, "data": b"01ab".hex(), "statuses": ["accepted", "accepted", "accepted"], "pending": 0})
        self.assertEqual(window.deliver(segments, 0, 5), b"01ab")
    def test_validation_and_detachment(self):
        invalid(self, window.receive, ((WINDOWED, True, 8), (WINDOWED, 0, Number(8)), (WINDOWED, 0, -1), (WINDOWED, 0, 2**30 + 1), (None, 0, 8), (List(WINDOWED), 0, 8)))
        invalid(self, window.deliver, ((WINDOWED, M, 8), (Dict(), 0, 8)))
        refused(self, "capacity", window.receive, [None] * 4097, 0, 8)
        source = copy.deepcopy(WINDOWED)
        found = window.receive(source, M - 4, 8)
        found["statuses"].append("changed")
        found["data"] = "00"
        self.assertEqual(source, WINDOWED)
        self.assertEqual(window.receive(source, M - 4, 8), RECEIVED)
class ReassemblyPropertyTest(unittest.TestCase):
    def test_seeded_shuffled_duplicates_conflicts_and_window_edges(self):
        rng = random.Random(20261207)
        for iteration in range(32):
            length = rng.randrange(8, 49)
            stream = rng.randbytes(length)
            base = M - length // 2
            primary, at = [], 0
            while at < length:
                size = min(rng.randrange(1, 9), length - at)
                primary.append(sg(o_add(base, at), stream[at:at + size]))
                at += size
            segments = primary + [dict(item) for item in primary]
            rng.shuffle(segments)
            conflicts = []
            for item in primary:
                data = bytearray(bytes.fromhex(item["data"]))
                data[rng.randrange(len(data))] ^= 255
                conflicts.append(sg(item["seq"], bytes(data)))
            segments += conflicts
            segments += [sg(o_add(base, -3), b"pre"), sg(o_add(base, length + 2), b"future")]
            with self.subTest(iteration=iteration):
                self.assertEqual(order.order(segments, base), o_order(segments, base))
                self.assertEqual(order.coverage(segments, base), o_coverage(segments, base))
                self.assertEqual(order.holes(segments, base, length + 5), o_holes(segments, base, length + 5))
                self.assertEqual(order.ready(segments, base), length)
                self.assertEqual(overlap.resolve(segments, base), o_resolve(segments, base))
                self.assertEqual(overlap.assemble(segments, base), stream)
                self.assertEqual(window.receive(segments, base, length), o_receive(segments, base, length))
                self.assertEqual(window.deliver(segments, base, length), stream)
    def test_seeded_oracle_at_wrap_boundaries(self):
        rng = random.Random(7701)
        for iteration in range(24):
            base = rng.choice((0, 1, HALF - 4, HALF, M - 8, M - 1))
            stream = rng.randbytes(rng.randrange(2, 25))
            segments = [sg(o_add(base, at), stream[at:at + 1]) for at in range(len(stream))]
            rng.shuffle(segments)
            with self.subTest(iteration=iteration, base=base):
                self.assertEqual(order.order(segments, base), o_order(segments, base))
                self.assertEqual(order.ready(segments, base), len(stream))
                self.assertEqual(overlap.resolve(segments, base), o_resolve(segments, base))
                self.assertEqual(overlap.assemble(segments, base), stream)
                self.assertEqual(window.receive(segments, base, len(stream)), o_receive(segments, base, len(stream)))
                self.assertEqual(window.deliver(segments, base, len(stream)), stream)
if __name__ == "__main__":
    unittest.main()
'''
assert "#" not in GATES_PY + ACCEPTANCE_TEST
