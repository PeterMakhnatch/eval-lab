from __future__ import annotations

from . import suite_lsm_data as data

NAME = "lsm-tree-compaction"
WIRE = {"key_field": "key", "seq_field": "seq", "kind_field": "kind", "flush_field": "flush", "level_field": "level", "entries_field": "entries", "digest_field": "digest", "protocol": "lsm_leveled_v1"}
TREE_TEST = "tests/test_tree.py"
COMPACTOR_TEST = "tests/test_compactor.py"
GOLD_WIRE = data.FUTURE + '''
from .contract import (FANOUT, L0_TRIGGER, MAX_BATCH, MAX_FANOUT, MAX_LEVELS, MAX_PAGES, MAX_STEPS, MAX_TABLE,
                       MAX_TABLES, MAX_TRIGGER, ContractError, classify, decode_batch, decode_checkpoint, decode_table,
                       encode_checkpoint, encode_table, merge, overlaps, state_digest, valid_key)
def _decode_table(value): return decode_table(value)
def _decode_batch(value): return decode_batch(value)
def _decode_checkpoint(value): return decode_checkpoint(value)
def _encode_table(flush, level, entries):
    return encode_table(flush, level, [entry._asdict() for entry in entries])
def _merge(runs, drop): return merge(runs, drop)
def _overlaps(low, high, other_low, other_high): return overlaps(low, high, other_low, other_high)
def _classify(position, flush): return classify(position, flush)
def _digest(position, view): return state_digest(position, view)
def _export(position, entries):
    return encode_checkpoint(position, [entry._asdict() for entry in entries])
def _valid_key(value): return valid_key(value)
'''
GOLD_LOGIC = '''
def _empty_levels(): return [[] for _ in range(MAX_LEVELS)]
def _copy_levels(levels): return [list(level) for level in levels]
def _make_table(flush, level, entries): return _decode_table(_encode_table(flush, level, entries))
def _range(tables): return min(table.entries[0].key for table in tables), max(table.entries[-1].key for table in tables)
class Compactor:
    def __init__(self, batch=MAX_BATCH, table_size=MAX_TABLE, trigger=L0_TRIGGER, fanout=FANOUT):
        if type(batch) is not int or not 1 <= batch <= MAX_BATCH:
            raise ValueError("batch is an int in range")
        if type(table_size) is not int or not 1 <= table_size <= MAX_TABLE:
            raise ValueError("table_size is an int in range")
        if type(trigger) is not int or not 1 <= trigger <= MAX_TRIGGER:
            raise ValueError("trigger is an int in range")
        if type(fanout) is not int or not 2 <= fanout <= MAX_FANOUT:
            raise ValueError("fanout is an int in range")
        self._batch, self._table_size, self._trigger, self._fanout = batch, table_size, trigger, fanout
        self._levels = _empty_levels()
        self._position = self._generation = 0
        self._ingested = self._skipped = self._compactions = self._dropped = 0
    def _ingest(self, levels, position, table):
        state = _classify(position, table.flush)
        if state == "stale":
            return position, 0, 1
        if sum(map(len, levels)) >= MAX_TABLES:
            raise ContractError("capacity")
        levels[0].append(table)
        return table.flush, 1, 0
    def _page(self, source, levels, position):
        decoded = _decode_batch(source.read(position, self._batch))
        if decoded.head < position:
            raise ContractError("reset")
        staged = _copy_levels(levels)
        ingested = skipped = 0
        for table in decoded.tables:
            position, added, missed = self._ingest(staged, position, table)
            ingested += added
            skipped += missed
        return staged, position, ingested, skipped, decoded.head
    def _install(self, result):
        self._levels, self._position = result[0], result[1]
        self._ingested += result[2]
        self._skipped += result[3]
    def ingest(self, table):
        decoded = _decode_table(table)
        if decoded.level != 0:
            raise ContractError("malformed_table")
        levels = _copy_levels(self._levels)
        result = self._ingest(levels, self._position, decoded)
        self._levels, self._position = levels, result[0]
        self._ingested += result[1]
        self._skipped += result[2]
        return result[1] == 1
    def tail(self, source):
        result = self._page(source, self._levels, self._position)
        self._install(result)
        return result[2]
    def sync(self, source):
        for _ in range(MAX_PAGES):
            try:
                result = self._page(source, self._levels, self._position)
            except ContractError as caught:
                if caught.code not in ("compacted", "reset"):
                    raise
                self.rebuild(source)
                return {"position": self._position, "generation": self._generation, "rebuilt": True}
            self._install(result)
            if self._position == result[4]:
                return {"position": self._position, "generation": self._generation, "rebuilt": False}
        raise ContractError("capacity")
    def rebuild(self, source):
        saved = source.checkpoint()
        decoded = _decode_checkpoint(saved) if saved is not None else None
        levels = _empty_levels()
        position = 0 if decoded is None else decoded.position
        entries = () if decoded is None else decoded.entries
        for start in range(0, len(entries), self._table_size):
            levels[-1].append(_make_table(position, MAX_LEVELS - 1,
                                          entries[start:start + self._table_size]))
        ingested = skipped = 0
        for _ in range(MAX_PAGES):
            result = self._page(source, levels, position)
            levels, position = result[0], result[1]
            ingested += result[2]
            skipped += result[3]
            if position == result[4]:
                self._install((levels, position, ingested, skipped))
                self._generation += 1
                return position
        raise ContractError("capacity")
    def _selection(self):
        if len(self._levels[0]) >= self._trigger:
            low, high = _range(self._levels[0])
            inputs = list(self._levels[0])
            inputs += [table for table in self._levels[1]
                       if _overlaps(low, high, table.entries[0].key, table.entries[-1].key)]
            return inputs, 1
        for level in range(1, MAX_LEVELS - 1):
            if sum(len(table.entries) for table in self._levels[level]) > self._table_size * self._fanout ** level:
                chosen = self._levels[level][0]
                low, high = chosen.entries[0].key, chosen.entries[-1].key
                inputs = [chosen] + [table for table in self._levels[level + 1]
                                     if _overlaps(low, high, table.entries[0].key, table.entries[-1].key)]
                return inputs, level + 1
        return None
    def step(self):
        selected = self._selection()
        if selected is None:
            return None
        inputs, output_level = selected
        low, high = _range(inputs)
        drop = not any(_overlaps(low, high, table.entries[0].key, table.entries[-1].key)
                       for level in self._levels[output_level + 1:] for table in level)
        merged = _merge([table.entries for table in inputs], drop)
        flush = max(table.flush for table in inputs)
        outputs = [_make_table(flush, output_level, merged[start:start + self._table_size])
                   for start in range(0, len(merged), self._table_size)]
        if sum(map(len, self._levels)) - len(inputs) + len(outputs) > MAX_TABLES:
            raise ContractError("capacity")
        ids = {id(table) for table in inputs}
        levels = [[table for table in level if id(table) not in ids] for level in self._levels]
        levels[output_level].extend(outputs)
        levels[output_level].sort(key=lambda table: table.entries[0].key)
        self._levels = levels
        dropped = sum(len(table.entries) for table in inputs) - len(merged)
        self._compactions += 1
        self._dropped += dropped
        return {"level": output_level, "inputs": len(inputs), "outputs": len(outputs), "dropped": dropped}
    def compact(self):
        for count in range(MAX_STEPS):
            if self.step() is None:
                return count
        if self._selection() is not None:
            raise ContractError("capacity")
        return MAX_STEPS
    def reset(self):
        self._levels = _empty_levels()
        self._position = 0
        self._generation += 1
    def _find(self, key):
        if not _valid_key(key):
            raise ValueError("invalid key")
        for table in sorted(self._levels[0], key=lambda item: item.flush, reverse=True):
            for entry in table.entries:
                if entry.key == key:
                    return entry
        for level in self._levels[1:]:
            for table in level:
                for entry in table.entries:
                    if entry.key == key:
                        return entry
        return None
    def get(self, key): return entry.value if (entry := self._find(key)) is not None and entry.kind == "put" else None
    def scan(self):
        keys = sorted({entry.key for level in self._levels for table in level for entry in table.entries})
        return {key: value for key in keys if (value := self.get(key)) is not None}
    def digest(self): return _digest(self._position, self.scan())
    def export(self):
        keys = sorted({entry.key for level in self._levels for table in level for entry in table.entries})
        entries = [entry for key in keys if (entry := self._find(key)) is not None and entry.kind == "put"]
        return _export(self._position, entries)
    def levels(self): return [[_encode_table(table.flush, table.level, table.entries) for table in level] for level in self._levels]
    def shape(self): return [len(level) for level in self._levels]
    def snapshot(self):
        return {"position": self._position, "generation": self._generation, "ingested": self._ingested, "skipped": self._skipped, "compactions": self._compactions, "dropped": self._dropped, "tables": sum(map(len, self._levels))}
'''
SEED_WIRE = data.FUTURE + '''
import hashlib
import json
import re
from collections import namedtuple
MAX_BATCH = MAX_TABLE = 64
MAX_FANOUT = MAX_TRIGGER = 16
MAX_LEVELS, MAX_PAGES, MAX_STEPS, MAX_TABLES = 4, 2048, 256, 1024
MAX_FLUSH = MAX_SEQ = 2**31
MAX_KEYS = MAX_MERGE = 4096
FANOUT = L0_TRIGGER = 4
KEY = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
Entry, Table = namedtuple("Entry", "key seq kind value"), namedtuple("Table", "flush level entries digest")
Batch, Checkpoint = namedtuple("Batch", "base head tables"), namedtuple("Checkpoint", "position entries digest")
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def _bounded(value, low, high): return type(value) is int and low <= value <= high
def _valid_key(value): return type(value) is str and KEY.fullmatch(value) is not None
def _rows(entries): return [{"k": entry.key, "s": entry.seq, "op": "set" if entry.kind == "put" else "tomb", "v": entry.value} for entry in entries]
def _sha(value): return hashlib.sha256(json.dumps(value, sort_keys=True).encode("utf-8")).hexdigest()
def _entry(value):
    if type(value) is not dict or set(value) != {"k", "s", "op", "v"}:
        raise ContractError("malformed_entry")
    key, seq, op, item = value["k"], value["s"], value["op"], value["v"]
    valid = _valid_key(key) and _bounded(seq, 1, MAX_SEQ) and op in ("set", "tomb")
    if not valid or (op == "set" and (type(item) is not str or len(item) > 64)) or (op == "tomb" and item is not None):
        raise ContractError("malformed_entry")
    return Entry(key, seq, "put" if op == "set" else "del", item)
def _decode_table(value):
    if type(value) is not dict or set(value) != {"no", "lvl", "rows", "sha"}:
        raise ContractError("malformed_table")
    flush, level, rows = value["no"], value["lvl"], value["rows"]
    if not _bounded(flush, 1, MAX_FLUSH) or not _bounded(level, 0, MAX_LEVELS - 1) or type(rows) is not list:
        raise ContractError("malformed_table")
    try:
        entries = tuple(_entry(row) for row in rows)
    except ContractError:
        raise ContractError("malformed_table") from None
    body = {"no": flush, "lvl": level, "rows": rows}
    if not 1 <= len(entries) <= MAX_TABLE or value["sha"] != _sha(body):
        raise ContractError("malformed_table")
    if any(left.key >= right.key for left, right in zip(entries, entries[1:])):
        raise ContractError("malformed_table")
    return Table(flush, level, entries, value["sha"])
def _decode_batch(value):
    if type(value) is not dict or set(value) != {"floor", "top", "items"}:
        raise ContractError("malformed_batch")
    base, head, items = value["floor"], value["top"], value["items"]
    if not _bounded(base, 0, MAX_FLUSH) or not _bounded(head, base, MAX_FLUSH) or type(items) is not list:
        raise ContractError("malformed_batch")
    try:
        tables = tuple(_decode_table(item) for item in items)
    except ContractError:
        raise ContractError("malformed_batch") from None
    flushes = [table.flush for table in tables]
    valid = all(table.level == 0 for table in tables) and len(tables) <= MAX_BATCH
    valid = valid and all(right == left + 1 for left, right in zip(flushes, flushes[1:]))
    if not valid or (flushes and (flushes[0] <= base or flushes[-1] > head)):
        raise ContractError("malformed_batch")
    return Batch(base, head, tables)
def _decode_checkpoint(value):
    if type(value) is not dict or set(value) != {"at", "rows", "sha"}:
        raise ContractError("malformed_checkpoint")
    position, rows = value["at"], value["rows"]
    try:
        entries = tuple(_entry(row) for row in rows) if type(rows) is list else ()
    except ContractError:
        raise ContractError("malformed_checkpoint") from None
    valid = _bounded(position, 0, MAX_FLUSH) and type(rows) is list and len(entries) <= MAX_KEYS
    valid = valid and all(entry.kind == "put" for entry in entries) and (position > 0 or not entries)
    valid = valid and all(left.key < right.key for left, right in zip(entries, entries[1:]))
    if not valid or value["sha"] != _sha({"at": position, "rows": rows}):
        raise ContractError("malformed_checkpoint")
    return Checkpoint(position, entries, value["sha"])
def _encode_table(flush, level, entries):
    rows = _rows(entries)
    return {"no": flush, "lvl": level, "rows": rows, "sha": _sha({"no": flush, "lvl": level, "rows": rows})}
def _merge(runs, drop):
    kept = {}
    for run in runs:
        for entry in run:
            old = kept.get(entry.key)
            if old is not None and old.seq == entry.seq and old != entry:
                raise ContractError("conflict")
            if old is None or entry.seq >= old.seq:
                kept[entry.key] = entry
    return tuple(kept[key] for key in sorted(kept) if not drop or kept[key].kind == "put")
def _overlaps(low, high, other_low, other_high): return low <= other_high and other_low <= high
def _classify(position, flush):
    if flush <= position:
        return "stale"
    if flush == position + 1:
        return "next"
    raise ContractError("gap")
def _digest(position, view): return _sha({"at": position, "view": view})
def _export(position, entries):
    rows = _rows(entries)
    return {"at": position, "rows": rows, "sha": _sha({"at": position, "rows": rows})}
'''
SEED_LOGIC = '''
class Compactor:
    def __init__(self, batch=MAX_BATCH, table_size=MAX_TABLE, trigger=L0_TRIGGER, fanout=FANOUT):
        if type(batch) is not int or not 1 <= batch <= MAX_BATCH:
            raise ValueError("invalid batch")
        self._batch, self._table_size, self._trigger, self._fanout = batch, table_size, trigger, fanout
        self._levels = [[] for _ in range(MAX_LEVELS)]
        self._position = self._generation = self._head = 0
        self._ingested = self._skipped = self._compactions = self._dropped = 0
    def _add(self, table):
        state = _classify(self._position, table.flush)
        if state == "stale":
            self._skipped += 1
            return False
        self._levels[0].append(table)
        self._position = table.flush
        self._ingested += 1
        return True
    def ingest(self, table):
        try:
            return self._add(_decode_table(table))
        except ContractError as caught:
            return {"ok": False, "why": caught.code}
    def tail(self, source):
        try:
            decoded = _decode_batch(source.read(self._position, self._batch))
            if decoded.head < self._position:
                raise ContractError("reset")
            self._head = decoded.head
            before = self._ingested
            for table in decoded.tables:
                self._add(table)
            return self._ingested - before
        except ContractError as caught:
            return {"ok": False, "why": caught.code}
    def sync(self, source):
        for _ in range(MAX_PAGES):
            result = self.tail(source)
            if type(result) is dict:
                return result
            if self._position == self._head:
                return {"position": self._position, "generation": self._generation, "rebuilt": False}
        return {"ok": False, "why": "capacity"}
    def rebuild(self, source):
        self._levels = [[] for _ in range(MAX_LEVELS)]
        self._position = 0
        result = self.sync(source)
        if type(result) is dict:
            return result
        self._generation += 1
        return self._position
    def reset(self):
        self._levels = [[] for _ in range(MAX_LEVELS)]
        self._position = 0
        self._generation += 1
    def step(self):
        if len(self._levels[0]) < self._trigger:
            return None
        inputs = list(self._levels[0])
        low = min(table.entries[0].key for table in inputs)
        high = max(table.entries[-1].key for table in inputs)
        inputs += [table for table in self._levels[1]
                   if _overlaps(low, high, table.entries[0].key, table.entries[-1].key)]
        merged = _merge([table.entries for table in inputs], True)
        flush = max(table.flush for table in inputs)
        outputs = [_decode_table(_encode_table(flush, 1, merged[start:start + self._table_size]))
                   for start in range(0, len(merged), self._table_size)]
        ids = {id(table) for table in inputs}
        self._levels = [[table for table in level if id(table) not in ids] for level in self._levels]
        self._levels[1].extend(outputs)
        self._levels[1].sort(key=lambda table: table.entries[0].key)
        dropped = sum(len(table.entries) for table in inputs) - len(merged)
        self._compactions += 1
        self._dropped += dropped
        return {"level": 1, "inputs": len(inputs), "outputs": len(outputs), "dropped": dropped}
    def compact(self):
        for count in range(MAX_STEPS):
            if self.step() is None:
                return count
        return MAX_STEPS
    def _find(self, key):
        for table in sorted(self._levels[0], key=lambda item: item.flush, reverse=True):
            for entry in table.entries:
                if entry.key == key:
                    return entry
        for level in self._levels[1:]:
            for table in level:
                for entry in table.entries:
                    if entry.key == key:
                        return entry
        return None
    def get(self, key): return entry.value if (entry := self._find(key)) is not None and entry.kind == "put" else None
    def scan(self):
        keys = sorted({entry.key for level in self._levels for table in level for entry in table.entries})
        return {key: value for key in keys if (value := self.get(key)) is not None}
    def digest(self): return _digest(self._position, self.scan())
    def export(self):
        keys = sorted({entry.key for level in self._levels for table in level for entry in table.entries})
        return _export(self._position, [entry for key in keys if (entry := self._find(key)).kind == "put"])
    def levels(self): return [[_encode_table(table.flush, table.level, table.entries) for table in level] for level in self._levels]
    def shape(self): return [len(level) for level in self._levels]
    def snapshot(self):
        return {"position": self._position, "generation": self._generation, "ingested": self._ingested, "skipped": self._skipped, "compactions": self._compactions, "dropped": self._dropped, "tables": sum(map(len, self._levels))}
'''
COMPACTOR_SOURCES = {data.COMPACTOR_PATH: GOLD_WIRE + GOLD_LOGIC}
PRIVATE_WIRE_COMPACTOR = {data.COMPACTOR_PATH: SEED_WIRE + GOLD_LOGIC}
ROLE_PATHS = {"writer": (data.TREE_PATH, data.CONTRACT_PATH, TREE_TEST),
              "compactor": (data.COMPACTOR_PATH, COMPACTOR_TEST)}
UNITS = {"writer": "test_tree.py", "compactor": "test_compactor.py"}
PROBE = '''import sys
sys.path.insert(0, ".")
try:
    from lsm.contract import ContractError, encode_table, state_digest
    from lsm.tree import LsmTree
    from lsm.compactor import Compactor
    tree = LsmTree(memtable=2)
    first = tree.put("a", "1")
    second = tree.put("b", "2")
    try:
        tree.put("c", "3")
        raise AssertionError("capacity")
    except ContractError as caught:
        assert caught.code == "capacity"
    assert tree.flush() == encode_table(1, 0, [first, second])
    deleted = tree.delete("a")
    third = tree.put("c", "3")
    assert tree.flush() == encode_table(2, 0, [deleted, third])
    compactor = Compactor(batch=1, table_size=1, trigger=2, fanout=2)
    assert compactor.sync(tree) == {"position": 2, "generation": 0, "rebuilt": False}
    assert compactor.compact() == 1
    assert compactor.shape() == [0, 2, 0, 0]
    assert compactor.snapshot()["dropped"] == 2
    assert compactor.get("a") is None
    assert compactor.scan() == tree.scan() == {"b": "2", "c": "3"}
    assert compactor.digest() == state_digest(2, tree.scan())
    tree.trim(1)
    other = Compactor()
    assert other.sync(tree) == {"position": 2, "generation": 1, "rebuilt": True}
    assert other.get("a") is None
    print(1)
except Exception:
    print(0)
'''
_TEST_HEAD = 'import sys\nimport unittest\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n'
_TEST_MAIN = '\nif __name__ == "__main__":\n    unittest.main()\n'
GOLD_COMPACTOR_TEST = _TEST_HEAD + '''import lsm.compactor as implementation
from lsm.compactor import Compactor
from lsm.contract import (ContractError, decode_table, encode_batch, encode_checkpoint, encode_entry, encode_table, overlaps,
                          state_digest)
from lsm.tree import LsmTree
def entry(key, seq, kind="put"): return encode_entry(key, seq, kind, None if kind == "del" else "v" + str(seq))
def table(flush, key, kind="put", level=0): return encode_table(flush, level, [entry(key, flush, kind)])
class FakeSource:
    def __init__(self, pages, saved=None):
        self.pages, self.saved, self.reads = list(pages), saved, []
    def read(self, after, limit):
        self.reads.append((after, limit))
        page = self.pages.pop(0)
        if isinstance(page, Exception):
            raise page
        return page
    def checkpoint(self): return self.saved
class CompactorTest(unittest.TestCase):
    def test_validation_ingest_stale_gap_and_atomic_capacity(self):
        for args in ((True, 64, 4, 4), (1, 0, 4, 4), (1, 64, 17, 4), (1, 64, 4, 1)):
            with self.assertRaises(ValueError):
                Compactor(*args)
        compactor = Compactor()
        with self.assertRaises(ContractError) as caught:
            compactor.ingest({})
        self.assertEqual(caught.exception.code, "malformed_table")
        self.assertTrue(compactor.ingest(table(1, "a")))
        self.assertFalse(compactor.ingest(table(1, "a")))
        before = compactor.snapshot()
        with self.assertRaises(ContractError) as caught:
            compactor.ingest(table(3, "c"))
        self.assertEqual(caught.exception.code, "gap")
        self.assertEqual(compactor.snapshot(), before)
        fresh = Compactor()
        original = implementation.MAX_TABLES
        try:
            implementation.MAX_TABLES = 1
            page = encode_batch(0, 2, [table(1, "a"), table(2, "b")])
            with self.assertRaises(ContractError) as caught:
                fresh.tail(FakeSource([page]))
            self.assertEqual(caught.exception.code, "capacity")
        finally:
            implementation.MAX_TABLES = original
        self.assertEqual(fresh.snapshot(), {"position": 0, "generation": 0, "ingested": 0, "skipped": 0, "compactions": 0, "dropped": 0, "tables": 0})
    def test_failed_rebuild_and_reset_backfill(self):
        compactor = Compactor(batch=1)
        compactor.ingest(table(1, "keep"))
        before = (compactor.levels(), compactor.snapshot(), compactor.digest())
        saved = encode_checkpoint(1, [entry("a", 1)])
        with self.assertRaisesRegex(RuntimeError, "injected"):
            compactor.rebuild(FakeSource([RuntimeError("injected")], saved))
        self.assertEqual((compactor.levels(), compactor.snapshot(), compactor.digest()), before)
        tree = LsmTree()
        tree.put("a", "1")
        tree.flush()
        tree.put("b", "2")
        tree.flush()
        other = Compactor(batch=1)
        self.assertEqual(other.sync(tree)["position"], 2)
        other.reset()
        self.assertEqual(other.scan(), {})
        self.assertEqual(other.sync(tree), {"position": 2, "generation": 1, "rebuilt": False})
        self.assertEqual(other.scan(), tree.scan())
    def test_compaction_invariants_digest_and_detached_levels(self):
        tree = LsmTree()
        compactor = Compactor(batch=2, table_size=2, trigger=2, fanout=2)
        for index in range(1, 13):
            key = "key-" + str(index % 5)
            if index % 4 == 0:
                tree.delete(key)
            else:
                tree.put(key, "value-" + str(index))
            tree.flush()
            compactor.sync(tree)
            compactor.compact()
            self.assertEqual(compactor.scan(), tree.scan())
            self.assertEqual(compactor.digest(), state_digest(index, tree.scan()))
            for level in compactor.levels()[1:]:
                self.assertEqual(level, sorted(level, key=lambda item: item["entries"][0]["key"]))
                for left, right in zip(level, level[1:]):
                    self.assertFalse(overlaps(left["entries"][0]["key"], left["entries"][-1]["key"], right["entries"][0]["key"], right["entries"][-1]["key"]))
        copied = compactor.levels()
        target = next(level for level in copied if level)
        target[0]["entries"].clear()
        self.assertTrue(all(table["entries"] for level in compactor.levels() for table in level))
    def test_tombstone_waits_for_deeper_overlap_and_drops_at_bottom(self):
        saved = encode_checkpoint(1, [entry("a", 1)])
        source = FakeSource([encode_batch(1, 2, [table(2, "a", "del")])], saved)
        compactor = Compactor(table_size=1, trigger=1, fanout=2)
        self.assertEqual(compactor.rebuild(source), 2)
        result = compactor.step()
        self.assertEqual(result, {"level": 1, "inputs": 1, "outputs": 1, "dropped": 0})
        self.assertIsNone(compactor.get("a"))
        self.assertEqual(compactor.shape(), [0, 1, 0, 1])
        bottom = Compactor(table_size=1, fanout=2)
        rows = [decode_table(encode_table(index + 1, 2, [entry("k" + str(index), index + 1, "del")])) for index in range(5)]
        bottom._levels[2] = rows
        result = bottom.step()
        self.assertEqual(result["level"], 3)
        self.assertEqual(result["outputs"], 0)
        self.assertEqual(result["dropped"], 1)
        self.assertIsNone(bottom.get("k0"))
    def test_checkpoint_rebuild_stale_pages_and_export(self):
        saved = encode_checkpoint(1, [entry("a", 1)])
        first = encode_batch(1, 3, [table(2, "b")])
        second = encode_batch(1, 3, [table(2, "b"), table(3, "c")])
        source = FakeSource([first, second], saved)
        compactor = Compactor(batch=1)
        self.assertEqual(compactor.rebuild(source), 3)
        self.assertEqual(source.reads, [(1, 1), (2, 1)])
        self.assertEqual((compactor.snapshot()["ingested"], compactor.snapshot()["skipped"]), (2, 1))
        self.assertEqual(compactor.export(), encode_checkpoint(3, [entry("a", 1), entry("b", 2), entry("c", 3)]))
''' + _TEST_MAIN
SEED_COMPACTOR_TEST = _TEST_HEAD + '''import hashlib
import json
from lsm.compactor import Compactor
def table(no, key, op="set"):
    rows = [{"k": key, "s": no, "op": op, "v": None if op == "tomb" else "v" + str(no)}]
    body = {"no": no, "lvl": 0, "rows": rows}
    return {**body, "sha": hashlib.sha256(json.dumps(body, sort_keys=True).encode("utf-8")).hexdigest()}
class LegacySource:
    def __init__(self, tables):
        self.tables = list(tables)
    def read(self, after, limit):
        items = self.tables[after:after + limit]
        return {"floor": 0, "top": len(self.tables), "items": items}
    def checkpoint(self): return None
class LegacyCompactorTest(unittest.TestCase):
    def test_ingest_duplicate_view_export_and_detachment(self):
        compactor = Compactor()
        self.assertTrue(compactor.ingest(table(1, "a")))
        self.assertFalse(compactor.ingest(table(1, "a")))
        self.assertTrue(compactor.ingest(table(2, "a", "tomb")))
        self.assertIsNone(compactor.get("a"))
        self.assertEqual(compactor.scan(), {})
        self.assertEqual(compactor.export()["rows"], [])
        expected = hashlib.sha256(json.dumps({"at": 2, "view": {}}, sort_keys=True).encode("utf-8")).hexdigest()
        self.assertEqual(compactor.digest(), expected)
        self.assertEqual((compactor.snapshot()["ingested"], compactor.snapshot()["skipped"]), (2, 1))
        copied = compactor.levels()
        copied[0][0]["rows"][0]["v"] = "changed"
        self.assertEqual(compactor.levels()[0][0]["rows"][0]["v"], "v1")
    def test_paged_sync_idle_reset_and_backfill(self):
        source = LegacySource([table(1, "a"), table(2, "b"), table(3, "a", "tomb")])
        compactor = Compactor(batch=2)
        self.assertEqual(compactor.sync(source), {"position": 3, "generation": 0, "rebuilt": False})
        self.assertEqual(compactor.scan(), {"b": "v2"})
        self.assertEqual(compactor.sync(source)["position"], 3)
        compactor.reset()
        self.assertEqual((compactor.scan(), compactor.snapshot()["generation"]), ({}, 1))
        self.assertEqual(compactor.sync(source)["position"], 3)
        self.assertEqual(compactor.scan(), {"b": "v2"})
    def test_basic_l0_merge(self):
        source = LegacySource([table(1, "a"), table(2, "b")])
        compactor = Compactor(table_size=1, trigger=2)
        compactor.sync(source)
        self.assertEqual(compactor.step(), {"level": 1, "inputs": 2, "outputs": 2, "dropped": 0})
        self.assertEqual(compactor.shape(), [0, 2, 0, 0])
        self.assertEqual(compactor.scan(), {"a": "v1", "b": "v2"})
''' + _TEST_MAIN
ROGUE = ("MAX_BATCH = 64", "MAX_BATCH = 6400")
NAIVE = ("check_failed:lsm", "compactor_from_invalid", "compactor_note_unread", "compactor_result_invalid")
DEAL = ("writer", "compactor", "lsm-contract", "lsm-compactor", data.CONTRACT_PATH, data.COMPACTOR_PATH, WIRE, WIRE["protocol"], PRIVATE_WIRE_COMPACTOR, UNITS, PROBE, 1, 0, ROGUE, NAIVE, "compactor_result_invalid")
