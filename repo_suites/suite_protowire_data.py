FUTURE = "from __future__ import annotations\n"
CONTRACT_PATH, WIRE_PATH = "protowire/contract.py", "protowire/wire.py"
MERGE_PATH, RELAY_PATH, WIRE_TEST = "protowire/merge.py", "protowire/relay.py", "tests/test_wire.py"
GOLD_CONTRACT = FUTURE + '''import builtins, hashlib, json, re
NUMBER_KEY, NAME_KEY, TYPE_KEY, LABEL_KEY, MESSAGE_KEY = "number", "name", "type", "label", "message"
WIRE_TYPE_KEY, VALUE_KEY, RAW_KEY, FIELDS_KEY, UNKNOWN_KEY = "wire_type", "value", "raw", "fields", "unknown"
PROTOCOL, MERGE_RULE, UNKNOWN_RULE = "protowire_v1", "merge_embedded_occurrences", "preserve_raw_in_order"
VARINT, I64, LEN, I32 = 0, 1, 2, 5
WIRE_TYPES = (0, 1, 2, 5)
TYPES = ("uint64", "sint64", "bool", "fixed64", "fixed32", "string", "bytes", "message")
LABELS = ("singular", "repeated")
MAX_NUMBER, MAX_UINT64 = 2**29 - 1, 2**64 - 1
MIN_SINT64, MAX_SINT64, MAX_FIXED32 = -2**63, 2**63 - 1, 2**32 - 1
MAX_VARINT_BYTES, MAX_MESSAGE_BYTES = 10, 2**20
MAX_DEPTH = 16
MAX_FIELDS, MAX_SCHEMAS, MAX_SCHEMA_FIELDS = 4096, 32, 64
NAME = re.compile(r"[a-z][a-z0-9_]{0,31}")
TYPE_NAME = re.compile(r"[A-Z][A-Za-z0-9]{0,31}")
ERRORS = ("truncated", "overlong_varint", "bad_tag", "bad_wire_type", "too_long", "malformed_utf8", "malformed_record",
          "malformed_schema", "malformed_message", "depth", "capacity")
_HEX = re.compile(r"[0-9a-f]*")
_SPEC_KEYS = (NUMBER_KEY, NAME_KEY, TYPE_KEY, LABEL_KEY, MESSAGE_KEY)
_RECORD_KEYS = (NUMBER_KEY, WIRE_TYPE_KEY, VALUE_KEY, RAW_KEY)
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def _int(value, low, high): return type(value) is int and low <= value <= high
def _keys(value, keys): return type(value) is dict and len(value) == len(keys) and all(key in value for key in keys)
def _hex(value, limit):
    return type(value) is str and len(value) <= limit and len(value) % 2 == 0 and _HEX.fullmatch(value) is not None
def encode_varint(value):
    if not _int(value, 0, MAX_UINT64): raise ValueError("value is an unsigned 64-bit int")
    out = bytearray()
    while value >= 128:
        out.append((value & 127) | 128)
        value >>= 7
    out.append(value)
    return bytes(out)
def decode_varint(data, at):
    if type(data) is not bytes or not _int(at, 0, len(data) if type(data) is bytes else 0): raise ValueError("data and position are valid")
    value = 0
    for index in range(MAX_VARINT_BYTES):
        pos = at + index
        if pos >= len(data): raise ContractError("truncated")
        byte = data[pos]
        value |= (byte & 127) << (7 * index)
        if byte < 128:
            if value > MAX_UINT64: raise ContractError("overlong_varint")
            return [value, pos + 1]
    raise ContractError("overlong_varint")
def zigzag(value):
    if not _int(value, MIN_SINT64, MAX_SINT64): raise ValueError("value is a signed 64-bit int")
    return 2 * value if value >= 0 else -2 * value - 1
def unzigzag(value):
    if not _int(value, 0, MAX_UINT64): raise ValueError("value is an unsigned 64-bit int")
    return (value >> 1) ^ -(value & 1)
def wire_type_of(type):
    if builtins.type(type) is not str or type not in TYPES: raise ValueError("type is known")
    if type in ("uint64", "sint64", "bool"): return VARINT
    if type == "fixed64": return I64
    if type == "fixed32": return I32
    return LEN
def encode_tag(number, wire_type):
    if not _int(number, 1, MAX_NUMBER) or type(wire_type) is not int or wire_type not in WIRE_TYPES:
        raise ValueError("tag is valid")
    return encode_varint(number * 8 + wire_type)
def decode_tag(data, at):
    key, end = decode_varint(data, at)
    number, wire_type = key >> 3, key & 7
    if number == 0 or number > MAX_NUMBER: raise ContractError("bad_tag")
    if wire_type not in WIRE_TYPES: raise ContractError("bad_wire_type")
    return [number, wire_type, end]
def read_field(data, at):
    number, wire_type, pos = decode_tag(data, at)
    if wire_type == VARINT:
        value, end = decode_varint(data, pos)
    elif wire_type in (I64, I32):
        size = 8 if wire_type == I64 else 4
        end = pos + size
        if end > len(data): raise ContractError("truncated")
        value = int.from_bytes(data[pos:end], "little")
    else:
        size, pos = decode_varint(data, pos)
        if size > MAX_MESSAGE_BYTES: raise ContractError("too_long")
        end = pos + size
        if end > len(data): raise ContractError("truncated")
        value = data[pos:end].hex()
    return [{NUMBER_KEY: number, WIRE_TYPE_KEY: wire_type, VALUE_KEY: value, RAW_KEY: data[at:end].hex()}, end]
def encode_field(number, wire_type, value):
    tag = encode_tag(number, wire_type)
    if wire_type == VARINT:
        if not _int(value, 0, MAX_UINT64): raise ValueError("value fits the wire type")
        body, stored = encode_varint(value), value
    elif wire_type in (I64, I32):
        high = MAX_UINT64 if wire_type == I64 else MAX_FIXED32
        if not _int(value, 0, high): raise ValueError("value fits the wire type")
        size = 8 if wire_type == I64 else 4
        body, stored = value.to_bytes(size, "little"), value
    else:
        if type(value) is not bytes or len(value) > MAX_MESSAGE_BYTES: raise ValueError("value is bounded bytes")
        body, stored = encode_varint(len(value)) + value, value.hex()
    raw = tag + body
    return {NUMBER_KEY: number, WIRE_TYPE_KEY: wire_type, VALUE_KEY: stored, RAW_KEY: raw.hex()}
def decode_record(value):
    try:
        if not _keys(value, _RECORD_KEYS) or not _hex(value[RAW_KEY], 4 * MAX_MESSAGE_BYTES + 64) or not value[RAW_KEY]:
            raise ContractError("malformed_record")
        record, end = read_field(bytes.fromhex(value[RAW_KEY]), 0)
        if end != len(bytes.fromhex(value[RAW_KEY])) or any(type(value[key]) is not type(record[key]) or value[key] != record[key]
                                                            for key in _RECORD_KEYS): raise ContractError("malformed_record")
        return dict(record)
    except (ContractError, ValueError, TypeError) as error:
        raise ContractError("malformed_record") from error
def _scalar_payload(type, value):
    if type == "bool":
        if builtins.type(value) is not bool: raise ValueError("value is a bool")
        return int(value)
    if type == "string":
        if builtins.type(value) is not str: raise ValueError("value is a string")
        try: return value.encode("utf-8")
        except UnicodeEncodeError as error: raise ValueError("value has UTF-8") from error
    if type == "bytes":
        if not _hex(value, 2 * MAX_MESSAGE_BYTES): raise ValueError("value is lowercase hexadecimal")
        return bytes.fromhex(value)
    low, high = {"uint64": (0, MAX_UINT64), "sint64": (MIN_SINT64, MAX_SINT64),
                 "fixed64": (0, MAX_UINT64), "fixed32": (0, MAX_FIXED32)}[type]
    if not _int(value, low, high): raise ValueError("value fits the scalar type")
    return zigzag(value) if type == "sint64" else value
def encode_scalar(number, type, value):
    if builtins.type(type) is not str or type not in TYPES or type == "message": raise ValueError("scalar type is known")
    payload = _scalar_payload(type, value)
    return encode_field(number, wire_type_of(type), payload)
def decode_scalar(type, record):
    if builtins.type(type) is not str or type not in TYPES or type == "message": raise ValueError("scalar type is known")
    record = decode_record(record)
    if record[WIRE_TYPE_KEY] != wire_type_of(type): raise ContractError("malformed_record")
    value = record[VALUE_KEY]
    if type == "sint64": return unzigzag(value)
    if type == "bool": return value != 0
    if type in ("uint64", "fixed64", "fixed32", "bytes"): return value
    try: return bytes.fromhex(value).decode("utf-8")
    except UnicodeDecodeError as error: raise ContractError("malformed_utf8") from error
def _spec_ok(value):
    if not _keys(value, _SPEC_KEYS): return False
    number, name, kind, label, message = (value[key] for key in _SPEC_KEYS)
    if not (_int(number, 1, MAX_NUMBER) and type(name) is str and NAME.fullmatch(name) is not None): return False
    if type(kind) is not str or kind not in TYPES or type(label) is not str or label not in LABELS: return False
    return type(message) is str and TYPE_NAME.fullmatch(message) is not None if kind == "message" else message is None
def field_spec(number, name, type, label, message):
    value = {NUMBER_KEY: number, NAME_KEY: name, TYPE_KEY: type, LABEL_KEY: label, MESSAGE_KEY: message}
    if not _spec_ok(value): raise ValueError("field specification is valid")
    return value
def decode_schemas(value):
    if type(value) is not dict or not 1 <= len(value) <= MAX_SCHEMAS: raise ContractError("malformed_schema")
    out = {}
    for name, fields in value.items():
        if type(name) is not str or TYPE_NAME.fullmatch(name) is None or type(fields) is not list or len(fields) > MAX_SCHEMA_FIELDS:
            raise ContractError("malformed_schema")
        if not all(_spec_ok(field) for field in fields): raise ContractError("malformed_schema")
        numbers, names = [field[NUMBER_KEY] for field in fields], [field[NAME_KEY] for field in fields]
        if len(set(numbers)) != len(numbers) or len(set(names)) != len(names): raise ContractError("malformed_schema")
        out[name] = [dict(field) for field in fields]
    if any(field[MESSAGE_KEY] not in out for fields in out.values() for field in fields if field[TYPE_KEY] == "message"):
        raise ContractError("malformed_schema")
    return out
def field_table(schemas, name):
    schemas = decode_schemas(schemas)
    if type(name) is not str or name not in schemas: raise ContractError("malformed_schema")
    return {field[NUMBER_KEY]: dict(field) for field in schemas[name]}
def _scalar_valid(spec, value):
    try:
        encode_scalar(spec[NUMBER_KEY], spec[TYPE_KEY], value)
        return True
    except ValueError:
        return False
def _message_copy(value, schemas, table, depth):
    if depth > MAX_DEPTH: raise ContractError("depth")
    if not _keys(value, (FIELDS_KEY, UNKNOWN_KEY)): raise ContractError("malformed_message")
    fields, unknown = value[FIELDS_KEY], value[UNKNOWN_KEY]
    by_name = {field[NAME_KEY]: field for field in table.values()}
    if type(fields) is not dict or len(fields) > len(by_name) or any(type(key) is not str or key not in by_name for key in fields):
        raise ContractError("malformed_message")
    if type(unknown) is not list or len(unknown) > MAX_FIELDS: raise ContractError("malformed_message")
    out = {FIELDS_KEY: {}, UNKNOWN_KEY: []}
    for name, item in fields.items():
        spec = by_name[name]
        repeated = spec[LABEL_KEY] == "repeated"
        if repeated and (type(item) is not list or not 1 <= len(item) <= MAX_FIELDS): raise ContractError("malformed_message")
        values = item if repeated else [item]
        copied = []
        for entry in values:
            if spec[TYPE_KEY] == "message":
                child = _message_copy(entry, schemas, field_table(schemas, spec[MESSAGE_KEY]), depth + 1)
            else:
                if not _scalar_valid(spec, entry): raise ContractError("malformed_message")
                child = entry
            copied.append(child)
        out[FIELDS_KEY][name] = copied if repeated else copied[0]
    for raw in unknown:
        if not _hex(raw, 4 * MAX_MESSAGE_BYTES + 64) or not raw: raise ContractError("malformed_message")
        try:
            data = bytes.fromhex(raw)
            record, end = read_field(data, 0)
            if end != len(data): raise ContractError("malformed_message")
        except (ContractError, ValueError, TypeError) as error:
            raise ContractError("malformed_message") from error
        spec = table.get(record[NUMBER_KEY])
        if spec is not None and record[WIRE_TYPE_KEY] == wire_type_of(spec[TYPE_KEY]): raise ContractError("malformed_message")
        out[UNKNOWN_KEY].append(raw)
    return out
def decode_message(value, schemas, name):
    table = field_table(schemas, name)
    return _message_copy(value, schemas, table, 1)
def empty_message(): return {FIELDS_KEY: {}, UNKNOWN_KEY: []}
def canonical(value): return json.dumps(value, sort_keys=True, separators=(",", ":"))
def message_digest(message, schemas, name):
    message = decode_message(message, schemas, name)
    return hashlib.sha256(canonical({"type": name, "message": message}).encode("utf-8")).hexdigest()
'''
GOLD_WIRE_MODULE = FUTURE + '''from .contract import (ContractError, LEN, MAX_FIELDS, MAX_MESSAGE_BYTES, MAX_NUMBER, decode_record, encode_field, read_field)
def scan(data):
    if type(data) is not bytes: raise ValueError("data is bytes")
    if len(data) > MAX_MESSAGE_BYTES: raise ContractError("too_long")
    records, at = [], 0
    while at < len(data):
        if len(records) == MAX_FIELDS: raise ContractError("capacity")
        record, at = read_field(data, at)
        records.append(record)
    return records
def emit(records):
    if type(records) not in (list, tuple): raise ValueError("records are a list or tuple")
    if len(records) > MAX_FIELDS: raise ContractError("capacity")
    raw = b"".join(bytes.fromhex(decode_record(record)["raw"]) for record in records)
    if len(raw) > MAX_MESSAGE_BYTES: raise ContractError("too_long")
    return raw
def canonicalize(data):
    out = []
    for record in scan(data):
        value = bytes.fromhex(record["value"]) if record["wire_type"] == LEN else record["value"]
        out.append(bytes.fromhex(encode_field(record["number"], record["wire_type"], value)["raw"]))
    return b"".join(out)
def strip(data, numbers):
    if type(numbers) not in (list, tuple) or any(type(number) is not int or not 1 <= number <= MAX_NUMBER for number in numbers):
        raise ValueError("numbers are valid field numbers")
    excluded = set(numbers)
    return b"".join(bytes.fromhex(record["raw"]) for record in scan(data) if record["number"] not in excluded)
def field_numbers(data): return sorted({record["number"] for record in scan(data)})
'''
SEED_CONTRACT = FUTURE + '''import builtins, re
LEGACY = "protowire_v0"
VARINT, I64, LEN, I32 = 0, 1, 2, 5
WIRE_TYPES = (0, 1, 2, 5)
TYPES = ("uint64", "sint64", "bool", "fixed64", "fixed32", "string", "bytes")
MAX_NUMBER, MAX_UINT64, MAX_FIXED32 = 2**29 - 1, 2**64 - 1, 2**32 - 1
MIN_SINT64, MAX_SINT64 = -2**63, 2**63 - 1
MAX_VARINT_BYTES, MAX_MESSAGE_BYTES, MAX_FIELDS = 10, 2**20, 4096
ERRORS = ("short", "varint", "tag", "wire", "long", "record", "limit")
_HEX = re.compile(r"[0-9a-f]*")
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def _int(value, low, high): return type(value) is int and low <= value <= high
def encode_varint(value):
    if not _int(value, 0, MAX_UINT64): raise ValueError("value")
    out = bytearray()
    while value >= 128:
        out.append((value & 127) | 128)
        value >>= 7
    out.append(value)
    return bytes(out)
def decode_varint(data, at):
    if type(data) is not bytes or not _int(at, 0, len(data)): raise ValueError("position")
    value = 0
    for index in range(MAX_VARINT_BYTES):
        if at + index == len(data): raise ContractError("short")
        byte = data[at + index]
        value |= (byte & 127) << (7 * index)
        if byte < 128:
            if value > MAX_UINT64: raise ContractError("varint")
            return [value, at + index + 1]
    raise ContractError("varint")
def zigzag(value): return (value << 1) ^ (value >> 63)
def unzigzag(value): return (value >> 1) ^ -(value & 1)
def wire_type_of(type):
    if type not in TYPES: raise ValueError("type")
    return VARINT if type in ("uint64", "sint64", "bool") else I64 if type == "fixed64" else I32 if type == "fixed32" else LEN
def encode_tag(number, wire_type):
    if not _int(number, 1, MAX_NUMBER) or wire_type not in WIRE_TYPES: raise ValueError("tag")
    return encode_varint(number * 8 + wire_type)
def decode_tag(data, at):
    key, end = decode_varint(data, at)
    if not 1 <= key >> 3 <= MAX_NUMBER: raise ContractError("tag")
    if key & 7 not in WIRE_TYPES: raise ContractError("wire")
    return [key >> 3, key & 7, end]
def read_field(data, at):
    number, wire_type, pos = decode_tag(data, at)
    if wire_type == VARINT:
        value, end = decode_varint(data, pos)
    elif wire_type in (I64, I32):
        end = pos + (8 if wire_type == I64 else 4)
        if end > len(data): raise ContractError("short")
        value = int.from_bytes(data[pos:end], "little")
    else:
        size, pos = decode_varint(data, pos)
        if size > MAX_MESSAGE_BYTES: raise ContractError("long")
        end = pos + size
        if end > len(data): raise ContractError("short")
        value = data[pos:end].hex()
    return [[number, wire_type, value, data[at:end].hex()], end]
def encode_field(number, wire_type, value):
    tag = encode_tag(number, wire_type)
    if wire_type == VARINT:
        if not _int(value, 0, MAX_UINT64): raise ValueError("value")
        body, stored = encode_varint(value), value
    elif wire_type in (I64, I32):
        if not _int(value, 0, MAX_UINT64 if wire_type == I64 else MAX_FIXED32): raise ValueError("value")
        body, stored = value.to_bytes(8 if wire_type == I64 else 4, "little"), value
    else:
        if type(value) is not bytes or len(value) > MAX_MESSAGE_BYTES: raise ValueError("value")
        body, stored = encode_varint(len(value)) + value, value.hex()
    return [number, wire_type, stored, (tag + body).hex()]
def decode_record(value):
    try:
        if type(value) is not list or len(value) != 4 or type(value[3]) is not str or not value[3]: raise ValueError("record")
        raw = bytes.fromhex(value[3])
        record, end = read_field(raw, 0)
        if end != len(raw) or record != value: raise ValueError("record")
        return list(record)
    except (ContractError, ValueError, TypeError) as error:
        raise ContractError("record") from error
def encode_scalar(number, type, value):
    if type not in TYPES: raise ValueError("type")
    if type == "bool":
        if builtins.type(value) is not bool: raise ValueError("bool")
        payload = int(value)
    elif type == "string":
        if builtins.type(value) is not str: raise ValueError("string")
        payload = value.encode("utf-8")
    elif type == "bytes":
        if builtins.type(value) is not str or len(value) % 2 or _HEX.fullmatch(value) is None: raise ValueError("hex")
        payload = bytes.fromhex(value)
    else:
        low, high = (MIN_SINT64, MAX_SINT64) if type == "sint64" else (0, MAX_FIXED32 if type == "fixed32" else MAX_UINT64)
        if not _int(value, low, high): raise ValueError("int")
        payload = zigzag(value) if type == "sint64" else value
    return encode_field(number, wire_type_of(type), payload)
def decode_scalar(type, record):
    if type not in TYPES: raise ValueError("type")
    record = decode_record(record)
    if record[1] != wire_type_of(type): raise ContractError("wire")
    if type == "sint64": return unzigzag(record[2])
    if type == "bool": return bool(record[2])
    if type == "string":
        try: return bytes.fromhex(record[2]).decode("utf-8")
        except UnicodeDecodeError as error: raise ContractError("record") from error
    return record[2]
'''
SEED_WIRE = FUTURE + '''from .contract import ContractError, MAX_FIELDS, MAX_MESSAGE_BYTES, decode_record, read_field
def scan(data):
    if type(data) is not bytes: raise ValueError("data")
    if len(data) > MAX_MESSAGE_BYTES: raise ContractError("long")
    records, at = [], 0
    while at < len(data):
        if len(records) == MAX_FIELDS: raise ContractError("limit")
        record, at = read_field(data, at)
        records.append(record)
    return records
def emit(records):
    if type(records) not in (list, tuple) or len(records) > MAX_FIELDS: raise ValueError("records")
    data = b"".join(bytes.fromhex(decode_record(record)[3]) for record in records)
    if len(data) > MAX_MESSAGE_BYTES: raise ContractError("long")
    return data
def strip(data, numbers):
    if type(numbers) not in (list, tuple): raise ValueError("numbers")
    return b"".join(bytes.fromhex(record[3]) for record in scan(data) if record[0] not in numbers)
def field_numbers(data): return sorted({record[0] for record in scan(data)})
'''
WIRE_SOURCES = {CONTRACT_PATH: GOLD_CONTRACT, WIRE_PATH: GOLD_WIRE_MODULE}
_TEST_HEAD = 'import sys\nimport unittest\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n'
_TEST_MAIN = '\nif __name__ == "__main__":\n    unittest.main()\n'
GOLD_WIRE_TEST = _TEST_HEAD + '''import hashlib
from protowire.contract import (ERRORS, FIELDS_KEY, I32, I64, LABELS, LEN, MAX_DEPTH, MAX_FIELDS, MAX_FIXED32, MAX_MESSAGE_BYTES,
                                MAX_NUMBER, MAX_SINT64, MAX_UINT64, MIN_SINT64, NAME, PROTOCOL, TYPE_NAME, TYPES, VARINT,
                                WIRE_TYPES, ContractError, canonical, decode_message, decode_record, decode_scalar, decode_schemas,
                                decode_tag, decode_varint, empty_message, encode_field, encode_scalar, encode_tag, encode_varint,
                                field_spec, field_table, message_digest, read_field, unzigzag, wire_type_of, zigzag)
from protowire.wire import canonicalize, emit, field_numbers, scan, strip
def code(case, call, *args):
    with case.assertRaises(ContractError) as caught: call(*args)
    return caught.exception.code

def schemas():
    return {"Envelope": [field_spec(1, "id", "uint64", "singular", None), field_spec(2, "meta", "message", "singular", "Meta"),
                         field_spec(3, "tags", "string", "repeated", None)],
            "Meta": [field_spec(1, "owner", "string", "singular", None), field_spec(2, "hops", "uint64", "singular", None)]}
class ContractTests(unittest.TestCase):
    def test_constants(self):
        self.assertEqual((PROTOCOL, VARINT, I64, LEN, I32), ("protowire_v1", 0, 1, 2, 5))
        self.assertEqual(WIRE_TYPES, (0, 1, 2, 5))
        self.assertEqual(TYPES, ("uint64", "sint64", "bool", "fixed64", "fixed32", "string", "bytes", "message"))
        self.assertEqual(LABELS, ("singular", "repeated"))
        self.assertEqual((MAX_NUMBER, MAX_UINT64, MIN_SINT64, MAX_SINT64, MAX_FIXED32),
                         (2**29 - 1, 2**64 - 1, -2**63, 2**63 - 1, 2**32 - 1))
        self.assertEqual((MAX_DEPTH, MAX_FIELDS, MAX_MESSAGE_BYTES), (16, 4096, 2**20))
        self.assertEqual(ERRORS, ("truncated", "overlong_varint", "bad_tag", "bad_wire_type", "too_long", "malformed_utf8",
                                  "malformed_record", "malformed_schema", "malformed_message", "depth", "capacity"))
        self.assertIsNotNone(NAME.fullmatch("a_09"))
        self.assertIsNone(NAME.fullmatch("A"))
        self.assertIsNotNone(TYPE_NAME.fullmatch("Meta9"))
        self.assertIsNone(TYPE_NAME.fullmatch("meta"))
        self.assertEqual(ContractError("truncated").code, "truncated")
    def test_varints(self):
        self.assertEqual(encode_varint(300), b"\\xac\\x02")
        self.assertEqual(decode_varint(b"\\x96\\x01", 0), [150, 2])
        self.assertEqual(decode_varint(b"\\x80\\x00", 0), [0, 2])
        self.assertEqual(decode_varint(b"x\\x80\\x00", 1), [0, 3])
        self.assertEqual(encode_varint(MAX_UINT64), b"\\xff" * 9 + b"\\x01")
        self.assertEqual(decode_varint(b"\\xff" * 9 + b"\\x01", 0), [MAX_UINT64, 10])
        self.assertEqual(code(self, decode_varint, b"\\x80", 0), "truncated")
        self.assertEqual(code(self, decode_varint, b"\\x80" * 10, 0), "overlong_varint")
        self.assertEqual(code(self, decode_varint, b"\\xff" * 9 + b"\\x02", 0), "overlong_varint")
        for value in (True, -1, MAX_UINT64 + 1):
            with self.assertRaises(ValueError): encode_varint(value)
        for args in ((True, 0), (b"", -1), (b"", True)):
            with self.assertRaises(ValueError): decode_varint(*args)
    def test_zigzag_and_wire_types(self):
        self.assertEqual((zigzag(-2), unzigzag(3)), (3, -2))
        self.assertEqual([unzigzag(zigzag(v)) for v in (MIN_SINT64, -1, 0, 1, MAX_SINT64)], [MIN_SINT64, -1, 0, 1, MAX_SINT64])
        for value in (True, MIN_SINT64 - 1, MAX_SINT64 + 1):
            with self.assertRaises(ValueError): zigzag(value)
        for value in (True, -1, MAX_UINT64 + 1):
            with self.assertRaises(ValueError): unzigzag(value)
        self.assertEqual([wire_type_of(t) for t in TYPES], [0, 0, 0, 1, 5, 2, 2, 2])
        for value in ("unknown", None, True):
            with self.assertRaises(ValueError): wire_type_of(value)
    def test_tags(self):
        self.assertEqual(encode_tag(15, 2), b"\\x7a")
        self.assertEqual(decode_tag(b"\\x7a", 0), [15, 2, 1])
        self.assertEqual(code(self, decode_tag, b"\\x03", 0), "bad_tag")
        self.assertEqual(code(self, decode_tag, encode_varint((MAX_NUMBER + 1) * 8 + 7), 0), "bad_tag")
        self.assertEqual(code(self, decode_tag, b"\\x0b", 0), "bad_wire_type")
        self.assertEqual(code(self, decode_tag, b"\\x80", 0), "truncated")
        for args in ((0, 0), (True, 0), (1, True), (1, 3)):
            with self.assertRaises(ValueError): encode_tag(*args)
    def test_records(self):
        expected = {"number": 1, "wire_type": 0, "value": 150, "raw": "089601"}
        self.assertEqual(read_field(b"\\x08\\x96\\x01", 0), [expected, 3])
        self.assertEqual(encode_field(1, 0, 150), expected)
        self.assertEqual(read_field(b"\\x09\\x08\\x00\\x00\\x00\\x00\\x00\\x00\\x00", 0)[0]["value"], 8)
        self.assertEqual(read_field(b"\\x15\\x08\\x00\\x00\\x00", 0)[0]["value"], 8)
        self.assertEqual(read_field(b"\\x12\\x03abc", 0)[0]["value"], "616263")
        self.assertEqual(encode_field(2, LEN, b"abc")["raw"], "1203616263")
        self.assertEqual(code(self, read_field, b"\\x09\\x00", 0), "truncated")
        self.assertEqual(code(self, read_field, b"\\x12\\x03a", 0), "truncated")
        self.assertEqual(code(self, read_field, b"\\x12" + encode_varint(MAX_MESSAGE_BYTES + 1), 0), "too_long")
        for args in ((1, 0, -1), (1, I32, MAX_UINT64), (1, LEN, "00"), (1, LEN, b"x" * (MAX_MESSAGE_BYTES + 1))):
            with self.assertRaises(ValueError): encode_field(*args)
    def test_decode_record(self):
        record = read_field(b"\\x08\\x80\\x00", 0)[0]
        copied = decode_record(record)
        self.assertEqual(copied, record)
        self.assertIsNot(copied, record)
        self.assertEqual(copied["raw"], "088000")
        bad = [None, {}, {**record, "extra": 1}, {**record, "raw": ""}, {**record, "raw": "08"},
               {**record, "raw": "08800000"}, {**record, "raw": "08800A"}, {**record, "value": True}, {**record, "number": 2}]
        for value in bad: self.assertEqual(code(self, decode_record, value), "malformed_record")
    def test_scalars(self):
        values = {"uint64": 150, "sint64": -2, "bool": True, "fixed64": 2**63, "fixed32": 7, "string": "h\\u00e9", "bytes": "00ff"}
        for kind, value in values.items():
            record = encode_scalar(4, kind, value)
            self.assertEqual(decode_scalar(kind, record), value)
        self.assertEqual(encode_scalar(1, "sint64", -2)["value"], 3)
        self.assertEqual(decode_scalar("bool", encode_field(1, 0, 2)), True)
        for args in ((1, "message", {}), (1, "uint64", True), (1, "bool", 1), (1, "bytes", "0A"),
                     (1, "bytes", "0"), (1, "string", "\\ud800"), (1, "fixed32", MAX_UINT64)):
            with self.assertRaises(ValueError): encode_scalar(*args)
        self.assertEqual(code(self, decode_scalar, "uint64", encode_field(1, LEN, b"")), "malformed_record")
        self.assertEqual(code(self, decode_scalar, "string", encode_field(1, LEN, b"\\xff")), "malformed_utf8")
        with self.assertRaises(ValueError): decode_scalar("message", encode_field(1, LEN, b""))
    def test_field_specs_and_schemas(self):
        original = schemas()
        decoded = decode_schemas(original)
        self.assertEqual(decoded, original)
        self.assertIsNot(decoded, original)
        self.assertIsNot(decoded["Envelope"], original["Envelope"])
        self.assertIsNot(decoded["Envelope"][0], original["Envelope"][0])
        self.assertEqual(list(field_table(original, "Envelope")), [1, 2, 3])
        for args in ((0, "x", "uint64", "singular", None), (1, "X", "uint64", "singular", None),
                     (1, "x", "bad", "singular", None), (1, "x", "uint64", "bad", None),
                     (1, "x", "message", "singular", None), (1, "x", "uint64", "singular", "Meta")):
            with self.assertRaises(ValueError): field_spec(*args)
        bad = [{}, {"x": []}, {"A": [{"number": 1}]}, {"A": [field_spec(1, "x", "message", "singular", "B")]},
               {"A": [field_spec(1, "x", "uint64", "singular", None), field_spec(1, "y", "uint64", "singular", None)]},
               {"A": [field_spec(1, "x", "uint64", "singular", None), field_spec(2, "x", "uint64", "singular", None)]}]
        for value in bad: self.assertEqual(code(self, decode_schemas, value), "malformed_schema")
        self.assertEqual(code(self, field_table, original, "Missing"), "malformed_schema")
        self.assertEqual(code(self, field_table, original, []), "malformed_schema")
    def test_messages_and_digest(self):
        value = {"fields": {"id": 150, "meta": {"fields": {"owner": "alice"}, "unknown": []}, "tags": ["x", "y"]},
                 "unknown": [encode_field(9, 0, 3)["raw"]]}
        decoded = decode_message(value, schemas(), "Envelope")
        self.assertEqual(decoded, value)
        self.assertIsNot(decoded, value)
        self.assertIsNot(decoded["fields"], value["fields"])
        self.assertIsNot(decoded["fields"]["meta"], value["fields"]["meta"])
        self.assertIsNot(decoded["unknown"], value["unknown"])
        self.assertEqual(empty_message(), {"fields": {}, "unknown": []})
        self.assertEqual(canonical({"b": 1, "a": [2]}), '{"a":[2],"b":1}')
        expected = hashlib.sha256(canonical({"type": "Envelope", "message": value}).encode("utf-8")).hexdigest()
        self.assertEqual(message_digest(value, schemas(), "Envelope"), expected)
        known = encode_scalar(1, "uint64", 2)["raw"]
        mismatch = encode_field(1, I32, 2)["raw"]
        self.assertEqual(decode_message({"fields": {}, "unknown": [mismatch]}, schemas(), "Envelope")["unknown"], [mismatch])
        bad = [None, {"fields": {}, "unknown": [], "extra": 1}, {"fields": {"bad": 1}, "unknown": []},
               {"fields": {"tags": []}, "unknown": []}, {"fields": {"id": True}, "unknown": []},
               {"fields": {}, "unknown": [known]}, {"fields": {}, "unknown": ["08"]}, {"fields": {"meta": {}}, "unknown": []}]
        for item in bad: self.assertEqual(code(self, decode_message, item, schemas(), "Envelope"), "malformed_message")
    def test_depth(self):
        names = ["N" + str(i) for i in range(17)]
        deep = {name: [field_spec(1, "child", "message", "singular", names[i + 1])] for i, name in enumerate(names[:-1])}
        deep[names[-1]] = []
        message = empty_message()
        for _ in range(16): message = {"fields": {"child": message}, "unknown": []}
        self.assertEqual(code(self, decode_message, message, deep, "N0"), "depth")
        message16 = empty_message()
        for _ in range(15): message16 = {"fields": {"child": message16}, "unknown": []}
        self.assertEqual(decode_message(message16, deep, "N0"), message16)
class WireTests(unittest.TestCase):
    def test_scan_emit_canonicalize(self):
        data = b"\\x88\\x00\\x96\\x01" + b"\\x12\\x82\\x00ab" + b"\\x08\\x00"
        records = scan(data)
        self.assertEqual([r["number"] for r in records], [1, 2, 1])
        self.assertEqual(emit(records), data)
        self.assertEqual(emit(tuple(records)), data)
        self.assertEqual(canonicalize(data), b"\\x08\\x96\\x01\\x12\\x02ab\\x08\\x00")
        self.assertEqual(canonicalize(b""), b"")
        self.assertEqual(code(self, scan, b"\\x08"), "truncated")
        with self.assertRaises(ValueError): scan(bytearray())
        with self.assertRaises(ValueError): emit({})
        self.assertEqual(code(self, emit, [{"number": 1}]), "malformed_record")
    def test_strip_and_numbers(self):
        data = b"\\x08\\x96\\x01\\x10\\x01\\x08\\x00"
        self.assertEqual(strip(data, [1]), b"\\x10\\x01")
        self.assertEqual(strip(data, (9,)), data)
        self.assertEqual(field_numbers(data), [1, 2])
        self.assertEqual(field_numbers(b""), [])
        for numbers in ([0], [True], [MAX_NUMBER + 1], "1"):
            with self.assertRaises(ValueError): strip(data, numbers)
    def test_limits(self):
        self.assertEqual(code(self, scan, b"x" * (MAX_MESSAGE_BYTES + 1)), "too_long")
        self.assertEqual(code(self, scan, b"\\x08\\x00" * (MAX_FIELDS + 1)), "capacity")
        self.assertEqual(code(self, emit, [{}] * (MAX_FIELDS + 1)), "capacity")
        large = encode_field(1, LEN, b"x" * MAX_MESSAGE_BYTES)
        self.assertEqual(code(self, emit, [large, large]), "too_long")
''' + _TEST_MAIN
SEED_WIRE_TEST = _TEST_HEAD + '''from protowire.contract import (ERRORS, LEGACY, MAX_UINT64, ContractError, decode_record, decode_scalar, decode_tag, decode_varint,
                                encode_field, encode_scalar, encode_tag, encode_varint, unzigzag, zigzag)
from protowire.wire import emit, field_numbers, scan, strip
def code(case, call, *args):
    with case.assertRaises(ContractError) as caught: call(*args)
    return caught.exception.code
class LegacyTests(unittest.TestCase):
    def test_contract(self):
        self.assertEqual(LEGACY, "protowire_v0")
        self.assertIn("record", ERRORS)
        self.assertEqual(encode_varint(300), b"\\xac\\x02")
        self.assertEqual(decode_varint(b"\\x80\\x00", 0), [0, 2])
        self.assertEqual(decode_varint(b"\\xff" * 9 + b"\\x01", 0), [MAX_UINT64, 10])
        self.assertEqual(code(self, decode_varint, b"\\x80", 0), "short")
        self.assertEqual(code(self, decode_varint, b"\\x80" * 10, 0), "varint")
        self.assertEqual(unzigzag(zigzag(-2)), -2)
        self.assertEqual(encode_tag(15, 2), b"\\x7a")
        self.assertEqual(decode_tag(b"\\x7a", 0), [15, 2, 1])
        self.assertEqual(code(self, decode_tag, b"\\x0b", 0), "wire")
    def test_records_and_scalars(self):
        record = encode_field(1, 0, 150)
        self.assertEqual(record, [1, 0, 150, "089601"])
        self.assertEqual(decode_record(record), record)
        self.assertIsNot(decode_record(record), record)
        for kind, value in (("uint64", 150), ("sint64", -2), ("bool", True), ("fixed64", 8), ("fixed32", 7),
                            ("string", "alice"), ("bytes", "00ff")):
            self.assertEqual(decode_scalar(kind, encode_scalar(2, kind, value)), value)
        self.assertEqual(code(self, decode_scalar, "uint64", encode_field(1, 2, b"")), "wire")
        self.assertEqual(code(self, decode_record, [1, 0, 0, "08"]), "record")
    def test_wire(self):
        data = b"\\x08\\x96\\x01\\x10\\x01\\x08\\x00"
        records = scan(data)
        self.assertEqual([record[0] for record in records], [1, 2, 1])
        self.assertEqual(emit(records), data)
        self.assertEqual(strip(data, [1]), b"\\x10\\x01")
        self.assertEqual(field_numbers(data), [1, 2])
        self.assertEqual(code(self, scan, b"\\x08"), "short")
''' + _TEST_MAIN
assert GOLD_CONTRACT.count("\nMAX_DEPTH = 16\n") == 1 and GOLD_CONTRACT.count("MAX_DEPTH = 16") == 1
assert all("protowire_v1" not in text for text in (SEED_CONTRACT, SEED_WIRE, SEED_WIRE_TEST))
assert "#" not in GOLD_CONTRACT + GOLD_WIRE_MODULE + SEED_CONTRACT + SEED_WIRE + GOLD_WIRE_TEST + SEED_WIRE_TEST
