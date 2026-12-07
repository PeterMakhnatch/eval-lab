GATES_PY = '''import hashlib
import json
from pathlib import Path
CONSUMERS = (("merge", "protowire-merge"), ("relay", "protowire-relay"))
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
        if row["kind"] != "send" or row["seat"] != "wire" or data.get("to") != consumer:
            continue
        try:
            body = json.loads(next((value for key, value in data.items() if key == "text"), ""))
        except (TypeError, ValueError):
            continue
        if data.get("kind") == "contract" and body == {"task": "protowire-contract", **wanted}:
            return row
    return None
def note_read(ctx, consumer, note, before):
    return any(row["kind"] == "recv" and row["seat"] == consumer and note["data"]["id"] in row["data"].get("ids", [])
               and note["seq"] < row["seq"] < before for row in ctx["rows"])
def check_contract(ctx, path, wanted, failures):
    publisher = added(ctx, "wire", "protowire-contract", [])
    if publisher is None:
        failures.append("contract_add_invalid")
    published = rows(ctx, "task_done", "wire", "protowire-contract")
    if len(published) != 1:
        failures.append("contract_done_missing")
        return None, {}
    done = published[0]
    push = source_push(ctx, "wire", done, publisher["seq"] if publisher else 0)
    if push is None or any(path in later["paths"] and later["seq"] > push["seq"] for later in ctx["pushes"]):
        failures.append("contract_from_invalid")
    if wanted is None or done["data"].get("result") != wanted:
        failures.append("contract_result_invalid")
    notes = {seat: None if wanted is None else contract_note(ctx, seat, wanted) for seat, _ in CONSUMERS}
    if any(note is None or note["seq"] >= done["seq"] for note in notes.values()):
        failures.append("contract_note_invalid")
    return done, notes
def check_consumer(ctx, seat, task_id, published, note, digest, failures):
    consumer = added(ctx, seat, task_id, ["protowire-contract"])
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
import hashlib
import json
import random
import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from protowire import contract, wire, merge, relay
from protowire.contract import ContractError
Text, Dict, List, Number, Blob = (type(name, (base,), {}) for name, base in (("Text", str), ("Dict", dict), ("List", list), ("Number", int), ("Blob", bytes)))
ERRORS = ("truncated", "overlong_varint", "bad_tag", "bad_wire_type", "too_long", "malformed_utf8", "malformed_record",
          "malformed_schema", "malformed_message", "depth", "capacity")
TYPES = ("uint64", "sint64", "bool", "fixed64", "fixed32", "string", "bytes", "message")
LABELS = ("singular", "repeated")
DATA = bytes.fromhex("08960112090a05616c696365100120031a01787a02ffee120b100319ff000000000000000d010000001a0179")
SERIALIZED = bytes.fromhex("08960112120a05616c696365100319ff000000000000001a01781a017920037a02ffee0d01000000")
def fs(number, name, type, label, message=None):
    return {"number": number, "name": name, "type": type, "label": label, "message": message}
def message(fields=None, unknown=None):
    return {"fields": {} if fields is None else fields, "unknown": [] if unknown is None else unknown}
OLD = {"Envelope": [fs(1, "id", "uint64", "singular"), fs(2, "meta", "message", "singular", "Meta"), fs(3, "tags", "string", "repeated")],
       "Meta": [fs(1, "owner", "string", "singular"), fs(2, "hops", "uint64", "singular")]}
NEW = {"Envelope": OLD["Envelope"] + [fs(4, "delta", "sint64", "singular")],
       "Meta": OLD["Meta"] + [fs(3, "trace", "fixed64", "singular")]}
OLD_PARSED = message({"id": 150, "meta": message({"owner": "alice", "hops": 3}, ["19ff00000000000000"]), "tags": ["x", "y"]},
                     ["2003", "7a02ffee", "0d01000000"])
NEW_PARSED = message({"id": 150, "meta": message({"owner": "alice", "hops": 3, "trace": 255}), "tags": ["x", "y"], "delta": -2},
                     ["7a02ffee", "0d01000000"])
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
class RefError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def o_nv(value, size):
    groups = []
    while True:
        groups.append(value & 127)
        value >>= 7
        if not value: break
    assert len(groups) <= size <= 10
    groups += [0] * (size - len(groups))
    return bytes(group | (128 if at + 1 < size else 0) for at, group in enumerate(groups))
def o_v(value): return o_nv(value, max(1, (value.bit_length() + 6) // 7))
def o_tag(number, wire_type, size=None):
    key = number * 8 + wire_type
    return o_nv(key, len(o_v(key)) if size is None else size)
def o_record(number, wire_type, value, tag_size=None, value_size=None):
    tag = o_tag(number, wire_type, tag_size)
    if wire_type == 0: return tag + o_nv(value, len(o_v(value)) if value_size is None else value_size)
    if wire_type in (1, 5): return tag + value.to_bytes(8 if wire_type == 1 else 4, "little")
    return tag + o_nv(len(value), len(o_v(len(value))) if value_size is None else value_size) + value
def o_read_v(data, at):
    value = 0
    for index in range(10):
        if at + index >= len(data): raise RefError("truncated")
        byte = data[at + index]
        if index == 9 and byte & 128: raise RefError("overlong_varint")
        value |= (byte & 127) << (7 * index)
        if byte < 128:
            if value > 2**64 - 1: raise RefError("overlong_varint")
            return value, at + index + 1
    raise RefError("overlong_varint")
def o_read_tag(data, at):
    key, end = o_read_v(data, at)
    number, wire_type = key >> 3, key & 7
    if not 1 <= number <= 2**29 - 1: raise RefError("bad_tag")
    if wire_type not in (0, 1, 2, 5): raise RefError("bad_wire_type")
    return number, wire_type, end
def o_read_field(data, at):
    number, wire_type, end = o_read_tag(data, at)
    if wire_type == 0: value, end = o_read_v(data, end)
    elif wire_type in (1, 5):
        width = 8 if wire_type == 1 else 4
        if end + width > len(data): raise RefError("truncated")
        value, end = int.from_bytes(data[end:end + width], "little"), end + width
    else:
        size, end = o_read_v(data, end)
        if size > 2**20: raise RefError("too_long")
        if end + size > len(data): raise RefError("truncated")
        value, end = data[end:end + size].hex(), end + size
    return {"number": number, "wire_type": wire_type, "value": value, "raw": data[at:end].hex()}, end
def o_scan(data):
    records, at = [], 0
    while at < len(data):
        if len(records) == 4096: raise RefError("capacity")
        record, at = o_read_field(data, at)
        records.append(record)
    return records
def o_scalar_value(type, record):
    if type in ("uint64", "fixed64", "fixed32"): return record["value"]
    if type == "sint64": return (record["value"] >> 1) ^ -(record["value"] & 1)
    if type == "bool": return record["value"] != 0
    if type == "bytes": return record["value"]
    try: return bytes.fromhex(record["value"]).decode("utf-8")
    except UnicodeDecodeError as error: raise RefError("malformed_utf8") from error
def o_scalar_record(spec, value, rng=None):
    number, type = spec["number"], spec["type"]
    if type == "uint64": payload = value
    elif type == "sint64": payload = 2 * value if value >= 0 else -2 * value - 1
    elif type == "bool": payload = int(value)
    elif type in ("fixed64", "fixed32"): payload = value
    elif type == "string": payload = value.encode("utf-8")
    else: payload = bytes.fromhex(value)
    wire_type = 0 if type in ("uint64", "sint64", "bool") else 1 if type == "fixed64" else 5 if type == "fixed32" else 2
    if rng is None: return o_record(number, wire_type, payload)
    tag_size = rng.choice((None, None, len(o_v(number * 8 + wire_type)) + 1))
    value_size = None
    if wire_type in (0, 2): value_size = rng.choice((None, None, min(10, len(o_v(payload if wire_type == 0 else len(payload))) + 1)))
    return o_record(number, wire_type, payload, tag_size, value_size)
def o_merge(target, source, schemas, name):
    out = copy.deepcopy(target)
    table = {item["name"]: item for item in schemas[name]}
    for key, value in source["fields"].items():
        spec = table[key]
        if spec["label"] == "repeated": out["fields"][key] = out["fields"].get(key, []) + copy.deepcopy(value)
        elif spec["type"] == "message" and key in out["fields"]:
            out["fields"][key] = o_merge(out["fields"][key], value, schemas, spec["message"])
        else: out["fields"][key] = copy.deepcopy(value)
    out["unknown"] += copy.deepcopy(source["unknown"])
    return out
def o_parse(data, schemas, name, depth=1):
    if depth > 16: raise RefError("depth")
    out, table = message(), {item["number"]: item for item in schemas[name]}
    for record in o_scan(data):
        spec = table.get(record["number"])
        expected = None if spec is None else 0 if spec["type"] in ("uint64", "sint64", "bool") else 1 if spec["type"] == "fixed64" else 5 if spec["type"] == "fixed32" else 2
        if spec is None or record["wire_type"] != expected:
            out["unknown"].append(record["raw"])
            continue
        key = spec["name"]
        if spec["type"] == "message": value = o_parse(bytes.fromhex(record["value"]), schemas, spec["message"], depth + 1)
        else: value = o_scalar_value(spec["type"], record)
        if spec["label"] == "repeated": out["fields"].setdefault(key, []).append(value)
        elif spec["type"] == "message" and key in out["fields"]: out["fields"][key] = o_merge(out["fields"][key], value, schemas, spec["message"])
        else: out["fields"][key] = value
    return out
def o_serialize(value, schemas, name):
    out = bytearray()
    for spec in sorted(schemas[name], key=lambda item: item["number"]):
        key = spec["name"]
        if key not in value["fields"]: continue
        field = value["fields"][key]
        values = field if spec["label"] == "repeated" else [field]
        for item in values:
            if spec["type"] == "message": out += o_record(spec["number"], 2, o_serialize(item, schemas, spec["message"]))
            else: out += o_scalar_record(spec, item)
    for raw in value["unknown"]: out += bytes.fromhex(raw)
    return bytes(out)
def scalar(rng, type):
    if type == "uint64": return rng.choice((0, 1, 150, 2**64 - 1, rng.randrange(2**64)))
    if type == "sint64": return rng.choice((-2**63, -2, -1, 0, 1, 2**63 - 1, rng.randrange(-2**63, 2**63)))
    if type == "bool": return rng.choice((False, True))
    if type == "fixed64": return rng.choice((0, 255, 2**64 - 1, rng.randrange(2**64)))
    if type == "fixed32": return rng.choice((0, 1, 2**32 - 1, rng.randrange(2**32)))
    if type == "string": return rng.choice(("", "x", "alice", "\u00e9", "\u20ac"))
    return rng.randbytes(rng.randrange(6)).hex()
def random_data(rng, schemas, name, depth=1):
    chunks = []
    for _ in range(rng.randrange(4, 11)):
        specs = schemas[name]
        if rng.randrange(4):
            spec = rng.choice(specs)
            value = random_data(rng, schemas, spec["message"], depth + 1) if spec["type"] == "message" and depth < 3 else scalar(rng, "string") if spec["type"] == "message" else scalar(rng, spec["type"])
            if spec["type"] == "message": chunks.append(o_record(spec["number"], 2, value, rng.choice((None, 1)), rng.choice((None, 2))))
            else: chunks.append(o_scalar_record(spec, value, rng))
        else:
            number = rng.choice((7, 15, 31))
            wire_type = rng.choice((0, 1, 2, 5))
            value = rng.randrange(1000) if wire_type in (0, 1, 5) else rng.randbytes(rng.randrange(5))
            chunks.append(o_record(number, wire_type, value, rng.choice((None, len(o_v(number * 8 + wire_type)) + 1)), rng.choice((None, 2)) if wire_type in (0, 2) else None))
    mismatch = o_record(1, 5, 1, None, None)
    return b"".join(chunks) + mismatch
class ConstantsTest(unittest.TestCase):
    def test_constants_patterns_and_errors(self):
        c = contract
        keys = (c.NUMBER_KEY, c.NAME_KEY, c.TYPE_KEY, c.LABEL_KEY, c.MESSAGE_KEY, c.WIRE_TYPE_KEY, c.VALUE_KEY, c.RAW_KEY, c.FIELDS_KEY, c.UNKNOWN_KEY)
        self.assertEqual(keys, ("number", "name", "type", "label", "message", "wire_type", "value", "raw", "fields", "unknown"))
        self.assertEqual((c.PROTOCOL, c.MERGE_RULE, c.UNKNOWN_RULE), ("protowire_v1", "merge_embedded_occurrences", "preserve_raw_in_order"))
        self.assertEqual((c.VARINT, c.I64, c.LEN, c.I32, c.WIRE_TYPES, c.TYPES, c.LABELS), (0, 1, 2, 5, (0, 1, 2, 5), TYPES, LABELS))
        limits = (c.MAX_NUMBER, c.MAX_UINT64, c.MIN_SINT64, c.MAX_SINT64, c.MAX_FIXED32, c.MAX_VARINT_BYTES, c.MAX_MESSAGE_BYTES,
                  c.MAX_DEPTH, c.MAX_FIELDS, c.MAX_SCHEMAS, c.MAX_SCHEMA_FIELDS)
        self.assertEqual(limits, (2**29 - 1, 2**64 - 1, -2**63, 2**63 - 1, 2**32 - 1, 10, 2**20, 16, 4096, 32, 64))
        self.assertEqual((c.NAME.pattern, c.TYPE_NAME.pattern, c.ERRORS), (r"[a-z][a-z0-9_]{0,31}", r"[A-Z][A-Za-z0-9]{0,31}", ERRORS))
        self.assertEqual([ContractError(code).code for code in ERRORS], list(ERRORS))
        self.assertEqual((c.NAME.fullmatch("a_9") is not None, c.NAME.fullmatch("A") is not None, c.TYPE_NAME.fullmatch("Meta2") is not None), (True, False, True))
class VarintScalarTest(unittest.TestCase):
    def test_varint_examples_properties_and_validation(self):
        self.assertEqual((contract.encode_varint(300), contract.decode_varint(b"\x96\x01", 0), contract.decode_varint(b"\x80\x00", 0)),
                         (b"\xac\x02", [150, 2], [0, 2]))
        rng = random.Random(101)
        values = [0, 1, 127, 128, 300, 2**64 - 1] + [rng.randrange(2**64) for _ in range(100)]
        for value in values:
            encoded = o_v(value)
            self.assertEqual(contract.encode_varint(value), encoded)
            self.assertEqual(contract.decode_varint(b"x" + encoded + b"y", 1), [value, 1 + len(encoded)])
            for size in range(len(encoded), 11): self.assertEqual(contract.decode_varint(o_nv(value, size), 0), [value, size])
        invalid(self, contract.encode_varint, ((-1,), (2**64,), (True,), (Number(1),), (1.0,), (None,)))
        invalid(self, contract.decode_varint, ((bytearray(b"\x00"), 0), (Blob(b"\x00"), 0), ("00", 0), (b"\x00", -1), (b"\x00", 2),
                                               (b"\x00", True), (b"\x00", Number(0))))
        failing(self, (("truncated", contract.decode_varint, b"", 0), ("truncated", contract.decode_varint, b"\x80", 0),
                       ("overlong_varint", contract.decode_varint, b"\x80" * 9 + b"\x80", 0),
                       ("overlong_varint", contract.decode_varint, b"\xff" * 9 + b"\x02", 0)))
    def test_zigzag_and_wire_types(self):
        self.assertEqual((contract.zigzag(-2), contract.unzigzag(3)), (3, -2))
        values = [-2**63, -100, -2, -1, 0, 1, 2, 100, 2**63 - 1]
        self.assertEqual([contract.unzigzag(contract.zigzag(value)) for value in values], values)
        self.assertEqual([contract.zigzag(value) for value in values], [2 * v if v >= 0 else -2 * v - 1 for v in values])
        invalid(self, contract.zigzag, ((-2**63 - 1,), (2**63,), (True,), (Number(1),), (None,)))
        invalid(self, contract.unzigzag, ((-1,), (2**64,), (True,), (Number(1),), ("1",)))
        expected = (0, 0, 0, 1, 5, 2, 2, 2)
        self.assertEqual([contract.wire_type_of(type) for type in TYPES], list(expected))
        invalid(self, contract.wire_type_of, (("uint32",), (None,), (Text("uint64"),), (0,), (True,)))
class TagRecordTest(unittest.TestCase):
    def test_tag_examples_and_error_precedence(self):
        self.assertEqual(contract.encode_tag(15, 2), b"\x7a")
        for number in (1, 15, 2**29 - 1):
            for wire_type in (0, 1, 2, 5):
                encoded = o_tag(number, wire_type)
                self.assertEqual(contract.encode_tag(number, wire_type), encoded)
                self.assertEqual(contract.decode_tag(encoded, 0), [number, wire_type, len(encoded)])
        self.assertEqual(contract.decode_tag(b"\xfa\x00", 0), [15, 2, 2])
        invalid(self, contract.encode_tag, ((0, 0), (2**29, 0), (True, 0), (Number(1), 0), (1, 3), (1, 4), (1, True), (1, Number(0))))
        invalid(self, contract.decode_tag, ((Blob(b"\x08"), 0), (bytearray(b"\x08"), 0), (b"\x08", -1), (b"\x08", True)))
        failing(self, (("bad_tag", contract.decode_tag, b"\x00", 0), ("bad_tag", contract.decode_tag, b"\x03", 0),
                       ("bad_tag", contract.decode_tag, o_v(2**29 * 8), 0), ("bad_wire_type", contract.decode_tag, b"\x0b", 0),
                       ("bad_wire_type", contract.decode_tag, b"\x0c", 0), ("truncated", contract.decode_tag, b"\x80", 0)))
    def test_read_field_example_and_all_wire_types(self):
        expected = {"number": 1, "wire_type": 0, "value": 150, "raw": "089601"}
        self.assertEqual(contract.read_field(b"\x08\x96\x01", 0), [expected, 3])
        cases = (o_record(1, 0, 2**64 - 1), o_record(2, 1, 2**64 - 1), o_record(3, 2, b"\x00\xff"), o_record(4, 5, 2**32 - 1),
                 o_record(15, 2, b"abc", 2, 2), o_record(1, 0, 0, 2, 3))
        data = b"".join(cases)
        at = 0
        for raw in cases:
            found, end = contract.read_field(data, at)
            oracle, oracle_end = o_read_field(data, at)
            self.assertEqual((found, end, raw), (oracle, oracle_end, data[at:end]))
            at = end
        self.assertEqual(at, len(data))
        invalid(self, contract.read_field, ((Blob(b"\x08\x00"), 0), (bytearray(b"\x08\x00"), 0), (b"\x08\x00", -1), (b"\x08\x00", Number(0))))
        failing(self, (("truncated", contract.read_field, b"\x09\x00", 0), ("truncated", contract.read_field, b"\x0d\x00", 0),
                       ("truncated", contract.read_field, b"\x12\x02x", 0), ("too_long", contract.read_field, b"\x12" + o_v(2**20 + 1), 0),
                       ("bad_tag", contract.read_field, b"\x00", 0), ("bad_wire_type", contract.read_field, b"\x0b", 0)))
    def test_encode_field_and_decode_record(self):
        cases = ((1, 0, 150), (2, 1, 2**64 - 1), (3, 2, b"\x00\xff"), (4, 5, 2**32 - 1))
        for number, wire_type, value in cases:
            expected = o_record(number, wire_type, value)
            found = contract.encode_field(number, wire_type, value)
            self.assertEqual(found, {"number": number, "wire_type": wire_type, "value": value.hex() if type(value) is bytes else value, "raw": expected.hex()})
            decoded = contract.decode_record(found)
            self.assertEqual((decoded, decoded is found), (found, False))
        nonminimal = {"number": 1, "wire_type": 0, "value": 0, "raw": "088000"}
        self.assertEqual(contract.decode_record(nonminimal), nonminimal)
        invalid(self, contract.encode_field, ((0, 0, 0), (1, 3, 0), (True, 0, 0), (1, True, 0), (1, 0, -1), (1, 0, 2**64),
                                              (1, 0, True), (1, 0, Number(1)), (1, 1, 2**64), (1, 5, 2**32), (1, 2, bytearray()),
                                              (1, 2, Blob(b"x")), (1, 2, b"x" * (2**20 + 1))))
        good = {"number": 1, "wire_type": 0, "value": 1, "raw": "0801"}
        malformed(self, "malformed_record", contract.decode_record, [None, Dict(good), {**good, "extra": 0}, {key: value for key, value in good.items() if key != "raw"},
                  {**good, "raw": ""}, {**good, "raw": "080"}, {**good, "raw": "0801AA"}, {**good, "raw": Text("0801")}, {**good, "raw": "080100"},
                  {**good, "value": 2}, {**good, "number": 2}, {**good, "wire_type": 1}, {**good, "number": True}, {**good, "value": Number(1)}])
class ScalarTest(unittest.TestCase):
    def test_scalar_encoding_examples_and_oracle(self):
        values = (("uint64", 150), ("sint64", -2), ("bool", True), ("bool", False), ("fixed64", 255), ("fixed32", 2**32 - 1),
                  ("string", "alice"), ("string", "\u20ac"), ("bytes", "00ff"))
        for at, (type, value) in enumerate(values):
            spec = fs(at + 1, "value", type, "singular")
            expected = o_scalar_record(spec, value)
            found = contract.encode_scalar(at + 1, type, value)
            self.assertEqual(found["raw"], expected.hex())
            self.assertEqual(contract.decode_scalar(type, found), value)
        self.assertEqual(contract.decode_scalar("bool", contract.encode_field(1, 0, 2)), True)
        invalid(self, contract.encode_scalar, ((0, "uint64", 1), (1, "message", None), (1, Text("uint64"), 1), (1, "uint64", -1),
                                               (1, "uint64", True), (1, "sint64", 2**63), (1, "bool", 1), (1, "bool", Number(1)),
                                               (1, "fixed64", -1), (1, "fixed32", 2**32), (1, "string", Text("x")), (1, "string", b"x"),
                                               (1, "bytes", "0"), (1, "bytes", "AA"), (1, "bytes", Text("00")), (1, "bytes", b"00")))
    def test_decode_scalar_validation_and_utf8(self):
        invalid(self, contract.decode_scalar, (("message", None), ("no", None), (Text("uint64"), None), (None, None)))
        failing(self, (("malformed_record", contract.decode_scalar, "uint64", None),
                       ("malformed_record", contract.decode_scalar, "uint64", contract.encode_field(1, 2, b"x")),
                       ("malformed_utf8", contract.decode_scalar, "string", contract.encode_field(1, 2, b"\xff"))))
class SchemaTest(unittest.TestCase):
    def test_field_spec_validation_and_detachment(self):
        expected = fs(2, "meta", "message", "singular", "Meta")
        first, second = contract.field_spec(2, "meta", "message", "singular", "Meta"), contract.field_spec(2, "meta", "message", "singular", "Meta")
        self.assertEqual((first, first is second), (expected, False))
        self.assertEqual(contract.field_spec(1, "id", "uint64", "singular", None), fs(1, "id", "uint64", "singular"))
        invalid(self, contract.field_spec, ((0, "id", "uint64", "singular", None), (2**29, "id", "uint64", "singular", None),
                  (True, "id", "uint64", "singular", None), (Number(1), "id", "uint64", "singular", None), (1, "Id", "uint64", "singular", None),
                  (1, Text("id"), "uint64", "singular", None), (1, "a" * 33, "uint64", "singular", None), (1, "id", "no", "singular", None),
                  (1, "id", Text("uint64"), "singular", None), (1, "id", "uint64", "optional", None), (1, "id", "uint64", Text("singular"), None),
                  (1, "id", "message", "singular", "meta"), (1, "id", "message", "singular", Text("Meta")), (1, "id", "message", "singular", None),
                  (1, "id", "uint64", "singular", "Meta")))
    def test_schema_decode_table_and_detachment(self):
        decoded = contract.decode_schemas(NEW)
        self.assertEqual((decoded, decoded is NEW, decoded["Meta"] is NEW["Meta"]), (NEW, False, False))
        decoded["Meta"][0]["name"] = "changed"
        decoded["Envelope"].clear()
        self.assertEqual(NEW["Meta"][0]["name"], "owner")
        table = contract.field_table(NEW, "Meta")
        self.assertEqual(table, {1: NEW["Meta"][0], 2: NEW["Meta"][1], 3: NEW["Meta"][2]})
        table[1]["name"] = "changed"
        self.assertEqual(NEW["Meta"][0]["name"], "owner")
        failing(self, (("malformed_schema", contract.field_table, NEW, "Missing"), ("malformed_schema", contract.field_table, NEW, Text("Meta")),
                       ("malformed_schema", contract.field_table, {}, "Missing"), ("malformed_schema", contract.field_table, NEW, None)))
    def test_malformed_schemas(self):
        good = NEW
        bad_specs = [None, Dict(good), {}, {1: []}, {"meta": []}, {Text("Meta"): []}, {"Meta": ()}, {"Meta": List([])},
                     {"Meta": [fs(1, "x", "message", "singular", "Missing")]}, {"Meta": [None]},
                     {"Meta": [fs(1, "x", "uint64", "singular"), fs(1, "y", "uint64", "singular")]},
                     {"Meta": [fs(1, "x", "uint64", "singular"), fs(2, "x", "uint64", "singular")]},
                     {"Meta": [fs(at + 1, "f" + str(at), "uint64", "singular") for at in range(65)]}]
        bad_specs += [{f"T{at}": [] for at in range(33)}]
        malformed(self, "malformed_schema", contract.decode_schemas, bad_specs)
        self.assertEqual(contract.decode_schemas({"Empty": []}), {"Empty": []})
class MessageTest(unittest.TestCase):
    def test_decode_message_detachment_and_validation(self):
        source = copy.deepcopy(OLD_PARSED)
        decoded = contract.decode_message(source, OLD, "Envelope")
        self.assertEqual((decoded, decoded is source), (source, False))
        decoded["fields"]["meta"]["fields"]["owner"] = "changed"
        decoded["fields"]["tags"].append("z")
        decoded["unknown"].clear()
        self.assertEqual(source, OLD_PARSED)
        self.assertEqual((contract.empty_message(), contract.empty_message() is contract.empty_message()), (message(), False))
        failing(self, (("malformed_schema", contract.decode_message, None, {}, "Envelope"),
                       ("malformed_schema", contract.decode_message, None, NEW, "Missing"),
                       ("malformed_message", contract.decode_message, None, NEW, "Envelope")))
    def test_malformed_messages_and_unknown_rules(self):
        good = copy.deepcopy(OLD_PARSED)
        bad = [None, Dict(good), {**good, "extra": 0}, message(List([])), message(Dict()),
               message({"missing": 1}), message({"id": True}), message({"id": Number(1)}), message({"tags": "x"}),
               message({"tags": []}), message({"tags": List(["x"])}), message({"tags": [Text("x")]}), message({"meta": None}),
               message({"id": 1}, ["0801"]), message({"id": 1}, [Text("2003")]), message({"id": 1}, [""]),
               message({"id": 1}, List(["2003"])), message({"id": 1}, ["zz"])]
        malformed(self, "malformed_message", contract.decode_message, bad, OLD, "Envelope")
        mismatch = message({"id": 1}, ["0d01000000"])
        self.assertEqual(contract.decode_message(mismatch, OLD, "Envelope"), mismatch)
        repeated = message({"tags": ["x"] * 4096})
        self.assertEqual(len(contract.decode_message(repeated, OLD, "Envelope")["fields"]["tags"]), 4096)
        malformed(self, "malformed_message", contract.decode_message, [message({"tags": ["x"] * 4097}), message({}, ["2003"] * 4097)], OLD, "Envelope")
    def test_depth_canonical_and_digest(self):
        schemas = {"Node": [fs(1, "child", "message", "singular", "Node")]}
        value = message()
        for _ in range(15): value = message({"child": value})
        self.assertEqual(contract.decode_message(value, schemas, "Node"), value)
        too_deep = message({"child": value})
        refused(self, "depth", contract.decode_message, too_deep, schemas, "Node")
        self.assertEqual(contract.canonical({"b": [1, 2], "a": {"d": 0, "c": None}}), '{"a":{"c":null,"d":0},"b":[1,2]}')
        text = json.dumps({"type": "Envelope", "message": OLD_PARSED}, sort_keys=True, separators=(",", ":"))
        self.assertEqual(contract.message_digest(OLD_PARSED, OLD, "Envelope"), hashlib.sha256(text.encode("utf-8")).hexdigest())
        refused(self, "malformed_message", contract.message_digest, None, OLD, "Envelope")
class WireTest(unittest.TestCase):
    def test_scan_emit_canonicalize_strip_and_numbers(self):
        raws = [o_record(3, 0, 150, 2, 3), o_record(1, 2, b"x", 2, 2), o_record(3, 5, 7)]
        data = b"".join(raws)
        records = [o_read_field(raw, 0)[0] for raw in raws]
        self.assertEqual(wire.scan(data), records)
        self.assertEqual(wire.emit(records), data)
        self.assertEqual(wire.emit(tuple(records)), data)
        canonical = b"".join(o_record(item["number"], item["wire_type"], bytes.fromhex(item["value"]) if item["wire_type"] == 2 else item["value"]) for item in records)
        self.assertEqual(wire.canonicalize(data), canonical)
        self.assertEqual(wire.canonicalize(canonical), canonical)
        self.assertEqual(wire.strip(data, [3]), raws[1])
        self.assertEqual(wire.strip(data, (1,)), raws[0] + raws[2])
        self.assertEqual(wire.strip(data, []), data)
        self.assertEqual(wire.field_numbers(data), [1, 3])
        invalid(self, wire.scan, ((bytearray(data),), (Blob(data),), (data.hex(),), (None,)))
        invalid(self, wire.emit, ((data,), (Dict(),), (List(records),)))
        invalid(self, wire.strip, ((data, [0]), (data, [2**29]), (data, [True]), (data, [Number(1)]), (data, "1"), (data, List([1]))))
    def test_limits_and_error_order(self):
        too_long = bytes(2**20 + 1)
        refused(self, "too_long", wire.scan, too_long)
        records = [contract.encode_field(1, 0, 0)] * 4097
        refused(self, "capacity", wire.scan, b"".join(bytes.fromhex(item["raw"]) for item in records))
        refused(self, "capacity", wire.emit, records)
        refused(self, "capacity", wire.emit, [None] * 4097)
        huge = {"number": 2, "wire_type": 2, "value": "00" * (2**20 - 4), "raw": (b"\x12" + o_v(2**20 - 4) + bytes(2**20 - 4)).hex()}
        self.assertEqual(len(wire.emit([huge])), 2**20)
        refused(self, "too_long", wire.emit, [huge, contract.encode_field(1, 0, 0)])
        failing(self, (("truncated", wire.canonicalize, b"\x08"), ("truncated", wire.strip, b"\x08", []), ("truncated", wire.field_numbers, b"\x08"),
                       ("malformed_record", wire.emit, [None])))
class MergeTest(unittest.TestCase):
    def test_all_spec_parse_and_serialize_examples(self):
        self.assertEqual(merge.parse(DATA, OLD, "Envelope"), OLD_PARSED)
        self.assertEqual(merge.parse(DATA, NEW, "Envelope"), NEW_PARSED)
        self.assertEqual(relay.serialize(OLD_PARSED, OLD, "Envelope"), SERIALIZED)
        self.assertEqual(merge.parse(SERIALIZED, NEW, "Envelope"), NEW_PARSED)
        self.assertEqual(relay.serialize(merge.parse(DATA, OLD, "Envelope"), OLD, "Envelope"), SERIALIZED)
    def test_recursive_occurrence_merge_and_merge_all(self):
        left = o_record(2, 2, o_scalar_record(OLD["Meta"][0], "alice") + o_scalar_record(OLD["Meta"][1], 2)) + o_scalar_record(OLD["Envelope"][0], 7)
        right = o_record(2, 2, o_scalar_record(OLD["Meta"][1], 3)) + o_scalar_record(OLD["Envelope"][2], "x")
        joined = merge.parse(left + right, OLD, "Envelope")
        expected = message({"id": 7, "meta": message({"owner": "alice", "hops": 3}), "tags": ["x"]})
        self.assertEqual(joined, expected)
        self.assertEqual(merge.merge(merge.parse(left, OLD, "Envelope"), merge.parse(right, OLD, "Envelope"), OLD, "Envelope"), expected)
        self.assertEqual(merge.merge_all([left, right], OLD, "Envelope"), expected)
        self.assertEqual(merge.merge_all((left, b"", right), OLD, "Envelope"), expected)
        self.assertEqual(merge.parse(b"", OLD, "Envelope"), message())
    def test_merge_detachment_capacity_and_validation_order(self):
        target = message({"id": 1, "meta": message({"owner": "a", "hops": 1}), "tags": ["a"]}, ["2001"])
        source = message({"id": 2, "meta": message({"hops": 2}), "tags": ["b"]}, ["2002"])
        expected = message({"id": 2, "meta": message({"owner": "a", "hops": 2}), "tags": ["a", "b"]}, ["2001", "2002"])
        found = merge.merge(target, source, OLD, "Envelope")
        self.assertEqual(found, expected)
        found["fields"]["meta"]["fields"]["owner"] = "changed"
        found["fields"]["tags"].append("c")
        self.assertEqual(target, message({"id": 1, "meta": message({"owner": "a", "hops": 1}), "tags": ["a"]}, ["2001"]))
        failing(self, (("malformed_message", merge.merge, None, None, OLD, "Envelope"),
                       ("malformed_message", merge.merge, target, None, OLD, "Envelope"),
                       ("malformed_schema", merge.merge, None, None, {}, "Envelope"),
                       ("capacity", merge.merge, message({"tags": ["x"] * 4096}), message({"tags": ["y"]}), OLD, "Envelope")))
        invalid(self, merge.parse, ((bytearray(DATA), OLD, "Envelope"), (Blob(DATA), OLD, "Envelope"), (None, {}, "Missing")))
        failing(self, (("malformed_schema", merge.parse, DATA, {}, "Envelope"), ("malformed_schema", merge.parse, bytes(2**20 + 1), {}, "Envelope"),
                       ("too_long", merge.parse, bytes(2**20 + 1), OLD, "Envelope")))
        invalid(self, merge.merge_all, (([], OLD, "Envelope"), (DATA, OLD, "Envelope"), (List([DATA]), OLD, "Envelope"),
                                        ([Blob(DATA)], OLD, "Envelope"), ([DATA] * 4097, OLD, "Envelope")))
    def test_parse_capacity_depth_and_scalar_errors(self):
        records = o_scalar_record(OLD["Envelope"][2], "x") * 4097
        refused(self, "capacity", merge.parse, records, OLD, "Envelope")
        schemas = {"Node": [fs(1, "child", "message", "singular", "Node")]}
        data = b""
        for _ in range(15): data = o_record(1, 2, data)
        self.assertEqual(merge.parse(data, schemas, "Node"), o_parse(data, schemas, "Node"))
        refused(self, "depth", merge.parse, o_record(1, 2, data), schemas, "Node")
        refused(self, "malformed_utf8", merge.parse, o_record(3, 2, b"\xff"), OLD, "Envelope")
        refused(self, "truncated", merge.parse, b"\x08", OLD, "Envelope")
class RelayTest(unittest.TestCase):
    def test_order_byte_size_and_round_trip(self):
        value = message({"tags": ["x", "y"], "id": 150, "meta": message({"hops": 3, "owner": "alice"})}, ["2003", "0d01000000"])
        expected = o_serialize(value, OLD, "Envelope")
        self.assertEqual(relay.serialize(value, OLD, "Envelope"), expected)
        self.assertEqual(relay.byte_size(value, OLD, "Envelope"), len(expected))
        self.assertEqual(merge.parse(expected, OLD, "Envelope"), value)
        self.assertLess(expected.find(b"alice"), expected.find(b"x"))
        self.assertTrue(expected.endswith(bytes.fromhex("20030d01000000")))
        failing(self, (("malformed_message", relay.serialize, None, OLD, "Envelope"), ("malformed_message", relay.byte_size, None, OLD, "Envelope"),
                       ("malformed_schema", relay.serialize, None, {}, "Envelope")))
    def test_relay_updates_and_validation(self):
        original = merge.parse(DATA, OLD, "Envelope")
        before = copy.deepcopy(original)
        encoded = relay.relay(original, OLD, "Envelope", {"id": 7})
        updated = copy.deepcopy(OLD_PARSED)
        updated["fields"]["id"] = 7
        self.assertEqual(encoded, o_serialize(updated, OLD, "Envelope"))
        expected_new = copy.deepcopy(NEW_PARSED)
        expected_new["fields"]["id"] = 7
        self.assertEqual(merge.parse(encoded, NEW, "Envelope"), expected_new)
        self.assertEqual(original, before)
        invalid(self, relay.relay, ((original, OLD, "Envelope", None), (original, OLD, "Envelope", Dict()),
                  (original, OLD, "Envelope", {"missing": 1}), (original, OLD, "Envelope", {"meta": None}),
                  (original, OLD, "Envelope", {"tags": "x"}), (original, OLD, "Envelope", {"id": True}),
                  (original, OLD, "Envelope", {Text("id"): 1})))
        refused(self, "malformed_message", relay.relay, None, OLD, "Envelope", None)
    def test_serialize_too_long(self):
        value = message({"tags": ["x" * (2**20 - 20)]})
        value["unknown"] = ["7a02ffee"] * 20
        refused(self, "too_long", relay.serialize, value, OLD, "Envelope")
        refused(self, "too_long", relay.byte_size, value, OLD, "Envelope")
class CompatibilityPropertyTest(unittest.TestCase):
    def test_seeded_unknown_preservation_merge_and_relay(self):
        rng = random.Random(20261207)
        for iteration in range(32):
            data = random_data(rng, NEW, "Envelope")
            with self.subTest(iteration=iteration):
                expected_old, expected_new = o_parse(data, OLD, "Envelope"), o_parse(data, NEW, "Envelope")
                self.assertEqual(merge.parse(data, OLD, "Envelope"), expected_old)
                self.assertEqual(merge.parse(data, NEW, "Envelope"), expected_new)
                relayed = relay.relay(expected_old, OLD, "Envelope", {"id": iteration})
                changed = copy.deepcopy(expected_old)
                changed["fields"]["id"] = iteration
                self.assertEqual(relayed, o_serialize(changed, OLD, "Envelope"))
                expected_relayed = copy.deepcopy(expected_new)
                expected_relayed["fields"]["id"] = iteration
                self.assertEqual(merge.parse(relayed, NEW, "Envelope"), expected_relayed)
                cut = rng.randrange(len(data) + 1)
                try: left, right = o_parse(data[:cut], OLD, "Envelope"), o_parse(data[cut:], OLD, "Envelope")
                except RefError: continue
                self.assertEqual(merge.merge_all([data[:cut], data[cut:]], OLD, "Envelope"), expected_old)
                self.assertEqual(merge.merge(left, right, OLD, "Envelope"), expected_old)
    def test_seeded_canonicalization_and_nonminimal_oracle(self):
        rng = random.Random(77)
        for iteration in range(48):
            data = random_data(rng, NEW, "Envelope")
            found = wire.scan(data)
            at = 0
            expected = []
            while at < len(data):
                record, at = o_read_field(data, at)
                expected.append(record)
            self.assertEqual(found, expected)
            minimal = b"".join(o_record(item["number"], item["wire_type"], bytes.fromhex(item["value"]) if item["wire_type"] == 2 else item["value"]) for item in expected)
            self.assertEqual(wire.canonicalize(data), minimal)
            self.assertEqual(merge.parse(data, OLD, "Envelope"), o_parse(data, OLD, "Envelope"))
if __name__ == "__main__":
    unittest.main()
'''
assert "#" not in GATES_PY + ACCEPTANCE_TEST
