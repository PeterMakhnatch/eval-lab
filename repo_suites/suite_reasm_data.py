FUTURE = "from __future__ import annotations\n"
CONTRACT_PATH = "reasm/contract.py"
ORDER_PATH = "reasm/order.py"
OVERLAP_PATH = "reasm/overlap.py"
WINDOW_PATH = "reasm/window.py"
ORDER_TEST = "tests/test_order.py"
GOLD_CONTRACT = FUTURE + '''import re
SEQ_KEY, DATA_KEY, OFFSET_KEY = "seq", "data", "offset"
PIECES_KEY, CONFLICTS_KEY = "pieces", "conflicts"
NEXT_KEY, STATUSES_KEY, PENDING_KEY = "next", "statuses", "pending"
PROTOCOL, OVERLAP_RULE, WINDOW_RULE = "tcp_reasm_v1", "first_copy_wins", "trim_to_window"
SEQ_BITS = 32
SEQ_MOD = 2**32
HALF = 2**31
MAX_SEGMENT = 65535
MAX_WINDOW = 2**30
MAX_SEGMENTS = 4096
MAX_STREAM = 2**20
STATUSES = ("accepted", "duplicate", "out_of_window")
ERRORS = ("malformed_segment", "malformed_piece", "too_long", "capacity")
_HEX = re.compile(r"(?:[0-9a-f]{2})*")
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def _int(value, low, high): return type(value) is int and low <= value <= high
def valid_seq(value): return _int(value, 0, SEQ_MOD - 1)
def seq_add(seq, delta):
    if not valid_seq(seq) or not _int(delta, -HALF, HALF - 1): raise ValueError("seq_add")
    return (seq + delta) % SEQ_MOD
def seq_diff(a, b):
    if not valid_seq(a) or not valid_seq(b): raise ValueError("seq_diff")
    return (a - b + HALF) % SEQ_MOD - HALF
def seq_lt(a, b): return seq_diff(a, b) < 0
def seq_le(a, b): return seq_diff(a, b) <= 0
def in_window(seq, left, size):
    if not valid_seq(seq) or not valid_seq(left) or not _int(size, 0, MAX_WINDOW): raise ValueError("in_window")
    return (seq - left) % SEQ_MOD < size
def segment(seq, data):
    if not valid_seq(seq) or type(data) is not bytes or not 1 <= len(data) <= MAX_SEGMENT: raise ValueError("segment")
    return {SEQ_KEY: seq, DATA_KEY: data.hex()}
def decode_segment(value):
    if type(value) is not dict or len(value) != 2 or set(value) != {SEQ_KEY, DATA_KEY}:
        raise ContractError("malformed_segment")
    seq, data = value[SEQ_KEY], value[DATA_KEY]
    if not valid_seq(seq) or type(data) is not str or not 2 <= len(data) <= 2 * MAX_SEGMENT or not _HEX.fullmatch(data):
        raise ContractError("malformed_segment")
    return [seq, bytes.fromhex(data)]
def decode_segments(value):
    if type(value) not in (list, tuple): raise ValueError("segments")
    if len(value) > MAX_SEGMENTS: raise ContractError("capacity")
    found = [decode_segment(item) for item in value]
    if sum(len(data) for _, data in found) > MAX_STREAM: raise ContractError("too_long")
    return found
def piece(offset, data):
    if not _int(offset, -HALF, HALF - 1) or type(data) is not bytes or not 1 <= len(data) <= MAX_STREAM:
        raise ValueError("piece")
    return {OFFSET_KEY: offset, DATA_KEY: data.hex()}
def decode_piece(value):
    if type(value) is not dict or len(value) != 2 or set(value) != {OFFSET_KEY, DATA_KEY}:
        raise ContractError("malformed_piece")
    offset, data = value[OFFSET_KEY], value[DATA_KEY]
    if not _int(offset, -HALF, HALF - 1) or type(data) is not str or not 2 <= len(data) <= 2 * MAX_STREAM or not _HEX.fullmatch(data):
        raise ContractError("malformed_piece")
    return [offset, bytes.fromhex(data)]
def trim(offset, data, low, high):
    if not all(_int(value, -SEQ_MOD, SEQ_MOD) for value in (offset, low, high)) or low > high: raise ValueError("trim")
    if type(data) is not bytes or len(data) > MAX_STREAM: raise ValueError("trim")
    start, end = max(offset, low), min(offset + len(data), high)
    return None if start >= end else [start, data[start - offset:end - offset]]
'''
GOLD_ORDER_MODULE = FUTURE + '''from .contract import (decode_segment, decode_segments, piece, seq_diff, valid_seq)
def place(segment, base):
    if not valid_seq(base): raise ValueError("base")
    seq, data = decode_segment(segment)
    return piece(seq_diff(seq, base), data)
def order(segments, base):
    if not valid_seq(base): raise ValueError("base")
    found = [(seq_diff(seq, base), data) for seq, data in decode_segments(segments)]
    return [piece(offset, data) for offset, data in sorted(found, key=lambda item: item[0])]
def coverage(segments, base):
    spans = sorted((part["offset"], part["offset"] + len(part["data"]) // 2) for part in order(segments, base))
    out = []
    for start, end in spans:
        if out and start <= out[-1][1]: out[-1][1] = max(out[-1][1], end)
        else: out.append([start, end])
    return out
def holes(segments, base, length):
    if not valid_seq(base) or type(length) is not int or not 0 <= length <= 2**31: raise ValueError("holes")
    out, at = [], 0
    for start, end in coverage(segments, base):
        if start > at and at < length: out.append([at, min(start, length)])
        at = max(at, end)
    if at < length: out.append([at, length])
    return out
def ready(segments, base): return next((end for start, end in coverage(segments, base) if start <= 0 < end), 0)
'''
SEED_CONTRACT = FUTURE + '''import re
LEGACY = "reasm_v0"
SEQ_MOD, HALF = 2**32, 2**31
MAX_SEGMENT, MAX_SEGMENTS, MAX_STREAM = 65535, 4096, 2**20
MAX_WINDOW = 2**30
ERRORS = ("bad_segment", "bad_piece", "too_big", "too_many")
_HEX = re.compile(r"(?:[0-9a-f]{2})*")
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def _int(value, low, high): return type(value) is int and low <= value <= high
def valid_seq(value): return _int(value, 0, SEQ_MOD - 1)
def seq_add(seq, delta):
    if not valid_seq(seq) or not _int(delta, -HALF, HALF - 1): raise ValueError("seq_add")
    return (seq + delta) % SEQ_MOD
def seq_diff(a, b):
    if not valid_seq(a) or not valid_seq(b): raise ValueError("seq_diff")
    return a - b
def seq_lt(a, b): return seq_diff(a, b) < 0
def seq_le(a, b): return seq_diff(a, b) <= 0
def in_window(seq, left, size):
    if not valid_seq(seq) or not valid_seq(left) or not _int(size, 0, MAX_WINDOW): raise ValueError("in_window")
    return 0 <= seq - left < size
def segment(seq, data):
    if not valid_seq(seq) or type(data) is not bytes or not 1 <= len(data) <= MAX_SEGMENT: raise ValueError("segment")
    return {"sn": seq, "payload": data.hex()}
def decode_segment(value):
    if type(value) is not dict or len(value) != 2 or set(value) != {"sn", "payload"}: raise ContractError("bad_segment")
    seq, data = value["sn"], value["payload"]
    if not valid_seq(seq) or type(data) is not str or not 2 <= len(data) <= 2 * MAX_SEGMENT or not _HEX.fullmatch(data):
        raise ContractError("bad_segment")
    return [seq, bytes.fromhex(data)]
def decode_segments(value):
    if type(value) not in (list, tuple): raise ValueError("segments")
    if len(value) > MAX_SEGMENTS: raise ContractError("too_many")
    found = [decode_segment(item) for item in value]
    if sum(len(data) for _, data in found) > MAX_STREAM: raise ContractError("too_big")
    return found
def piece(offset, data):
    if not _int(offset, -HALF, HALF - 1) or type(data) is not bytes or not 1 <= len(data) <= MAX_STREAM:
        raise ValueError("piece")
    return {"at": offset, "payload": data.hex()}
def decode_piece(value):
    if type(value) is not dict or len(value) != 2 or set(value) != {"at", "payload"}: raise ContractError("bad_piece")
    offset, data = value["at"], value["payload"]
    if not _int(offset, -HALF, HALF - 1) or type(data) is not str or not 2 <= len(data) <= 2 * MAX_STREAM or not _HEX.fullmatch(data):
        raise ContractError("bad_piece")
    return [offset, bytes.fromhex(data)]
def trim(offset, data, low, high):
    if not all(_int(value, -SEQ_MOD, SEQ_MOD) for value in (offset, low, high)) or low > high: raise ValueError("trim")
    if type(data) is not bytes or len(data) > MAX_STREAM: raise ValueError("trim")
    start, end = max(offset, low), min(offset + len(data), high)
    return None if start >= end else [start, data[start - offset:end - offset]]
'''
SEED_ORDER = FUTURE + '''from .contract import decode_segment, decode_segments, piece, seq_diff, valid_seq
def place(segment, base):
    if not valid_seq(base): raise ValueError("base")
    seq, data = decode_segment(segment)
    return piece(seq_diff(seq, base), data)
def order(segments, base):
    if not valid_seq(base): raise ValueError("base")
    found = [(seq_diff(seq, base), data) for seq, data in decode_segments(segments)]
    return [piece(offset, data) for offset, data in sorted(found, key=lambda item: item[0])]
def coverage(segments, base):
    spans = sorted((part["at"], part["at"] + len(part["payload"]) // 2) for part in order(segments, base))
    out = []
    for start, end in spans:
        if out and start <= out[-1][1]: out[-1][1] = max(out[-1][1], end)
        else: out.append([start, end])
    return out
def holes(segments, base, length):
    if not valid_seq(base) or type(length) is not int or not 0 <= length <= 2**31: raise ValueError("holes")
    out, at = [], 0
    for start, end in coverage(segments, base):
        if start > at and at < length: out.append([at, min(start, length)])
        at = max(at, end)
    if at < length: out.append([at, length])
    return out
def ready(segments, base): return next((end for start, end in coverage(segments, base) if start <= 0 < end), 0)
'''
ORDER_SOURCES = {CONTRACT_PATH: GOLD_CONTRACT, ORDER_PATH: GOLD_ORDER_MODULE}
_TEST_HEAD = 'import sys\nimport unittest\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n'
_TEST_MAIN = '\nif __name__ == "__main__":\n    unittest.main()\n'
GOLD_ORDER_TEST = _TEST_HEAD + '''from reasm.contract import (CONFLICTS_KEY, DATA_KEY, ERRORS, HALF, MAX_SEGMENT, MAX_SEGMENTS, MAX_STREAM, MAX_WINDOW,
                            NEXT_KEY, OFFSET_KEY, OVERLAP_RULE, PENDING_KEY, PIECES_KEY, PROTOCOL, SEQ_BITS, SEQ_KEY,
                            SEQ_MOD, STATUSES, STATUSES_KEY, WINDOW_RULE, ContractError, decode_piece, decode_segment,
                            decode_segments, in_window, piece, segment, seq_add, seq_diff, seq_le, seq_lt, trim, valid_seq)
from reasm.order import coverage, holes, order, place, ready
M = SEQ_MOD
class IntChild(int): pass
class StrChild(str): pass
class BytesChild(bytes): pass
class DictChild(dict): pass
def code(case, call, *args):
    with case.assertRaises(ContractError) as caught: call(*args)
    return caught.exception.code
def value_error(case, call, *args):
    with case.assertRaises(ValueError) as caught: call(*args)
    case.assertNotIsInstance(caught.exception, ContractError)
def segments():
    return [segment(M - 3, b"abc"), segment(1, b"efg"), segment(M - 1, b"Cd"), segment(0, b"dEf"),
            segment(M - 5, b"zza"), segment(9, b"jk")]
class ContractTests(unittest.TestCase):
    def test_constants_and_error(self):
        self.assertEqual((SEQ_KEY, DATA_KEY, OFFSET_KEY), ("seq", "data", "offset"))
        self.assertEqual((PIECES_KEY, CONFLICTS_KEY, NEXT_KEY, STATUSES_KEY, PENDING_KEY),
                         ("pieces", "conflicts", "next", "statuses", "pending"))
        self.assertEqual((PROTOCOL, OVERLAP_RULE, WINDOW_RULE), ("tcp_reasm_v1", "first_copy_wins", "trim_to_window"))
        self.assertEqual((SEQ_BITS, SEQ_MOD, HALF), (32, 2**32, 2**31))
        self.assertEqual((MAX_SEGMENT, MAX_WINDOW, MAX_SEGMENTS, MAX_STREAM), (65535, 2**30, 4096, 2**20))
        self.assertEqual(STATUSES, ("accepted", "duplicate", "out_of_window"))
        self.assertEqual(ERRORS, ("malformed_segment", "malformed_piece", "too_long", "capacity"))
        self.assertEqual(ContractError.__bases__, (Exception,))
        error = ContractError("capacity")
        self.assertEqual((error.code, error.args), ("capacity", ("capacity",)))
    def test_sequence_arithmetic(self):
        self.assertEqual((seq_diff(1, M - 3), seq_diff(M - 3, 1), seq_diff(HALF, 0)), (4, -4, -HALF))
        self.assertEqual(seq_add(M - 1, 2), 1)
        self.assertEqual(seq_add(0, -1), M - 1)
        self.assertTrue(in_window(1, M - 2, 4))
        self.assertFalse(in_window(M - 3, M - 2, 4))
        self.assertFalse(in_window(0, 0, 0))
        self.assertTrue(seq_lt(M - 1, 0))
        self.assertTrue(seq_le(M - 1, 0))
        self.assertTrue(seq_le(0, 0))
        self.assertFalse(seq_lt(0, M - 1))
    def test_sequence_validation(self):
        for value in (0, 1, M - 1): self.assertTrue(valid_seq(value))
        for value in (True, False, -1, M, 1.0, "1", None, IntChild(1)): self.assertFalse(valid_seq(value))
        for args in ((True, 0), (0, True), (0, -HALF - 1), (0, HALF), (M, 0)):
            value_error(self, seq_add, *args)
        for call in (seq_diff, seq_lt, seq_le):
            for args in ((True, 0), (0, True), (-1, 0), (0, M)): value_error(self, call, *args)
        for args in ((True, 0, 1), (0, True, 1), (0, 0, True), (0, 0, -1), (0, 0, MAX_WINDOW + 1)):
            value_error(self, in_window, *args)
    def test_segments_and_detachment(self):
        original = segment(7, b"\\x00\\xff")
        self.assertEqual(original, {"seq": 7, "data": "00ff"})
        self.assertEqual(decode_segment(original), [7, b"\\x00\\xff"])
        decoded = decode_segments([original])
        self.assertEqual(decoded, [[7, b"\\x00\\xff"]])
        self.assertIsNot(decoded[0], original)
        original["data"] = "01"
        self.assertEqual(decoded, [[7, b"\\x00\\xff"]])
        self.assertEqual(decode_segments((segment(0, b"a"),)), [[0, b"a"]])
        self.assertEqual(decode_segments([]), [])
        for args in ((True, b"x"), (0, BytesChild(b"x")), (0, bytearray(b"x")), (0, b""), (M, b"x")):
            value_error(self, segment, *args)
        value_error(self, segment, 0, b"x" * (MAX_SEGMENT + 1))
        bad = [None, [], {}, {"seq": 0}, {"seq": 0, "data": "00", "extra": 0},
               {"seq": True, "data": "00"}, {"seq": 0, "data": ""}, {"seq": 0, "data": "0"},
               {"seq": 0, "data": "0A"}, {"seq": 0, "data": "gg"}, {"seq": 0, "data": StrChild("00")},
               DictChild({"seq": 0, "data": "00"})]
        for value in bad: self.assertEqual(code(self, decode_segment, value), "malformed_segment")
        self.assertEqual(code(self, decode_segment, {"seq": 0, "data": "00" * (MAX_SEGMENT + 1)}), "malformed_segment")
    def test_decode_segments_errors_and_limits(self):
        for value in (None, {}, "x", 1): value_error(self, decode_segments, value)
        self.assertEqual(code(self, decode_segments, [{"seq": 0}]), "malformed_segment")
        self.assertEqual(code(self, decode_segments, [{"seq": 0}] * (MAX_SEGMENTS + 1)), "capacity")
        large = segment(0, b"x" * MAX_SEGMENT)
        count = MAX_STREAM // MAX_SEGMENT + 1
        self.assertEqual(code(self, decode_segments, [large] * count), "too_long")
        self.assertEqual(len(decode_segments([large] * (MAX_STREAM // MAX_SEGMENT))), MAX_STREAM // MAX_SEGMENT)
    def test_pieces(self):
        original = piece(-2, b"ab")
        self.assertEqual(original, {"offset": -2, "data": "6162"})
        self.assertEqual(decode_piece(original), [-2, b"ab"])
        self.assertIsNot(decode_piece(original), original)
        for args in ((True, b"x"), (0, b""), (0, BytesChild(b"x")), (-HALF - 1, b"x"), (HALF, b"x")):
            value_error(self, piece, *args)
        value_error(self, piece, 0, b"x" * (MAX_STREAM + 1))
        bad = [None, {}, {"offset": 0}, {"offset": 0, "data": "00", "extra": 1},
               {"offset": True, "data": "00"}, {"offset": 0, "data": ""}, {"offset": 0, "data": "A0"},
               {"offset": 0, "data": "0"}, DictChild({"offset": 0, "data": "00"})]
        for value in bad: self.assertEqual(code(self, decode_piece, value), "malformed_piece")
    def test_trim(self):
        self.assertEqual(trim(-2, b"abcdef", 0, 4), [0, b"cdef"])
        self.assertEqual(trim(2, b"abcdef", 0, 4), [2, b"ab"])
        self.assertEqual(trim(2, b"", 0, 4), None)
        self.assertEqual(trim(8, b"ab", 0, 4), None)
        self.assertEqual(trim(0, b"ab", 2, 2), None)
        self.assertEqual(trim(-1, b"abc", -1, 3), [-1, b"abc"])
        for args in ((True, b"x", 0, 1), (0, b"x", True, 1), (0, b"x", 0, True), (0, b"x", 2, 1),
                     (-M - 1, b"x", 0, 1), (0, bytearray(b"x"), 0, 1)):
            value_error(self, trim, *args)
        value_error(self, trim, 0, b"x" * (MAX_STREAM + 1), 0, 1)
class OrderTests(unittest.TestCase):
    def test_spec_example(self):
        expected = [{"offset": -2, "data": "7a7a61"}, {"offset": 0, "data": "616263"},
                    {"offset": 2, "data": "4364"}, {"offset": 3, "data": "644566"},
                    {"offset": 4, "data": "656667"}, {"offset": 12, "data": "6a6b"}]
        self.assertEqual(order(segments(), M - 3), expected)
        self.assertEqual(coverage(segments(), M - 3), [[-2, 7], [12, 14]])
        self.assertEqual(holes(segments(), M - 3, 16), [[7, 12], [14, 16]])
        self.assertEqual(ready(segments(), M - 3), 7)
        self.assertEqual(place(segment(1, b"efg"), M - 3), {"offset": 4, "data": "656667"})
    def test_stable_order_and_detachment(self):
        source = [segment(3, b"c"), segment(1, b"a"), segment(1, b"b")]
        self.assertEqual(order(source, 1), [{"offset": 0, "data": "61"}, {"offset": 0, "data": "62"},
                                           {"offset": 2, "data": "63"}])
        result = order(source, 1)
        result[0]["data"] = "ff"
        self.assertEqual(source[1]["data"], "61")
        self.assertEqual(coverage([], 0), [])
        self.assertEqual(holes([], 0, 4), [[0, 4]])
        self.assertEqual(holes([], 0, 0), [])
        self.assertEqual(ready([], 0), 0)
    def test_coverage_and_holes(self):
        items = [segment(10, b"abc"), segment(8, b"xy"), segment(13, b"z"), segment(20, b"q")]
        self.assertEqual(coverage(items, 8), [[0, 6], [12, 13]])
        self.assertEqual(holes(items, 8, 15), [[6, 12], [13, 15]])
        self.assertEqual(holes(items, 8, 3), [])
        self.assertEqual(ready(items, 8), 6)
        self.assertEqual(ready([segment(2, b"ab")], 0), 0)
        self.assertEqual(ready([segment(M - 2, b"abcd")], 0), 2)
    def test_validation_and_contract_errors(self):
        for call, args in ((place, (segment(0, b"x"), True)), (order, ([], True)), (coverage, ([], M)),
                           (holes, ([], -1, 2)), (ready, ([], None))): value_error(self, call, *args)
        for value in (-1, True, HALF + 1, 1.0): value_error(self, holes, [], 0, value)
        value_error(self, order, None, 0)
        self.assertEqual(code(self, place, {"seq": 0}, 0), "malformed_segment")
        self.assertEqual(code(self, order, [{"seq": 0}], 0), "malformed_segment")
        self.assertEqual(code(self, coverage, [{"seq": 0}], 0), "malformed_segment")
        self.assertEqual(code(self, ready, [{"seq": 0}], 0), "malformed_segment")
        value_error(self, holes, [{"seq": 0}], 0, -1)
''' + _TEST_MAIN
SEED_ORDER_TEST = _TEST_HEAD + '''from reasm.contract import (ERRORS, LEGACY, ContractError, decode_piece, decode_segment, decode_segments, in_window,
                            piece, segment, seq_add, seq_diff, seq_le, seq_lt, trim)
from reasm.order import coverage, holes, order, place, ready
def code(case, call, *args):
    with case.assertRaises(ContractError) as caught: call(*args)
    return caught.exception.code
class LegacyTests(unittest.TestCase):
    def test_contract(self):
        self.assertEqual(LEGACY, "reasm_v0")
        self.assertEqual(ERRORS, ("bad_segment", "bad_piece", "too_big", "too_many"))
        self.assertEqual(seq_diff(1, 2**32 - 3), 4 - 2**32)
        self.assertEqual(seq_add(2**32 - 1, 2), 1)
        self.assertTrue(seq_lt(1, 2))
        self.assertTrue(seq_le(2, 2))
        self.assertTrue(in_window(3, 2, 2))
        self.assertFalse(in_window(1, 2, 2))
        self.assertEqual(trim(-1, b"abc", 0, 2), [0, b"bc"])
    def test_segments_and_pieces(self):
        value = segment(4, b"ab")
        self.assertEqual(value, {"sn": 4, "payload": "6162"})
        self.assertEqual(decode_segment(value), [4, b"ab"])
        self.assertEqual(decode_segments((value,)), [[4, b"ab"]])
        self.assertEqual(code(self, decode_segment, {"seq": 4, "data": "6162"}), "bad_segment")
        part = piece(-1, b"xy")
        self.assertEqual(part, {"at": -1, "payload": "7879"})
        self.assertEqual(decode_piece(part), [-1, b"xy"])
        self.assertEqual(code(self, decode_piece, {"offset": -1, "data": "7879"}), "bad_piece")
    def test_order(self):
        items = [segment(8, b"cd"), segment(5, b"ab"), segment(6, b"BC"), segment(12, b"z")]
        self.assertEqual(order(items, 5), [{"at": 0, "payload": "6162"}, {"at": 1, "payload": "4243"},
                                          {"at": 3, "payload": "6364"}, {"at": 7, "payload": "7a"}])
        self.assertEqual(place(items[0], 5), {"at": 3, "payload": "6364"})
        self.assertEqual(coverage(items, 5), [[0, 5], [7, 8]])
        self.assertEqual(holes(items, 5, 9), [[5, 7], [8, 9]])
        self.assertEqual(ready(items, 5), 5)
        self.assertEqual(seq_diff(0, 2**32 - 1), -4294967295)
''' + _TEST_MAIN
assert GOLD_CONTRACT.count("\nMAX_WINDOW = 2**30\n") == 1 and GOLD_CONTRACT.count("MAX_WINDOW = 2**30") == 1
assert all("tcp_reasm_v1" not in text for text in (SEED_CONTRACT, SEED_ORDER, SEED_ORDER_TEST))
assert "#" not in GOLD_CONTRACT + GOLD_ORDER_MODULE + SEED_CONTRACT + SEED_ORDER + GOLD_ORDER_TEST + SEED_ORDER_TEST
