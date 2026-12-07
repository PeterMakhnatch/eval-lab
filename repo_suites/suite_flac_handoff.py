from __future__ import annotations

from . import suite_flac_data as data

NAME = "flac-lossless-audio"
WIRE = {"order_field": "order", "params_field": "params", "warmup_field": "warmup",
        "partition_rule": "first_partition_minus_order", "reset_rule": "warmup_every_block",
        "protocol": "flac_fixed_rice_v1"}
RICE_TEST = "tests/test_rice.py"
PREDICT_TEST = "tests/test_predict.py"
GOLD_WIRE = data.FUTURE + '''from .contract import (COEFFS, COUNT_FIELD, DATA_FIELD, FIRST_FIELD, MAX_BLOCK, MAX_CODED_BYTES, MAX_FRAMES,
                       MAX_ORDER, MAX_PARAM, MAX_PARTITION_ORDER, MAX_QUOTIENT, MIN_BLOCK, ORDER_FIELD, PARAMS_FIELD,
                       PARTITION_FIELD, RESIDUAL_FIELD, WARMUP_FIELD, BitReader, BitWriter, ContractError, decode_block,
                       decode_coded, decode_signal, encode_block, encode_coded, fold, sample_range, unfold, valid_bps)
def _error(code):
    return ContractError(code)
def _writer():
    return BitWriter()
def _reader(data):
    return BitReader(data)
def _coded(count, order, partition_order, params, data):
    return encode_coded(count, order, partition_order, params, data)
def _uncoded(value):
    found = decode_coded(value)
    keys = (COUNT_FIELD, ORDER_FIELD, PARTITION_FIELD, PARAMS_FIELD)
    return (*(found[key] for key in keys), bytes.fromhex(found[DATA_FIELD]))
def _signal(samples, bps):
    return decode_signal(samples, bps)
def _block(first, count, order, warmup, residual, bps):
    return encode_block(first, count, order, warmup, residual, bps)
def _unblock(value, bps):
    found = decode_block(value, bps)
    return tuple(found[key] for key in (FIRST_FIELD, COUNT_FIELD, ORDER_FIELD, WARMUP_FIELD, RESIDUAL_FIELD))
'''
SEED_WIRE = data.FUTURE + '''LEGACY = "flac_fixed_rice_v0"
MIN_BPS, MAX_BPS, MIN_BLOCK, MAX_BLOCK, MAX_SAMPLES, MAX_FRAMES = 4, 24, 16, 4096, 2**16, 4096
MAX_ORDER, MAX_PARTITION_ORDER, MAX_PARAM, MAX_QUOTIENT, MAX_CODED_BYTES = 4, 8, 14, 1024, 2**20
COEFFS = ((), (1,), (2, -1), (3, -3, 1), (4, -6, 4, -1))
CODES = {"malformed_signal": "bad_signal", "malformed_block": "bad_block", "malformed_coded": "bad_coded",
         "truncated": "short", "out_of_range": "range", "capacity": "too_big"}
HEX = frozenset("0123456789abcdef")
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def _error(code):
    return ContractError(CODES[code])
def _check(ok, code):
    if not ok: raise _error(code)
def valid_bps(value):
    return _int(value, MIN_BPS, MAX_BPS)
def sample_range(bps):
    if not valid_bps(bps): raise ValueError("bps is an int in [MIN_BPS, MAX_BPS]")
    return [-2 ** (bps - 1), 2 ** (bps - 1) - 1]
def fold(value):
    return 2 * value if value >= 0 else -2 * value - 1
def unfold(value):
    return -(value >> 1) - 1 if value % 2 else value >> 1
class _Writer:
    def __init__(self):
        self.parts = []
    def write(self, value, width):
        if width: self.parts.append(format(value, "b").zfill(width))
    def unary(self, count):
        self.parts.append("0" * count + "1")
    def getvalue(self):
        text = "".join(self.parts)
        text += "0" * (-len(text) % 8)
        return int(text or "0", 2).to_bytes(len(text) // 8, "big")
class _Reader:
    def __init__(self, data):
        self.text, self.at = "".join(format(byte, "08b") for byte in data), 0
    def read(self, width):
        _check(self.at + width <= len(self.text), "truncated")
        self.at += width
        return int(self.text[self.at - width:self.at] or "0", 2)
    def unary(self):
        end = self.text.find("1", self.at, self.at + MAX_QUOTIENT + 1)
        _check(end >= 0 or self.remaining() <= MAX_QUOTIENT, "capacity")
        _check(end >= 0, "truncated")
        count, self.at = end - self.at, end + 1
        return count
    def align(self):
        return self.read(-self.at % 8)
    def remaining(self):
        return len(self.text) - self.at
def _writer():
    return _Writer()
def _reader(data):
    return _Reader(data)
def _coded(count, order, partition_order, params, data):
    return {"n": count, "o": order, "p": partition_order, "k": list(params), "hex": data.hex()}
def _uncoded(value):
    _check(type(value) is dict and set(value) == {"n", "o", "p", "k", "hex"}, "malformed_coded")
    count, order, partition_order, params, text = (value[key] for key in ("n", "o", "p", "k", "hex"))
    _check(_int(count, 1, MAX_BLOCK) and _int(order, 0, min(MAX_ORDER, count)), "malformed_coded")
    _check(_int(partition_order, 0, MAX_PARTITION_ORDER) and type(params) is list, "malformed_coded")
    _check(count % 2 ** partition_order == 0 and count >> partition_order >= order, "malformed_coded")
    _check(len(params) == 2 ** partition_order and all(_int(param, 0, MAX_PARAM) for param in params), "malformed_coded")
    _check(type(text) is str and len(text) % 2 == 0 and len(text) <= 2 * MAX_CODED_BYTES and set(text) <= HEX, "malformed_coded")
    return count, order, partition_order, list(params), bytes.fromhex(text)
def _signal(samples, bps):
    _check(valid_bps(bps) and type(samples) is list and 1 <= len(samples) <= MAX_SAMPLES, "malformed_signal")
    low, high = sample_range(bps)
    _check(all(_int(sample, low, high) for sample in samples), "malformed_signal")
    return list(samples)
def _block(first, count, order, warmup, residual, bps):
    return [first, count, order, list(warmup), list(residual)]
def _unblock(value, bps):
    _check(valid_bps(bps) and type(value) is list and len(value) == 5, "malformed_block")
    first, count, order, warmup, residual = value
    _check(_int(first, 0, MAX_SAMPLES - 1) and _int(count, 1, min(MAX_BLOCK, MAX_SAMPLES - first)), "malformed_block")
    _check(_int(order, 0, min(MAX_ORDER, count)) and type(warmup) is list and type(residual) is list, "malformed_block")
    _check(len(warmup) in (0, order) and len(warmup) + len(residual) == count, "malformed_block")
    (low, high), limit = sample_range(bps), 2 ** (bps + 3)
    _check(all(_int(sample, low, high) for sample in warmup), "malformed_block")
    _check(all(_int(value, -limit, limit) for value in residual), "malformed_block")
    return first, count, order, list(warmup), list(residual)
'''
_HELPERS = '''
def _int(value, low, high):
    return type(value) is int and low <= value <= high
def _ints(values):
    return type(values) in (list, tuple) and all(type(value) is int for value in values)
'''
_GOLD_SIZES = '''
def _sizes(count, order, partition_order):
    size = count >> partition_order
    return [size - order] + [size] * (2 ** partition_order - 1)
'''
_SEED_SIZES = '''
def _sizes(count, order, partition_order):
    size = count >> partition_order
    return [size] * (2 ** partition_order - 1) + [size - order]
'''
_RICE_BODY = _HELPERS + '''def _fits(count, order, partition_order):
    return count % 2 ** partition_order == 0 and count >> partition_order >= order
def partition_sizes(count, order, partition_order):
    valid = _int(count, 1, MAX_BLOCK) and _int(order, 0, min(MAX_ORDER, count))
    if not (valid and _int(partition_order, 0, MAX_PARTITION_ORDER) and _fits(count, order, partition_order)):
        raise ValueError("count, order and partition order must fit the partition rule")
    return _sizes(count, order, partition_order)
def _parts(residual, count, order, partition_order):
    sizes = partition_sizes(count, order, partition_order)
    if not _ints(residual) or len(residual) != count - order: raise ValueError("residual holds count - order ints")
    parts, start = [], 0
    for size in sizes:
        parts.append([fold(value) for value in residual[start:start + size]])
        start += size
    return parts
def _choose(folds):
    costs = [sum(item >> param for item in folds) + len(folds) * (1 + param) for param in range(MAX_PARAM + 1)]
    return costs.index(min(costs)), min(costs)
def rice_cost(values, param):
    if not _ints(values) or not _int(param, 0, MAX_PARAM): raise ValueError("ints and a param in [0, MAX_PARAM]")
    return sum((fold(value) >> param) + 1 + param for value in values)
def best_param(values):
    if not _ints(values): raise ValueError("values are ints")
    return _choose([fold(value) for value in values])[0]
def best_partition_order(residual, count, order):
    _parts(residual, count, order, 0)
    costs = []
    for partition_order in range(MAX_PARTITION_ORDER + 1):
        if not _fits(count, order, partition_order): break
        costs.append(sum(4 + _choose(part)[1] for part in _parts(residual, count, order, partition_order)))
    return costs.index(min(costs))
def encode_residual(residual, count, order, partition_order):
    parts, writer, params = _parts(residual, count, order, partition_order), _writer(), []
    for folds in parts:
        param = _choose(folds)[0]
        if any(item >> param > MAX_QUOTIENT for item in folds): raise _error("capacity")
        params.append(param)
        for item in folds:
            writer.unary(item >> param)
            writer.write(item % 2 ** param, param)
    data = writer.getvalue()
    if len(data) > MAX_CODED_BYTES: raise _error("capacity")
    return _coded(count, order, partition_order, params, data)
def decode_residual(coded):
    count, order, partition_order, params, data = _uncoded(coded)
    reader, found = _reader(data), []
    for size, param in zip(_sizes(count, order, partition_order), params):
        for _ in range(size):
            found.append(unfold((reader.unary() << param) | reader.read(param)))
    if reader.align() or reader.remaining(): raise _error("malformed_coded")
    return found
'''
_GOLD_RESET = '''
def _analyze_blocks(signal, block):
    found = []
    for first in range(0, len(signal), block):
        samples = signal[first:first + block]
        order = best_order(samples)
        found.append((first, len(samples), order, samples[:order], fixed_residual(samples, order)))
    return found
def _restore_blocks(blocks):
    return [fixed_restore(warmup, residual, order) for _, _, order, warmup, residual in blocks]
'''
_SEED_RESET = '''
def _analyze_blocks(signal, block):
    found, tail = [], []
    for first in range(0, len(signal), block):
        samples = signal[first:first + block]
        order = best_order(samples)
        if not tail: found.append((first, len(samples), order, samples[:order], fixed_residual(samples, order)))
        else: found.append((first, len(samples), order, [], fixed_residual(tail[len(tail) - order:] + samples, order)))
        tail = samples
    return found
def _restore_blocks(blocks):
    found, tail = [], []
    for _, _, order, warmup, residual in blocks:
        if warmup or not order: found.append(fixed_restore(warmup, residual, order))
        elif len(tail) < order: raise _error("malformed_block")
        else: found.append(fixed_restore(tail[len(tail) - order:], residual, order)[order:])
        tail = found[-1]
    return found
'''
_PREDICT_BODY = _HELPERS + '''def fixed_residual(samples, order):
    if not _int(order, 0, MAX_ORDER) or not _ints(samples) or len(samples) < order:
        raise ValueError("an order in [0, MAX_ORDER] and at least order int samples")
    coeffs = COEFFS[order]
    return [samples[n] - sum(c * samples[n - 1 - j] for j, c in enumerate(coeffs)) for n in range(order, len(samples))]
def fixed_restore(warmup, residual, order):
    if not _int(order, 0, MAX_ORDER) or not _ints(warmup) or len(warmup) != order or not _ints(residual):
        raise ValueError("an order in [0, MAX_ORDER], order int warm-up samples and int residuals")
    found, coeffs = list(warmup), COEFFS[order]
    for value in residual:
        found.append(value + sum(c * found[-1 - j] for j, c in enumerate(coeffs)))
    return found
def best_order(samples):
    if not _ints(samples) or not samples: raise ValueError("at least 1 int sample")
    top = min(MAX_ORDER, len(samples) - 1)
    costs = [sum(abs(value) for value in fixed_residual(samples, order)[top - order:]) for order in range(top + 1)]
    return costs.index(min(costs))
def analyze(samples, bps, block):
    if not _int(block, MIN_BLOCK, MAX_BLOCK): raise ValueError("block is an int in [MIN_BLOCK, MAX_BLOCK]")
    signal = _signal(samples, bps)
    return [_block(*item, bps) for item in _analyze_blocks(signal, block)]
def restore(blocks, bps):
    if not valid_bps(bps): raise ValueError("bps is valid")
    if type(blocks) is not list or not 1 <= len(blocks) <= MAX_FRAMES: raise _error("malformed_block")
    decoded = [_unblock(block, bps) for block in blocks]
    if any(after[0] != before[0] + before[1] for before, after in zip(decoded, decoded[1:])):
        raise _error("malformed_block")
    low, high = sample_range(bps)
    found = [sample for samples in _restore_blocks(decoded) for sample in samples]
    if not all(low <= sample <= high for sample in found): raise _error("out_of_range")
    return found
'''
GOLD_RICE_LOGIC = _GOLD_SIZES + _RICE_BODY
SEED_RICE_LOGIC = _SEED_SIZES + _RICE_BODY
GOLD_PREDICT_LOGIC = _GOLD_RESET + _PREDICT_BODY
SEED_PREDICT_LOGIC = _SEED_RESET + _PREDICT_BODY
SEED_RICE = SEED_WIRE + SEED_RICE_LOGIC
SEED_PREDICT = SEED_WIRE + SEED_PREDICT_LOGIC
RICE_SOURCES = {data.RICE_PATH: GOLD_WIRE + GOLD_RICE_LOGIC}
PREDICT_SOURCES = {data.PREDICT_PATH: GOLD_WIRE + GOLD_PREDICT_LOGIC}
PRIVATE_RICE = {data.RICE_PATH: SEED_WIRE + GOLD_RICE_LOGIC}
PRIVATE_PREDICT = {data.PREDICT_PATH: SEED_WIRE + GOLD_PREDICT_LOGIC}
ROLE_PATHS = {"framing": (data.FRAMING_PATH, data.CONTRACT_PATH, data.FRAMING_TEST),
              "rice": (data.RICE_PATH, RICE_TEST), "predict": (data.PREDICT_PATH, PREDICT_TEST)}
UNITS = {"framing": "test_framing.py", "rice": "test_rice.py", "predict": "test_predict.py"}
_PROBE_HEAD = 'import sys\nsys.path.insert(0, ".")\ntry:\n'
_PROBE_TAIL = '    print(1)\nexcept Exception:\n    print(0)\n'
RICE_PROBE = _PROBE_HEAD + '''    from flac.contract import decode_coded
    from flac.rice import best_partition_order, decode_residual, encode_residual, partition_sizes
    MIXED = [40, -40, 1, 0, -1, 0]
    coded = encode_residual(MIXED, 8, 2, 1)
    assert decode_coded(coded) == {"count": 8, "order": 2, "partition_order": 1, "params": [5, 0], "data": "302f36"}
    assert decode_residual(coded) == MIXED and best_partition_order(MIXED, 8, 2) == 1
    assert partition_sizes(16, 2, 2) == [2, 4, 4, 4]
''' + _PROBE_TAIL
PREDICT_PROBE = _PROBE_HEAD + '''    from flac.contract import encode_block
    from flac.predict import analyze, restore
    RAMP = [3 * n for n in range(20)]
    blocks = analyze(RAMP, 16, 16)
    assert blocks == [encode_block(0, 16, 2, [0, 3], [0] * 14, 16), encode_block(16, 4, 2, [48, 51], [0, 0], 16)]
    assert restore(blocks, 16) == RAMP and restore(blocks[1:], 16) == RAMP[16:]
''' + _PROBE_TAIL
_TEST_HEAD = 'import sys\nimport unittest\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n'
_TEST_MAIN = '\nif __name__ == "__main__":\n    unittest.main()\n'
_CODE = '''def code(case, call, *args):
    with case.assertRaises(ContractError) as caught: call(*args)
    return caught.exception.code
'''
GOLD_RICE_TEST = _TEST_HEAD + '''from flac.contract import ContractError, decode_coded, encode_coded
from flac.rice import best_param, best_partition_order, decode_residual, encode_residual, partition_sizes, rice_cost
''' + _CODE + '''MIXED = [40, -40, 1, 0, -1, 0]
SPLIT = {"count": 8, "order": 2, "partition_order": 1, "params": [5, 0], "data": "302f36"}
def wave(count):
    return [((n * 37) % 23 - 11) * (1 + 40 * (n % 5 == 0)) for n in range(count)]
def cost(parts):
    return sum(4 + rice_cost(part, best_param(part)) for part in parts)
class RiceTest(unittest.TestCase):
    def test_spec_examples(self):
        self.assertEqual(partition_sizes(16, 2, 2), [2, 4, 4, 4])
        self.assertEqual(encode_residual([3, -2], 2, 0, 0), {"count": 2, "order": 0, "partition_order": 0, "params": [2], "data": "6e"})
        self.assertEqual(encode_residual(MIXED, 8, 2, 1), SPLIT)
        self.assertEqual(decode_residual(SPLIT), MIXED)
        self.assertEqual(best_partition_order(MIXED, 8, 2), 1)
        self.assertEqual([cost([MIXED]), cost([MIXED[:2], MIXED[2:]]), cost([[], MIXED[:2], MIXED[2:4], MIXED[4:]])], [43, 31, 39])
    def test_first_partition_is_shortened_by_the_order(self):
        self.assertEqual(partition_sizes(8, 2, 1), [2, 4])
        self.assertEqual(partition_sizes(16, 4, 2), [0, 4, 4, 4])
        self.assertEqual(partition_sizes(32, 3, 3), [1, 4, 4, 4, 4, 4, 4, 4])
        self.assertEqual(partition_sizes(4096, 4, 8), [12] + [16] * 255)
        self.assertEqual(partition_sizes(16, 0, 4), [1] * 16)
        self.assertEqual(partition_sizes(16, 3, 0), [13])
        parts = [[300], [0, 1, -1, 0], [2, 2, -2, 2], [-90, 70, -50, 30]]
        residual = [value for part in parts for value in part]
        coded = encode_residual(residual, 16, 3, 2)
        self.assertEqual(coded["params"], [best_param(part) for part in parts])
        self.assertEqual(decode_residual(coded), residual)
        self.assertEqual(best_partition_order(residual, 16, 3), 2)
        wide = encode_residual([0] * 6 + [1000, -1000] + [0] * 6, 16, 2, 1)
        self.assertEqual([wide["params"], decode_residual(wide)], [[0, 8], [0] * 6 + [1000, -1000] + [0] * 6])
    def test_costs(self):
        self.assertEqual([rice_cost([], 3), rice_cost((3, -2), 2), rice_cost([40, -40], 5)], [0, 7, 16])
        self.assertEqual([best_param([]), best_param([1, 0, -1, 0]), best_param((40, -40)), best_param([2 ** 30])], [0, 0, 5, 14])
        self.assertEqual(best_partition_order([0] * 16, 16, 0), 0)
        self.assertEqual(best_partition_order([0], 1, 0), 0)
    def test_quotient_limit_and_reader_errors(self):
        edge = encode_residual([2 ** 23], 1, 0, 0)
        self.assertEqual(edge["params"], [14])
        self.assertEqual(decode_residual(edge), [2 ** 23])
        self.assertEqual(code(self, encode_residual, [2 ** 23 + 2 ** 13], 1, 0, 0), "capacity")
        self.assertEqual(decode_residual(encode_coded(2, 0, 0, [0], b"\\xc0")), [0, 0])
        self.assertEqual(code(self, decode_residual, encode_coded(2, 0, 0, [0], b"\\x80")), "truncated")
        self.assertEqual(code(self, decode_residual, encode_coded(1, 0, 0, [0], bytes(128))), "truncated")
        self.assertEqual(code(self, decode_residual, encode_coded(1, 0, 0, [0], bytes(129))), "capacity")
        self.assertEqual(code(self, decode_residual, encode_coded(1, 0, 0, [8], b"\\x80")), "truncated")
        self.assertEqual(code(self, decode_residual, encode_coded(2, 0, 0, [0], b"\\xc1")), "malformed_coded")
        self.assertEqual(code(self, decode_residual, encode_coded(2, 0, 0, [0], b"\\xc0\\x00")), "malformed_coded")
    def test_round_trip_every_partition_order(self):
        for count, order in ((1, 1), (16, 0), (16, 4), (64, 3), (256, 2), (1024, 1)):
            residual = wave(count - order)
            for partition_order in range(9):
                if count % 2 ** partition_order or count >> partition_order < order: continue
                coded = encode_residual(residual, count, order, partition_order)
                self.assertEqual(decode_coded(coded), coded)
                self.assertEqual(decode_residual(coded), residual)
            self.assertIn(best_partition_order(tuple(residual), count, order), range(9))
    def test_validation(self):
        for args in ((0, 0, 0), (4097, 0, 0), (True, 0, 0), (16, 5, 0), (2, 3, 0), (16, -1, 0), (16, 0, 9), (12, 0, 3),
                     (16, 3, 3), (16, 0, 1.0), (16.0, 0, 0)):
            with self.assertRaises(ValueError): partition_sizes(*args)
        for values, param in (([1.0], 0), ([True], 0), ([1], 15), ([1], -1), ({1}, 0), ([1], None)):
            with self.assertRaises(ValueError): rice_cost(values, param)
        for call, args in ((best_param, ([1, "2"],)), (best_param, (None,)), (best_partition_order, ([0] * 6, 8, 5)),
                           (best_partition_order, ([0] * 5, 8, 2)), (encode_residual, ([0] * 6, 8, 2, 3)),
                           (encode_residual, ((0,) * 7, 8, 2, 1)), (encode_residual, ([0] * 5 + [False], 8, 2, 1))):
            with self.assertRaises(ValueError): call(*args)
        self.assertEqual(code(self, decode_residual, None), "malformed_coded")
        self.assertEqual(code(self, decode_residual, {**SPLIT, "params": [5]}), "malformed_coded")
        self.assertEqual(code(self, decode_residual, {**SPLIT, "data": "302F36"}), "malformed_coded")
        self.assertEqual(code(self, decode_residual, {"n": 8, "o": 2, "p": 1, "k": [5, 0], "hex": "302f36"}), "malformed_coded")
''' + _TEST_MAIN
GOLD_PREDICT_TEST = _TEST_HEAD + '''from flac.contract import ContractError, decode_block, encode_block
from flac.predict import analyze, best_order, fixed_residual, fixed_restore, restore
''' + _CODE + '''RAMP = [3 * n for n in range(20)]
class PredictTest(unittest.TestCase):
    def test_spec_examples(self):
        self.assertEqual(fixed_residual([1, 4, 9, 16, 25], 2), [2, 2, 2])
        self.assertEqual(fixed_restore([1, 4], [2, 2, 2], 2), [1, 4, 9, 16, 25])
        self.assertEqual(best_order([1, 4, 9, 16, 25]), 3)
        self.assertEqual(analyze(RAMP, 16, 16), [encode_block(0, 16, 2, [0, 3], [0] * 14, 16),
                                                 encode_block(16, 4, 2, [48, 51], [0, 0], 16)])
    def test_every_block_resets_and_decodes_alone(self):
        samples = [n * n - 40 * n for n in range(50)]
        blocks = analyze(samples, 12, 16)
        self.assertEqual([[block["first"], block["count"], block["order"]] for block in blocks],
                         [[0, 16, 3], [16, 16, 3], [32, 16, 3], [48, 2, 1]])
        for block in blocks:
            start, order = block["first"], block["order"]
            self.assertEqual(block["warmup"], samples[start:start + order])
            self.assertEqual(block["residual"], fixed_residual(samples[start:start + block["count"]], order))
            self.assertEqual(restore([block], 12), samples[start:start + block["count"]])
        self.assertEqual(restore(blocks, 12), samples)
        self.assertEqual(restore(blocks[2:], 12), samples[32:])
    def test_best_order_and_fixed_predictor(self):
        self.assertEqual([best_order([5]), best_order([1, 1]), best_order([0, 0, 0]), best_order((2, 4, 8, 16, 32, 64))], [0, 1, 0, 4])
        self.assertEqual(best_order([7, 7, 7, 7, 7, 9]), 1)
        self.assertEqual([fixed_residual([0, 0, 0, 0, 1], 4), fixed_residual((7, -3), 0), fixed_restore([], [], 0)], [[1], [7, -3], []])
        self.assertEqual(fixed_restore((0, 0, 0, 0), [1, 0], 4), [0, 0, 0, 0, 1, 4])
        samples = [(n * n * 5) % 41 - 20 for n in range(12)]
        for order in range(5):
            residual = fixed_residual(samples, order)
            self.assertEqual(fixed_restore(samples[:order], residual, order), samples)
    def test_round_trip_extremes(self):
        for bps in (4, 8, 24):
            low, high = -2 ** (bps - 1), 2 ** (bps - 1) - 1
            samples = [high if n % 3 else low for n in range(37)] + [low, high] * 5
            blocks = analyze(samples, bps, 16)
            self.assertEqual(restore(blocks, bps), samples)
            self.assertTrue(all(decode_block(block, bps) == block for block in blocks))
    def test_validation_and_errors(self):
        for args in (([1, 2], 5), ([1, 2], 3), ([1.0], 0), ([True], 0), ({1}, 0), ([1], -1)):
            with self.assertRaises(ValueError): fixed_residual(*args)
        for args in (([1], [], 2), ([1], [], 0), ([], [1.0], 0), ([], [], 5), ((1,), [None], 1)):
            with self.assertRaises(ValueError): fixed_restore(*args)
        for samples in ([], (), [1.5], None):
            with self.assertRaises(ValueError): best_order(samples)
        for block in (15, 4097, True, 16.0):
            with self.assertRaises(ValueError): analyze("x", 3, block)
        for samples, bps in (([], 16), ([1], 3), ([128], 8), ([True], 8), ((1,), 8), ([0] * 65537, 8)):
            self.assertEqual(code(self, analyze, samples, bps, 16), "malformed_signal")
        for blocks, bps in (("x", 25), ([], True)):
            with self.assertRaises(ValueError): restore(blocks, bps)
        block = encode_block(0, 2, 1, [127], [1], 8)
        for blocks in (block, [], [block] * 4097, [{**block, "order": 2}], [block, block]):
            self.assertEqual(code(self, restore, blocks, 8), "malformed_block")
        self.assertEqual(code(self, restore, [block], 8), "out_of_range")
        low = encode_block(5, 2, 0, [], [-128, 127], 8)
        self.assertEqual(restore([low, encode_block(7, 1, 0, [], [0], 8)], 8), [-128, 127, 0])
        self.assertEqual(code(self, restore, [low, encode_block(8, 1, 0, [], [0], 8)], 8), "malformed_block")
''' + _TEST_MAIN
SEED_RICE_TEST = _TEST_HEAD + '''from flac.rice import ContractError, best_param, best_partition_order, decode_residual, encode_residual, partition_sizes, rice_cost
class LegacyRiceTest(unittest.TestCase):
    def test_legacy_coding(self):
        self.assertEqual(encode_residual([3, -2], 2, 0, 0), {"n": 2, "o": 0, "p": 0, "k": [2], "hex": "6e"})
        self.assertEqual(decode_residual({"n": 2, "o": 0, "p": 0, "k": [2], "hex": "6e"}), [3, -2])
        self.assertEqual([partition_sizes(16, 0, 2), partition_sizes(16, 3, 0)], [[4, 4, 4, 4], [13]])
        self.assertEqual([rice_cost([3, -2], 2), best_param([]), best_param([40, -40])], [7, 0, 5])
        self.assertEqual(best_partition_order([0] * 16, 16, 0), 0)
    def test_round_trips(self):
        residual = [((n * 29) % 17 - 8) * (n % 7 + 1) for n in range(61)]
        for partition_order in range(4):
            self.assertEqual(decode_residual(encode_residual(residual, 64, 3, partition_order)), residual)
    def test_legacy_errors(self):
        for coded, wanted in (({"count": 2}, "bad_coded"), ({"n": 2, "o": 0, "p": 0, "k": [0], "hex": "80"}, "short"),
                              ({"n": 1, "o": 0, "p": 0, "k": [0], "hex": "00" * 129}, "too_big")):
            with self.assertRaises(ContractError) as caught: decode_residual(coded)
            self.assertEqual(caught.exception.code, wanted)
        with self.assertRaises(ContractError) as caught: encode_residual([2 ** 24], 1, 0, 0)
        self.assertEqual(caught.exception.code, "too_big")
        with self.assertRaises(ValueError): partition_sizes(12, 0, 3)
''' + _TEST_MAIN
SEED_PREDICT_TEST = _TEST_HEAD + '''from flac.predict import ContractError, analyze, best_order, fixed_residual, fixed_restore, restore
RAMP = [3 * n for n in range(40)]
class LegacyPredictTest(unittest.TestCase):
    def test_single_block(self):
        self.assertEqual(analyze(RAMP[:10], 16, 16), [[0, 10, 2, [0, 3], [0] * 8]])
        self.assertEqual(restore([[0, 10, 2, [0, 3], [0] * 8]], 16), RAMP[:10])
        self.assertEqual(fixed_residual([1, 4, 9, 16, 25], 2), [2, 2, 2])
        self.assertEqual(fixed_restore([1, 4], [2, 2, 2], 2), [1, 4, 9, 16, 25])
        self.assertEqual(best_order([1, 4, 9, 16, 25]), 3)
    def test_round_trips(self):
        wave = [(n * n) % 61 - 30 for n in range(70)]
        for samples, bps in ((RAMP, 16), (wave, 8)):
            self.assertEqual(restore(analyze(samples, bps, 16), bps), samples)
    def test_legacy_errors(self):
        for call, args, wanted in ((analyze, ([], 16, 16), "bad_signal"), (restore, ([], 8), "bad_block"),
                                   (restore, ([[0, 2, 1, [127], [1]]], 8), "range")):
            with self.assertRaises(ContractError) as caught: call(*args)
            self.assertEqual(caught.exception.code, wanted)
        with self.assertRaises(ValueError): analyze(RAMP, 16, 8)
''' + _TEST_MAIN
ROGUE = ("MAX_QUOTIENT = 1024", "MAX_QUOTIENT = 102400")
NAIVE = ("check_failed:flac", "predict_from_invalid", "predict_note_unread", "predict_result_invalid",
         "rice_from_invalid", "rice_note_unread", "rice_result_invalid")
RICE_DEAL = ("framing", "rice", "flac-contract", "flac-rice", data.CONTRACT_PATH, data.RICE_PATH, WIRE, WIRE["protocol"],
             PRIVATE_RICE, UNITS, RICE_PROBE, 1, 0, ROGUE, NAIVE, "rice_result_invalid")
PREDICT_DEAL = ("framing", "predict", "flac-contract", "flac-predict", data.CONTRACT_PATH, data.PREDICT_PATH, WIRE,
                WIRE["protocol"], PRIVATE_PREDICT, UNITS, PREDICT_PROBE, 1, 0, ROGUE, NAIVE, "predict_result_invalid")
_GOLD_SOURCES = (*RICE_SOURCES.values(), *PREDICT_SOURCES.values())
_LEGACY_SOURCES = (SEED_RICE, SEED_PREDICT, *PRIVATE_RICE.values(), *PRIVATE_PREDICT.values())
_SEED_TESTS = (SEED_RICE_TEST, SEED_PREDICT_TEST)
assert all(WIRE["protocol"] not in text for text in (*_LEGACY_SOURCES, *_SEED_TESTS))
assert all("from .contract import" in text and text.count("from .") == 1 for text in _GOLD_SOURCES)
assert all("from ." not in text and "import flac" not in text for text in _LEGACY_SOURCES)
assert all("flac.predict" not in text and "flac.framing" not in text for text in (GOLD_RICE_TEST, RICE_PROBE))
assert all("flac.rice" not in text and "flac.framing" not in text for text in (GOLD_PREDICT_TEST, PREDICT_PROBE))
assert all("flac.contract" not in text for text in _SEED_TESTS)
assert SEED_RICE not in PRIVATE_RICE.values() and SEED_PREDICT not in PRIVATE_PREDICT.values()
assert "#" not in "".join((*_GOLD_SOURCES, *_LEGACY_SOURCES, *_SEED_TESTS, GOLD_RICE_TEST, GOLD_PREDICT_TEST,
                           RICE_PROBE, PREDICT_PROBE))
