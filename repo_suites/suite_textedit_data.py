FUTURE = "from __future__ import annotations\n"
CONTRACT_PATH = "textedit/contract.py"
POSITION_PATH = "textedit/position.py"
PLAN_PATH = "textedit/plan.py"
BUFFER_PATH = "textedit/buffer.py"
POSITION_TEST = "tests/test_position.py"
GOLD_CONTRACT = FUTURE + r'''import hashlib, json
URI_FIELD, VERSION_FIELD, TEXT_FIELD = "uri", "version", "text"
LINE_FIELD, CHARACTER_FIELD = "line", "character"
START_FIELD, END_FIELD, RANGE_FIELD, NEW_TEXT_FIELD = "start", "end", "range", "newText"
BASE_FIELD, SPANS_FIELD = "base", "spans"
PROTOCOL = "textedit_utf16_v1"
ENCODING = "utf-16"
MAX_URI, MAX_VERSION, MAX_POSITION, MAX_BYTES = 256, 2147483647, 65536, 65536
MAX_EDITS = 64
TERMINATORS = ("\r\n", "\n", "\r")
ERRORS = ("malformed_document", "malformed_position", "malformed_range", "malformed_edit", "malformed_span",
          "malformed_plan", "line_range", "split_surrogate", "boundary", "inverted", "overlap", "stale", "capacity")
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def _fields(value, fields):
    return (type(value) is dict and len(value) == len(fields)
            and all(type(key) is str and key in fields for key in value))
def _count(value, limit): return type(value) is int and 0 <= value <= limit
def valid_text(value):
    if type(value) is not str: return False
    try:
        size = len(value.encode("utf-8"))
    except UnicodeEncodeError:
        return False
    return size <= MAX_BYTES
def _data(text):
    if not valid_text(text): raise ValueError("text is valid UTF-8 within MAX_BYTES")
    return text.encode("utf-8")
def utf8_length(text): return len(_data(text))
def utf16_length(text):
    _data(text)
    return sum(2 if ord(char) > 0xFFFF else 1 for char in text)
def boundary(text, offset):
    data = _data(text)
    if type(offset) is not int: raise ValueError("offset is an int")
    return 0 <= offset <= len(data) and (offset == len(data) or not 0x80 <= data[offset] < 0xC0)
def lines(text):
    data = _data(text)
    result, start, skip = [], 0, False
    for index, byte in enumerate(data):
        if skip:
            skip = False
            continue
        if byte in (10, 13):
            width = 2 if data[index:index + 2] == b"\r\n" else 1
            result.append([start, index, index + width])
            start, skip = index + width, width == 2
    result.append([start, len(data), len(data)])
    return result
def decode_document(value):
    if (not _fields(value, (URI_FIELD, VERSION_FIELD, TEXT_FIELD)) or type(value[URI_FIELD]) is not str
            or not 0 < len(value[URI_FIELD]) <= MAX_URI or not _count(value[VERSION_FIELD], MAX_VERSION)
            or not valid_text(value[TEXT_FIELD])):
        raise ContractError("malformed_document")
    return {URI_FIELD: value[URI_FIELD], VERSION_FIELD: value[VERSION_FIELD], TEXT_FIELD: value[TEXT_FIELD]}
def encode_document(uri, version, text):
    try:
        return decode_document({URI_FIELD: uri, VERSION_FIELD: version, TEXT_FIELD: text})
    except ContractError as error:
        raise ValueError("document arguments are valid") from error
def decode_position(value):
    fields = (LINE_FIELD, CHARACTER_FIELD)
    if not _fields(value, fields) or not all(_count(value[field], MAX_POSITION) for field in fields):
        raise ContractError("malformed_position")
    return {LINE_FIELD: value[LINE_FIELD], CHARACTER_FIELD: value[CHARACTER_FIELD]}
def encode_position(line, character):
    try:
        return decode_position({LINE_FIELD: line, CHARACTER_FIELD: character})
    except ContractError as error:
        raise ValueError("position arguments are valid") from error
def decode_range(value):
    if not _fields(value, (START_FIELD, END_FIELD)): raise ContractError("malformed_range")
    try:
        return {START_FIELD: decode_position(value[START_FIELD]), END_FIELD: decode_position(value[END_FIELD])}
    except ContractError as error:
        raise ContractError("malformed_range") from error
def encode_range(start, end):
    try:
        return decode_range({START_FIELD: start, END_FIELD: end})
    except ContractError as error:
        raise ValueError("range arguments are valid") from error
def decode_edit(value):
    if not _fields(value, (RANGE_FIELD, NEW_TEXT_FIELD)) or not valid_text(value[NEW_TEXT_FIELD]):
        raise ContractError("malformed_edit")
    try:
        span = decode_range(value[RANGE_FIELD])
    except ContractError as error:
        raise ContractError("malformed_edit") from error
    return {RANGE_FIELD: span, NEW_TEXT_FIELD: value[NEW_TEXT_FIELD]}
def encode_edit(range_value, new_text):
    try:
        return decode_edit({RANGE_FIELD: range_value, NEW_TEXT_FIELD: new_text})
    except ContractError as error:
        raise ValueError("edit arguments are valid") from error
def _span_ok(value):
    return (_fields(value, (START_FIELD, END_FIELD, TEXT_FIELD)) and _count(value[START_FIELD], MAX_BYTES)
            and _count(value[END_FIELD], MAX_BYTES) and value[START_FIELD] <= value[END_FIELD]
            and valid_text(value[TEXT_FIELD]))
def decode_span(value):
    if not _span_ok(value): raise ContractError("malformed_span")
    return {START_FIELD: value[START_FIELD], END_FIELD: value[END_FIELD], TEXT_FIELD: value[TEXT_FIELD]}
def encode_span(start, end, text):
    try:
        return decode_span({START_FIELD: start, END_FIELD: end, TEXT_FIELD: text})
    except ContractError as error:
        raise ValueError("span arguments are valid") from error
def _plan_ok(value):
    if not _fields(value, (VERSION_FIELD, BASE_FIELD, SPANS_FIELD)): return False
    base, spans = value[BASE_FIELD], value[SPANS_FIELD]
    if (not _count(value[VERSION_FIELD], MAX_VERSION) or type(base) is not str or len(base) != 64
            or any(char not in "0123456789abcdef" for char in base) or type(spans) is not list
            or len(spans) > MAX_EDITS or not all(_span_ok(span) for span in spans)):
        return False
    return all(spans[index - 1][END_FIELD] <= spans[index][START_FIELD] for index in range(1, len(spans)))
def decode_plan(value):
    if not _plan_ok(value): raise ContractError("malformed_plan")
    return {VERSION_FIELD: value[VERSION_FIELD], BASE_FIELD: value[BASE_FIELD],
            SPANS_FIELD: [decode_span(span) for span in value[SPANS_FIELD]]}
def encode_plan(version, base, spans):
    if type(spans) not in (list, tuple): raise ValueError("spans are a list or tuple")
    try:
        return decode_plan({VERSION_FIELD: version, BASE_FIELD: base, SPANS_FIELD: list(spans)})
    except ContractError as error:
        raise ValueError("plan arguments are valid") from error
def canonical(value): return json.dumps(value, sort_keys=True, separators=(",", ":"))
def text_digest(text): return hashlib.sha256(_data(text)).hexdigest()
'''
GOLD_POSITION = FUTURE + r'''from .contract import (MAX_EDITS, ContractError, decode_document, decode_edit, decode_position,
                       encode_position, encode_span, lines, utf16_length)
def _offset(text, where):
    table = lines(text)
    if where["line"] >= len(table): raise ContractError("line_range")
    start, stop, _ = table[where["line"]]
    units, offset = 0, start
    for char in text.encode("utf-8")[start:stop].decode("utf-8"):
        if units >= where["character"]: return offset
        width = 2 if ord(char) > 0xFFFF else 1
        if units + width > where["character"]: raise ContractError("split_surrogate")
        units, offset = units + width, offset + len(char.encode("utf-8"))
    return offset
def offset_at(document, position):
    text = decode_document(document)["text"]
    return _offset(text, decode_position(position))
def position_at(document, offset):
    text = decode_document(document)["text"]
    data = text.encode("utf-8")
    if type(offset) is not int or not 0 <= offset <= len(data): raise ValueError("offset is within the text")
    if offset < len(data) and 0x80 <= data[offset] < 0xC0: raise ContractError("boundary")
    for index, (start, stop, after) in enumerate(lines(text)):
        if start <= offset <= stop:
            return encode_position(index, utf16_length(data[start:offset].decode("utf-8")))
        if offset < after: raise ContractError("boundary")
    raise AssertionError("offset lies inside the line table")
def resolve(document, edits):
    text = decode_document(document)["text"]
    if type(edits) not in (list, tuple): raise ValueError("edits are a list or tuple")
    if len(edits) > MAX_EDITS: raise ContractError("capacity")
    spans = []
    for edit in edits:
        item = decode_edit(edit)
        start = _offset(text, item["range"]["start"])
        end = _offset(text, item["range"]["end"])
        if start > end: raise ContractError("inverted")
        spans.append(encode_span(start, end, item["newText"]))
    return spans
'''
SEED_CONTRACT = FUTURE + r'''import hashlib
LEGACY = "textedit_codepoint_v0"
MAX_EDITS = 64
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def encode_document(path, rev, body):
    if type(path) is not str or type(rev) is not int or type(body) is not str: raise ValueError("document is valid")
    return {"path": path, "rev": rev, "body": body}
def decode_document(value):
    if type(value) is not dict or set(value) != {"path", "rev", "body"}: raise ContractError("malformed_document")
    return dict(value)
def encode_position(row, col):
    if type(row) is not int or type(col) is not int or row < 0 or col < 0: raise ValueError("position is valid")
    return {"row": row, "col": col}
def body_digest(body): return hashlib.sha256(body.encode("utf-8")).hexdigest()
'''
SEED_POSITION = FUTURE + r'''from .contract import MAX_EDITS, ContractError, decode_document
def offset_at(document, position):
    rows = decode_document(document)["body"].splitlines(keepends=True)
    if position["row"] > len(rows): raise ContractError("line_range")
    start = sum(len(row) for row in rows[:position["row"]])
    row = rows[position["row"]] if position["row"] < len(rows) else ""
    return start + min(position["col"], len(row))
def resolve(document, edits):
    if type(edits) not in (list, tuple): raise ValueError("edits are a list or tuple")
    if len(edits) > MAX_EDITS: raise ContractError("capacity")
    return [{"from": offset_at(document, edit["from"]), "to": offset_at(document, edit["to"]),
             "insert": edit["insert"]} for edit in edits]
'''
POSITION_SOURCES = {CONTRACT_PATH: GOLD_CONTRACT, POSITION_PATH: GOLD_POSITION}
_TEST_HEAD = 'import sys\nimport unittest\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n'
_TEST_MAIN = '\nif __name__ == "__main__":\n    unittest.main()\n'
GOLD_POSITION_TEST = _TEST_HEAD + r'''import hashlib
from textedit.contract import *
from textedit.position import offset_at, position_at, resolve
class Text(str): pass
TEXT = "a\U0001F600b\r\nc\u00e9d\n"
DOC = {"uri": "file:///notes.txt", "version": 7, "text": TEXT}
def code(case, call, *args):
    with case.assertRaises(ContractError) as caught: call(*args)
    return caught.exception.code
def edit(start, end, new_text):
    return encode_edit(encode_range(encode_position(*start), encode_position(*end)), new_text)
class ContractTest(unittest.TestCase):
    def test_constants(self):
        self.assertEqual((URI_FIELD, VERSION_FIELD, TEXT_FIELD, LINE_FIELD, CHARACTER_FIELD),
                         ("uri", "version", "text", "line", "character"))
        self.assertEqual((START_FIELD, END_FIELD, RANGE_FIELD, NEW_TEXT_FIELD, BASE_FIELD, SPANS_FIELD),
                         ("start", "end", "range", "newText", "base", "spans"))
        self.assertEqual((PROTOCOL, ENCODING), ("textedit_utf16_v1", "utf-16"))
        self.assertEqual((MAX_URI, MAX_VERSION, MAX_POSITION, MAX_BYTES, MAX_EDITS), (256, 2**31 - 1, 65536, 65536, 64))
        self.assertEqual(TERMINATORS, ("\r\n", "\n", "\r"))
        self.assertEqual(len(ERRORS), 13)
        self.assertEqual(ContractError("stale").code, "stale")
    def test_lengths_boundaries_and_lines(self):
        self.assertEqual((utf8_length(TEXT), utf16_length(TEXT)), (13, 10))
        self.assertEqual(lines(TEXT), [[0, 6, 8], [8, 12, 13], [13, 13, 13]])
        self.assertEqual(lines("a\rb\u2028c\x85d\n\r"), [[0, 1, 2], [2, 11, 12], [12, 12, 13], [13, 13, 13]])
        self.assertEqual(lines(""), [[0, 0, 0]])
        self.assertEqual([boundary(TEXT, offset) for offset in (0, 1, 2, 5, 13, 14, -1)],
                         [True, True, False, True, True, False, False])
        self.assertFalse(valid_text("\ud800"))
        self.assertFalse(valid_text(Text("a")))
        with self.assertRaises(ValueError): utf16_length("\udc00")
        with self.assertRaises(ValueError): boundary(TEXT, True)
    def test_codecs(self):
        self.assertEqual(encode_document("file:///notes.txt", 7, TEXT), DOC)
        self.assertEqual(code(self, decode_document, {**DOC, "uri": ""}), "malformed_document")
        self.assertEqual(code(self, decode_document, {**DOC, "version": True}), "malformed_document")
        self.assertEqual(code(self, decode_position, {"line": 0, "character": -1}), "malformed_position")
        self.assertEqual(code(self, decode_range, {"start": {}, "end": {}}), "malformed_range")
        self.assertEqual(code(self, decode_edit, {"range": {}, "newText": ""}), "malformed_edit")
        self.assertEqual(code(self, decode_span, {"start": 2, "end": 1, "text": ""}), "malformed_span")
        base = text_digest(TEXT)
        spans = [encode_span(1, 5, "x"), encode_span(5, 5, "y")]
        self.assertEqual(encode_plan(7, base, tuple(spans)), {"version": 7, "base": base, "spans": spans})
        self.assertEqual(code(self, decode_plan, {"version": 7, "base": base, "spans": spans[::-1]}), "malformed_plan")
        self.assertEqual(code(self, decode_plan, {"version": 7, "base": base.upper(), "spans": []}), "malformed_plan")
        self.assertEqual(base, hashlib.sha256(TEXT.encode("utf-8")).hexdigest())
        self.assertEqual(canonical({"b": 1, "a": [None]}), '{"a":[null],"b":1}')
        with self.assertRaises(ValueError): encode_span(0, 1, "\udfff")
class PositionTest(unittest.TestCase):
    def test_spec_example_offsets(self):
        self.assertEqual([offset_at(DOC, encode_position(0, c)) for c in (0, 1, 3, 4, 99)], [0, 1, 5, 6, 6])
        self.assertEqual([offset_at(DOC, encode_position(1, c)) for c in (0, 2, 3, 9)], [8, 11, 12, 12])
        self.assertEqual(offset_at(DOC, encode_position(2, 5)), 13)
        self.assertEqual(code(self, offset_at, DOC, encode_position(0, 2)), "split_surrogate")
        self.assertEqual(code(self, offset_at, DOC, encode_position(3, 0)), "line_range")
        self.assertEqual(code(self, offset_at, {}, None), "malformed_document")
        self.assertEqual(code(self, offset_at, DOC, None), "malformed_position")
    def test_position_at(self):
        self.assertEqual(position_at(DOC, 5), {"line": 0, "character": 3})
        self.assertEqual(position_at(DOC, 6), {"line": 0, "character": 4})
        self.assertEqual(position_at(DOC, 8), {"line": 1, "character": 0})
        self.assertEqual(position_at(DOC, 13), {"line": 2, "character": 0})
        self.assertEqual(code(self, position_at, DOC, 7), "boundary")
        self.assertEqual(code(self, position_at, DOC, 2), "boundary")
        for bad in (14, -1, True, None):
            with self.assertRaises(ValueError): position_at(DOC, bad)
    def test_resolve_keeps_order(self):
        edits = [edit((0, 1), (0, 3), "\u2603"), edit((0, 99), (0, 99), "!"), edit((1, 1), (1, 2), "e\u0301"),
                 edit((2, 0), (2, 0), "z")]
        spans = [encode_span(1, 5, "\u2603"), encode_span(6, 6, "!"), encode_span(9, 11, "e\u0301"),
                 encode_span(13, 13, "z")]
        self.assertEqual(resolve(DOC, edits), spans)
        self.assertEqual(resolve(DOC, tuple(edits[::-1])), spans[::-1])
        self.assertEqual(code(self, resolve, DOC, [edit((0, 4), (0, 1), "")]), "inverted")
        self.assertEqual(code(self, resolve, DOC, [edits[0]] * 65), "capacity")
        self.assertEqual(code(self, resolve, DOC, [edits[0], {}, edit((0, 2), (0, 2), "")]), "malformed_edit")
        self.assertEqual(code(self, resolve, DOC, [edit((0, 2), (0, 2), ""), {}]), "split_surrogate")
        with self.assertRaises(ValueError): resolve(DOC, None)
''' + _TEST_MAIN
SEED_POSITION_TEST = _TEST_HEAD + r'''from textedit.contract import LEGACY, ContractError, body_digest, decode_document, encode_document, encode_position
from textedit.position import offset_at, resolve
DOC = encode_document("notes.txt", 1, "ab\ncd\n")
class LegacyPositionTest(unittest.TestCase):
    def test_legacy_document_and_rows(self):
        self.assertEqual(LEGACY, "textedit_codepoint_v0")
        self.assertEqual(decode_document(DOC), {"path": "notes.txt", "rev": 1, "body": "ab\ncd\n"})
        self.assertEqual(offset_at(DOC, encode_position(1, 1)), 4)
        self.assertEqual(offset_at(DOC, encode_position(0, 0)), 0)
        self.assertEqual(len(body_digest("ab")), 64)
    def test_legacy_resolve_and_rejections(self):
        edits = [{"from": encode_position(0, 1), "to": encode_position(0, 2), "insert": "X"}]
        self.assertEqual(resolve(DOC, edits), [{"from": 1, "to": 2, "insert": "X"}])
        with self.assertRaises(ContractError): offset_at(DOC, encode_position(9, 0))
        with self.assertRaises(ContractError): resolve(DOC, edits * 65)
        with self.assertRaises(ValueError): resolve(DOC, None)
''' + _TEST_MAIN
assert GOLD_CONTRACT.count("MAX_EDITS = 64") == 1
assert all("textedit_utf16_v1" not in text for text in (SEED_CONTRACT, SEED_POSITION, SEED_POSITION_TEST))
assert all("\r" not in text for text in (GOLD_CONTRACT, GOLD_POSITION, GOLD_POSITION_TEST))
assert "#" not in GOLD_CONTRACT + GOLD_POSITION + SEED_CONTRACT + SEED_POSITION + GOLD_POSITION_TEST + SEED_POSITION_TEST
