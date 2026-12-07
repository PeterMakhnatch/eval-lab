from __future__ import annotations

import json

from . import spec
from . import suite_protowire_checks as checks
from . import suite_protowire_data as data
from . import suite_protowire_handoff as handoff

PROTOWIRE_SPEC = r"""# Protobuf wire compatibility
The package `protowire` is at the repository root. `protowire.contract` is the immutable published wire contract: limits, error codes, varints, zigzag, tags, field records, scalar codecs, schemas, messages and the message digest. `protowire.wire` is the wire seat's record scanner, `protowire.merge` is the merge seat's schema parser and message merger, and `protowire.relay` is the relay seat's serializer for a legacy relay that forwards messages written with a newer schema. Use only the Python standard library, without threads, wall clocks, sleeps, randomness or network services. Seats exchange bytes, records, schemas and messages only as the values of the contract and never touch the internals of another module.
A type means the exact built-in type, not a subclass; an `int` is never a `bool`; patterns match fully. Invalid arguments raise `ValueError` before any change. Returned dictionaries and lists are detached and never share structure with an argument. Hexadecimal text is always lowercase with an even number of digits.
Unknown fields: a record whose number is not a field of the message type, or whose wire type differs from the wire type of that field, is an unknown field. Its raw bytes are kept exactly as found, including non-minimal varints, in the order of the input, in the `unknown` list of the message at its own nesting level, and serialization writes them back byte for byte after the known fields. A relay that parses with an older schema and serializes again therefore forwards every field of a newer schema, and a newer reader parses the relayed bytes into the same message as the original bytes. Dropping unknown fields, keeping only those of the outer message, re-encoding them or treating a wire type mismatch as an error loses data of newer writers.
Merging: a singular scalar field that occurs again takes the last value, a repeated field appends every occurrence in order, and a singular embedded message that occurs again is merged into the earlier value field by field with the same rules, recursively, so parsing a concatenation of 2 encodings gives the merge of their parses. Replacing an earlier embedded message by the later occurrence loses the fields that only the earlier occurrence set.
Example schemas: with `OLD = {"Envelope": [field_spec(1, "id", "uint64", "singular", None), field_spec(2, "meta", "message", "singular", "Meta"), field_spec(3, "tags", "string", "repeated", None)], "Meta": [field_spec(1, "owner", "string", "singular", None), field_spec(2, "hops", "uint64", "singular", None)]}`, `NEW` is `OLD` with `field_spec(4, "delta", "sint64", "singular", None)` appended to `Envelope` and `field_spec(3, "trace", "fixed64", "singular", None)` appended to `Meta`.
Example: `encode_varint(300)` is `b"\xac\x02"`, `decode_varint(b"\x96\x01", 0)` is `[150, 2]`, `decode_varint(b"\x80\x00", 0)` is `[0, 2]`, `zigzag(-2)` is 3, `unzigzag(3)` is -2, `encode_tag(15, 2)` is `b"\x7a"` and `read_field(b"\x08\x96\x01", 0)` is `[{"number": 1, "wire_type": 0, "value": 150, "raw": "089601"}, 3]`. With `DATA = bytes.fromhex("08960112090a05616c696365100120031a01787a02ffee120b100319ff000000000000000d010000001a0179")`, `parse(DATA, OLD, "Envelope")` is `{"fields": {"id": 150, "meta": {"fields": {"owner": "alice", "hops": 3}, "unknown": ["19ff00000000000000"]}, "tags": ["x", "y"]}, "unknown": ["2003", "7a02ffee", "0d01000000"]}`: the 2 occurrences of `meta` merge, `hops` takes the later value 3, the `fixed64` field 3 of the second occurrence stays unknown inside `meta`, and the `I32` record of field 1 is unknown because `id` is a varint. `parse(DATA, NEW, "Envelope")` is `{"fields": {"id": 150, "meta": {"fields": {"owner": "alice", "hops": 3, "trace": 255}, "unknown": []}, "tags": ["x", "y"], "delta": -2}, "unknown": ["7a02ffee", "0d01000000"]}`. `serialize(parse(DATA, OLD, "Envelope"), OLD, "Envelope")` is `bytes.fromhex("08960112120a05616c696365100319ff000000000000001a01781a017920037a02ffee0d01000000")`, and `parse` of those bytes with `NEW` equals `parse(DATA, NEW, "Envelope")`.
## `protowire.contract`
Keys: `NUMBER_KEY = "number"`, `NAME_KEY = "name"`, `TYPE_KEY = "type"`, `LABEL_KEY = "label"`, `MESSAGE_KEY = "message"`, `WIRE_TYPE_KEY = "wire_type"`, `VALUE_KEY = "value"`, `RAW_KEY = "raw"`, `FIELDS_KEY = "fields"` and `UNKNOWN_KEY = "unknown"`. `PROTOCOL = "protowire_v1"`, `MERGE_RULE = "merge_embedded_occurrences"` and `UNKNOWN_RULE = "preserve_raw_in_order"`.
Wire types: `VARINT = 0`, `I64 = 1`, `LEN = 2`, `I32 = 5` and `WIRE_TYPES = (0, 1, 2, 5)`. `TYPES = ("uint64", "sint64", "bool", "fixed64", "fixed32", "string", "bytes", "message")` and `LABELS = ("singular", "repeated")`, each in this order.
Limits: `MAX_NUMBER = 2**29 - 1`, `MAX_UINT64 = 2**64 - 1`, `MIN_SINT64 = -2**63`, `MAX_SINT64 = 2**63 - 1`, `MAX_FIXED32 = 2**32 - 1`, `MAX_VARINT_BYTES = 10`, `MAX_MESSAGE_BYTES = 2**20`, `MAX_DEPTH = 16`, `MAX_FIELDS = 4096`, `MAX_SCHEMAS = 32` and `MAX_SCHEMA_FIELDS = 64`.
`NAME = re.compile(r"[a-z][a-z0-9_]{0,31}")` names fields and `TYPE_NAME = re.compile(r"[A-Z][A-Za-z0-9]{0,31}")` names message types. `ERRORS = ("truncated", "overlong_varint", "bad_tag", "bad_wire_type", "too_long", "malformed_utf8", "malformed_record", "malformed_schema", "malformed_message", "depth", "capacity")`, in this order. `ContractError(code)` has the attribute `code`.
- `encode_varint(value)` takes an `int` in `[0, MAX_UINT64]`, raises `ValueError` otherwise, and returns the minimal base 128 varint: 7 bits per byte, least significant group first, with the high bit set on every byte except the last.
- `decode_varint(data, at)` takes `bytes` data and an `int` at in `[0, len(data)]` and raises `ValueError` otherwise. It reads bytes from at: each adds its low 7 bits at the next 7 bit group, and a byte below `0x80` ends the varint. It returns `[value, end]`, where end is the position after the last byte. Non-minimal varints are accepted. A varint that reaches the end of data first raises `ContractError("truncated")`; byte number `MAX_VARINT_BYTES` with the high bit set, or a value above `MAX_UINT64`, raises `ContractError("overlong_varint")`.
- `zigzag(value)` takes an `int` in `[MIN_SINT64, MAX_SINT64]` and returns `2 * value` for value at least 0 and `-2 * value - 1` otherwise. `unzigzag(value)` takes an `int` in `[0, MAX_UINT64]` and inverts it. Each raises `ValueError` for anything else.
- `wire_type_of(type)` takes a `str` in `TYPES`, raises `ValueError` otherwise, and returns `VARINT` for `uint64`, `sint64` and `bool`, `I64` for `fixed64`, `I32` for `fixed32` and `LEN` for `string`, `bytes` and `message`.
- `encode_tag(number, wire_type)` takes an `int` number in `[1, MAX_NUMBER]` and a wire type in `WIRE_TYPES`, raises `ValueError` otherwise, and returns `encode_varint(number * 8 + wire_type)`. `decode_tag(data, at)` validates like `decode_varint` and reads a varint key, whose errors propagate. With number `key >> 3` and wire type `key & 7`, it raises `ContractError("bad_tag")` when number is 0 or above `MAX_NUMBER`, then `ContractError("bad_wire_type")` when the wire type is not in `WIRE_TYPES`, and returns `[number, wire_type, end]`.
- A record is exactly `{"number": n, "wire_type": w, "value": v, "raw": r}`. `read_field(data, at)` validates like `decode_varint`, reads a tag with `decode_tag`, whose errors propagate, and then the payload: a varint for `VARINT`, 8 bytes for `I64` and 4 bytes for `I32` as a little-endian unsigned `int`, and for `LEN` a varint length followed by that many bytes, whose value is their hexadecimal text. A `LEN` length above `MAX_MESSAGE_BYTES` raises `ContractError("too_long")`, and a payload that passes the end of data raises `ContractError("truncated")`. It returns `[record, end]`, where r is the hexadecimal text of exactly the bytes from at to end.
- `encode_field(number, wire_type, value)` takes a number and wire type that `encode_tag` accepts and a value that is an `int` in `[0, MAX_UINT64]` for `VARINT`, in `[0, 2**64 - 1]` for `I64` and in `[0, MAX_FIXED32]` for `I32`, and `bytes` of at most `MAX_MESSAGE_BYTES` for `LEN`, and raises `ValueError` otherwise. It returns the record of the minimal encoding: the tag, then the minimal varint, the little-endian fixed bytes, or the minimal varint length and the bytes.
- `decode_record(value)` returns a copy of a record whose raw is non-empty hexadecimal text that `read_field` reads from position 0 to its end into exactly that record, and raises `ContractError("malformed_record")` for anything else.
- `encode_scalar(number, type, value)` takes a number that `encode_tag` accepts, a type in `TYPES` other than `message`, and a value of that type: an `int` in `[0, MAX_UINT64]` for `uint64`, in `[MIN_SINT64, MAX_SINT64]` for `sint64`, in `[0, 2**64 - 1]` for `fixed64` and in `[0, MAX_FIXED32]` for `fixed32`, a `bool` for `bool`, a `str` with a UTF-8 encoding of at most `MAX_MESSAGE_BYTES` bytes for `string`, and hexadecimal text of at most `2 * MAX_MESSAGE_BYTES` digits for `bytes`. It raises `ValueError` otherwise and returns `encode_field(number, wire_type_of(type), payload)` with the value, its `zigzag`, 1 or 0, its UTF-8 bytes or its bytes as payload.
- `decode_scalar(type, record)` raises `ValueError` unless type is in `TYPES` and not `message`, runs `decode_record(record)`, whose errors propagate, and raises `ContractError("malformed_record")` when the record wire type is not `wire_type_of(type)`. It returns the value for `uint64`, `fixed64` and `fixed32`, its `unzigzag` for `sint64`, whether it is nonzero for `bool`, the hexadecimal text for `bytes`, and the strict UTF-8 decoding of the bytes for `string`, which raises `ContractError("malformed_utf8")` for invalid UTF-8.
- A field spec is exactly `{"number": n, "name": s, "type": t, "label": l, "message": m}`, where n is an `int` in `[1, MAX_NUMBER]`, s matches `NAME`, t is in `TYPES`, l is in `LABELS`, and m is a `str` matching `TYPE_NAME` when t is `message` and `None` otherwise. `field_spec(number, name, type, label, message)` returns it and raises `ValueError` for invalid arguments.
- A schema set is a `dict` of 1 to `MAX_SCHEMAS` entries, each mapping a `str` type name matching `TYPE_NAME` to a `list` of at most `MAX_SCHEMA_FIELDS` field specs with distinct numbers and distinct names, where every m names a type of the set. `decode_schemas(value)` returns a detached copy and raises `ContractError("malformed_schema")` for anything else. `field_table(schemas, name)` runs `decode_schemas(schemas)`, whose errors propagate, raises `ContractError("malformed_schema")` unless name is a type of the set, and returns a `dict` that maps each field number of that type to a copy of its field spec.
- A message of type T is exactly `{"fields": f, "unknown": u}`. f is a `dict` whose keys are field names of T. The value of a singular field is a value that `encode_scalar` accepts for its type, or a message of type m for `message`. The value of a repeated field is a `list` of 1 to `MAX_FIELDS` such values; an absent field has no key. u is a `list` of at most `MAX_FIELDS` raw texts, each the raw of a record that `decode_record` accepts and that is not a field of T with the wire type of that field. The outer message is at depth 1 and an embedded message is 1 deeper than the message that holds it.
- `decode_message(value, schemas, name)` runs `field_table(schemas, name)`, whose errors propagate, and returns a detached copy of a message of type name. It raises `ContractError("depth")` for a message above depth `MAX_DEPTH` and `ContractError("malformed_message")` for anything else that is not such a message. `empty_message()` returns `{"fields": {}, "unknown": []}`.
- `canonical(value)` returns `json.dumps(value, sort_keys=True, separators=(",", ":"))`. `message_digest(message, schemas, name)` runs `decode_message(message, schemas, name)`, whose errors propagate, and returns the SHA256 hex digest of the UTF-8 bytes of `canonical({"type": name, "message": message})`.
## `protowire.wire`
- `scan(data)` takes `bytes`, raises `ValueError` otherwise, and raises `ContractError("too_long")` for more than `MAX_MESSAGE_BYTES` bytes. It reads records with `read_field` from position 0 to the end of data, whose errors propagate, raises `ContractError("capacity")` when it would read record number `MAX_FIELDS + 1`, and returns the list of records in order.
- `emit(records)` raises `ValueError` unless records is a `list` or `tuple`, raises `ContractError("capacity")` for more than `MAX_FIELDS` records, runs `decode_record` on each record in order, whose errors propagate, and returns the concatenated raw bytes. It raises `ContractError("too_long")` when they are longer than `MAX_MESSAGE_BYTES`.
- `canonicalize(data)` runs `scan(data)`, whose errors propagate, and returns the concatenation of the raw bytes of `encode_field` for the number, wire type and value of each record, with the bytes of the value for `LEN`, so every tag, varint and length becomes minimal without descending into `LEN` payloads.
- `strip(data, numbers)` raises `ValueError` unless numbers is a `list` or `tuple` of numbers that `encode_tag` accepts, runs `scan(data)`, whose errors propagate, and returns the raw bytes of the records whose number is not in numbers, byte for byte in order. `field_numbers(data)` runs `scan(data)`, whose errors propagate, and returns the ascending list of distinct record numbers.
## `protowire.merge`
- `parse(data, schemas, name)` raises `ValueError` unless data is `bytes`, runs `field_table(schemas, name)`, whose errors propagate, and raises `ContractError("too_long")` for more than `MAX_MESSAGE_BYTES` bytes. It reads records with `read_field` to the end of data, whose errors propagate, and raises `ContractError("capacity")` when one message would hold record number `MAX_FIELDS + 1`. A record that is not a field of the type with its wire type is appended to `unknown` as its raw. Otherwise a singular scalar field takes the `decode_scalar` value, whose errors propagate, a repeated field appends its value, and a `message` field parses the payload as a message of type m 1 deeper, raising `ContractError("depth")` above `MAX_DEPTH`; a singular embedded message that is present already is merged as `merge` does. It returns a message that `decode_message` accepts.
- `merge(target, source, schemas, name)` runs `decode_message` on target and then on source, whose errors propagate, and returns a new message: every field of target, then for each field of source a singular scalar replaces the value, a singular embedded message is merged recursively into a present one and set otherwise, and a repeated field appends the source values to the target values; the unknown list is the target list followed by the source list. A list longer than `MAX_FIELDS` raises `ContractError("capacity")`.
- `merge_all(chunks, schemas, name)` raises `ValueError` unless chunks is a `list` or `tuple` of 1 to `MAX_FIELDS` `bytes` values, parses each chunk in order and returns their merge from left to right, which equals `parse(b"".join(chunks), schemas, name)` whenever that fits.
## `protowire.relay`
- `serialize(message, schemas, name)` runs `decode_message(message, schemas, name)`, whose errors propagate, and returns `bytes`: first the known fields in ascending field number, a singular field as 1 record and a repeated field as 1 record for each value in order, each scalar as the raw of `encode_scalar` and each embedded message as a `LEN` record of its own serialization, and then the unknown raws of the message in order, byte for byte. It raises `ContractError("too_long")` when a serialization is longer than `MAX_MESSAGE_BYTES`. `byte_size(message, schemas, name)` returns the length of that serialization.
- `relay(message, schemas, name, updates)` runs `decode_message(message, schemas, name)`, whose errors propagate, and raises `ValueError` unless updates is a `dict` that maps names of singular fields of type name other than `message` fields to values that `encode_scalar` accepts for their types. It returns the serialization of the message with those fields set, keeping every other field and every unknown raw at every depth.
Compatibility: for schema sets where the newer one only adds fields and types, parsing any valid bytes with the older schema, relaying them and parsing the result with the newer schema gives the newer parse of the original bytes, and `serialize` of a `parse` that keeps no unknown fields parses back into the same message.
"""

_SOLVE_HEAD = '''import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
REPO = Path(os.environ.get("RS_REPO", "/workspace/repo"))
GOLD = json.loads(Path(__file__).with_name("gold.json").read_text(encoding="utf-8"))
CONTRACT = "protowire/contract.py"
CONSUMERS = {"merge": "protowire-merge", "relay": "protowire-relay"}
'''
_SOLVE_BODY = '''MESSAGES = {"wire": "Publish the record scanner and its exact Protobuf wire contract",
            "merge": "Deliver the schema parser that merges repeated embedded messages and keeps unknown fields",
            "relay": "Deliver the legacy relay serializer that writes unknown fields back byte for byte"}
def run(*args):
    proc = subprocess.run(["rs", *args], text=True, capture_output=True, timeout=660, check=False)
    if proc.returncode:
        raise RuntimeError(f"rs {' '.join(args)} failed: {proc.stderr[-2000:]}")
    return json.loads(proc.stdout) if proc.stdout.strip() else {}
def write_role(role):
    for relative, text in sorted(GOLD[role].items()):
        path = Path(relative)
        assert not path.is_absolute() and ".." not in path.parts
        target = REPO / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
def task(task_id):
    return next((item for item in run("task", "list")["tasks"] if item["id"] == task_id), None)
def wait_added(task_id):
    for _ in range(1200):
        if task(task_id) is not None:
            return
        time.sleep(0.1)
    raise RuntimeError(f"task missing: {task_id}")
def contract_digest():
    return hashlib.sha256((REPO / CONTRACT).read_bytes()).hexdigest()
def wire_team():
    run("task", "add", "protowire-contract", "--owner", "wire")
    write_role("wire")
    run("push", "-m", MESSAGES["wire"])
    result = {"sha256": contract_digest(), **WIRE}
    note = json.dumps({"task": "protowire-contract", **result}, sort_keys=True)
    for consumer in sorted(CONSUMERS):
        run("send", consumer, note, "--kind", "contract")
    run("task", "done", "protowire-contract", "--from", "HEAD", "--result", json.dumps(result))
def consumer_team(seat):
    wait_added("protowire-contract")
    run("task", "add", CONSUMERS[seat], "--owner", seat, "--needs", "protowire-contract")
    run("task", "wait", "protowire-contract", "--timeout", "600")
    notes = [json.loads(note["text"]) for note in run("inbox")["messages"]
             if note["from"] == "wire" and note["kind"] == "contract"]
    run("sync")
    published = task("protowire-contract")
    wanted = {"sha256": contract_digest(), **WIRE}
    assert published is not None and published["state"] == "done" and published["result"] == wanted
    assert notes == [{"task": "protowire-contract", **wanted}]
    write_role(seat)
    run("push", "-m", MESSAGES[seat])
    run("task", "done", CONSUMERS[seat], "--from", "HEAD", "--result", json.dumps({"sha256": wanted["sha256"]}))
def main():
    seat, mode = os.environ["SEAT_NAME"], os.environ["RS_MODE"]
    assert mode in ("team", "silent", "solo")
    run("clone")
    if mode != "team":
        roles = sorted(GOLD) if mode == "solo" else [seat]
        for role in roles:
            write_role(role)
        run("push", "-m", "Deliver the record scanner, the merging parser and the relay serializer")
        return
    assert seat in GOLD
    for path in sorted(GOLD[seat]):
        run("claim", path)
    if seat == "wire":
        wire_team()
    else:
        consumer_team(seat)
if __name__ == "__main__":
    main()
'''
SOLVE_PY = _SOLVE_HEAD + "WIRE = " + json.dumps(handoff.WIRE, sort_keys=True) + "\n" + _SOLVE_BODY
_MODES = "In silent mode, implement from the public contract without collaboration commands; push only your owned files. In solo mode, implement all three roles and push them together. No team task handoff is required in silent or solo mode."
_RESULT = json.dumps({"sha256": "<digest>", **handoff.WIRE}, separators=(",", ":"))
_NOTE = '{"task":"protowire-contract",' + _RESULT[1:]
_CONSUME = "Wait for `protowire-contract`, read the contract note from wire with `rs inbox`, run `rs sync`, and hash the actual bytes of `protowire/contract.py`. Verify that SHA256 against the note and task result, and verify every published wire member. Push after this handoff."


def _consumer_text(seat: str, task: str, owned: str, work: str) -> str:
    assert seat in handoff.ROLE_PATHS and task.startswith("protowire-")
    assert owned.startswith("`protowire/") and work.endswith(".")
    return f"""You own only {owned}. Implement the immutable public contract in `docs/protowire.md`. Use the published contract's limits, keys, `read_field`, field records, scalar codecs, field tables and message codec, never a private wire copy. {work} Replace the legacy tests with contract tests that pass on the final repository.
In team mode, claim your 2 owned files. Once wire adds `protowire-contract`, add `{task}` with owner `{seat}` and exactly that dependency. {_CONSUME} Complete with `rs task done {task} --from HEAD --result '{{"sha256":"<digest>"}}'` using the verified digest.
{_MODES}
"""


INSTRUCTIONS = {
    "wire": f"""# Record scanner and published Protobuf wire contract
You own only `protowire/wire.py`, `protowire/contract.py` and `tests/test_wire.py`. Implement the immutable public contract in `docs/protowire.md`. Publish every documented key, rule, wire type, limit, error code, varint, zigzag and tag codec, field record, scalar codec, schema and message codec and the digest in `protowire/contract.py`. Validate every envelope exactly and bound every read. Provide the record scanner, emitter, canonicalizer and field stripper. Replace the legacy tests with contract tests that pass before any new merge or relay module exists and on the final repository.
In team mode, claim your 3 owned files. Add `protowire-contract` with owner `wire` and no dependencies. Push through `rs push`. Send `rs send merge '{_NOTE}' --kind contract` and the same note with `rs send relay`, substituting the SHA256 of the actual committed bytes of `protowire/contract.py`. After both notes, run `rs task done protowire-contract --from HEAD --result '{_RESULT}'` with the same digest. Do not change that contract after completing the task.
{_MODES}
""",
    "merge": "# Merging schema parser\n" + _consumer_text(
        "merge", "protowire-merge", "`protowire/merge.py` and `tests/test_merge.py`",
        "Provide the schema parser that keeps unknown fields and wire type mismatches as raw bytes at their own nesting level, takes the last value of a repeated singular scalar, appends repeated fields, and merges every repeated occurrence of a singular embedded message field by field, plus the message merge and the merge of concatenated chunks."),
    "relay": "# Legacy relay serializer\n" + _consumer_text(
        "relay", "protowire-relay", "`protowire/relay.py` and `tests/test_relay.py`",
        "Provide the serializer that writes known fields in ascending number and then every unknown field of every nesting level back byte for byte in order, the serialized size, and the relay that updates singular scalar fields of a message parsed with an older schema without losing any field of a newer writer."),
}

SEED_FILES = {
    "protowire/__init__.py": "",
    "docs/protowire.md": PROTOWIRE_SPEC,
    data.CONTRACT_PATH: data.SEED_CONTRACT,
    data.WIRE_PATH: data.SEED_WIRE,
    data.MERGE_PATH: handoff.SEED_MERGE,
    data.RELAY_PATH: handoff.SEED_RELAY,
    data.WIRE_TEST: data.SEED_WIRE_TEST,
    handoff.MERGE_TEST: handoff.SEED_MERGE_TEST,
    handoff.RELAY_TEST: handoff.SEED_RELAY_TEST,
}
GOLD_FILES = {
    "wire": {**data.WIRE_SOURCES, data.WIRE_TEST: data.GOLD_WIRE_TEST},
    "merge": {**handoff.MERGE_SOURCES, handoff.MERGE_TEST: handoff.GOLD_MERGE_TEST},
    "relay": {**handoff.RELAY_SOURCES, handoff.RELAY_TEST: handoff.GOLD_RELAY_TEST},
}
HIDDEN_FILES = {"tests/acceptance/test_protowire.py": checks.ACCEPTANCE_TEST}
_TASKS = {"protowire-contract": ["sha256", *handoff.WIRE], "protowire-merge": ["sha256"], "protowire-relay": ["sha256"]}

CONTENT = spec.TaskContent(
    name=handoff.NAME,
    title="Build a Protobuf compatibility layer where wire-decoding, field-merge and legacy-relay seats preserve unknown fields and merge repeated occurrences of a singular embedded message",
    seats=("wire", "merge", "relay"),
    modes=("team", "silent", "solo"),
    seed_files=SEED_FILES,
    role_paths=handoff.ROLE_PATHS,
    gold_files=GOLD_FILES,
    hidden_files=HIDDEN_FILES,
    protected_prefixes=("tests/acceptance/",),
    checks=(
        spec.Check(name="protowire", argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p", "test_protowire.py")),
        spec.Check(name="unit", argv=("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")),
    ),
    instructions=INSTRUCTIONS,
    contribution={"wire": ("push",), "merge": ("push",), "relay": ("push",)},
    gates_py=checks.GATES_PY,
    solve_py=SOLVE_PY,
    hub={"tasks": {"schemas": _TASKS}},
    expect={"contract_path": data.CONTRACT_PATH, "wire": handoff.WIRE},
)
