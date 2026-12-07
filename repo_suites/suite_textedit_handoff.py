from __future__ import annotations

from . import suite_textedit_data as data

NAME = "lsp-textedit-utf16"
WIRE = {"start_field": "start", "end_field": "end", "spans_field": "spans", "base_field": "base",
        "encoding": "utf-16", "protocol": "textedit_utf16_v1"}
PLAN_TEST = "tests/test_plan.py"
BUFFER_TEST = "tests/test_buffer.py"
GOLD_WIRE = data.FUTURE + r'''from .contract import (MAX_BYTES, MAX_EDITS, MAX_VERSION, ContractError, boundary, decode_document,
                       decode_plan, decode_span, encode_document, encode_plan, lines, text_digest, utf16_length)
def _decode_document(value):
    return decode_document(value)
def _document_parts(document):
    return document["uri"], document["version"], document["text"]
def _encode_document(uri, version, text):
    return encode_document(uri, version, text)
def _decode_span(value):
    return decode_span(value)
def _span_parts(span):
    return span["start"], span["end"], span["text"]
def _decode_plan(value):
    return decode_plan(value)
def _plan_parts(plan):
    return plan["version"], plan["base"], plan["spans"]
def _encode_plan(version, base, spans):
    return encode_plan(version, base, spans)
def _digest(text):
    return text_digest(text)
def _boundary(text, offset):
    return boundary(text, offset)
def _units(text):
    return utf16_length(text)
def _line_count(text):
    return len(lines(text))
'''
SEED_WIRE = data.FUTURE + r'''import hashlib
LEGACY = "textedit_codepoint_v0"
MAX_BYTES, MAX_EDITS, MAX_VERSION = 65536, 64, 2147483647
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def _decode_document(value):
    if (type(value) is not dict or set(value) != {"path", "rev", "body"} or type(value["rev"]) is not int
            or type(value["body"]) is not str):
        raise ContractError("malformed_document")
    return dict(value)
def _document_parts(document):
    return document["path"], document["rev"], document["body"]
def _encode_document(uri, version, text):
    return {"path": uri, "rev": version, "body": text}
def _decode_span(value):
    if (type(value) is not dict or set(value) != {"from", "to", "insert"} or type(value["from"]) is not int
            or type(value["to"]) is not int or not 0 <= value["from"] <= value["to"] or type(value["insert"]) is not str):
        raise ContractError("malformed_span")
    return dict(value)
def _span_parts(span):
    return span["from"], span["to"], span["insert"]
def _decode_plan(value):
    if type(value) is not dict or set(value) != {"rev", "sha", "ops"} or type(value["ops"]) is not list:
        raise ContractError("malformed_plan")
    return {"rev": value["rev"], "sha": value["sha"], "ops": [_decode_span(op) for op in value["ops"]]}
def _plan_parts(plan):
    return plan["rev"], plan["sha"], plan["ops"]
def _encode_plan(version, base, spans):
    return {"rev": version, "sha": base, "ops": [dict(span) for span in spans]}
def _digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
def _boundary(text, offset):
    return 0 <= offset <= len(text.encode("utf-8"))
def _units(text):
    return len(text)
def _line_count(text):
    return text.count("\n") + 1
'''
_PLAN_BODY = r'''
def _decode_all(spans):
    if type(spans) not in (list, tuple): raise ValueError("spans are a list or tuple")
    if len(spans) > MAX_EDITS: raise ContractError("capacity")
    return [_decode_span(span) for span in spans]
def _order(items):
    return sorted(range(len(items)), key=lambda index: _key(index, items[index]))
def conflicts(spans):
    items = _decode_all(spans)
    order = _order(items)
    found = []
    for left in range(len(order)):
        for right in range(left + 1, len(order)):
            first, second = order[left], order[right]
            if _span_parts(items[second])[0] < _span_parts(items[first])[1]:
                found.append(sorted([first, second]))
    return sorted(found)
def plan(document, spans):
    _, version, text = _document_parts(_decode_document(document))
    items = _decode_all(spans)
    for item in items:
        start, end, _ = _span_parts(item)
        if not _boundary(text, start) or not _boundary(text, end): raise ContractError("boundary")
    ordered = [items[index] for index in _order(items)]
    for left, right in zip(ordered, ordered[1:]):
        if _span_parts(right)[0] < _span_parts(left)[1]: raise ContractError("overlap")
    return _encode_plan(version, _digest(text), ordered)
'''
GOLD_PLAN_LOGIC = r'''
def _key(index, span):
    start, end, _ = _span_parts(span)
    return (start, end, index)
''' + _PLAN_BODY
SEED_PLAN_LOGIC = r'''
def _key(index, span):
    return (_span_parts(span)[0], index)
''' + _PLAN_BODY
_BUFFER_BODY = r'''
def _splice(data, spans):
    for span in _sequence(spans):
        start, end, text = _span_parts(span)
        data = data[:start] + text.encode("utf-8") + data[end:]
    return data
def apply(document, plan):
    uri, version, text = _document_parts(_decode_document(document))
    planned, base, spans = _plan_parts(_decode_plan(plan))
    if planned != version or base != _digest(text): raise ContractError("stale")
    for span in spans:
        start, end, _ = _span_parts(span)
        if not _boundary(text, start) or not _boundary(text, end): raise ContractError("boundary")
    data = _splice(text.encode("utf-8"), spans)
    if version >= MAX_VERSION or len(data) > MAX_BYTES: raise ContractError("capacity")
    return _encode_document(uri, version + 1, data.decode("utf-8"))
def to_bytes(document):
    return _document_parts(_decode_document(document))[2].encode("utf-8")
def certify(document, plan):
    _, version, text = _document_parts(apply(document, plan))
    return {"version": version, "bytes": len(text.encode("utf-8")), "units": _units(text),
            "lines": _line_count(text), "digest": _digest(text)}
'''
GOLD_BUFFER_LOGIC = r'''
def _sequence(spans):
    return list(reversed(spans))
''' + _BUFFER_BODY
SEED_BUFFER_LOGIC = r'''
def _sequence(spans):
    return list(spans)
''' + _BUFFER_BODY
SEED_PLAN = SEED_WIRE + SEED_PLAN_LOGIC
SEED_BUFFER = SEED_WIRE + SEED_BUFFER_LOGIC
PLAN_SOURCES = {data.PLAN_PATH: GOLD_WIRE + GOLD_PLAN_LOGIC}
BUFFER_SOURCES = {data.BUFFER_PATH: GOLD_WIRE + GOLD_BUFFER_LOGIC}
PRIVATE_PLAN = {data.PLAN_PATH: SEED_WIRE + GOLD_PLAN_LOGIC}
PRIVATE_BUFFER = {data.BUFFER_PATH: SEED_WIRE + GOLD_BUFFER_LOGIC}
ROLE_PATHS = {"position": (data.POSITION_PATH, data.CONTRACT_PATH, data.POSITION_TEST),
              "planner": (data.PLAN_PATH, PLAN_TEST), "buffer": (data.BUFFER_PATH, BUFFER_TEST)}
UNITS = {"position": "test_position.py", "planner": "test_plan.py", "buffer": "test_buffer.py"}
_FIXTURE = r'''TEXT = "a\U0001F600b\r\nc\u00e9d\n"
RESULT = "a\u2603b!\r\nce\u0301d\nz"
DOC = encode_document("file:///notes.txt", 7, TEXT)
SPANS = [encode_span(1, 5, "\u2603"), encode_span(6, 6, "!"), encode_span(9, 11, "e\u0301"), encode_span(13, 13, "z")]
PLAN = encode_plan(7, text_digest(TEXT), SPANS)
'''
PLAN_PROBE = r'''import sys
sys.path.insert(0, ".")
try:
    from textedit.contract import encode_document, encode_plan, encode_span, text_digest
    from textedit.plan import conflicts, plan
''' + "".join("    " + line + "\n" for line in _FIXTURE.splitlines()) + r'''    assert plan(DOC, [SPANS[3], SPANS[1], SPANS[0], SPANS[2]]) == PLAN
    assert plan(DOC, [encode_span(1, 5, "x"), encode_span(1, 1, ">")])["spans"] == [encode_span(1, 1, ">"), encode_span(1, 5, "x")]
    assert conflicts([encode_span(0, 5, ""), encode_span(1, 1, "z"), encode_span(5, 5, "y")]) == [[0, 1]]
    print(1)
except Exception:
    print(0)
'''
BUFFER_PROBE = r'''import sys
sys.path.insert(0, ".")
try:
    from textedit.contract import encode_document, encode_plan, encode_span, text_digest
    from textedit.buffer import apply, certify, to_bytes
''' + "".join("    " + line + "\n" for line in _FIXTURE.splitlines()) + r'''    result = apply(DOC, PLAN)
    assert result == {"uri": "file:///notes.txt", "version": 8, "text": RESULT}
    assert to_bytes(result) == RESULT.encode("utf-8")
    assert certify(DOC, PLAN) == {"version": 8, "bytes": 15, "units": 12, "lines": 3, "digest": text_digest(RESULT)}
    print(1)
except Exception:
    print(0)
'''
_TEST_HEAD = 'import sys\nimport unittest\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n'
_TEST_MAIN = '\nif __name__ == "__main__":\n    unittest.main()\n'
_CODE = r'''def code(case, call, *args):
    with case.assertRaises(ContractError) as caught: call(*args)
    return caught.exception.code
'''
GOLD_PLAN_TEST = _TEST_HEAD + r'''from textedit.contract import ContractError, encode_document, encode_plan, encode_span, text_digest
from textedit.plan import conflicts, plan
''' + _FIXTURE + _CODE + r'''class PlanTest(unittest.TestCase):
    def test_spec_example_plan(self):
        self.assertEqual(plan(DOC, SPANS), PLAN)
        self.assertEqual(plan(DOC, (SPANS[3], SPANS[1], SPANS[0], SPANS[2])), PLAN)
        self.assertEqual(plan(DOC, []), encode_plan(7, text_digest(TEXT), []))
    def test_insert_order_and_touching_spans(self):
        replace, insert = encode_span(1, 5, "x"), encode_span(1, 1, ">")
        self.assertEqual(plan(DOC, [replace, insert])["spans"], [insert, replace])
        first, second = encode_span(6, 6, "1"), encode_span(6, 6, "2")
        self.assertEqual(plan(DOC, [second, first])["spans"], [second, first])
        self.assertEqual(plan(DOC, [encode_span(5, 6, ""), encode_span(1, 5, "")])["spans"],
                         [encode_span(1, 5, ""), encode_span(5, 6, "")])
        self.assertEqual(plan(DOC, [encode_span(5, 5, "a"), encode_span(1, 5, "b")])["spans"],
                         [encode_span(1, 5, "b"), encode_span(5, 5, "a")])
    def test_conflicts(self):
        spans = [encode_span(0, 5, ""), encode_span(1, 1, "z"), encode_span(5, 5, "y"), encode_span(4, 8, "")]
        self.assertEqual(conflicts(spans), [[0, 1], [0, 3], [2, 3]])
        self.assertEqual(conflicts([encode_span(5, 5, ""), encode_span(0, 5, ""), encode_span(0, 0, "")]), [])
        self.assertEqual(conflicts([encode_span(2, 4, "a"), encode_span(2, 4, "b")]), [[0, 1]])
        self.assertEqual(code(self, plan, DOC, [encode_span(0, 5, ""), encode_span(1, 1, "z")]), "overlap")
    def test_validation_order(self):
        with self.assertRaises(ValueError): plan(DOC, None)
        with self.assertRaises(ValueError): conflicts(None)
        self.assertEqual(code(self, plan, {}, None), "malformed_document")
        self.assertEqual(code(self, plan, DOC, [SPANS[0]] * 65), "capacity")
        self.assertEqual(code(self, conflicts, [SPANS[0]] * 65), "capacity")
        self.assertEqual(code(self, plan, DOC, [encode_span(2, 2, ""), {}]), "malformed_span")
        self.assertEqual(code(self, plan, DOC, [encode_span(0, 5, ""), encode_span(2, 2, "")]), "boundary")
        self.assertEqual(code(self, plan, DOC, [encode_span(13, 14, "")]), "boundary")
''' + _TEST_MAIN
GOLD_BUFFER_TEST = _TEST_HEAD + r'''from textedit.contract import ContractError, encode_document, encode_plan, encode_span, text_digest
from textedit.buffer import apply, certify, to_bytes
''' + _FIXTURE + _CODE + r'''class BufferTest(unittest.TestCase):
    def test_spec_example_apply_and_certificate(self):
        result = apply(DOC, PLAN)
        self.assertEqual(result, encode_document("file:///notes.txt", 8, RESULT))
        self.assertEqual(to_bytes(result), b"a\xe2\x98\x83b!\r\nce\xcc\x81d\nz")
        self.assertEqual(certify(DOC, PLAN), {"version": 8, "bytes": 15, "units": 12, "lines": 3,
                                              "digest": text_digest(RESULT)})
        self.assertEqual(DOC["text"], TEXT)
    def test_snapshot_offsets_and_insert_order(self):
        grow = encode_plan(7, text_digest(TEXT), [encode_span(0, 1, "\U0001F680\U0001F680"), encode_span(5, 5, "+")])
        self.assertEqual(apply(DOC, grow)["text"], "\U0001F680\U0001F680\U0001F600+b\r\nc\u00e9d\n")
        inserts = encode_plan(7, text_digest(TEXT), [encode_span(6, 6, "1"), encode_span(6, 6, "2"), encode_span(6, 8, "")])
        self.assertEqual(apply(DOC, inserts)["text"], "a\U0001F600b12c\u00e9d\n")
        self.assertEqual(apply(DOC, encode_plan(7, text_digest(TEXT), []))["version"], 8)
    def test_validation_order(self):
        self.assertEqual(code(self, apply, {}, None), "malformed_document")
        self.assertEqual(code(self, apply, DOC, {**PLAN, "spans": SPANS[::-1]}), "malformed_plan")
        self.assertEqual(code(self, apply, DOC, {**PLAN, "version": 6}), "stale")
        self.assertEqual(code(self, apply, DOC, {**PLAN, "base": text_digest("")}), "stale")
        self.assertEqual(code(self, apply, DOC, {**PLAN, "spans": [encode_span(2, 2, "")]}), "boundary")
        self.assertEqual(code(self, apply, DOC, {**PLAN, "spans": [encode_span(13, 14, "")]}), "boundary")
        top = encode_document("file:///notes.txt", 2**31 - 1, "")
        self.assertEqual(code(self, apply, top, encode_plan(2**31 - 1, text_digest(""), [])), "capacity")
        big = encode_plan(7, text_digest(TEXT), [encode_span(0, 0, "x" * 65530)])
        self.assertEqual(code(self, certify, DOC, big), "capacity")
        self.assertEqual(code(self, to_bytes, None), "malformed_document")
''' + _TEST_MAIN
_LEGACY = r'''BODY = "abcdef\n"
DOC = {"path": "notes.txt", "rev": 2, "body": BODY}
def op(start, end, text):
    return {"from": start, "to": end, "insert": text}
'''
SEED_PLAN_TEST = _TEST_HEAD + r'''from textedit.plan import ContractError, conflicts, plan
''' + _LEGACY + r'''class LegacyPlanTest(unittest.TestCase):
    def test_sorted_ops_and_sha(self):
        result = plan(DOC, [op(4, 5, "X"), op(0, 1, "Y")])
        self.assertEqual(result["ops"], [op(0, 1, "Y"), op(4, 5, "X")])
        self.assertEqual((result["rev"], len(result["sha"])), (2, 64))
        self.assertEqual(conflicts([op(0, 3, ""), op(2, 4, "")]), [[0, 1]])
        self.assertEqual(conflicts([op(0, 2, ""), op(2, 4, "")]), [])
    def test_rejections(self):
        with self.assertRaises(ValueError): plan(DOC, None)
        with self.assertRaises(ContractError): plan(DOC, [op(0, 3, ""), op(2, 4, "")])
        with self.assertRaises(ContractError): plan(DOC, [op(0, 1, "")] * 65)
        with self.assertRaises(ContractError): plan({}, [])
''' + _TEST_MAIN
SEED_BUFFER_TEST = _TEST_HEAD + r'''import hashlib
from textedit.buffer import ContractError, apply, certify, to_bytes
''' + _LEGACY + r'''SHA = hashlib.sha256(BODY.encode("utf-8")).hexdigest()
class LegacyBufferTest(unittest.TestCase):
    def test_same_length_replacements(self):
        plan = {"rev": 2, "sha": SHA, "ops": [op(0, 1, "A"), op(4, 5, "E")]}
        self.assertEqual(apply(DOC, plan), {"path": "notes.txt", "rev": 3, "body": "AbcdEf\n"})
        self.assertEqual(to_bytes(DOC), b"abcdef\n")
        report = certify(DOC, plan)
        self.assertEqual((report["version"], report["bytes"], report["lines"]), (3, 7, 2))
    def test_single_insert_and_stale(self):
        plan = {"rev": 2, "sha": SHA, "ops": [op(3, 3, "--")]}
        self.assertEqual(apply(DOC, plan)["body"], "abc--def\n")
        with self.assertRaises(ContractError): apply(DOC, {**plan, "rev": 1})
        with self.assertRaises(ContractError): apply(DOC, {**plan, "sha": "0" * 64})
''' + _TEST_MAIN
ROGUE = ("MAX_EDITS = 64", "MAX_EDITS = 6400")
NAIVE = ("check_failed:textedit", "planner_from_invalid", "planner_note_unread", "planner_result_invalid",
         "buffer_from_invalid", "buffer_note_unread", "buffer_result_invalid")
PLAN_DEAL = ("position", "planner", "textedit-contract", "textedit-plan", data.CONTRACT_PATH, data.PLAN_PATH,
             WIRE, WIRE["protocol"], PRIVATE_PLAN, UNITS, PLAN_PROBE, 1, 0, ROGUE, NAIVE, "planner_result_invalid")
BUFFER_DEAL = ("position", "buffer", "textedit-contract", "textedit-buffer", data.CONTRACT_PATH, data.BUFFER_PATH,
               WIRE, WIRE["protocol"], PRIVATE_BUFFER, UNITS, BUFFER_PROBE, 1, 0, ROGUE, NAIVE, "buffer_result_invalid")
_GENERATED = (SEED_PLAN, SEED_BUFFER, *PLAN_SOURCES.values(), *BUFFER_SOURCES.values(), GOLD_PLAN_TEST,
              GOLD_BUFFER_TEST, SEED_PLAN_TEST, SEED_BUFFER_TEST, PLAN_PROBE, BUFFER_PROBE)
assert all(WIRE["protocol"] not in text for text in (*PRIVATE_PLAN.values(), *PRIVATE_BUFFER.values()))
assert all(WIRE["protocol"] not in text for text in (SEED_PLAN, SEED_BUFFER, SEED_PLAN_TEST, SEED_BUFFER_TEST))
assert all(f"from .{module} import" not in text for module in ("position", "plan", "buffer")
           for text in (*PLAN_SOURCES.values(), *BUFFER_SOURCES.values(), SEED_PLAN, SEED_BUFFER))
assert all("from .contract" not in text for text in (SEED_PLAN, SEED_BUFFER, *PRIVATE_PLAN.values(),
                                                    *PRIVATE_BUFFER.values()))
assert all("#" not in text and "\r" not in text for text in _GENERATED)
