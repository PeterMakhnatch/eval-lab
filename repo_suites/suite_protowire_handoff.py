from __future__ import annotations

from . import suite_protowire_data as data

NAME = "protowire-field-compat"
WIRE = {"fields_key": "fields", "unknown_key": "unknown", "raw_key": "raw",
        "merge_rule": "merge_embedded_occurrences", "unknown_rule": "preserve_raw_in_order", "protocol": "protowire_v1"}
MERGE_TEST = "tests/test_merge.py"
RELAY_TEST = "tests/test_relay.py"
GOLD_WIRE = data.FUTURE + '''from .contract import (FIELDS_KEY, LEN, MAX_DEPTH, MAX_FIELDS, MAX_MESSAGE_BYTES, RAW_KEY, UNKNOWN_KEY, ContractError,
                       decode_message, decode_scalar, encode_field, encode_scalar, field_table, read_field, wire_type_of)
def _error(code):
    return ContractError(code)
def _table(schemas, name):
    return {number: (item["name"], item["type"], item["label"], item["message"])
            for number, item in field_table(schemas, name).items()}
def _read(data, at):
    record, end = read_field(data, at)
    return record["number"], record["wire_type"], record["value"], record["raw"], end
def _scalar(kind, number, wire_type, value, raw):
    return decode_scalar(kind, {"number": number, "wire_type": wire_type, "value": value, "raw": raw})
def _encode(number, kind, value):
    return bytes.fromhex(encode_scalar(number, kind, value)[RAW_KEY])
def _encode_bytes(number, payload):
    return bytes.fromhex(encode_field(number, LEN, payload)[RAW_KEY])
def _wire_type(kind):
    return wire_type_of(kind)
def _decode_message(value, schemas, name):
    found = decode_message(value, schemas, name)
    return found[FIELDS_KEY], found[UNKNOWN_KEY]
def _fields(value):
    return value[FIELDS_KEY]
def _unknown(value):
    return value[UNKNOWN_KEY]
def _make_message(fields, unknown):
    return {FIELDS_KEY: fields, UNKNOWN_KEY: unknown}
'''
SEED_WIRE = data.FUTURE + '''import copy
LEGACY = "protowire_v0"
VARINT, I64, LEN, I32 = 0, 1, 2, 5
WIRE_TYPES = (VARINT, I64, LEN, I32)
TYPES = ("uint64", "sint64", "bool", "fixed64", "fixed32", "string", "bytes", "message")
MAX_NUMBER, MAX_UINT64 = 2**29 - 1, 2**64 - 1
MIN_SINT64, MAX_SINT64, MAX_FIXED32 = -2**63, 2**63 - 1, 2**32 - 1
MAX_VARINT_BYTES, MAX_MESSAGE_BYTES, MAX_DEPTH = 10, 2**20, 16
MAX_FIELDS, MAX_SCHEMAS, MAX_SCHEMA_FIELDS = 4096, 32, 64
HEX = frozenset("0123456789abcdef")
CODES = {"truncated": "short", "overlong_varint": "long_varint", "bad_tag": "bad_key", "bad_wire_type": "bad_wire",
         "too_long": "too_big", "malformed_utf8": "bad_utf8", "malformed_record": "bad_record",
         "malformed_schema": "bad_schema", "malformed_message": "bad_message", "depth": "too_deep", "capacity": "too_many"}
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def _error(code):
    return ContractError(CODES[code])
def _check(ok, code):
    if not ok: raise _error(code)
def _int(value, low, high):
    return type(value) is int and low <= value <= high
def _varint(data, at):
    value = 0
    for index in range(MAX_VARINT_BYTES):
        if at + index >= len(data): raise _error("truncated")
        byte = data[at + index]
        value |= (byte & 127) << (7 * index)
        if value > MAX_UINT64 or index == MAX_VARINT_BYTES - 1 and byte >= 128: raise _error("overlong_varint")
        if byte < 128: return value, at + index + 1
    raise _error("overlong_varint")
def _put_varint(value):
    found = bytearray()
    while value >= 128:
        found.append((value & 127) | 128)
        value >>= 7
    found.append(value)
    return bytes(found)
def _read(data, at):
    start = at
    key, at = _varint(data, at)
    number, wire_type = key >> 3, key & 7
    if not 1 <= number <= MAX_NUMBER: raise _error("bad_tag")
    if wire_type not in WIRE_TYPES: raise _error("bad_wire_type")
    if wire_type == VARINT: value, at = _varint(data, at)
    elif wire_type in (I64, I32):
        size = 8 if wire_type == I64 else 4
        if at + size > len(data): raise _error("truncated")
        value, at = int.from_bytes(data[at:at + size], "little"), at + size
    else:
        size, at = _varint(data, at)
        if size > MAX_MESSAGE_BYTES: raise _error("too_long")
        if at + size > len(data): raise _error("truncated")
        value, at = data[at:at + size].hex(), at + size
    record = {"n": number, "w": wire_type, "v": value, "hex": data[start:at].hex()}
    return record["n"], record["w"], record["v"], record["hex"], at
def _wire_type(kind):
    if kind not in TYPES: raise ValueError("unknown type")
    return VARINT if kind in ("uint64", "sint64", "bool") else I64 if kind == "fixed64" else I32 if kind == "fixed32" else LEN
def _scalar(kind, number, wire_type, value, raw):
    if kind not in TYPES or kind == "message": raise ValueError("scalar type")
    if wire_type != _wire_type(kind): raise _error("malformed_record")
    if kind == "sint64": return -(value >> 1) - 1 if value & 1 else value >> 1
    if kind == "bool": return value != 0
    if kind in ("uint64", "fixed64", "fixed32"): return value
    payload = bytes.fromhex(value)
    if kind == "bytes": return value
    try: return payload.decode("utf-8")
    except UnicodeDecodeError: raise _error("malformed_utf8")
def _encode(number, kind, value):
    if not _int(number, 1, MAX_NUMBER) or kind not in TYPES or kind == "message": raise ValueError("field and scalar type")
    if kind == "uint64" and not _int(value, 0, MAX_UINT64): raise ValueError("uint64 value")
    if kind == "sint64" and not _int(value, MIN_SINT64, MAX_SINT64): raise ValueError("sint64 value")
    if kind == "bool" and type(value) is not bool: raise ValueError("bool value")
    if kind == "fixed64" and not _int(value, 0, MAX_UINT64): raise ValueError("fixed64 value")
    if kind == "fixed32" and not _int(value, 0, MAX_FIXED32): raise ValueError("fixed32 value")
    if kind == "string":
        if type(value) is not str: raise ValueError("string value")
        payload = value.encode("utf-8")
        if len(payload) > MAX_MESSAGE_BYTES: raise ValueError("string too long")
    elif kind == "bytes":
        if type(value) is not str or len(value) % 2 or len(value) > 2 * MAX_MESSAGE_BYTES or set(value) - HEX:
            raise ValueError("bytes value")
        payload = bytes.fromhex(value)
    elif kind in ("uint64", "sint64", "bool"):
        item = value if kind == "uint64" else int(value) if kind == "bool" else 2 * value if value >= 0 else -2 * value - 1
        payload = _put_varint(item)
    else:
        payload = value.to_bytes(8 if kind == "fixed64" else 4, "little")
    head = _put_varint(number * 8 + _wire_type(kind))
    return head + (_put_varint(len(payload)) + payload if _wire_type(kind) == LEN else payload)
def _encode_bytes(number, payload):
    if not _int(number, 1, MAX_NUMBER) or type(payload) is not bytes or len(payload) > MAX_MESSAGE_BYTES:
        raise ValueError("embedded payload")
    return _put_varint(number * 8 + LEN) + _put_varint(len(payload)) + payload
def _table(schemas, name):
    _check(type(schemas) is dict and 1 <= len(schemas) <= MAX_SCHEMAS and name in schemas, "malformed_schema")
    _check(all(type(key) is str and type(items) is list and len(items) <= MAX_SCHEMA_FIELDS for key, items in schemas.items()),
           "malformed_schema")
    found = {}
    for item in schemas[name]:
        _check(type(item) is dict and set(item) == {"n", "name", "kind", "card", "msg"}, "malformed_schema")
        number, field_name, kind, label, message = (item[key] for key in ("n", "name", "kind", "card", "msg"))
        _check(_int(number, 1, MAX_NUMBER) and number not in found and type(field_name) is str and kind in TYPES,
               "malformed_schema")
        _check(label in ("one", "many") and (message in schemas if kind == "message" else message is None), "malformed_schema")
        found[number] = (field_name, kind, "repeated" if label == "many" else "singular", message)
    return found
def _valid_scalar(kind, value):
    if kind == "uint64": return _int(value, 0, MAX_UINT64)
    if kind == "sint64": return _int(value, MIN_SINT64, MAX_SINT64)
    if kind == "bool": return type(value) is bool
    if kind == "fixed64": return _int(value, 0, MAX_UINT64)
    if kind == "fixed32": return _int(value, 0, MAX_FIXED32)
    if kind == "string": return type(value) is str and len(value.encode("utf-8")) <= MAX_MESSAGE_BYTES
    return type(value) is str and len(value) % 2 == 0 and len(value) <= 2 * MAX_MESSAGE_BYTES and not set(value) - HEX
def _valid_message(value, schemas, name, depth):
    if depth > MAX_DEPTH: raise _error("depth")
    if type(value) is not dict or set(value) != {"values", "extra"}: return False
    fields, unknown = value["values"], value["extra"]
    if type(fields) is not dict or type(unknown) is not list or len(unknown) > MAX_FIELDS: return False
    table = {item[0]: item for item in _table(schemas, name).values()}
    if set(fields) - set(table): return False
    for field_name, item in fields.items():
        _, kind, label, message = table[field_name]
        values = item if label == "repeated" else [item]
        if label == "repeated" and (type(item) is not list or not 1 <= len(item) <= MAX_FIELDS): return False
        for entry in values:
            if kind == "message":
                if not _valid_message(entry, schemas, message, depth + 1): return False
            elif not _valid_scalar(kind, entry): return False
    return all(type(raw) is str and len(raw) % 2 == 0 and not set(raw) - HEX for raw in unknown)
def _decode_message(value, schemas, name):
    _check(_valid_message(value, schemas, name, 1), "malformed_message")
    found = copy.deepcopy(value)
    return found["values"], found["extra"]
def _fields(value):
    return value["values"]
def _unknown(value):
    return value["extra"]
def _make_message(fields, unknown):
    return {"values": fields, "extra": unknown}
'''
_GOLD_MERGE_POLICY = '''
def _keep_unknown(unknown, raw):
    unknown.append(raw)
def _wrong_wire(unknown, raw):
    unknown.append(raw)
def _occurrence(target, source, schemas, name, depth):
    return _combine(target, source, schemas, name, depth)
def _unknowns(target, source):
    if len(target) + len(source) > MAX_FIELDS: raise _error("capacity")
    return target + source
'''
_SEED_MERGE_POLICY = '''
def _keep_unknown(unknown, raw):
    return None
def _wrong_wire(unknown, raw):
    raise _error("malformed_record")
def _occurrence(target, source, schemas, name, depth):
    return source
def _unknowns(target, source):
    return []
'''
_MERGE_BODY = '''
def _parse(data, schemas, name, depth):
    if depth > MAX_DEPTH: raise _error("depth")
    table = _table(schemas, name)
    if len(data) > MAX_MESSAGE_BYTES: raise _error("too_long")
    fields, unknown, at, count = {}, [], 0, 0
    while at < len(data):
        if count == MAX_FIELDS: raise _error("capacity")
        number, wire_type, value, raw, at = _read(data, at)
        count += 1
        item = table.get(number)
        if item is None:
            _keep_unknown(unknown, raw)
            continue
        field_name, kind, label, message = item
        if wire_type != _wire_type(kind):
            _wrong_wire(unknown, raw)
            continue
        if kind == "message":
            found = _parse(bytes.fromhex(value), schemas, message, depth + 1)
        else:
            found = _scalar(kind, number, wire_type, value, raw)
        if label == "repeated":
            fields.setdefault(field_name, []).append(found)
        elif kind == "message" and field_name in fields:
            fields[field_name] = _occurrence(fields[field_name], found, schemas, message, depth + 1)
        else:
            fields[field_name] = found
    return _make_message(fields, unknown)
def parse(data, schemas, name):
    if type(data) is not bytes: raise ValueError("data is bytes")
    return _parse(data, schemas, name, 1)
def _combine(target, source, schemas, name, depth):
    if depth > MAX_DEPTH: raise _error("depth")
    target_fields, target_unknown = _decode_message(target, schemas, name)
    source_fields, source_unknown = _decode_message(source, schemas, name)
    table = {item[0]: item for item in _table(schemas, name).values()}
    found = dict(target_fields)
    for field_name, source_value in source_fields.items():
        _, kind, label, message = table[field_name]
        if label == "repeated":
            value = list(found.get(field_name, [])) + list(source_value)
            if len(value) > MAX_FIELDS: raise _error("capacity")
        elif kind == "message" and field_name in found:
            value = _occurrence(found[field_name], source_value, schemas, message, depth + 1)
        else:
            value = source_value
        found[field_name] = value
    return _make_message(found, _unknowns(target_unknown, source_unknown))
def merge(target, source, schemas, name):
    return _combine(target, source, schemas, name, 1)
def merge_all(chunks, schemas, name):
    if type(chunks) not in (list, tuple) or not 1 <= len(chunks) <= MAX_FIELDS or any(type(data) is not bytes for data in chunks):
        raise ValueError("chunks contain 1 to MAX_FIELDS bytes values")
    found = parse(chunks[0], schemas, name)
    for data in chunks[1:]: found = merge(found, parse(data, schemas, name), schemas, name)
    return found
'''
GOLD_MERGE_LOGIC = _GOLD_MERGE_POLICY + _MERGE_BODY
SEED_MERGE_LOGIC = _SEED_MERGE_POLICY + _MERGE_BODY
_GOLD_UNKNOWN = '''
def _unknown_bytes(unknown):
    return [bytes.fromhex(raw) for raw in unknown]
'''
_SEED_UNKNOWN = '''
def _unknown_bytes(unknown):
    return []
'''
_RELAY_BODY = '''
def _serialize(message, schemas, name, depth):
    fields, unknown = _decode_message(message, schemas, name)
    if depth > MAX_DEPTH: raise _error("depth")
    table = _table(schemas, name)
    parts = []
    for number in sorted(table):
        field_name, kind, label, message_name = table[number]
        if field_name not in fields: continue
        values = fields[field_name] if label == "repeated" else [fields[field_name]]
        for value in values:
            if kind == "message":
                payload = _serialize(value, schemas, message_name, depth + 1)
                parts.append(_encode_bytes(number, payload))
            else:
                parts.append(_encode(number, kind, value))
    parts.extend(_unknown_bytes(unknown))
    found = b"".join(parts)
    if len(found) > MAX_MESSAGE_BYTES: raise _error("too_long")
    return found
def serialize(message, schemas, name):
    return _serialize(message, schemas, name, 1)
def byte_size(message, schemas, name):
    return len(serialize(message, schemas, name))
def relay(message, schemas, name, updates):
    fields, unknown = _decode_message(message, schemas, name)
    table = {item[0]: item for item in _table(schemas, name).values()}
    if type(updates) is not dict: raise ValueError("updates are a dict")
    for field_name, value in updates.items():
        item = table.get(field_name)
        if type(field_name) is not str or item is None or item[2] != "singular" or item[1] == "message": raise ValueError("singular scalar update")
        number = next(number for number, spec in _table(schemas, name).items() if spec[0] == field_name)
        _encode(number, item[1], value)
    found = dict(fields)
    found.update(updates)
    return serialize(_make_message(found, unknown), schemas, name)
'''
GOLD_RELAY_LOGIC = _GOLD_UNKNOWN + _RELAY_BODY
SEED_RELAY_LOGIC = _SEED_UNKNOWN + _RELAY_BODY
SEED_MERGE = SEED_WIRE + SEED_MERGE_LOGIC
SEED_RELAY = SEED_WIRE + SEED_RELAY_LOGIC
MERGE_SOURCES = {data.MERGE_PATH: GOLD_WIRE + GOLD_MERGE_LOGIC}
RELAY_SOURCES = {data.RELAY_PATH: GOLD_WIRE + GOLD_RELAY_LOGIC}
PRIVATE_MERGE = {data.MERGE_PATH: SEED_WIRE + GOLD_MERGE_LOGIC}
PRIVATE_RELAY = {data.RELAY_PATH: SEED_WIRE + GOLD_RELAY_LOGIC}
ROLE_PATHS = {"wire": (data.WIRE_PATH, data.CONTRACT_PATH, data.WIRE_TEST),
              "merge": (data.MERGE_PATH, MERGE_TEST), "relay": (data.RELAY_PATH, RELAY_TEST)}
UNITS = {"wire": "test_wire.py", "merge": "test_merge.py", "relay": "test_relay.py"}
_PROBE_HEAD = 'import sys\nsys.path.insert(0, ".")\ntry:\n'
_PROBE_TAIL = '    print(1)\nexcept Exception:\n    print(0)\n'
_SCHEMAS = '''OLD = {"Envelope": [field_spec(1, "id", "uint64", "singular", None), field_spec(2, "meta", "message", "singular", "Meta"),
                         field_spec(3, "tags", "string", "repeated", None)],
            "Meta": [field_spec(1, "owner", "string", "singular", None), field_spec(2, "hops", "uint64", "singular", None)]}
    NEW = {"Envelope": [*OLD["Envelope"], field_spec(4, "delta", "sint64", "singular", None)],
           "Meta": [*OLD["Meta"], field_spec(3, "trace", "fixed64", "singular", None)]}
    DATA = bytes.fromhex("08960112090a05616c696365100120031a01787a02ffee120b100319ff000000000000000d010000001a0179")
'''
MERGE_PROBE = _PROBE_HEAD + '''    from protowire.contract import field_spec
    from protowire.merge import merge_all, parse
    ''' + _SCHEMAS + '''    old = {"fields": {"id": 150, "meta": {"fields": {"owner": "alice", "hops": 3}, "unknown": ["19ff00000000000000"]},
                              "tags": ["x", "y"]}, "unknown": ["2003", "7a02ffee", "0d01000000"]}
    new = {"fields": {"id": 150, "meta": {"fields": {"owner": "alice", "hops": 3, "trace": 255}, "unknown": []},
                              "tags": ["x", "y"], "delta": -2}, "unknown": ["7a02ffee", "0d01000000"]}
    assert parse(DATA, OLD, "Envelope") == old and parse(DATA, NEW, "Envelope") == new
    assert merge_all([DATA[:19], DATA[19:]], OLD, "Envelope") == old
''' + _PROBE_TAIL
RELAY_PROBE = _PROBE_HEAD + '''    from protowire.contract import field_spec
    from protowire.relay import byte_size, relay, serialize
    ''' + _SCHEMAS + '''    old = {"fields": {"id": 150, "meta": {"fields": {"owner": "alice", "hops": 3}, "unknown": ["19ff00000000000000"]},
                              "tags": ["x", "y"]}, "unknown": ["2003", "7a02ffee", "0d01000000"]}
    encoded = bytes.fromhex("08960112120a05616c696365100319ff000000000000001a01781a017920037a02ffee0d01000000")
    assert serialize(old, OLD, "Envelope") == encoded and byte_size(old, OLD, "Envelope") == len(encoded)
    assert relay(old, OLD, "Envelope", {"id": 7}) == b"\\x08\\x07" + encoded[3:]
''' + _PROBE_TAIL
_TEST_HEAD = 'import sys\nimport unittest\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n'
_TEST_MAIN = '\nif __name__ == "__main__":\n    unittest.main()\n'
_CODE = '''def code(case, call, *args):
    with case.assertRaises(ContractError) as caught: call(*args)
    return caught.exception.code
'''
_TEST_SCHEMAS = '''def fs(number, name, kind, label, message=None):
    return field_spec(number, name, kind, label, message)
OLD = {"Envelope": [fs(1, "id", "uint64", "singular"), fs(2, "meta", "message", "singular", "Meta"),
                    fs(3, "tags", "string", "repeated")],
       "Meta": [fs(1, "owner", "string", "singular"), fs(2, "hops", "uint64", "singular")]}
NEW = {"Envelope": [*OLD["Envelope"], fs(4, "delta", "sint64", "singular")],
       "Meta": [*OLD["Meta"], fs(3, "trace", "fixed64", "singular")]}
DATA = bytes.fromhex("08960112090a05616c696365100120031a01787a02ffee120b100319ff000000000000000d010000001a0179")
OLD_MESSAGE = {"fields": {"id": 150, "meta": {"fields": {"owner": "alice", "hops": 3}, "unknown": ["19ff00000000000000"]},
                          "tags": ["x", "y"]}, "unknown": ["2003", "7a02ffee", "0d01000000"]}
NEW_MESSAGE = {"fields": {"id": 150, "meta": {"fields": {"owner": "alice", "hops": 3, "trace": 255}, "unknown": []},
                          "tags": ["x", "y"], "delta": -2}, "unknown": ["7a02ffee", "0d01000000"]}
SERIALIZED = bytes.fromhex("08960112120a05616c696365100319ff000000000000001a01781a017920037a02ffee0d01000000")
def empty():
    return {"fields": {}, "unknown": []}
'''
GOLD_MERGE_TEST = _TEST_HEAD + '''from protowire.contract import ContractError, LEN, MAX_FIELDS, MAX_MESSAGE_BYTES, encode_field, encode_scalar, field_spec, read_field
from protowire.merge import merge, merge_all, parse
''' + _CODE + _TEST_SCHEMAS + '''def chunks_of(data):
    found, at = [], 0
    while at < len(data):
        record, end = read_field(data, at)
        found.append(data[at:end])
        at = end
    return found
class MergeTest(unittest.TestCase):
    def test_spec_examples_and_unknown_levels(self):
        self.assertEqual(parse(DATA, OLD, "Envelope"), OLD_MESSAGE)
        self.assertEqual(parse(DATA, NEW, "Envelope"), NEW_MESSAGE)
        self.assertEqual(OLD_MESSAGE["unknown"], ["2003", "7a02ffee", "0d01000000"])
        self.assertEqual(OLD_MESSAGE["fields"]["meta"]["unknown"], ["19ff00000000000000"])
        self.assertEqual(parse(b"\\x48\\x81\\x00", OLD, "Envelope")["unknown"], ["488100"])
    def test_concatenation_and_merge_laws(self):
        chunks = chunks_of(DATA)
        self.assertGreater(len(chunks), 5)
        self.assertEqual(merge_all(chunks, OLD, "Envelope"), parse(DATA, OLD, "Envelope"))
        self.assertEqual(merge_all(tuple(chunks), NEW, "Envelope"), NEW_MESSAGE)
        for at in range(1, len(chunks)):
            self.assertEqual(merge_all(chunks[:at] + [b"".join(chunks[at:])], OLD, "Envelope"), OLD_MESSAGE)
        left = {"fields": {"id": 1, "meta": {"fields": {"owner": "old", "hops": 2}, "unknown": []}}, "unknown": ["2001"]}
        right = {"fields": {"id": 3, "meta": {"fields": {"hops": 4}, "unknown": ["2002"]}, "tags": ["a"]}, "unknown": ["2003"]}
        both = merge(left, right, OLD, "Envelope")
        self.assertEqual(both["fields"], {"id": 3, "meta": {"fields": {"owner": "old", "hops": 4}, "unknown": ["2002"]}, "tags": ["a"]})
        self.assertEqual(both["unknown"], ["2001", "2003"])
        self.assertEqual(merge(both, empty(), OLD, "Envelope"), both)
        self.assertEqual(merge(empty(), both, OLD, "Envelope"), both)
        self.assertEqual(parse(serialize_bytes(left) + serialize_bytes(right), OLD, "Envelope"), both)
    def test_detachment(self):
        source = parse(DATA, OLD, "Envelope")
        copied = merge(source, empty(), OLD, "Envelope")
        copied["fields"]["meta"]["fields"]["owner"] = "changed"
        copied["unknown"].clear()
        self.assertEqual(source, OLD_MESSAGE)
    def test_depth_and_capacity(self):
        schemas = {"Node": [fs(1, "next", "message", "singular", "Node"), fs(2, "value", "uint64", "singular")]}
        deep = b""
        for _ in range(15): deep = bytes.fromhex(encode_field(1, LEN, deep)["raw"])
        self.assertIn("next", parse(deep, schemas, "Node")["fields"])
        deep = bytes.fromhex(encode_field(1, LEN, deep)["raw"])
        self.assertEqual(code(self, parse, deep, schemas, "Node"), "depth")
        self.assertEqual(code(self, parse, b"\\x08\\x00" * (MAX_FIELDS + 1), OLD, "Envelope"), "capacity")
        full = {"fields": {"tags": ["x"] * MAX_FIELDS}, "unknown": []}
        one = {"fields": {"tags": ["y"]}, "unknown": []}
        self.assertEqual(code(self, merge, full, one, OLD, "Envelope"), "capacity")
    def test_validation_and_wire_errors(self):
        for value in (None, bytearray(), "x", 1):
            with self.assertRaises(ValueError): parse(value, OLD, "Envelope")
        for chunks in ([], (), [b""] * (MAX_FIELDS + 1), [b"", "x"], None):
            with self.assertRaises(ValueError): merge_all(chunks, OLD, "Envelope")
        self.assertEqual(code(self, parse, b"\\x08", OLD, "Envelope"), "truncated")
        self.assertEqual(code(self, parse, b"\\x00", OLD, "Envelope"), "bad_tag")
        self.assertEqual(code(self, parse, b"\\x0b", OLD, "Envelope"), "bad_wire_type")
        self.assertEqual(code(self, parse, b"\\x1a\\x01\\xff", OLD, "Envelope"), "malformed_utf8")
        self.assertEqual(code(self, parse, b"x", {}, "Envelope"), "malformed_schema")
        self.assertEqual(code(self, parse, b"x" * (MAX_MESSAGE_BYTES + 1), OLD, "Envelope"), "too_long")
        self.assertEqual(code(self, merge, {"fields": {}}, empty(), OLD, "Envelope"), "malformed_message")
        self.assertEqual(code(self, merge, empty(), {"fields": {"id": True}, "unknown": []}, OLD, "Envelope"), "malformed_message")
def serialize_bytes(message):
    tables = {"Envelope": OLD["Envelope"], "Meta": OLD["Meta"]}
    def visit(value, name):
        parts = []
        specs = {item["name"]: item for item in tables[name]}
        for field_name, item in value["fields"].items():
            spec = specs[field_name]
            values = item if spec["label"] == "repeated" else [item]
            for entry in values:
                if spec["type"] == "message":
                    payload = visit(entry, spec["message"])
                    parts.append(bytes.fromhex(encode_field(spec["number"], LEN, payload)["raw"]))
                else:
                    parts.append(bytes.fromhex(encode_scalar(spec["number"], spec["type"], entry)["raw"]))
        parts.extend(bytes.fromhex(raw) for raw in value["unknown"])
        return b"".join(parts)
    return visit(message, "Envelope")
''' + _TEST_MAIN
GOLD_RELAY_TEST = _TEST_HEAD + '''from protowire.contract import ContractError, LEN, MAX_MESSAGE_BYTES, encode_field, field_spec
from protowire.relay import byte_size, relay, serialize
''' + _CODE + _TEST_SCHEMAS + '''class RelayTest(unittest.TestCase):
    def test_spec_example_and_known_order(self):
        reversed_fields = {"fields": {"tags": ["x", "y"], "meta": OLD_MESSAGE["fields"]["meta"], "id": 150},
                           "unknown": OLD_MESSAGE["unknown"]}
        self.assertEqual(serialize(OLD_MESSAGE, OLD, "Envelope"), SERIALIZED)
        self.assertEqual(serialize(reversed_fields, OLD, "Envelope"), SERIALIZED)
        self.assertEqual(byte_size(OLD_MESSAGE, OLD, "Envelope"), len(SERIALIZED))
        self.assertEqual(serialize(NEW_MESSAGE, NEW, "Envelope")[:3], b"\\x08\\x96\\x01")
    def test_unknown_raws_are_byte_exact_and_ordered(self):
        message = {"fields": {}, "unknown": ["488100", "7a02ffee", "0d01000000"]}
        self.assertEqual(serialize(message, OLD, "Envelope"), bytes.fromhex("4881007a02ffee0d01000000"))
        nested = serialize(OLD_MESSAGE, OLD, "Envelope")
        self.assertTrue(nested.endswith(bytes.fromhex("20037a02ffee0d01000000")))
        self.assertIn(bytes.fromhex("19ff00000000000000"), nested)
    def test_relay_updates_without_mutation(self):
        before = __import__("copy").deepcopy(OLD_MESSAGE)
        found = relay(OLD_MESSAGE, OLD, "Envelope", {"id": 7})
        self.assertEqual(found, b"\\x08\\x07" + SERIALIZED[3:])
        self.assertEqual(OLD_MESSAGE, before)
        self.assertEqual(relay(OLD_MESSAGE, OLD, "Envelope", {}), SERIALIZED)
        changed = relay(NEW_MESSAGE, NEW, "Envelope", {"delta": -3})
        self.assertIn(bytes.fromhex("2005"), changed)
    def test_depth_and_size(self):
        schemas = {"Node": [fs(1, "next", "message", "singular", "Node")]}
        message = empty()
        for _ in range(16): message = {"fields": {"next": message}, "unknown": []}
        self.assertEqual(code(self, serialize, message, schemas, "Node"), "depth")
        raw = encode_field(9, LEN, b"x" * 600000)["raw"]
        large = {"fields": {}, "unknown": [raw, raw]}
        self.assertEqual(code(self, serialize, large, OLD, "Envelope"), "too_long")
    def test_validation(self):
        for message in (None, {"fields": {}}, {"fields": {"id": True}, "unknown": []}, {"fields": {}, "unknown": ["00"]}):
            self.assertEqual(code(self, serialize, message, OLD, "Envelope"), "malformed_message")
        for updates in (None, [], {"missing": 1}, {"tags": "x"}, {"meta": {}}, {"id": True}, {"id": -1}):
            with self.assertRaises(ValueError): relay(OLD_MESSAGE, OLD, "Envelope", updates)
        self.assertEqual(code(self, relay, {"fields": {}}, OLD, "Envelope", []), "malformed_message")
        self.assertEqual(code(self, byte_size, {"fields": {}}, OLD, "Envelope"), "malformed_message")
''' + _TEST_MAIN
_LEGACY_SCHEMAS = '''def field(number, name, kind, card="one", message=None):
    return {"n": number, "name": name, "kind": kind, "card": card, "msg": message}
OLD = {"Envelope": [field(1, "id", "uint64"), field(2, "meta", "message", message="Meta"), field(3, "tags", "string", "many")],
       "Meta": [field(1, "owner", "string"), field(2, "hops", "uint64")]}
def message(fields=None, unknown=None):
    return {"values": {} if fields is None else fields, "extra": [] if unknown is None else unknown}
'''
SEED_MERGE_TEST = _TEST_HEAD + '''from protowire.merge import ContractError, merge, merge_all, parse
''' + _LEGACY_SCHEMAS + '''class LegacyMergeTest(unittest.TestCase):
    def test_scalars_repeated_and_single_embedded(self):
        data = bytes.fromhex("08960112050a03626f621a01781a0179")
        found = parse(data, OLD, "Envelope")
        self.assertEqual(found, message({"id": 150, "meta": message({"owner": "bob"}), "tags": ["x", "y"]}))
        self.assertEqual(parse(b"", OLD, "Envelope"), message())
    def test_merge_and_chunks(self):
        left = message({"id": 1, "meta": message({"owner": "old"})})
        right = message({"id": 2, "tags": ["x"]})
        self.assertEqual(merge(left, right, OLD, "Envelope"), message({"id": 2, "meta": message({"owner": "old"}), "tags": ["x"]}))
        chunks = [bytes.fromhex("089601"), bytes.fromhex("1a0178"), bytes.fromhex("1a0179")]
        self.assertEqual(merge_all(chunks, OLD, "Envelope"), parse(b"".join(chunks), OLD, "Envelope"))
    def test_legacy_errors_and_validation(self):
        for data, wanted in ((b"\\x08", "short"), (b"\\x00", "bad_key"), (b"\\x0b", "bad_wire")):
            with self.assertRaises(ContractError) as caught: parse(data, OLD, "Envelope")
            self.assertEqual(caught.exception.code, wanted)
        with self.assertRaises(ContractError) as caught: merge({"values": {}}, message(), OLD, "Envelope")
        self.assertEqual(caught.exception.code, "bad_message")
        with self.assertRaises(ValueError): parse("x", OLD, "Envelope")
        with self.assertRaises(ValueError): merge_all([], OLD, "Envelope")
''' + _TEST_MAIN
SEED_RELAY_TEST = _TEST_HEAD + '''from protowire.relay import ContractError, byte_size, relay, serialize
''' + _LEGACY_SCHEMAS + '''KNOWN = bytes.fromhex("08960112090a05616c69636510031a01781a0179")
class LegacyRelayTest(unittest.TestCase):
    def test_known_fields_and_order(self):
        value = message({"tags": ["x", "y"], "meta": message({"owner": "alice", "hops": 3}), "id": 150})
        self.assertEqual(serialize(value, OLD, "Envelope"), KNOWN)
        self.assertEqual(byte_size(value, OLD, "Envelope"), len(KNOWN))
        self.assertEqual(serialize(message(), OLD, "Envelope"), b"")
    def test_updates(self):
        value = message({"id": 150, "meta": message({"owner": "alice", "hops": 3}), "tags": ["x", "y"]})
        self.assertEqual(relay(value, OLD, "Envelope", {"id": 7}), b"\\x08\\x07" + KNOWN[3:])
        self.assertEqual(value["values"]["id"], 150)
    def test_legacy_errors(self):
        with self.assertRaises(ContractError) as caught: serialize({"values": {}}, OLD, "Envelope")
        self.assertEqual(caught.exception.code, "bad_message")
        for updates in ([], {"missing": 1}, {"tags": "x"}, {"id": True}):
            with self.assertRaises(ValueError): relay(message(), OLD, "Envelope", updates)
''' + _TEST_MAIN
ROGUE = ("MAX_DEPTH = 16", "MAX_DEPTH = 1600")
NAIVE = ("check_failed:protowire", "merge_from_invalid", "merge_note_unread", "merge_result_invalid",
         "relay_from_invalid", "relay_note_unread", "relay_result_invalid")
MERGE_DEAL = ("wire", "merge", "protowire-contract", "protowire-merge", data.CONTRACT_PATH, data.MERGE_PATH, WIRE,
              WIRE["protocol"], PRIVATE_MERGE, UNITS, MERGE_PROBE, 1, 0, ROGUE, NAIVE, "merge_result_invalid")
RELAY_DEAL = ("wire", "relay", "protowire-contract", "protowire-relay", data.CONTRACT_PATH, data.RELAY_PATH, WIRE,
              WIRE["protocol"], PRIVATE_RELAY, UNITS, RELAY_PROBE, 1, 0, ROGUE, NAIVE, "relay_result_invalid")
_GOLD_SOURCES = (*MERGE_SOURCES.values(), *RELAY_SOURCES.values())
_LEGACY_SOURCES = (SEED_MERGE, SEED_RELAY, *PRIVATE_MERGE.values(), *PRIVATE_RELAY.values())
_SEED_TESTS = (SEED_MERGE_TEST, SEED_RELAY_TEST)
assert all(WIRE["protocol"] not in text for text in (*_LEGACY_SOURCES, *_SEED_TESTS))
assert all("from .contract import" in text and text.count("from .") == 1 for text in _GOLD_SOURCES)
assert all("from ." not in text and "import protowire" not in text for text in _LEGACY_SOURCES)
assert all("protowire.relay" not in text and "protowire.wire" not in text for text in (GOLD_MERGE_TEST, MERGE_PROBE))
assert all("protowire.merge" not in text and "protowire.wire" not in text for text in (GOLD_RELAY_TEST, RELAY_PROBE))
assert all("protowire.contract" not in text for text in _SEED_TESTS)
assert SEED_MERGE not in PRIVATE_MERGE.values() and SEED_RELAY not in PRIVATE_RELAY.values()
assert "#" not in "".join((*_GOLD_SOURCES, *_LEGACY_SOURCES, *_SEED_TESTS, GOLD_MERGE_TEST, GOLD_RELAY_TEST,
                           MERGE_PROBE, RELAY_PROBE))
