FUTURE = "from __future__ import annotations\n"
GOLD_CONTRACT = FUTURE + '''
import hashlib
import json
import re
from collections import namedtuple
KEY_FIELD = "key"
SEQ_FIELD = "seq"
KIND_FIELD = "kind"
VALUE_FIELD = "value"
FLUSH_FIELD = "flush"
LEVEL_FIELD = "level"
ENTRIES_FIELD = "entries"
DIGEST_FIELD = "digest"
BASE_FIELD = "base"
HEAD_FIELD = "head"
TABLES_FIELD = "tables"
POSITION_FIELD = "position"
VIEW_FIELD = "view"
PROTOCOL = "lsm_leveled_v1"
POLICY = "leveled_tombstone_gc"
MAX_SEQ = 2**31
MAX_FLUSH = 2**31
MAX_LEVELS = 4
MAX_TABLE = 64
MAX_BATCH = 64
MAX_LOG = 1024
MAX_KEYS = 4096
MAX_MERGE = 16384
MAX_TABLES = 1024
MAX_PAGES = 2048
MAX_STEPS = 256
L0_TRIGGER = 4
MAX_TRIGGER = 16
FANOUT = 4
MAX_FANOUT = 16
KEY = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
VALUE = re.compile(r"[ -~]{0,64}")
KINDS = ("put", "del")
ERRORS = ("malformed_entry", "malformed_table", "malformed_batch", "malformed_checkpoint", "conflict", "gap", "reset",
          "compacted", "capacity")
Entry = namedtuple("Entry", "key seq kind value")
Table = namedtuple("Table", "flush level entries digest")
Batch = namedtuple("Batch", "base head tables")
Checkpoint = namedtuple("Checkpoint", "position entries digest")
_ENTRY_FIELDS = (KEY_FIELD, SEQ_FIELD, KIND_FIELD, VALUE_FIELD)
_TABLE_FIELDS = (FLUSH_FIELD, LEVEL_FIELD, ENTRIES_FIELD, DIGEST_FIELD)
_BATCH_FIELDS = (BASE_FIELD, HEAD_FIELD, TABLES_FIELD)
_CHECKPOINT_FIELDS = (POSITION_FIELD, ENTRIES_FIELD, DIGEST_FIELD)
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def _bounded(value, low, high):
    return type(value) is int and low <= value <= high
def _fields(value, fields):
    return (type(value) is dict and len(value) == len(fields)
            and all(type(key) is str and key in fields for key in value))
def _sha256(value):
    text = json.dumps(value, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
def valid_key(value):
    return type(value) is str and KEY.fullmatch(value) is not None
def valid_value(value):
    return type(value) is str and VALUE.fullmatch(value) is not None
def valid_seq(value): return _bounded(value, 1, MAX_SEQ)
def valid_flush(value): return _bounded(value, 1, MAX_FLUSH)
def valid_position(value): return _bounded(value, 0, MAX_FLUSH)
def valid_level(value): return _bounded(value, 0, MAX_LEVELS - 1)
def _entry_ok(key, seq, kind, value):
    return (valid_key(key) and valid_seq(seq) and type(kind) is str and kind in KINDS
            and ((kind == "put" and valid_value(value)) or (kind == "del" and value is None)))
def encode_entry(key, seq, kind, value):
    if not _entry_ok(key, seq, kind, value):
        raise ValueError("entry arguments are valid")
    return dict(zip(_ENTRY_FIELDS, (key, seq, kind, value)))
def decode_entry(value):
    if not _fields(value, _ENTRY_FIELDS):
        raise ContractError("malformed_entry")
    fields = tuple(value[name] for name in _ENTRY_FIELDS)
    if not _entry_ok(*fields):
        raise ContractError("malformed_entry")
    return Entry(*fields)
def _entries(value):
    if type(value) not in (list, tuple):
        return None
    try:
        return tuple(decode_entry(item) for item in value)
    except ContractError:
        return None
def table_digest(flush, level, entries):
    decoded = _entries(entries)
    if not valid_flush(flush) or not valid_level(level) or decoded is None:
        raise ValueError("table digest arguments are valid")
    wires = [encode_entry(*entry) for entry in decoded]
    return _sha256({FLUSH_FIELD: flush, LEVEL_FIELD: level, ENTRIES_FIELD: wires})
def _table_data(flush, level, entries):
    decoded = _entries(entries)
    if not valid_flush(flush) or not valid_level(level) or decoded is None or not 1 <= len(decoded) <= MAX_TABLE:
        return None
    if any(right.key <= left.key for left, right in zip(decoded, decoded[1:])):
        return None
    return decoded
def encode_table(flush, level, entries):
    decoded = _table_data(flush, level, entries)
    if decoded is None:
        raise ValueError("table arguments are valid")
    wires = [encode_entry(*entry) for entry in decoded]
    digest = table_digest(flush, level, wires)
    return dict(zip(_TABLE_FIELDS, (flush, level, wires, digest)))
def decode_table(value):
    if not _fields(value, _TABLE_FIELDS) or type(value[ENTRIES_FIELD]) is not list:
        raise ContractError("malformed_table")
    flush, level, entries, digest = (value[name] for name in _TABLE_FIELDS)
    decoded = _table_data(flush, level, entries)
    if decoded is None or type(digest) is not str or digest != table_digest(flush, level, entries):
        raise ContractError("malformed_table")
    return Table(flush, level, decoded, digest)
def _wire_table(table):
    return encode_table(table.flush, table.level, [encode_entry(*entry) for entry in table.entries])
def _batch_data(base, head, tables):
    if (not valid_position(base) or not valid_position(head) or base > head
            or type(tables) not in (list, tuple) or len(tables) > MAX_BATCH):
        return None
    try:
        decoded = tuple(decode_table(item) for item in tables)
    except ContractError:
        return None
    flushes = [table.flush for table in decoded]
    if any(table.level != 0 for table in decoded):
        return None
    if any(right != left + 1 for left, right in zip(flushes, flushes[1:])):
        return None
    if flushes and (flushes[0] <= base or flushes[-1] > head):
        return None
    return decoded
def encode_batch(base, head, tables):
    decoded = _batch_data(base, head, tables)
    if decoded is None:
        raise ValueError("batch arguments are valid")
    return dict(zip(_BATCH_FIELDS, (base, head, [_wire_table(table) for table in decoded])))
def decode_batch(value):
    if not _fields(value, _BATCH_FIELDS) or type(value[TABLES_FIELD]) is not list:
        raise ContractError("malformed_batch")
    base, head, tables = (value[name] for name in _BATCH_FIELDS)
    decoded = _batch_data(base, head, tables)
    if decoded is None:
        raise ContractError("malformed_batch")
    return Batch(base, head, decoded)
def checkpoint_digest(position, entries):
    decoded = _entries(entries)
    if not valid_position(position) or decoded is None:
        raise ValueError("checkpoint digest arguments are valid")
    wires = [encode_entry(*entry) for entry in decoded]
    return _sha256({POSITION_FIELD: position, ENTRIES_FIELD: wires})
def _checkpoint_data(position, entries):
    decoded = _entries(entries)
    if not valid_position(position) or decoded is None or len(decoded) > MAX_KEYS:
        return None
    if any(entry.kind != "put" for entry in decoded):
        return None
    if any(right.key <= left.key for left, right in zip(decoded, decoded[1:])):
        return None
    if position == 0 and decoded:
        return None
    return decoded
def encode_checkpoint(position, entries):
    decoded = _checkpoint_data(position, entries)
    if decoded is None:
        raise ValueError("checkpoint arguments are valid")
    wires = [encode_entry(*entry) for entry in decoded]
    digest = checkpoint_digest(position, wires)
    return dict(zip(_CHECKPOINT_FIELDS, (position, wires, digest)))
def decode_checkpoint(value):
    if not _fields(value, _CHECKPOINT_FIELDS) or type(value[ENTRIES_FIELD]) is not list:
        raise ContractError("malformed_checkpoint")
    position, entries, digest = (value[name] for name in _CHECKPOINT_FIELDS)
    decoded = _checkpoint_data(position, entries)
    if decoded is None or type(digest) is not str or digest != checkpoint_digest(position, entries):
        raise ContractError("malformed_checkpoint")
    return Checkpoint(position, decoded, digest)
def classify(position, flush):
    if not valid_position(position) or not valid_flush(flush):
        raise ValueError("position and flush are valid")
    if flush <= position:
        return "stale"
    if flush == position + 1:
        return "next"
    raise ContractError("gap")
def merge(runs, drop):
    valid = (type(runs) in (list, tuple) and type(drop) is bool
             and all(type(run) in (list, tuple) for run in runs)
             and all(type(entry) is Entry and _entry_ok(*entry) for run in runs for entry in run))
    if not valid or sum(len(run) for run in runs) > MAX_MERGE:
        raise ValueError("merge arguments are valid")
    kept, seen = {}, {}
    for run in runs:
        for entry in run:
            known = seen.setdefault((entry.key, entry.seq), entry)
            if known != entry:
                raise ContractError("conflict")
            current = kept.get(entry.key)
            if current is None or entry.seq > current.seq:
                kept[entry.key] = entry
    return tuple(kept[key] for key in sorted(kept) if not (drop and kept[key].kind == "del"))
def overlaps(low, high, other_low, other_high):
    if not all(valid_key(key) for key in (low, high, other_low, other_high)) or low > high or other_low > other_high:
        raise ValueError("overlap arguments are valid")
    return low <= other_high and other_low <= high
def state_digest(position, view):
    if (not valid_position(position) or type(view) is not dict or len(view) > MAX_KEYS
            or not all(valid_key(key) and valid_value(value) for key, value in view.items())):
        raise ValueError("state digest arguments are valid")
    return _sha256({POSITION_FIELD: position, VIEW_FIELD: view})
'''
CONTRACT_PATH = "lsm/contract.py"
TREE_PATH = "lsm/tree.py"
COMPACTOR_PATH = "lsm/compactor.py"
GOLD_TREE = FUTURE + '''
from .contract import (MAX_BATCH, MAX_FLUSH, MAX_KEYS, MAX_LOG, MAX_SEQ, MAX_TABLE, ContractError, decode_checkpoint, decode_entry,
                       decode_table, encode_batch, encode_checkpoint, encode_entry, encode_table, merge, valid_key, valid_position, valid_value)
def _table_wire(table):
    return encode_table(table.flush, table.level, [encode_entry(*entry) for entry in table.entries])
def _checkpoint_wire(checkpoint):
    return encode_checkpoint(checkpoint.position, [encode_entry(*entry) for entry in checkpoint.entries])
class LsmTree:
    def __init__(self, memtable=MAX_TABLE, capacity=MAX_LOG):
        if type(memtable) is not int or not 1 <= memtable <= MAX_TABLE:
            raise ValueError("memtable is in bounds")
        if type(capacity) is not int or not 1 <= capacity <= MAX_LOG:
            raise ValueError("capacity is in bounds")
        self._memtable_limit, self._capacity = memtable, capacity
        self._seq, self._head, self._base = 0, 0, 0
        self._memtable, self._tables, self._checkpoint = {}, [], None
    def _write(self, key, kind, value):
        if self._seq == MAX_SEQ or (key not in self._memtable and len(self._memtable) >= self._memtable_limit):
            raise ContractError("capacity")
        entry = decode_entry(encode_entry(key, self._seq + 1, kind, value))
        self._seq += 1
        self._memtable[key] = entry
        return encode_entry(*entry)
    def put(self, key, value):
        if not valid_key(key) or not valid_value(value):
            raise ValueError("key and value are valid")
        return self._write(key, "put", value)
    def delete(self, key):
        if not valid_key(key):
            raise ValueError("key is valid")
        return self._write(key, "del", None)
    def flush(self):
        if not self._memtable:
            return None
        if len(self._tables) >= self._capacity or self._head == MAX_FLUSH:
            raise ContractError("capacity")
        entries = [self._memtable[key] for key in sorted(self._memtable)]
        table = decode_table(encode_table(self._head + 1, 0, [encode_entry(*entry) for entry in entries]))
        self._tables.append(table)
        self._head = table.flush
        self._memtable = {}
        return _table_wire(table)
    def read(self, after, limit=MAX_BATCH):
        if not valid_position(after) or type(limit) is not int or not 1 <= limit <= MAX_BATCH:
            raise ValueError("after and limit are valid")
        if after < self._base:
            raise ContractError("compacted")
        tables = [_table_wire(table) for table in self._tables if table.flush > after][:limit]
        return encode_batch(self._base, self._head, tables)
    def trim(self, position):
        if not valid_position(position) or position > self._head:
            raise ValueError("position is valid and at most head")
        if position <= self._base:
            raise ContractError("compacted")
        runs = [] if self._checkpoint is None else [self._checkpoint.entries]
        runs.extend(table.entries for table in self._tables if table.flush <= position)
        merged = merge(runs, True)
        if len(merged) > MAX_KEYS:
            raise ContractError("capacity")
        checkpoint = decode_checkpoint(encode_checkpoint(position, [encode_entry(*entry) for entry in merged]))
        self._tables = [table for table in self._tables if table.flush > position]
        self._checkpoint, self._base = checkpoint, position
        return _checkpoint_wire(checkpoint)
    def checkpoint(self):
        return None if self._checkpoint is None else _checkpoint_wire(self._checkpoint)
    def get(self, key):
        if not valid_key(key):
            raise ValueError("key is valid")
        entry = self._memtable.get(key)
        if entry is None:
            for table in reversed(self._tables):
                entry = next((item for item in table.entries if item.key == key), None)
                if entry is not None:
                    break
        if entry is None and self._checkpoint is not None:
            entry = next((item for item in self._checkpoint.entries if item.key == key), None)
        return entry.value if entry is not None and entry.kind == "put" else None
    def scan(self):
        keys = set(self._memtable)
        for table in self._tables:
            keys.update(entry.key for entry in table.entries)
        if self._checkpoint is not None:
            keys.update(entry.key for entry in self._checkpoint.entries)
        view = {}
        for key in sorted(keys):
            value = self.get(key)
            if value is not None:
                view[key] = value
        return view
    def snapshot(self):
        return {"seq": self._seq, "head": self._head, "base": self._base, "retained": len(self._tables), "memtable": len(self._memtable)}
'''
SEED_CONTRACT = FUTURE + '''
import re
KEY = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
def valid_key(value):
    return type(value) is str and KEY.fullmatch(value) is not None
def bad(reason):
    return {"ok": False, "why": reason}
'''
SEED_TREE = FUTURE + '''
import hashlib
import json
from .contract import bad, valid_key
def _row(key, seq, op, value):
    return {"k": key, "s": seq, "op": op, "v": value}
def _signed(value):
    text = json.dumps(value, sort_keys=True)
    return {**value, "sha": hashlib.sha256(text.encode("utf-8")).hexdigest()}
def _table(flush, level, rows):
    return _signed({"no": flush, "lvl": level, "rows": rows})
def _checkpoint(position, rows):
    return _signed({"at": position, "rows": rows})
class LsmTree:
    def __init__(self, memtable=64, capacity=1024):
        self._memtable_limit, self._capacity = memtable, capacity
        self._seq, self._head, self._base = 0, 0, 0
        self._memtable, self._tables, self._checkpoint, self._view = {}, [], None, {}
    def put(self, key, value):
        if not valid_key(key) or type(value) is not str:
            return bad("malformed_entry")
        self._seq += 1
        row = _row(key, self._seq, "set", value)
        self._memtable[key], self._view[key] = row, value
        return dict(row)
    def delete(self, key):
        if not valid_key(key):
            return bad("malformed_entry")
        self._seq += 1
        row = _row(key, self._seq, "tomb", None)
        self._memtable[key] = row
        self._view.pop(key, None)
        return dict(row)
    def flush(self):
        if not self._memtable:
            return None
        if len(self._tables) >= self._capacity:
            return bad("capacity")
        rows = [dict(self._memtable[key]) for key in sorted(self._memtable)]
        table = _table(self._head + 1, 0, rows)
        self._tables.append(table)
        self._head, self._memtable = table["no"], {}
        return _table(table["no"], table["lvl"], [dict(row) for row in rows])
    def read(self, after, limit=64):
        items = [_table(table["no"], table["lvl"], [dict(row) for row in table["rows"]])
                 for table in self._tables if table["no"] > after][:limit]
        return {"floor": self._base, "top": self._head, "items": items}
    def trim(self, position):
        if type(position) is not int or not self._base < position <= self._head:
            return bad("compacted")
        kept = {} if self._checkpoint is None else {row["k"]: row for row in self._checkpoint["rows"]}
        for table in self._tables:
            if table["no"] <= position:
                for row in table["rows"]:
                    if row["k"] not in kept or row["s"] >= kept[row["k"]]["s"]:
                        kept[row["k"]] = row
        rows = [dict(kept[key]) for key in sorted(kept)]
        self._checkpoint = _checkpoint(position, rows)
        self._tables = [table for table in self._tables if table["no"] > position]
        self._base = position
        return self._checkpoint
    def checkpoint(self):
        return self._checkpoint
    def get(self, key):
        if not valid_key(key):
            return bad("malformed_entry")
        return self._view.get(key)
    def scan(self):
        return self._view
    def digest(self):
        text = json.dumps({"at": self._head, "view": self._view}, sort_keys=True)
        return hashlib.sha256(text.encode("utf-8")).hexdigest()
    def snapshot(self):
        return {"seq": self._seq, "head": self._head, "base": self._base, "retained": len(self._tables), "memtable": len(self._memtable)}
'''
_TEST_HEAD = 'import sys\nimport unittest\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n'
_TEST_MAIN = '\nif __name__ == "__main__":\n    unittest.main()\n'
GOLD_TREE_TEST = _TEST_HEAD + '''import hashlib
import json
from lsm.contract import (ERRORS, MAX_BATCH, MAX_FLUSH, MAX_SEQ, Batch, Checkpoint, ContractError, Entry, Table, checkpoint_digest,
                          classify, decode_batch, decode_checkpoint, decode_entry, decode_table, encode_batch, encode_checkpoint,
                          encode_entry, encode_table, merge, overlaps, state_digest, table_digest, valid_flush, valid_key,
                          valid_level, valid_position, valid_seq, valid_value)
from lsm.tree import LsmTree
class Str(str): pass
class Int(int): pass
class Dict(dict): pass
class List(list): pass
def row(key="a", seq=1, kind="put", value="1"):
    return encode_entry(key, seq, kind, value)
def entry(key="a", seq=1, kind="put", value="1"):
    return decode_entry(row(key, seq, kind, value))
class TreeTest(unittest.TestCase):
    def failure(self, code, call, *args):
        with self.assertRaises(ContractError) as caught:
            call(*args)
        self.assertEqual(caught.exception.code, code)
    def test_scalars_constants_and_exact_types(self):
        self.assertEqual(MAX_BATCH, 64)
        self.assertEqual(ERRORS, ("malformed_entry", "malformed_table", "malformed_batch", "malformed_checkpoint",
                                  "conflict", "gap", "reset", "compacted", "capacity"))
        self.assertTrue(valid_key("a_0-") and valid_value(" ~") and valid_seq(MAX_SEQ))
        self.assertTrue(valid_flush(MAX_FLUSH) and valid_position(0) and valid_level(3))
        for call, value in ((valid_key, Str("a")), (valid_value, Str("x")), (valid_seq, Int(1)),
                            (valid_seq, True), (valid_flush, False), (valid_position, Int(0)), (valid_level, True)):
            with self.subTest(call=call.__name__, value=value):
                self.assertFalse(call(value))
        self.failure("gap", classify, 0, 2)
        self.assertEqual((classify(1, 1), classify(1, 2)), ("stale", "next"))
        with self.assertRaises(ValueError):
            classify(True, 1)
    def test_entry_table_and_digest_codecs(self):
        raw = row()
        self.assertEqual(raw, {"key": "a", "seq": 1, "kind": "put", "value": "1"})
        self.assertEqual(decode_entry(raw), Entry("a", 1, "put", "1"))
        self.assertEqual(row("a", 2, "del", None)["value"], None)
        for bad in (Dict(raw), dict(raw, seq=True), dict(raw, key=Str("a")), dict(raw, extra=1)):
            self.failure("malformed_entry", decode_entry, bad)
        for args in ((Str("a"), 1, "put", "1"), ("a", Int(1), "put", "1"), ("a", True, "put", "1")):
            with self.assertRaises(ValueError):
                encode_entry(*args)
        table = encode_table(1, 0, [raw])
        expected = json.dumps({"flush": 1, "level": 0, "entries": [raw]}, sort_keys=True, separators=(",", ":"))
        self.assertEqual(table_digest(1, 0, [raw]), hashlib.sha256(expected.encode("utf-8")).hexdigest())
        self.assertEqual(decode_table(table), Table(1, 0, (entry(),), table["digest"]))
        self.failure("malformed_table", decode_table, Dict(table))
        self.failure("malformed_table", decode_table, dict(table, entries=List(table["entries"])))
        self.failure("malformed_table", decode_table, dict(table, digest="bad"))
        self.failure("malformed_table", decode_table, encode_table(1, 0, [row()]) | {"flush": 2})
        with self.assertRaises(ValueError):
            encode_table(1, 0, [row("b", 2), row("a", 1)])
        raw["value"] = "changed"
        self.assertEqual(decode_table(table).entries[0].value, "1")
    def test_batch_checkpoint_state_and_classify(self):
        table = encode_table(1, 0, [row()])
        batch = encode_batch(0, 1, [table])
        self.assertEqual(decode_batch(batch), Batch(0, 1, (decode_table(table),)))
        self.failure("malformed_batch", decode_batch, Dict(batch))
        self.failure("malformed_batch", decode_batch, dict(batch, tables=List(batch["tables"])))
        self.failure("malformed_batch", decode_batch, dict(batch, tables=[table, table]))
        with self.assertRaises(ValueError):
            encode_batch(1, 2, [table])
        checkpoint = encode_checkpoint(1, [raw := row()])
        expected = json.dumps({"position": 1, "entries": [raw]}, sort_keys=True, separators=(",", ":"))
        self.assertEqual(checkpoint_digest(1, [raw]), hashlib.sha256(expected.encode("utf-8")).hexdigest())
        self.assertEqual(decode_checkpoint(checkpoint), Checkpoint(1, (entry(),), checkpoint["digest"]))
        self.failure("malformed_checkpoint", decode_checkpoint, Dict(checkpoint))
        self.failure("malformed_checkpoint", decode_checkpoint, dict(checkpoint, entries=List(checkpoint["entries"])))
        self.failure("malformed_checkpoint", decode_checkpoint, dict(checkpoint, digest="bad"))
        with self.assertRaises(ValueError):
            encode_checkpoint(0, [raw])
        with self.assertRaises(ValueError):
            encode_checkpoint(1, [row(kind="del", value=None)])
        view = {"a": "1", "b": "2"}
        expected = json.dumps({"position": 2, "view": view}, sort_keys=True, separators=(",", ":"))
        self.assertEqual(state_digest(2, view), hashlib.sha256(expected.encode("utf-8")).hexdigest())
        with self.assertRaises(ValueError):
            state_digest(2, Dict(view))
    def test_merge_conflicts_order_drop_and_overlaps(self):
        old, new, deleted = entry("b", 1), entry("a", 3), entry("b", 4, "del", None)
        self.assertEqual(merge([[old], [new, old], []], False), (new, old))
        self.assertEqual(merge(([old, deleted], [new]), True), (new,))
        self.failure("conflict", merge, [[old, entry("b", 1, value="other")]], False)
        with self.assertRaises(ValueError):
            merge(List([]), False)
        with self.assertRaises(ValueError):
            merge([], 1)
        with self.assertRaises(ValueError):
            merge([[Entry("a", 1, "put", None)]], False)
        self.assertTrue(overlaps("a", "c", "c", "d"))
        self.assertFalse(overlaps("a", "b", "c", "d"))
        with self.assertRaises(ValueError):
            overlaps(Str("a"), "b", "a", "b")
    def test_spec_example_tree_half(self):
        tree = LsmTree(memtable=2)
        put_a, put_b = tree.put("a", "1"), tree.put("b", "2")
        self.assertEqual(put_a, {"key": "a", "seq": 1, "kind": "put", "value": "1"})
        self.assertEqual(put_b["seq"], 2)
        self.failure("capacity", tree.put, "c", "3")
        self.assertEqual(tree.flush(), encode_table(1, 0, [put_a, put_b]))
        self.assertEqual(tree.delete("a"), {"key": "a", "seq": 3, "kind": "del", "value": None})
        self.assertEqual(tree.put("c", "3")["seq"], 4)
        self.assertEqual(tree.flush()["flush"], 2)
        self.assertEqual(tree.scan(), {"b": "2", "c": "3"})
        checkpoint = tree.trim(1)
        self.assertEqual([item["key"] for item in checkpoint["entries"]], ["a", "b"])
        self.assertEqual(tree.checkpoint(), checkpoint)
        self.assertIsNone(tree.get("a"))
        self.assertEqual(tree.snapshot(), {"seq": 4, "head": 2, "base": 1, "retained": 1, "memtable": 0})
    def test_tree_strict_arguments_capacity_and_empty_flush(self):
        for args in ((True, 1), (1, True), (0, 1), (1, 0)):
            with self.assertRaises(ValueError):
                LsmTree(*args)
        tree = LsmTree(memtable=1, capacity=1)
        self.assertIsNone(tree.flush())
        for call, args in ((tree.put, (Str("a"), "1")), (tree.put, ("a", Str("1"))), (tree.delete, (True,))):
            with self.assertRaises(ValueError):
                call(*args)
        tree.put("a", "1")
        self.assertEqual(tree.put("a", "2")["seq"], 2)
        self.failure("capacity", tree.put, "b", "2")
        tree.flush()
        tree.put("b", "2")
        self.failure("capacity", tree.flush)
        exhausted = LsmTree()
        exhausted._seq = MAX_SEQ
        self.failure("capacity", exhausted.put, "a", "1")
        full = LsmTree()
        full.put("a", "1")
        full._head = MAX_FLUSH
        self.failure("capacity", full.flush)
    def test_paging_trim_detachment_and_compacted_reads(self):
        tree = LsmTree()
        for key in ("b", "a"):
            tree.put(key, key)
        first = tree.flush()
        tree.delete("a")
        second = tree.flush()
        self.assertEqual(tree.read(0, 1)["tables"], [first])
        self.assertEqual(tree.read(1)["tables"], [second])
        self.assertEqual(tree.read(9)["tables"], [])
        self.failure("compacted", tree.trim, 0)
        checkpoint = tree.trim(1)
        self.failure("compacted", tree.read, 0)
        self.failure("compacted", tree.trim, 1)
        self.assertIsNone(tree.get("a"))
        self.assertEqual(tree.scan(), {"b": "b"})
        checkpoint["entries"].clear()
        self.assertEqual(len(tree.checkpoint()["entries"]), 2)
        table = tree.read(1)["tables"][0]
        table["entries"].clear()
        self.assertEqual(len(tree.read(1)["tables"][0]["entries"]), 1)
        with self.assertRaises(ValueError):
            tree.read(0, True)
        with self.assertRaises(ValueError):
            tree.trim(3)
''' + _TEST_MAIN
SEED_TREE_TEST = _TEST_HEAD + '''import hashlib
import json
from lsm.tree import LsmTree
class LegacyTreeTest(unittest.TestCase):
    def test_legacy_rows_tables_and_unbounded_memtable(self):
        tree = LsmTree(memtable=1)
        first = tree.put("a", "1")
        second = tree.put("b", "2")
        self.assertEqual(first, {"k": "a", "s": 1, "op": "set", "v": "1"})
        self.assertEqual(second["s"], 2)
        table = tree.flush()
        payload = {"no": 1, "lvl": 0, "rows": [first, second]}
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()
        self.assertEqual(table, {**payload, "sha": digest})
        self.assertEqual(tree.read(0), {"floor": 0, "top": 1, "items": [table]})
    def test_legacy_trim_keeps_tombstones_and_read_ignores_base(self):
        tree = LsmTree()
        tree.put("a", "1")
        tree.flush()
        tree.delete("a")
        tree.flush()
        checkpoint = tree.trim(2)
        self.assertEqual([row["op"] for row in checkpoint["rows"]], ["tomb"])
        payload = {"at": 2, "rows": checkpoint["rows"]}
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()
        self.assertEqual(checkpoint["sha"], digest)
        self.assertEqual(tree.read(0), {"floor": 2, "top": 2, "items": []})
        self.assertIsNone(tree.get("a"))
    def test_legacy_failures_shared_view_and_digest(self):
        tree = LsmTree(capacity=1)
        self.assertEqual(tree.put("!", "1"), {"ok": False, "why": "malformed_entry"})
        tree.put("a", "1")
        view = tree.scan()
        view["z"] = "leaked"
        self.assertEqual(tree.get("z"), "leaked")
        expected = json.dumps({"at": 0, "view": view}, sort_keys=True)
        self.assertEqual(tree.digest(), hashlib.sha256(expected.encode("utf-8")).hexdigest())
        tree.flush()
        tree.put("b", "2")
        self.assertEqual(tree.flush(), {"ok": False, "why": "capacity"})
''' + _TEST_MAIN
WRITER_SOURCES = {CONTRACT_PATH: GOLD_CONTRACT, TREE_PATH: GOLD_TREE}
