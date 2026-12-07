from __future__ import annotations

from . import suite_reasm_data as data

NAME = "tcp-stream-reassembly"
WIRE = {"seq_key": "seq", "data_key": "data", "offset_key": "offset", "overlap_rule": "first_copy_wins",
        "window_rule": "trim_to_window", "protocol": "tcp_reasm_v1"}
OVERLAP_TEST = "tests/test_overlap.py"
WINDOW_TEST = "tests/test_window.py"
GOLD_ADAPTER = data.FUTURE + '''from .contract import (CONFLICTS_KEY, DATA_KEY, HALF, MAX_SEGMENT, MAX_WINDOW, NEXT_KEY, OFFSET_KEY, PENDING_KEY,
                       PIECES_KEY, SEQ_MOD, STATUSES_KEY, ContractError, decode_segments, piece, seq_add, seq_diff, trim,
                       valid_seq)
def _error(code):
    return ContractError(code)
def _int(value, low, high):
    return type(value) is int and low <= value <= high
def _valid_seq(value):
    return valid_seq(value)
def _segments(value):
    return decode_segments(value)
def _diff(a, b):
    return seq_diff(a, b)
def _add(seq, delta):
    return seq_add(seq, delta)
def _trim(offset, data, low, high):
    return trim(offset, data, low, high)
def _piece(offset, data):
    return piece(offset, data)
def _overlap_result(pieces, conflicts):
    return {PIECES_KEY: pieces, CONFLICTS_KEY: conflicts}
def _pieces(value):
    return value[PIECES_KEY]
def _offset(value):
    return value[OFFSET_KEY]
def _payload(value):
    return value[DATA_KEY]
def _window_result(nxt, data, statuses, pending):
    return {NEXT_KEY: nxt, DATA_KEY: data, STATUSES_KEY: statuses, PENDING_KEY: pending}
def _delivered(value):
    return value[DATA_KEY]
'''
SEED_ADAPTER = data.FUTURE + '''LEGACY = "reasm_v0"
SEQ_MOD, HALF = 2**32, 2**31
MAX_SEGMENT, MAX_WINDOW, MAX_SEGMENTS, MAX_STREAM = 65535, 2**30, 4096, 2**20
HEX = frozenset("0123456789abcdef")
CODES = {"malformed_segment": "bad_segment", "malformed_piece": "bad_piece", "too_long": "too_big", "capacity": "too_many"}
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def _error(code):
    return ContractError(CODES[code])
def _int(value, low, high):
    return type(value) is int and low <= value <= high
def _valid_seq(value):
    return _int(value, 0, SEQ_MOD - 1)
def _segments(value):
    if type(value) not in (list, tuple): raise ValueError("segments are a list or tuple")
    if len(value) > MAX_SEGMENTS: raise _error("capacity")
    found = []
    for item in value:
        if type(item) is not dict or len(item) != 2 or set(item) != {"sn", "payload"}: raise _error("malformed_segment")
        seq, data = item["sn"], item["payload"]
        if not _valid_seq(seq) or type(data) is not str or not 2 <= len(data) <= 2 * MAX_SEGMENT:
            raise _error("malformed_segment")
        if len(data) % 2 or set(data) - HEX: raise _error("malformed_segment")
        found.append([seq, bytes.fromhex(data)])
    if sum(len(data) for _, data in found) > MAX_STREAM: raise _error("too_long")
    return found
def _diff(a, b):
    if not _valid_seq(a) or not _valid_seq(b): raise ValueError("sequence numbers")
    return a - b
def _add(seq, delta):
    if not _valid_seq(seq) or not _int(delta, -HALF, HALF - 1): raise ValueError("sequence addition")
    return seq + delta
def _trim(offset, data, low, high):
    if not all(_int(value, -SEQ_MOD, SEQ_MOD) for value in (offset, low, high)) or low > high:
        raise ValueError("trim bounds")
    if type(data) is not bytes or len(data) > MAX_STREAM: raise ValueError("trim data")
    start, end = max(offset, low), min(offset + len(data), high)
    return None if start >= end else [start, data[start - offset:end - offset]]
def _piece(offset, data):
    if not _int(offset, -HALF, HALF - 1) or type(data) is not bytes or not 1 <= len(data) <= MAX_STREAM:
        raise ValueError("piece")
    return {"at": offset, "payload": data.hex()}
def _overlap_result(pieces, conflicts):
    return {"pieces": pieces, "conflicts": conflicts}
def _pieces(value):
    return value["pieces"]
def _offset(value):
    return value["at"]
def _payload(value):
    return value["payload"]
def _window_result(nxt, data, statuses, pending):
    return {"next": nxt, "data": data, "statuses": statuses, "pending": pending}
def _delivered(value):
    return value["data"]
'''
_GOLD_OVERLAP_POLICY = '''
def _hold(held, conflicts, offset, value):
    if offset not in held:
        held[offset] = value
    elif held[offset] != value:
        conflicts.add(offset)
'''
_SEED_OVERLAP_POLICY = '''
def _hold(held, conflicts, offset, value):
    held[offset] = value
'''
_OVERLAP_BODY = '''
def resolve(segments, base):
    if not _valid_seq(base): raise ValueError("base is a sequence number")
    held, conflicts = {}, set()
    for seq, data in _segments(segments):
        part = _trim(_diff(seq, base), data, 0, HALF)
        if part is None: continue
        start, chunk = part
        for index, value in enumerate(chunk): _hold(held, conflicts, start + index, value)
    pieces, run_start, run = [], None, bytearray()
    for offset in sorted(held):
        if run and offset == run_start + len(run):
            run.append(held[offset])
            continue
        if run: pieces.append(_piece(run_start, bytes(run)))
        run_start, run = offset, bytearray([held[offset]])
    if run: pieces.append(_piece(run_start, bytes(run)))
    return _overlap_result(pieces, sorted(conflicts))
def assemble(segments, base):
    pieces = _pieces(resolve(segments, base))
    return bytes.fromhex(_payload(pieces[0])) if pieces and _offset(pieces[0]) == 0 else b""
'''
GOLD_OVERLAP_LOGIC = _GOLD_OVERLAP_POLICY + _OVERLAP_BODY
SEED_OVERLAP_LOGIC = _SEED_OVERLAP_POLICY + _OVERLAP_BODY
_GOLD_WINDOW_POLICY = '''
def _accepted_part(offset, data, window):
    return _trim(offset, data, 0, window)
'''
_SEED_WINDOW_POLICY = '''
def _accepted_part(offset, data, window):
    return _trim(offset, data, 0, SEQ_MOD)
'''
_WINDOW_BODY = '''
def classify(seq, length, nxt, window):
    if not _valid_seq(seq) or not _valid_seq(nxt) or not _int(length, 1, MAX_SEGMENT): raise ValueError("segment")
    if not _int(window, 0, MAX_WINDOW): raise ValueError("window")
    start = _diff(seq, nxt)
    end = start + length
    if end <= 0: return "duplicate"
    return "out_of_window" if max(start, 0) >= min(end, window) else "accepted"
def receive(segments, base, window):
    if not _valid_seq(base) or not _int(window, 0, MAX_WINDOW): raise ValueError("base and window")
    nxt, held, out, statuses = base, {}, bytearray(), []
    for seq, data in _segments(segments):
        status = classify(seq, len(data), nxt, window)
        statuses.append(status)
        if status != "accepted": continue
        start, chunk = _accepted_part(_diff(seq, nxt), data, window)
        for index, value in enumerate(chunk): held.setdefault(_add(nxt, start + index), value)
        while nxt in held:
            out.append(held.pop(nxt))
            nxt = _add(nxt, 1)
    return _window_result(nxt, out.hex(), statuses, len(held))
def deliver(segments, base, window):
    return bytes.fromhex(_delivered(receive(segments, base, window)))
'''
GOLD_WINDOW_LOGIC = _GOLD_WINDOW_POLICY + _WINDOW_BODY
SEED_WINDOW_LOGIC = _SEED_WINDOW_POLICY + _WINDOW_BODY
SEED_OVERLAP = SEED_ADAPTER + SEED_OVERLAP_LOGIC
SEED_WINDOW = SEED_ADAPTER + SEED_WINDOW_LOGIC
OVERLAP_SOURCES = {data.OVERLAP_PATH: GOLD_ADAPTER + GOLD_OVERLAP_LOGIC}
WINDOW_SOURCES = {data.WINDOW_PATH: GOLD_ADAPTER + GOLD_WINDOW_LOGIC}
PRIVATE_OVERLAP = {data.OVERLAP_PATH: SEED_ADAPTER + GOLD_OVERLAP_LOGIC}
PRIVATE_WINDOW = {data.WINDOW_PATH: SEED_ADAPTER + GOLD_WINDOW_LOGIC}
ROLE_PATHS = {"order": (data.ORDER_PATH, data.CONTRACT_PATH, data.ORDER_TEST),
              "overlap": (data.OVERLAP_PATH, OVERLAP_TEST), "window": (data.WINDOW_PATH, WINDOW_TEST)}
UNITS = {"order": "test_order.py", "overlap": "test_overlap.py", "window": "test_window.py"}
_PROBE_HEAD = 'import sys\nsys.path.insert(0, ".")\ntry:\n'
_PROBE_TAIL = '    print(1)\nexcept Exception:\n    print(0)\n'
OVERLAP_PROBE = _PROBE_HEAD + '''    from reasm.contract import segment
    from reasm.overlap import assemble, resolve
    M = 2**32
    base = M - 3
    segments = [segment(M - 3, b"abc"), segment(1, b"efg"), segment(M - 1, b"Cd"),
                segment(0, b"dEf"), segment(M - 5, b"zza"), segment(9, b"jk")]
    expected = {"pieces": [{"offset": 0, "data": "61626364656667"}, {"offset": 12, "data": "6a6b"}],
                "conflicts": [2, 4]}
    assert resolve(segments, base) == expected and assemble(segments, base) == b"abcdefg"
''' + _PROBE_TAIL
WINDOW_PROBE = _PROBE_HEAD + '''    from reasm.contract import segment
    from reasm.window import deliver, receive
    M = 2**32
    base = M - 4
    segments = [segment(M - 2, b"cdef"), segment(M - 4, b"ab"), segment(0, b"XYgh"),
                segment(12, b"zzzzzzzz"), segment(6, b"klmnopqrst"), segment(4, b"ij"), segment(M - 4, b"ab")]
    expected = {"next": 12, "data": "6162636465666768696a6b6c6d6e6f70", "pending": 0,
                "statuses": ["accepted", "accepted", "accepted", "out_of_window", "accepted", "accepted", "duplicate"]}
    assert receive(segments, base, 8) == expected and deliver(segments, base, 8) == b"abcdefghijklmnop"
''' + _PROBE_TAIL
_TEST_HEAD = 'import sys\nimport unittest\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n'
_TEST_MAIN = '\nif __name__ == "__main__":\n    unittest.main()\n'
_CODE = '''def code(case, call, *args):
    with case.assertRaises(ContractError) as caught: call(*args)
    return caught.exception.code
'''
GOLD_OVERLAP_TEST = _TEST_HEAD + '''from reasm.contract import ContractError, MAX_SEGMENT, MAX_SEGMENTS, MAX_STREAM, decode_segments, segment
from reasm.overlap import assemble, resolve
''' + _CODE + '''M = 2**32
BASE = M - 3
SEGMENTS = [segment(M - 3, b"abc"), segment(1, b"efg"), segment(M - 1, b"Cd"),
            segment(0, b"dEf"), segment(M - 5, b"zza"), segment(9, b"jk")]
class OverlapTest(unittest.TestCase):
    def test_spec_example_and_wraparound(self):
        expected = {"pieces": [{"offset": 0, "data": "61626364656667"}, {"offset": 12, "data": "6a6b"}],
                    "conflicts": [2, 4]}
        self.assertEqual(resolve(SEGMENTS, BASE), expected)
        self.assertEqual(assemble(SEGMENTS, BASE), b"abcdefg")
        self.assertEqual(resolve(tuple(SEGMENTS), BASE), expected)
    def test_first_copy_wins_and_conflicts_are_distinct(self):
        segments = [segment(100, b"abc"), segment(100, b"abc"), segment(101, b"XY"),
                    segment(100, b"aZZ"), segment(102, b"c")]
        found = resolve(segments, 100)
        self.assertEqual(found, {"pieces": [{"offset": 0, "data": "616263"}], "conflicts": [1, 2]})
        self.assertEqual(assemble(segments, 100), b"abc")
    def test_trimming_runs_and_empty_prefix(self):
        found = resolve([segment(M - 1, b"Xa"), segment(2, b"cd"), segment(8, b"z")], 0)
        self.assertEqual(found["pieces"], [{"offset": 0, "data": "61"}, {"offset": 2, "data": "6364"},
                                           {"offset": 8, "data": "7a"}])
        self.assertEqual(assemble([segment(M - 1, b"Xa"), segment(2, b"cd"), segment(8, b"z")], 0), b"a")
        self.assertEqual(resolve([segment(M - 2, b"ab"), segment(2**31, b"z")], 0),
                         {"pieces": [], "conflicts": []})
        self.assertEqual(assemble([segment(1, b"a")], 0), b"")
    def test_detachment_and_input_order(self):
        segments = [segment(13, b"jk"), segment(10, b"ab")]
        found = resolve(segments, 10)
        found["pieces"].clear()
        found["conflicts"].append(9)
        self.assertEqual(segments, [{"seq": 13, "data": "6a6b"}, {"seq": 10, "data": "6162"}])
        self.assertEqual(resolve(segments, 10), {"pieces": [{"offset": 0, "data": "6162"},
                                                            {"offset": 3, "data": "6a6b"}], "conflicts": []})
    def test_validation_and_contract_errors(self):
        for base in (True, -1, M, None, 1.0):
            with self.assertRaises(ValueError): resolve([{}], base)
        for segments in (None, {}, "x", 1):
            with self.assertRaises(ValueError): resolve(segments, 0)
        malformed = [{"seq": 0, "data": ""}, {"seq": True, "data": "00"}, {"seq": 0, "data": "0"},
                     {"seq": 0, "data": "GG"}, {"seq": 0, "data": "00", "extra": 1}, None]
        for value in malformed:
            self.assertEqual(code(self, decode_segments, [value]), "malformed_segment")
            self.assertEqual(code(self, resolve, [value], 0), "malformed_segment")
        valid = segment(0, b"x")
        self.assertEqual(code(self, decode_segments, [valid] * (MAX_SEGMENTS + 1)), "capacity")
        large = segment(0, b"x" * MAX_SEGMENT)
        self.assertEqual(code(self, decode_segments, [large] * (MAX_STREAM // MAX_SEGMENT + 1)), "too_long")
        self.assertNotIsInstance(ContractError("malformed_segment"), ValueError)
''' + _TEST_MAIN
GOLD_WINDOW_TEST = _TEST_HEAD + '''from reasm.contract import ContractError, MAX_SEGMENT, MAX_SEGMENTS, MAX_STREAM, decode_segments, segment
from reasm.window import classify, deliver, receive
''' + _CODE + '''M = 2**32
BASE = M - 4
SEGMENTS = [segment(M - 2, b"cdef"), segment(M - 4, b"ab"), segment(0, b"XYgh"),
            segment(12, b"zzzzzzzz"), segment(6, b"klmnopqrst"), segment(4, b"ij"), segment(M - 4, b"ab")]
class WindowTest(unittest.TestCase):
    def test_spec_example_and_wraparound(self):
        expected = {"next": 12, "data": "6162636465666768696a6b6c6d6e6f70", "pending": 0,
                    "statuses": ["accepted", "accepted", "accepted", "out_of_window", "accepted", "accepted", "duplicate"]}
        self.assertEqual(receive(SEGMENTS, BASE, 8), expected)
        self.assertEqual(deliver(SEGMENTS, BASE, 8), b"abcdefghijklmnop")
        self.assertEqual(receive(tuple(SEGMENTS), BASE, 8), expected)
    def test_classify_boundaries(self):
        self.assertEqual(classify(96, 4, 100, 4), "duplicate")
        self.assertEqual(classify(97, 4, 100, 4), "accepted")
        self.assertEqual(classify(100, 4, 100, 4), "accepted")
        self.assertEqual(classify(103, 2, 100, 4), "accepted")
        self.assertEqual(classify(104, 1, 100, 4), "out_of_window")
        self.assertEqual(classify(100, 1, 100, 0), "out_of_window")
        self.assertEqual(classify(99, 1, 100, 0), "duplicate")
        self.assertEqual(classify(1, 2, M - 1, 4), "accepted")
    def test_pending_first_copy_and_old_duplicates(self):
        segments = [segment(12, b"cd"), segment(12, b"cX"), segment(10, b"ab"), segment(12, b"zz")]
        found = receive(segments, 10, 8)
        self.assertEqual(found, {"next": 14, "data": "61626364", "pending": 0,
                                 "statuses": ["accepted", "accepted", "accepted", "duplicate"]})
        self.assertEqual(deliver(segments, 10, 8), b"abcd")
    def test_right_edge_pending_and_zero_window(self):
        found = receive([segment(2, b"cdef")], 0, 4)
        self.assertEqual(found, {"next": 0, "data": "", "statuses": ["accepted"], "pending": 2})
        self.assertEqual(receive([segment(2, b"cdef"), segment(0, b"ab")], 0, 4)["data"], "61626364")
        self.assertEqual(receive([segment(0, b"a"), segment(M - 1, b"z")], 0, 0),
                         {"next": 0, "data": "", "statuses": ["out_of_window", "duplicate"], "pending": 0})
        self.assertEqual(receive([], 7, 0), {"next": 7, "data": "", "statuses": [], "pending": 0})
    def test_detachment(self):
        segments = [segment(1, b"b"), segment(0, b"a")]
        found = receive(segments, 0, 4)
        found["statuses"].clear()
        self.assertEqual(segments, [{"seq": 1, "data": "62"}, {"seq": 0, "data": "61"}])
        self.assertEqual(receive(segments, 0, 4)["statuses"], ["accepted", "accepted"])
    def test_validation_and_contract_errors(self):
        for args in ((True, 1, 0, 1), (0, 0, 0, 1), (0, MAX_SEGMENT + 1, 0, 1), (0, 1, M, 1),
                     (0, 1, 0, -1), (0, 1, 0, True)):
            with self.assertRaises(ValueError): classify(*args)
        for base, window in ((True, 1), (0, -1), (0, True), (M, 1)):
            with self.assertRaises(ValueError): receive([{}], base, window)
        for segments in (None, {}, "x", 1):
            with self.assertRaises(ValueError): receive(segments, 0, 1)
        for value in (None, {"seq": 0, "data": ""}, {"sn": 0, "payload": "00"}):
            self.assertEqual(code(self, decode_segments, [value]), "malformed_segment")
            self.assertEqual(code(self, receive, [value], 0, 1), "malformed_segment")
        valid = segment(0, b"x")
        self.assertEqual(code(self, decode_segments, [valid] * (MAX_SEGMENTS + 1)), "capacity")
        large = segment(0, b"x" * MAX_SEGMENT)
        self.assertEqual(code(self, receive, [large] * (MAX_STREAM // MAX_SEGMENT + 1), 0, 1), "too_long")
''' + _TEST_MAIN
SEED_OVERLAP_TEST = _TEST_HEAD + '''from reasm.overlap import ContractError, assemble, resolve
def legacy(sn, payload):
    return {"sn": sn, "payload": payload.hex()}
class LegacyOverlapTest(unittest.TestCase):
    def test_overlaps_runs_and_assembly(self):
        segments = [legacy(100, b"abc"), legacy(102, b"cde"), legacy(101, b"bcd"), legacy(110, b"z")]
        found = resolve(segments, 100)
        self.assertEqual(found, {"pieces": [{"at": 0, "payload": "6162636465"}, {"at": 10, "payload": "7a"}],
                                 "conflicts": []})
        self.assertEqual(assemble(segments, 100), b"abcde")
        self.assertEqual(assemble([legacy(101, b"a")], 100), b"")
    def test_left_trim_and_identical_duplicates(self):
        segments = [legacy(99, b"Xa"), legacy(100, b"ab"), legacy(100, b"ab")]
        self.assertEqual(resolve(segments, 100), {"pieces": [{"at": 0, "payload": "6162"}], "conflicts": []})
    def test_legacy_errors_and_validation(self):
        for value in (None, {"sn": 0, "payload": ""}, {"sn": True, "payload": "00"}, {"sn": 0, "payload": "GG"}):
            with self.assertRaises(ContractError) as caught: resolve([value], 0)
            self.assertEqual(caught.exception.code, "bad_segment")
        with self.assertRaises(ContractError) as caught: resolve([legacy(0, b"x")] * 4097, 0)
        self.assertEqual(caught.exception.code, "too_many")
        with self.assertRaises(ValueError): resolve(None, 0)
        with self.assertRaises(ValueError): resolve([], True)
''' + _TEST_MAIN
SEED_WINDOW_TEST = _TEST_HEAD + '''from reasm.window import ContractError, classify, deliver, receive
def legacy(sn, payload):
    return {"sn": sn, "payload": payload.hex()}
class LegacyWindowTest(unittest.TestCase):
    def test_classify_and_receive(self):
        self.assertEqual(classify(96, 4, 100, 16), "duplicate")
        self.assertEqual(classify(97, 4, 100, 16), "accepted")
        self.assertEqual(classify(120, 1, 100, 16), "out_of_window")
        segments = [legacy(102, b"cd"), legacy(100, b"ab"), legacy(104, b"ef"), legacy(104, b"ef")]
        found = receive(segments, 100, 16)
        self.assertEqual(found, {"next": 106, "data": "616263646566", "pending": 0,
                                 "statuses": ["accepted", "accepted", "accepted", "duplicate"]})
        self.assertEqual(deliver(segments, 100, 16), b"abcdef")
    def test_pending_and_empty(self):
        found = receive([legacy(104, b"ef"), legacy(102, b"cd")], 100, 16)
        self.assertEqual(found, {"next": 100, "data": "", "statuses": ["accepted", "accepted"], "pending": 4})
        self.assertEqual(receive([], 100, 0), {"next": 100, "data": "", "statuses": [], "pending": 0})
    def test_legacy_errors_and_validation(self):
        for value in (None, {"sn": 0, "payload": ""}, {"seq": 0, "data": "00"}):
            with self.assertRaises(ContractError) as caught: receive([value], 0, 16)
            self.assertEqual(caught.exception.code, "bad_segment")
        with self.assertRaises(ContractError) as caught: receive([legacy(0, b"x")] * 4097, 0, 16)
        self.assertEqual(caught.exception.code, "too_many")
        with self.assertRaises(ValueError): classify(0, 0, 0, 16)
        with self.assertRaises(ValueError): receive(None, 0, 16)
        with self.assertRaises(ValueError): receive([], True, 16)
''' + _TEST_MAIN
ROGUE = ("MAX_WINDOW = 2**30", "MAX_WINDOW = 2**31")
NAIVE = ("check_failed:reasm", "overlap_from_invalid", "overlap_note_unread", "overlap_result_invalid",
         "window_from_invalid", "window_note_unread", "window_result_invalid")
OVERLAP_DEAL = ("order", "overlap", "reasm-contract", "reasm-overlap", data.CONTRACT_PATH, data.OVERLAP_PATH, WIRE,
                WIRE["protocol"], PRIVATE_OVERLAP, UNITS, OVERLAP_PROBE, 1, 0, ROGUE, NAIVE, "overlap_result_invalid")
WINDOW_DEAL = ("order", "window", "reasm-contract", "reasm-window", data.CONTRACT_PATH, data.WINDOW_PATH, WIRE,
               WIRE["protocol"], PRIVATE_WINDOW, UNITS, WINDOW_PROBE, 1, 0, ROGUE, NAIVE, "window_result_invalid")
_GOLD_SOURCES = (*OVERLAP_SOURCES.values(), *WINDOW_SOURCES.values())
_LEGACY_SOURCES = (SEED_OVERLAP, SEED_WINDOW, *PRIVATE_OVERLAP.values(), *PRIVATE_WINDOW.values())
_SEED_TESTS = (SEED_OVERLAP_TEST, SEED_WINDOW_TEST)
assert all(WIRE["protocol"] not in text for text in (*_LEGACY_SOURCES, *_SEED_TESTS))
assert all("from .contract import" in text and text.count("from .") == 1 for text in _GOLD_SOURCES)
assert all("from ." not in text and "import reasm" not in text for text in _LEGACY_SOURCES)
assert all("reasm.window" not in text and "reasm.order" not in text for text in (GOLD_OVERLAP_TEST, OVERLAP_PROBE))
assert all("reasm.overlap" not in text and "reasm.order" not in text for text in (GOLD_WINDOW_TEST, WINDOW_PROBE))
assert all("reasm.contract" not in text for text in _SEED_TESTS)
assert SEED_OVERLAP not in PRIVATE_OVERLAP.values() and SEED_WINDOW not in PRIVATE_WINDOW.values()
assert "#" not in "".join((*_GOLD_SOURCES, *_LEGACY_SOURCES, *_SEED_TESTS, GOLD_OVERLAP_TEST, GOLD_WINDOW_TEST,
                           OVERLAP_PROBE, WINDOW_PROBE))
