FUTURE = "from __future__ import annotations\n"
CONTRACT_PATH = "flac/contract.py"
FRAMING_PATH = "flac/framing.py"
RICE_PATH = "flac/rice.py"
PREDICT_PATH = "flac/predict.py"
FRAMING_TEST = "tests/test_framing.py"
GOLD_CONTRACT = FUTURE + '''import hashlib, json, re
FIRST_FIELD, COUNT_FIELD, ORDER_FIELD, WARMUP_FIELD, RESIDUAL_FIELD = "first", "count", "order", "warmup", "residual"
PARTITION_FIELD, PARAMS_FIELD, DATA_FIELD, INDEX_FIELD = "partition_order", "params", "data", "index"
BPS_FIELD, BLOCK_FIELD, TOTAL_FIELD, FRAMES_FIELD = "bps", "block", "total", "frames"
PROTOCOL, PARTITION_RULE, RESET_RULE = "flac_fixed_rice_v1", "first_partition_minus_order", "warmup_every_block"
MIN_BPS, MAX_BPS, MIN_BLOCK, MAX_BLOCK = 4, 24, 16, 4096
MAX_SAMPLES, MAX_FRAMES, MAX_ORDER, MAX_PARTITION_ORDER, MAX_PARAM = 2**16, 4096, 4, 8, 14
MAX_QUOTIENT = 1024
MAX_CODED_BYTES, MAGIC, SYNC = 2**20, b"fLaC", 0xFFF8
COEFFS = ((), (1,), (2, -1), (3, -3, 1), (4, -6, 4, -1))
ERRORS = ("malformed_signal", "malformed_block", "malformed_coded", "malformed_frame", "malformed_stream", "sync_lost", "crc_mismatch", "truncated", "out_of_range", "capacity")
_HEX = re.compile("[0-9a-f]*")
_BLOCK = (FIRST_FIELD, COUNT_FIELD, ORDER_FIELD, WARMUP_FIELD, RESIDUAL_FIELD)
_CODED = (COUNT_FIELD, ORDER_FIELD, PARTITION_FIELD, PARAMS_FIELD, DATA_FIELD)
_FRAME = (INDEX_FIELD, FIRST_FIELD, COUNT_FIELD, ORDER_FIELD, WARMUP_FIELD, PARTITION_FIELD, PARAMS_FIELD, DATA_FIELD)
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def _int(value, low, high): return type(value) is int and low <= value <= high
def _ints(values, size, low, high):
    return type(values) is list and len(values) == size and all(type(v) is int and low <= v <= high for v in values)
def _keys(value, fields):
    return type(value) is dict and len(value) == len(fields) and all(type(key) is str and key in fields for key in value)
def _copy(value, fields): return {field: list(value[field]) if type(value[field]) is list else value[field] for field in fields}
def _build(decode, *args):
    try:
        return decode(*args)
    except ContractError as error:
        raise ValueError("arguments are valid") from error
def _seq(value):
    if type(value) not in (list, tuple): raise ValueError("value is a list or tuple")
    return list(value)
def valid_bps(value): return _int(value, MIN_BPS, MAX_BPS)
def _bps(bps):
    if not valid_bps(bps): raise ValueError("bps is valid")
    return bps
def sample_range(bps): return [-2**(_bps(bps) - 1), 2**(bps - 1) - 1]
def residual_limit(bps): return 2**(_bps(bps) + 3)
def decode_signal(samples, bps):
    if not valid_bps(bps) or type(samples) is not list or not 1 <= len(samples) <= MAX_SAMPLES: raise ContractError("malformed_signal")
    low, high = sample_range(bps)
    if not all(type(v) is int and low <= v <= high for v in samples): raise ContractError("malformed_signal")
    return list(samples)
def fold(value):
    if type(value) is not int: raise ValueError("value is an int")
    return 2 * value if value >= 0 else -2 * value - 1
def unfold(value):
    if type(value) is not int or value < 0: raise ValueError("value is a folded int")
    return (value >> 1) ^ -(value & 1)
def _half(width):
    if not _int(width, 1, 32): raise ValueError("width is in range")
    return 1 << (width - 1)
def to_twos(value, width):
    half = _half(width)
    if not _int(value, -half, half - 1): raise ValueError("value fits in width")
    return value % (2 * half)
def from_twos(value, width):
    half = _half(width)
    if not _int(value, 0, 2 * half - 1): raise ValueError("value fits in width")
    return value - 2 * half if value >= half else value
def _table(poly, width):
    top, mask, table = 1 << (width - 1), (1 << width) - 1, []
    for byte in range(256):
        crc = byte << (width - 8)
        for _ in range(8): crc = ((crc << 1) ^ poly if crc & top else crc << 1) & mask
        table.append(crc)
    return tuple(table)
_CRC8, _CRC16 = _table(0x07, 8), _table(0x8005, 16)
def _crc(data, table, width):
    if type(data) is not bytes: raise ValueError("data is bytes")
    crc, shift, mask = 0, width - 8, (1 << width) - 1
    for byte in data: crc = ((crc << 8) & mask) ^ table[(crc >> shift) ^ byte]
    return crc
def crc8(data): return _crc(data, _CRC8, 8)
def crc16(data): return _crc(data, _CRC16, 16)
class BitWriter:
    def __init__(self):
        self._bytes, self._acc, self._count = bytearray(), 0, 0
    def _push(self, value, width):
        self._acc, self._count = (self._acc << width) | value, self._count + width
        full = self._count >> 3
        if full:
            self._count -= 8 * full
            self._bytes += (self._acc >> self._count).to_bytes(full, "big")
            self._acc &= (1 << self._count) - 1
    def write(self, value, width):
        if not _int(width, 0, 32) or not _int(value, 0, (1 << width) - 1): raise ValueError("value fits in width")
        self._push(value, width)
    def unary(self, count):
        if not _int(count, 0, MAX_QUOTIENT): raise ValueError("count is in range")
        self._push(1, count + 1)
    def pad(self): self._push(0, -self._count % 8)
    def bits(self): return 8 * len(self._bytes) + self._count
    def getvalue(self):
        tail = (self._acc << (8 - self._count)).to_bytes(1, "big") if self._count else b""
        return bytes(self._bytes) + tail
class BitReader:
    def __init__(self, data):
        if type(data) is not bytes: raise ValueError("data is bytes")
        self._data, self._size, self._pos = data, 8 * len(data), 0
    def _peek(self, width):
        start, end = self._pos >> 3, (self._pos + width + 7) >> 3
        chunk = int.from_bytes(self._data[start:end], "big")
        return (chunk >> (8 * end - self._pos - width)) & ((1 << width) - 1)
    def read(self, width):
        if not _int(width, 0, 32): raise ValueError("width is in range")
        if width > self._size - self._pos: raise ContractError("truncated")
        value = self._peek(width)
        self._pos += width
        return value
    def unary(self):
        width = min(MAX_QUOTIENT + 1, self._size - self._pos)
        window = self._peek(width)
        if window == 0: raise ContractError("capacity" if width == MAX_QUOTIENT + 1 else "truncated")
        zeros = width - window.bit_length()
        self._pos += zeros + 1
        return zeros
    def align(self): return self.read(-self._pos % 8)
    def position(self): return self._pos
    def remaining(self): return self._size - self._pos
def _span(value, bps):
    first, count, order = value[FIRST_FIELD], value[COUNT_FIELD], value[ORDER_FIELD]
    if not (_int(first, 0, MAX_SAMPLES - 1) and _int(count, 1, MAX_BLOCK) and first + count <= MAX_SAMPLES): return False
    low, high = sample_range(bps)
    return _int(order, 0, min(MAX_ORDER, count)) and _ints(value[WARMUP_FIELD], order, low, high)
def _block_ok(value, bps):
    if not valid_bps(bps) or not _keys(value, _BLOCK) or not _span(value, bps): return False
    limit = residual_limit(bps)
    return _ints(value[RESIDUAL_FIELD], value[COUNT_FIELD] - value[ORDER_FIELD], -limit, limit)
def decode_block(value, bps):
    if not _block_ok(value, bps): raise ContractError("malformed_block")
    return _copy(value, _BLOCK)
def encode_block(first, count, order, warmup, residual, bps):
    block = {FIRST_FIELD: first, COUNT_FIELD: count, ORDER_FIELD: order, WARMUP_FIELD: _seq(warmup), RESIDUAL_FIELD: _seq(residual)}
    return _build(decode_block, block, bps)
def _coded_ok(value):
    if not _keys(value, _CODED): return False
    count, order, part, data = (value[field] for field in (COUNT_FIELD, ORDER_FIELD, PARTITION_FIELD, DATA_FIELD))
    if not (_int(count, 1, MAX_BLOCK) and _int(order, 0, min(MAX_ORDER, count)) and _int(part, 0, MAX_PARTITION_ORDER)): return False
    if count % (1 << part) or count >> part < order or not _ints(value[PARAMS_FIELD], 1 << part, 0, MAX_PARAM): return False
    return type(data) is str and len(data) % 2 == 0 and len(data) <= 2 * MAX_CODED_BYTES and _HEX.fullmatch(data) is not None
def decode_coded(value):
    if not _coded_ok(value): raise ContractError("malformed_coded")
    return _copy(value, _CODED)
def encode_coded(count, order, partition_order, params, data):
    if type(data) is not bytes: raise ValueError("data is bytes")
    coded = {COUNT_FIELD: count, ORDER_FIELD: order, PARTITION_FIELD: partition_order, PARAMS_FIELD: _seq(params), DATA_FIELD: data.hex()}
    return _build(decode_coded, coded)
def _frame_ok(value, bps):
    if not valid_bps(bps) or not _keys(value, _FRAME) or not _int(value[INDEX_FIELD], 0, MAX_FRAMES - 1): return False
    return _span(value, bps) and _coded_ok({field: value[field] for field in _CODED})
def decode_frame(value, bps):
    if not _frame_ok(value, bps): raise ContractError("malformed_frame")
    return _copy(value, _FRAME)
def join_frame(index, block, coded, bps):
    block, coded = decode_block(block, bps), decode_coded(coded)
    if not _int(index, 0, MAX_FRAMES - 1) or any(block[field] != coded[field] for field in (COUNT_FIELD, ORDER_FIELD)):
        raise ContractError("malformed_frame")
    return {INDEX_FIELD: index, **{field: block[field] for field in _FRAME[1:5]}, **{field: coded[field] for field in _FRAME[5:]}}
def split_frame(frame, bps):
    frame = decode_frame(frame, bps)
    return [frame[FIRST_FIELD], frame[WARMUP_FIELD], {field: frame[field] for field in _CODED}]
def canonical(value): return json.dumps(value, sort_keys=True, separators=(",", ":"))
def pcm_digest(samples, bps):
    samples = decode_signal(samples, bps)
    return hashlib.sha256(canonical({"bps": bps, "samples": samples}).encode("utf-8")).hexdigest()
'''
GOLD_FRAMING = FUTURE + '''from .contract import (BLOCK_FIELD, BPS_FIELD, COUNT_FIELD, DATA_FIELD, FIRST_FIELD, FRAMES_FIELD, INDEX_FIELD, MAGIC,
                       MAX_BLOCK, MAX_BPS, MAX_CODED_BYTES, MAX_FRAMES, MAX_ORDER, MAX_PARAM, MAX_PARTITION_ORDER, MAX_SAMPLES,
                       MIN_BLOCK, ORDER_FIELD, PARAMS_FIELD, PARTITION_FIELD, SYNC, TOTAL_FIELD, WARMUP_FIELD, BitReader,
                       BitWriter, ContractError, crc8, crc16, decode_frame, from_twos, to_twos, valid_bps)
_HEAD, _PREFIX = 13, 160
assert 8 * _PREFIX >= 96 + MAX_ORDER * MAX_BPS + 4 * 2**MAX_PARTITION_ORDER + 7 + 24
def _int(value, low, high): return type(value) is int and low <= value <= high
def split(total, block):
    if not _int(total, 1, MAX_SAMPLES) or not _int(block, MIN_BLOCK, MAX_BLOCK): raise ValueError("total and block are in range")
    return [[first, min(block, total - first)] for first in range(0, total, block)]
def _pack_frame(frame, bps):
    writer = BitWriter()
    for value, width in ((SYNC, 16), (frame[INDEX_FIELD], 16), (frame[FIRST_FIELD], 32), (frame[COUNT_FIELD] - 1, 12),
                         (frame[ORDER_FIELD], 3), (frame[PARTITION_FIELD], 4), (0, 5)):
        writer.write(value, width)
    writer.write(crc8(writer.getvalue()), 8)
    for sample in frame[WARMUP_FIELD]: writer.write(to_twos(sample, bps), bps)
    for param in frame[PARAMS_FIELD]: writer.write(param, 4)
    writer.pad()
    data = bytes.fromhex(frame[DATA_FIELD])
    writer.write(len(data), 24)
    body = writer.getvalue() + data
    return body + crc16(body).to_bytes(2, "big")
def pack_stream(bps, block, frames):
    if not valid_bps(bps) or not _int(block, MIN_BLOCK, MAX_BLOCK): raise ValueError("bps and block are valid")
    if type(frames) is not list or not 1 <= len(frames) <= MAX_FRAMES: raise ContractError("malformed_stream")
    decoded = [decode_frame(frame, bps) for frame in frames]
    total = sum(frame[COUNT_FIELD] for frame in decoded)
    pairs = [[frame[FIRST_FIELD], frame[COUNT_FIELD]] for frame in decoded]
    if total > MAX_SAMPLES or pairs != split(total, block) or any(frame[INDEX_FIELD] != i for i, frame in enumerate(decoded)):
        raise ContractError("malformed_stream")
    head = MAGIC + bytes([bps]) + block.to_bytes(2, "big") + total.to_bytes(4, "big") + len(decoded).to_bytes(2, "big")
    return head + b"".join(_pack_frame(frame, bps) for frame in decoded)
def _stream_head(data):
    if type(data) is not bytes: raise ValueError("data is bytes")
    if len(data) < _HEAD: raise ContractError("truncated")
    if data[:4] != MAGIC: raise ContractError("sync_lost")
    bps, block, total, count = data[4], int.from_bytes(data[5:7], "big"), int.from_bytes(data[7:11], "big"), int.from_bytes(data[11:13], "big")
    if not valid_bps(bps) or not _int(block, MIN_BLOCK, MAX_BLOCK) or not _int(total, 1, MAX_SAMPLES) or count != len(split(total, block)):
        raise ContractError("malformed_stream")
    return bps, block, total
def _frame_head(prefix, index, pair):
    reader = BitReader(prefix)
    if reader.read(16) != SYNC: raise ContractError("sync_lost")
    number, first, count, order, part, zero = [reader.read(width) for width in (16, 32, 12, 3, 4, 5)]
    if reader.read(8) != crc8(prefix[:11]): raise ContractError("crc_mismatch")
    if zero: raise ContractError("malformed_frame")
    count += 1
    if [number, first, count] != [index, *pair]: raise ContractError("malformed_stream")
    if order > min(MAX_ORDER, count) or part > MAX_PARTITION_ORDER or count % (1 << part) or count >> part < order:
        raise ContractError("malformed_frame")
    return reader, {INDEX_FIELD: index, FIRST_FIELD: first, COUNT_FIELD: count, ORDER_FIELD: order}, part
def _unpack_frame(data, start, index, pair, bps):
    reader, frame, part = _frame_head(data[start:start + _PREFIX], index, pair)
    warmup = [from_twos(reader.read(bps), bps) for _ in range(frame[ORDER_FIELD])]
    params = [reader.read(4) for _ in range(1 << part)]
    if reader.align() or max(params) > MAX_PARAM: raise ContractError("malformed_frame")
    size = reader.read(24)
    if size > MAX_CODED_BYTES: raise ContractError("malformed_frame")
    begin = start + reader.position() // 8
    end = begin + size
    if end + 2 > len(data): raise ContractError("truncated")
    if int.from_bytes(data[end:end + 2], "big") != crc16(data[start:end]): raise ContractError("crc_mismatch")
    frame.update({WARMUP_FIELD: warmup, PARTITION_FIELD: part, PARAMS_FIELD: params, DATA_FIELD: data[begin:end].hex()})
    return frame, end + 2
def unpack_stream(data):
    bps, block, total = _stream_head(data)
    frames, start = [], _HEAD
    for index, pair in enumerate(split(total, block)):
        frame, start = _unpack_frame(data, start, index, pair, bps)
        frames.append(frame)
    if start != len(data): raise ContractError("malformed_stream")
    return {BPS_FIELD: bps, BLOCK_FIELD: block, TOTAL_FIELD: total, FRAMES_FIELD: frames}
'''
SEED_CONTRACT = FUTURE + '''import hashlib, json
LEGACY = "flac_fixed_rice_v0"
MIN_BPS, MAX_BPS, MIN_BLOCK, MAX_BLOCK, MAX_ORDER = 4, 24, 16, 4096, 4
MAX_SAMPLES, MAX_FRAMES, MAX_RUN = 2**16, 4096, 4096
MAGIC, SYNC = b"fLaC", 0x3FFE
COEFFS = ((), (1,), (2, -1), (3, -3, 1), (4, -6, 4, -1))
ERRORS = ("bad_signal", "bad_block", "bad_coded", "bad_frame", "bad_stream", "sync", "crc", "short", "range", "too_big")
_CODED = ("n", "o", "p", "k", "hex")
_FRAME = ("i", "first", "n", "o", "warm", "p", "k", "hex")
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def valid_bps(value): return type(value) is int and MIN_BPS <= value <= MAX_BPS
def _ints(values, size): return type(values) is list and len(values) == size and all(type(v) is int for v in values)
def decode_signal(samples, bps):
    if not valid_bps(bps) or type(samples) is not list or not 1 <= len(samples) <= MAX_SAMPLES or not all(
            type(v) is int and -(1 << (bps - 1)) <= v < 1 << (bps - 1) for v in samples): raise ContractError("bad_signal")
    return list(samples)
def zigzag(value): return (value << 1) ^ (value >> 63)
def unzigzag(value): return (value >> 1) ^ -(value & 1)
def crc8(data):
    crc = 0
    for byte in data:
        crc ^= byte
        for _ in range(8): crc = ((crc << 1) ^ 0x07) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc
class BitWriter:
    def __init__(self): self.bits = []
    def put(self, value, width): self.bits.extend((value >> shift) & 1 for shift in range(width - 1, -1, -1))
    def unary(self, count):
        if count > MAX_RUN: raise ContractError("too_big")
        self.bits.extend([0] * count + [1])
    def getvalue(self):
        padded = self.bits + [0] * (-len(self.bits) % 8)
        return bytes(int("".join(map(str, padded[at:at + 8])), 2) for at in range(0, len(padded), 8))
class BitReader:
    def __init__(self, data): self.data, self.at = data, 0
    def left(self): return 8 * len(self.data) - self.at
    def get(self, width):
        if width > self.left(): raise ContractError("short")
        value = 0
        for _ in range(width):
            value = (value << 1) | (self.data[self.at >> 3] >> (7 - (self.at & 7))) & 1
            self.at += 1
        return value
    def unary(self):
        for count in range(MAX_RUN + 1):
            if self.get(1): return count
        raise ContractError("too_big")
    def skip_to_byte(self): return self.get(-self.at % 8)
def decode_block(value, bps):
    ok = (valid_bps(bps) and type(value) is list and len(value) == 5 and all(type(v) is int for v in value[:3])
          and value[0] >= 0 and 1 <= value[1] <= MAX_BLOCK and 0 <= value[2] <= min(MAX_ORDER, value[1])
          and _ints(value[3], value[2]) and _ints(value[4], value[1] - value[2]))
    if not ok: raise ContractError("bad_block")
    return [value[0], value[1], value[2], list(value[3]), list(value[4])]
def decode_coded(value):
    ok = (type(value) is dict and set(value) == set(_CODED) and all(type(value[key]) is int for key in "nop")
          and 1 <= value["n"] <= MAX_BLOCK and 0 <= value["o"] <= MAX_ORDER and 0 <= value["p"] <= 8
          and _ints(value["k"], 1 << value["p"]) and type(value["hex"]) is str)
    if not ok: raise ContractError("bad_coded")
    return {**value, "k": list(value["k"])}
def decode_frame(value, bps):
    if type(value) is not dict or set(value) != set(_FRAME) or type(value["i"]) is not int or not 0 <= value["i"] < MAX_FRAMES:
        raise ContractError("bad_frame")
    try:
        coded = decode_coded({key: value[key] for key in _CODED})
        decode_block([value["first"], value["n"], value["o"], value["warm"], [0] * (value["n"] - value["o"])], bps)
    except ContractError as error:
        raise ContractError("bad_frame") from error
    return {**value, "warm": list(value["warm"]), "k": coded["k"]}
def make_frame(index, block, coded, bps):
    first, count, order, warm, _ = decode_block(block, bps)
    coded = decode_coded(coded)
    if (count, order) != (coded["n"], coded["o"]): raise ContractError("bad_frame")
    frame = {"i": index, "first": first, "n": count, "o": order, "warm": warm, "p": coded["p"], "k": coded["k"], "hex": coded["hex"]}
    return decode_frame(frame, bps)
def canonical(value): return json.dumps(value, sort_keys=True, separators=(",", ":"))
def pcm_digest(samples, bps): return hashlib.sha256(canonical({"bps": bps, "pcm": decode_signal(samples, bps)}).encode()).hexdigest()
'''
SEED_FRAMING = FUTURE + '''from .contract import MAGIC, MAX_FRAMES, SYNC, BitReader, BitWriter, ContractError, crc8, decode_frame, valid_bps
def split(total, block):
    if type(total) is not int or type(block) is not int or total < 1 or block < 1: raise ValueError("total and block are positive")
    return [[first, min(block, total - first)] for first in range(0, total, block)]
def _frame_bytes(frame, bps):
    writer = BitWriter()
    for value, width in ((SYNC, 14), (frame["i"], 16), (frame["first"], 32), (frame["n"] - 1, 12), (frame["o"], 3), (frame["p"], 4), (0, 7)):
        writer.put(value, width)
    for sample in frame["warm"]: writer.put(sample % (1 << bps), bps)
    for param in frame["k"]: writer.put(param, 4)
    writer.put(0, -len(writer.bits) % 8)
    data = bytes.fromhex(frame["hex"])
    writer.put(len(data), 24)
    body = writer.getvalue() + data
    return body + bytes([crc8(body)])
def pack_stream(bps, block, frames):
    if not valid_bps(bps) or type(block) is not int or type(frames) is not list or not frames: raise ContractError("bad_stream")
    frames = [decode_frame(frame, bps) for frame in frames]
    total = sum(frame["n"] for frame in frames)
    head = MAGIC + bytes([bps]) + block.to_bytes(2, "big") + total.to_bytes(4, "big") + len(frames).to_bytes(2, "big")
    return head + b"".join(_frame_bytes(frame, bps) for frame in frames)
def _read_frame(data, start, bps):
    reader = BitReader(data[start:])
    if reader.get(14) != SYNC: raise ContractError("sync")
    index, first, count, order, part, _ = (reader.get(width) for width in (16, 32, 12, 3, 4, 7))
    warm = [value - (1 << bps) if value >= 1 << (bps - 1) else value for value in (reader.get(bps) for _ in range(order))]
    params = [reader.get(4) for _ in range(1 << part)]
    reader.skip_to_byte()
    size = reader.get(24)
    begin = start + (reader.at >> 3)
    end = begin + size
    if end + 1 > len(data): raise ContractError("short")
    if data[end] != crc8(data[start:end]): raise ContractError("crc")
    frame = {"i": index, "first": first, "n": count + 1, "o": order, "warm": warm, "p": part, "k": params, "hex": data[begin:end].hex()}
    return decode_frame(frame, bps), end + 1
def unpack_stream(data):
    if type(data) is not bytes or len(data) < 13: raise ContractError("short")
    if data[:4] != MAGIC: raise ContractError("sync")
    bps, block, total, count = data[4], int.from_bytes(data[5:7], "big"), int.from_bytes(data[7:11], "big"), int.from_bytes(data[11:13], "big")
    if not valid_bps(bps) or not 1 <= count <= MAX_FRAMES: raise ContractError("bad_stream")
    frames, start = [], 13
    for _ in range(count):
        frame, start = _read_frame(data, start, bps)
        frames.append(frame)
    if start != len(data): raise ContractError("bad_stream")
    return {"bps": bps, "block": block, "total": total, "frames": frames}
'''
FRAMING_SOURCES = {CONTRACT_PATH: GOLD_CONTRACT, FRAMING_PATH: GOLD_FRAMING}
_TEST_HEAD = 'import sys\nimport unittest\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n'
_TEST_MAIN = '\nif __name__ == "__main__":\n    unittest.main()\n'
GOLD_FRAMING_TEST = _TEST_HEAD + '''import hashlib
from flac.contract import *
from flac.framing import pack_stream, split, unpack_stream
STREAM = "664c6143100010000000140002fff800000000000000f400b10000000300000002fffc293afff8000100000010003400280030003300000001c0325f"
class Text(str): pass
def code(case, call, *args):
    with case.assertRaises(ContractError) as caught: call(*args)
    return caught.exception.code
def ramp_frames():
    blocks = [encode_block(0, 16, 2, [0, 3], [0] * 14, 16), encode_block(16, 4, 2, [48, 51], [0, 0], 16)]
    coded = [encode_coded(16, 2, 0, [0], bytes.fromhex("fffc")), encode_coded(4, 2, 0, [0], bytes.fromhex("c0"))]
    return [join_frame(index, blocks[index], coded[index], 16) for index in range(2)]
def stream_frames(total, block, bps):
    frames, (low, high) = [], sample_range(bps)
    for index, (first, count) in enumerate(split(total, block)):
        order = min(index % 5, count)
        part = max(p for p in range(index % 4 + 1) if count % (1 << p) == 0 and count >> p >= order)
        warm = [(low, high, -1, 0)[(index + j) % 4] for j in range(order)]
        params = [(index + j) % (MAX_PARAM + 1) for j in range(1 << part)]
        data = bytes((index * 7 + j) % 256 for j in range(index % 9))
        block_value = encode_block(first, count, order, warm, [0] * (count - order), bps)
        frames.append(join_frame(index, block_value, encode_coded(count, order, part, params, data), bps))
    return frames
def patch(stream, offset, value): return stream[:offset] + bytes([value]) + stream[offset + 1:]
def reheader(stream, offset, value):
    stream = patch(stream, offset, value)
    return patch(stream, 24, crc8(stream[13:24]))
class ContractTest(unittest.TestCase):
    def test_constants(self):
        self.assertEqual((FIRST_FIELD, COUNT_FIELD, ORDER_FIELD, WARMUP_FIELD, RESIDUAL_FIELD, PARTITION_FIELD, PARAMS_FIELD, DATA_FIELD),
                         ("first", "count", "order", "warmup", "residual", "partition_order", "params", "data"))
        self.assertEqual((INDEX_FIELD, BPS_FIELD, BLOCK_FIELD, TOTAL_FIELD, FRAMES_FIELD, PROTOCOL, PARTITION_RULE, RESET_RULE), ("index", "bps",
                         "block", "total", "frames", "flac_fixed_rice_v1", "first_partition_minus_order", "warmup_every_block"))
        self.assertEqual((MIN_BPS, MAX_BPS, MIN_BLOCK, MAX_BLOCK, MAX_SAMPLES, MAX_FRAMES), (4, 24, 16, 4096, 2**16, 4096))
        self.assertEqual((MAX_ORDER, MAX_PARTITION_ORDER, MAX_PARAM, MAX_QUOTIENT, MAX_CODED_BYTES), (4, 8, 14, 1024, 2**20))
        self.assertEqual((MAGIC, SYNC, COEFFS), (b"fLaC", 0xFFF8, ((), (1,), (2, -1), (3, -3, 1), (4, -6, 4, -1))))
        self.assertEqual(ERRORS, ("malformed_signal", "malformed_block", "malformed_coded", "malformed_frame", "malformed_stream", "sync_lost", "crc_mismatch", "truncated", "out_of_range", "capacity"))
        self.assertEqual(ContractError("capacity").code, "capacity")
    def test_bps_and_signal(self):
        self.assertEqual([valid_bps(v) for v in (4, 24, 16, 3, 25, True, 4.0, "4", None)], [True] * 3 + [False] * 6)
        self.assertEqual((sample_range(4), sample_range(24)), ([-8, 7], [-2**23, 2**23 - 1]))
        self.assertEqual((residual_limit(4), residual_limit(16)), (128, 2**19))
        for bad in (3, 25, True, 16.0): self.assertRaises(ValueError, sample_range, bad); self.assertRaises(ValueError, residual_limit, bad)
        samples = [-8, 7, 0]; copied = decode_signal(samples, 4); copied[0] = 1
        self.assertEqual(samples, [-8, 7, 0])
        self.assertEqual(len(decode_signal([0] * MAX_SAMPLES, 16)), MAX_SAMPLES)
        for samples, bps in (([], 16), ([0] * (MAX_SAMPLES + 1), 16), ((1, 2), 16), ([True], 16), ([8], 4), ([-9], 4),
                             ([1.0], 16), ([1], 3), ([1], True), (None, 16)):
            self.assertEqual(code(self, decode_signal, samples, bps), "malformed_signal")
    def test_folding_and_twos(self):
        self.assertEqual((fold(3), fold(-3), unfold(5), fold(0), fold(-1)), (6, 5, -3, 0, 1))
        self.assertEqual([unfold(fold(v)) for v in range(-40, 40)], list(range(-40, 40)))
        self.assertEqual((to_twos(-1, 4), from_twos(8, 4), to_twos(7, 4), from_twos(15, 4)), (15, -8, 7, -1))
        self.assertEqual((to_twos(-2**31, 32), from_twos(2**31, 32), to_twos(0, 1), from_twos(1, 1)), (2**31, -2**31, 0, -1))
        for call, args in ((fold, (True,)), (fold, (1.0,)), (unfold, (-1,)), (unfold, (True,)), (to_twos, (8, 4)),
                           (to_twos, (-9, 4)), (to_twos, (0, 0)), (to_twos, (0, 33)), (to_twos, (True, 4)), (to_twos, (0, True)),
                           (from_twos, (16, 4)), (from_twos, (-1, 4)), (from_twos, (0, 0))): self.assertRaises(ValueError, call, *args)
    def test_crc(self):
        self.assertEqual((crc8(b"123456789"), crc16(b"123456789"), crc8(b""), crc16(b"")), (0xF4, 0xFEE8, 0, 0))
        for bad in (bytearray(b"1"), "1", None, [1]): self.assertRaises(ValueError, crc8, bad); self.assertRaises(ValueError, crc16, bad)
    def test_bit_writer(self):
        writer = BitWriter(); writer.write(5, 3); writer.unary(2)
        self.assertEqual((writer.bits(), writer.getvalue()), (6, bytes.fromhex("a4")))
        for call, args in ((writer.write, (8, 3)), (writer.write, (-1, 3)), (writer.write, (1, 33)), (writer.write, (True, 1)),
                           (writer.write, (1, True)), (writer.write, (1, 0)), (writer.unary, (MAX_QUOTIENT + 1,)),
                           (writer.unary, (-1,)), (writer.unary, (True,))): self.assertRaises(ValueError, call, *args)
        self.assertEqual((writer.bits(), writer.getvalue()), (6, bytes.fromhex("a4")))
        writer.write(0, 0); writer.pad(); writer.pad(); writer.write(0xABCD, 16); writer.write(2**32 - 1, 32)
        self.assertEqual((writer.bits(), writer.getvalue()), (56, bytes.fromhex("a4abcdffffffff")))
        writer.unary(MAX_QUOTIENT)
        self.assertEqual((writer.bits(), writer.getvalue()[-1]), (56 + MAX_QUOTIENT + 1, 0x80))
    def test_bit_reader(self):
        reader = BitReader(bytes.fromhex("a780"))
        self.assertEqual((reader.read(3), reader.unary(), reader.position(), reader.remaining()), (5, 2, 6, 10))
        self.assertEqual((reader.align(), reader.position(), reader.align(), reader.read(1), reader.read(0)), (3, 8, 0, 1, 0))
        self.assertEqual((code(self, reader.read, 8), code(self, reader.unary)), ("truncated", "truncated"))
        self.assertEqual((reader.position(), reader.remaining(), reader.read(7)), (9, 7, 0))
        self.assertEqual((code(self, reader.read, 1), code(self, reader.unary)), ("truncated", "truncated"))
        self.assertEqual(BitReader(bytes(128) + bytes.fromhex("80")).unary(), MAX_QUOTIENT)
        for data in (bytes(129), bytes(128) + bytes.fromhex("40")):
            reader = BitReader(data); self.assertEqual((code(self, reader.unary), reader.position()), ("capacity", 0))
        self.assertEqual(code(self, BitReader(bytes(128)).unary), "truncated")
        for bad in (bytearray(1), "a", None): self.assertRaises(ValueError, BitReader, bad)
        for bad in (33, -1, True, 1.0): self.assertRaises(ValueError, BitReader(bytes(8)).read, bad)
        writer = BitWriter()
        for value in range(-300, 300, 7): writer.unary(fold(value) >> 3); writer.write(fold(value) % 8, 3)
        reader = BitReader(writer.getvalue())
        self.assertEqual([unfold((reader.unary() << 3) | reader.read(3)) for _ in range(-300, 300, 7)], list(range(-300, 300, 7)))
        self.assertEqual(reader.align(), 0)
    def test_block_codec(self):
        block = encode_block(0, 16, 2, (0, 3), (0,) * 14, 16)
        self.assertEqual(block, {"first": 0, "count": 16, "order": 2, "warmup": [0, 3], "residual": [0] * 14})
        copied = decode_block(block, 16); copied["warmup"][0] = 9; self.assertEqual(block["warmup"], [0, 3])
        limit = residual_limit(16)
        self.assertEqual(decode_block(encode_block(MAX_SAMPLES - 1, 1, 1, [-2**15], [], 16), 16)["order"], 1)
        self.assertEqual(encode_block(0, 2, 0, [], [limit, -limit], 16)["residual"], [limit, -limit])
        bads = ({**block, "first": -1}, {**block, "first": MAX_SAMPLES - 15}, {**block, "count": True}, {**block, "order": 5},
                {**block, "count": 2, "order": 3, "residual": []}, {**block, "warmup": [0, 2**15]}, {**block, "warmup": (0, 3)},
                {**block, "residual": [0] * 13}, {**block, "residual": [limit + 1] + [0] * 13}, {**block, "extra": 1},
                {key: value for key, value in block.items() if key != "residual"}, {Text("first") if k == "first" else k: v for k, v in block.items()},
                {**block, "count": 4097, "residual": [0] * 4095}, [0, 16, 2, [0, 3], [0] * 14], None)
        for bad in bads: self.assertEqual(code(self, decode_block, bad, 16), "malformed_block")
        for bps in (3, True, 16.0): self.assertEqual(code(self, decode_block, block, bps), "malformed_block")
        for args in ((0, 16, 2, None, [0] * 14, 16), (0, 16, 2, [0, 3], [0] * 13, 16), (0, 16, 2, [0, 3], [0] * 14, 2),
                     (0, 0, 0, [], [], 16)): self.assertRaises(ValueError, encode_block, *args)
    def test_coded_codec(self):
        coded = encode_coded(16, 2, 0, (0,), bytes.fromhex("fffc"))
        self.assertEqual(coded, {"count": 16, "order": 2, "partition_order": 0, "params": [0], "data": "fffc"})
        copied = decode_coded(coded); copied["params"][0] = 3; self.assertEqual(coded["params"], [0])
        self.assertEqual(encode_coded(256, 1, 8, [MAX_PARAM] * 256, b"")["partition_order"], 8)
        self.assertEqual(encode_coded(16, 4, 2, [1, 2, 3, 4], b"")["data"], "")
        bads = ({**coded, "data": "FFFC"}, {**coded, "data": "fff"}, {**coded, "data": Text("ff")}, {**coded, "data": b"ff"},
                {**coded, "count": 12, "order": 0, "partition_order": 3, "params": [0] * 8}, {**coded, "partition_order": 3, "order": 3, "params": [0] * 8},
                {**coded, "params": [0, 0]}, {**coded, "params": [15]}, {**coded, "params": (0,)}, {**coded, "extra": 1},
                {**coded, "partition_order": 9, "count": 512, "params": [0] * 512}, {**coded, "count": 0}, {**coded, "order": True},
                {**coded, "data": "f" * (2 * MAX_CODED_BYTES + 2)}, {**coded, "data": "ff "}, None)
        for bad in bads: self.assertEqual(code(self, decode_coded, bad), "malformed_coded")
        for args in ((16, 2, 0, [0], "fffc"), (16, 2, 0, [0], bytearray(2)), (16, 2, 0, None, b""), (16, 2, 1, [0], b"")): self.assertRaises(ValueError, encode_coded, *args)
    def test_frames(self):
        frames = ramp_frames()
        self.assertEqual(frames[0], {"index": 0, "first": 0, "count": 16, "order": 2, "warmup": [0, 3], "partition_order": 0, "params": [0], "data": "fffc"})
        copied = decode_frame(frames[1], 16); copied["warmup"][0] = 0; self.assertEqual(frames[1]["warmup"], [48, 51])
        coded = {"count": 4, "order": 2, "partition_order": 0, "params": [0], "data": "c0"}
        self.assertEqual(split_frame(frames[1], 16), [16, [48, 51], coded])
        for bad in ({**frames[0], "index": MAX_FRAMES}, {**frames[0], "index": True}, {**frames[0], "params": [0, 0]},
                    {**frames[0], "warmup": [0]}, {k: v for k, v in frames[0].items() if k != "index"}, {**frames[0], "data": "f"}):
            self.assertEqual(code(self, decode_frame, bad, 16), "malformed_frame")
        for call in (decode_frame, split_frame): self.assertEqual(code(self, call, frames[1], 4), "malformed_frame")
        block, good = encode_block(16, 4, 2, [48, 51], [0, 0], 16), decode_coded(coded)
        self.assertEqual(join_frame(1, block, good, 16), frames[1])
        self.assertEqual(code(self, join_frame, 1, {**block, "count": 5}, {**good, "data": "x"}, 16), "malformed_block")
        self.assertEqual(code(self, join_frame, MAX_FRAMES, block, {**good, "data": "x"}, 16), "malformed_coded")
        for args in ((MAX_FRAMES, block, good), (True, block, good), (1, block, {**good, "order": 1}), (1, block, encode_coded(8, 2, 0, [0], b""))):
            self.assertEqual(code(self, join_frame, *args, 16), "malformed_frame")
    def test_digest(self):
        self.assertEqual(canonical({"b": 1, "a": [1, "x"]}), '{"a":[1,"x"],"b":1}')
        self.assertEqual(pcm_digest([1, -2, 3], 16), hashlib.sha256(b'{"bps":16,"samples":[1,-2,3]}').hexdigest())
        for args in (([1, -2, 3], 2), ((1,), 16)): self.assertEqual(code(self, pcm_digest, *args), "malformed_signal")
class FramingTest(unittest.TestCase):
    def test_split(self):
        self.assertEqual((split(40, 16), split(16, 16), split(1, 16)), ([[0, 16], [16, 16], [32, 8]], [[0, 16]], [[0, 1]]))
        self.assertEqual((len(split(MAX_SAMPLES, MIN_BLOCK)), split(MAX_SAMPLES, MAX_BLOCK)[-1]), (MAX_FRAMES, [61440, 4096]))
        for args in ((0, 16), (MAX_SAMPLES + 1, 16), (40, 15), (40, 4097), (True, 16), (40, True), (40.0, 16)): self.assertRaises(ValueError, split, *args)
    def test_pack_example(self):
        frames = ramp_frames(); stream = pack_stream(16, 16, frames)
        self.assertEqual((len(stream), stream.hex()), (60, STREAM))
        self.assertEqual(stream[:13], MAGIC + bytes([16, 0, 16, 0, 0, 0, 20, 0, 2]))
        self.assertEqual((stream[13:24].hex(), stream[24], stream[35:37]), ("fff800000000000000f400", crc8(stream[13:24]), crc16(stream[13:35]).to_bytes(2, "big")))
        self.assertEqual(unpack_stream(stream), {"bps": 16, "block": 16, "total": 20, "frames": frames})
        self.assertEqual(unpack_stream(pack_stream(16, 16, frames[:1]))["total"], 16)
    def test_round_trips(self):
        for total, block, bps in ((1000, 64, 24), (50, 16, 4), (300, 4096, 12), (4097, 4096, 8)):
            frames = stream_frames(total, block, bps)
            self.assertEqual(unpack_stream(pack_stream(bps, block, frames)), {"bps": bps, "block": block, "total": total, "frames": frames})
    def test_pack_errors(self):
        frames = ramp_frames()
        for args in ((3, 16, frames), (16, 15, frames), (True, 16, frames), (16, 4097, frames), (3, 16, None), (16, 16.0, frames)): self.assertRaises(ValueError, pack_stream, *args)
        for bad in ([], tuple(frames), None, [frames[1], frames[0]], [frames[1]], [{**frames[0], "index": 1}, frames[1]]):
            self.assertEqual(code(self, pack_stream, 16, 16, bad), "malformed_stream")
        self.assertEqual(code(self, pack_stream, 16, 32, frames), "malformed_stream")
        self.assertEqual(code(self, pack_stream, 4, 16, frames), "malformed_frame")
        self.assertEqual(code(self, pack_stream, 16, 16, [{**frames[0], "index": 5}, {**frames[1], "params": [15]}]), "malformed_frame")
    def test_unpack_errors_in_order(self):
        stream = bytes.fromhex(STREAM)
        for bad in (bytearray(stream), None, stream.hex()): self.assertRaises(ValueError, unpack_stream, bad)
        self.assertEqual({code(self, unpack_stream, stream[:size]) for size in range(len(stream))}, {"truncated"})
        for offset, value in ((4, 3), (4, 25), (6, 15), (5, 16), (10, 0), (8, 1), (12, 3), (12, 1)): self.assertEqual(code(self, unpack_stream, patch(stream, offset, value)), "malformed_stream")
        cases = ((b"fLaX" + stream[4:6], "truncated"), (b"fLaX" + stream[4:], "sync_lost"), (b"fLaX" + bytes([3]) + stream[5:], "sync_lost"),
                 (patch(stream, 14, 0xF9), "sync_lost"), (patch(stream, 38, 0xF0), "sync_lost"),
                 (patch(patch(stream, 14, 0), 24, 0), "sync_lost"), (patch(stream, 24, stream[24] ^ 1), "crc_mismatch"),
                 (patch(stream, 23, 1), "crc_mismatch"), (reheader(stream, 23, 1), "malformed_frame"),
                 (reheader(reheader(stream, 23, 1), 16, 1), "malformed_frame"), (reheader(stream, 16, 1), "malformed_stream"),
                 (reheader(stream, 20, 1), "malformed_stream"), (reheader(stream, 22, 0xE4), "malformed_stream"),
                 (reheader(reheader(stream, 16, 1), 22, 0xFA), "malformed_stream"), (reheader(stream, 22, 0xFA), "malformed_frame"),
                 (reheader(reheader(stream, 22, 0xF5), 23, 0x20), "malformed_frame"), (reheader(stream, 23, 0x80), "malformed_frame"),
                 (patch(stream, 29, 0xF0), "malformed_frame"), (patch(stream, 29, 0x01), "malformed_frame"),
                 (patch(stream, 30, 0x10), "malformed_frame"), (patch(stream, 32, 3), "crc_mismatch"), (patch(stream, 32, 200), "truncated"),
                 (patch(stream, 33, 0), "crc_mismatch"), (patch(stream, 26, 1), "crc_mismatch"), (patch(stream, 36, stream[36] ^ 1), "crc_mismatch"),
                 (patch(patch(stream, 29, 0xF0), 36, 0), "malformed_frame"), (stream + bytes(1), "malformed_stream"),
                 (patch(stream, 59, stream[59] ^ 1), "crc_mismatch"))
        for data, expected in cases: self.assertEqual(code(self, unpack_stream, data), expected)
''' + _TEST_MAIN
SEED_FRAMING_TEST = _TEST_HEAD + '''from flac.contract import (LEGACY, MAGIC, BitReader, BitWriter, ContractError, crc8, decode_block, decode_coded, make_frame,
                           unzigzag, zigzag)
from flac.framing import pack_stream, split, unpack_stream
def frames():
    first = make_frame(0, [0, 16, 2, [0, 3], [0] * 14], {"n": 16, "o": 2, "p": 0, "k": [0], "hex": "fffc"}, 16)
    second = make_frame(1, [16, 4, 2, [48, -51], [0, 0]], {"n": 4, "o": 2, "p": 0, "k": [0], "hex": "c0"}, 16)
    return [first, second]
class LegacyFramingTest(unittest.TestCase):
    def code(self, call, *args):
        with self.assertRaises(ContractError) as caught: call(*args)
        return caught.exception.code
    def test_legacy_wire(self):
        self.assertEqual(LEGACY, "flac_fixed_rice_v0")
        self.assertEqual(([zigzag(v) for v in (0, -1, 1, -3, 3)], [unzigzag(v) for v in (0, 1, 2, 5, 6)]), ([0, 1, 2, 5, 6], [0, -1, 1, -3, 3]))
        self.assertEqual(crc8(b"123456789"), 0xF4)
        writer = BitWriter(); writer.put(5, 3); writer.unary(2)
        self.assertEqual(writer.getvalue(), bytes.fromhex("a4"))
        reader = BitReader(bytes.fromhex("a4"))
        self.assertEqual((reader.get(3), reader.unary()), (5, 2))
        self.assertEqual(self.code(reader.get, 8), "short")
        self.assertEqual(decode_block([0, 16, 0, [], [1] * 16], 16)[4], [1] * 16)
        self.assertEqual(self.code(decode_block, {"first": 0}, 16), "bad_block")
        self.assertEqual(self.code(decode_coded, {"count": 1}), "bad_coded")
        self.assertEqual(self.code(make_frame, 0, [0, 4, 0, [], [0] * 4], {"n": 8, "o": 0, "p": 0, "k": [0], "hex": ""}, 16), "bad_frame")
        self.assertEqual(frames()[1]["warm"], [48, -51])
    def test_legacy_stream(self):
        stream = pack_stream(16, 16, frames())
        self.assertEqual(stream[:4], MAGIC)
        self.assertEqual(unpack_stream(stream), {"bps": 16, "block": 16, "total": 20, "frames": frames()})
        self.assertEqual(split(40, 16), [[0, 16], [16, 16], [32, 8]])
        self.assertEqual(self.code(unpack_stream, b"fLaX" + stream[4:]), "sync")
        self.assertEqual(self.code(unpack_stream, stream[:20]), "short")
        self.assertEqual(self.code(unpack_stream, stream[:-1] + bytes([stream[-1] ^ 1])), "crc")
        self.assertEqual(self.code(unpack_stream, stream + bytes(1)), "bad_stream")
''' + _TEST_MAIN
assert GOLD_CONTRACT.count("\nMAX_QUOTIENT = 1024\n") == 1 and GOLD_CONTRACT.count("MAX_QUOTIENT = 1024") == 1
assert all("flac_fixed_rice_v1" not in text for text in (SEED_CONTRACT, SEED_FRAMING, SEED_FRAMING_TEST))
assert "#" not in GOLD_CONTRACT + GOLD_FRAMING + SEED_CONTRACT + SEED_FRAMING + GOLD_FRAMING_TEST + SEED_FRAMING_TEST
