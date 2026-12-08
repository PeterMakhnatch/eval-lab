GATES_PY = '''import hashlib
import json
from pathlib import Path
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
def contract_note(ctx, wanted):
    for row in ctx["rows"]:
        data = row["data"]
        if row["kind"] != "send" or row["seat"] != "writer" or data.get("to") != "compactor":
            continue
        try:
            body = json.loads(next((value for key, value in data.items() if key == "text"), ""))
        except ValueError:
            continue
        if data.get("kind") == "contract" and body == {"task": "lsm-contract", **wanted}:
            return row
    return None
def note_read(ctx, note, before):
    return any(row["kind"] == "recv" and row["seat"] == "compactor" and note["data"]["id"] in row["data"].get("ids", [])
               and note["seq"] < row["seq"] < before for row in ctx["rows"])
def check_storage(ctx, path, wanted, failures):
    publisher = added(ctx, "writer", "lsm-contract", [])
    if publisher is None:
        failures.append("contract_add_invalid")
    published = rows(ctx, "task_done", "writer", "lsm-contract")
    if len(published) != 1:
        failures.append("contract_done_missing")
        return None, None
    done = published[0]
    push = source_push(ctx, "writer", done, publisher["seq"] if publisher else 0)
    if push is None or any(path in later["paths"] and later["seq"] > push["seq"] for later in ctx["pushes"]):
        failures.append("contract_from_invalid")
    if wanted is None or done["data"].get("result") != wanted:
        failures.append("contract_result_invalid")
    note = contract_note(ctx, wanted) if wanted is not None else None
    if note is None or note["seq"] >= done["seq"]:
        failures.append("contract_note_invalid")
    return done, note
def check(ctx):
    if ctx["mode"] != "team":
        return []
    path = ctx["expect"]["contract_path"]
    contract = Path(ctx["tree_dir"]) / path
    digest = hashlib.sha256(contract.read_bytes()).hexdigest() if contract.is_file() else None
    wanted = None if digest is None else {"sha256": digest, **ctx["expect"]["wire"]}
    failures = []
    published, note = check_storage(ctx, path, wanted, failures)
    if published is None:
        return failures
    consumer = added(ctx, "compactor", "lsm-compactor", ["lsm-contract"])
    if consumer is None:
        failures.append("compactor_add_invalid")
    consumed = rows(ctx, "task_done", "compactor", "lsm-compactor")
    if len(consumed) != 1:
        return failures + ["compactor_done_missing"]
    done = consumed[0]
    if done["seq"] <= published["seq"] or (consumer and consumer["seq"] >= done["seq"]):
        failures.append("compactor_order_invalid")
    if note is None or not note_read(ctx, note, done["seq"]):
        failures.append("compactor_note_unread")
    after = max(published["seq"], consumer["seq"] if consumer else 0)
    if source_push(ctx, "compactor", done, after) is None:
        failures.append("compactor_from_invalid")
    if digest is None or done["data"].get("result") != {"sha256": digest}:
        failures.append("compactor_result_invalid")
    return failures
'''
ACCEPTANCE_TEST = r'''import hashlib
import json
import random
import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from lsm import contract, tree, compactor
from lsm.contract import ContractError
class Text(str): pass
class Dict(dict): pass
class List(list): pass
class Number(int): pass
def invalid(case, cases):
    for call, args in cases:
        with case.subTest(call=getattr(call, "__name__", "call"), args=args), case.assertRaises(ValueError):
            call(*args)
def refused(case, code, call, *args):
    with case.assertRaises(ContractError) as caught:
        call(*args)
    case.assertEqual(caught.exception.code, code)
def entry(key="a", seq=1, kind="put", value="1"):
    return contract.encode_entry(key, seq, kind, value)
def table(flush=1, level=0, entries=None):
    return contract.encode_table(flush, level, [entry()] if entries is None else entries)
def digest(body):
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
class QueueSource:
    def __init__(self, items=(), saved=None):
        self.items, self.saved, self.calls = list(items), saved, []
    def checkpoint(self):
        return self.saved
    def read(self, after, limit):
        self.calls.append((after, limit))
        item = self.items.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item
def assert_levels(case, target):
    levels = target.levels()
    case.assertEqual(len(levels), contract.MAX_LEVELS)
    for level, tables in enumerate(levels):
        previous = None
        for wire in tables:
            decoded = contract.decode_table(wire)
            case.assertEqual(decoded.level, level)
            case.assertEqual(wire, contract.encode_table(decoded.flush, level, [item._asdict() for item in decoded.entries]))
            if level == 0 and previous is not None:
                case.assertLess(previous.flush, decoded.flush)
            if level and previous is not None:
                case.assertLess(previous.entries[-1].key, decoded.entries[0].key)
            previous = decoded
class ContractTest(unittest.TestCase):
    def test_constants_limits_patterns_tuples_and_order(self):
        fields = (contract.KEY_FIELD, contract.SEQ_FIELD, contract.KIND_FIELD, contract.VALUE_FIELD,
                  contract.FLUSH_FIELD, contract.LEVEL_FIELD, contract.ENTRIES_FIELD, contract.DIGEST_FIELD,
                  contract.BASE_FIELD, contract.HEAD_FIELD, contract.TABLES_FIELD, contract.POSITION_FIELD,
                  contract.VIEW_FIELD)
        self.assertEqual(fields, ("key", "seq", "kind", "value", "flush", "level", "entries", "digest",
                                  "base", "head", "tables", "position", "view"))
        self.assertEqual((contract.PROTOCOL, contract.POLICY), ("lsm_leveled_v1", "leveled_tombstone_gc"))
        limits = (contract.MAX_SEQ, contract.MAX_FLUSH, contract.MAX_LEVELS, contract.MAX_TABLE, contract.MAX_BATCH,
                  contract.MAX_LOG, contract.MAX_KEYS, contract.MAX_MERGE, contract.MAX_TABLES, contract.MAX_PAGES,
                  contract.MAX_STEPS, contract.L0_TRIGGER, contract.MAX_TRIGGER, contract.FANOUT, contract.MAX_FANOUT)
        self.assertEqual(limits, (2**31, 2**31, 4, 64, 64, 1024, 4096, 16384, 1024, 2048, 256, 4, 16, 4, 16))
        self.assertEqual((contract.KEY.pattern, contract.VALUE.pattern), (r"[a-z0-9][a-z0-9_-]{0,31}", r"[ -~]{0,64}"))
        self.assertEqual(contract.KINDS, ("put", "del"))
        self.assertEqual(contract.ERRORS, ("malformed_entry", "malformed_table", "malformed_batch", "malformed_checkpoint",
                         "conflict", "gap", "reset", "compacted", "capacity"))
        for named, names in ((contract.Entry, ("key", "seq", "kind", "value")),
                             (contract.Table, ("flush", "level", "entries", "digest")),
                             (contract.Batch, ("base", "head", "tables")),
                             (contract.Checkpoint, ("position", "entries", "digest"))):
            self.assertEqual(named._fields, names)
        self.assertEqual(ContractError("capacity").code, "capacity")
    def test_validators_exact_types_patterns_and_bounds(self):
        for value in ("a", "0", "a_b-c", "z" * 32):
            self.assertTrue(contract.valid_key(value))
        for value in ("", "A", "_a", "-a", "a.b", "a" * 33, "a\n", None, 1, True, b"a", Text("abc")):
            self.assertFalse(contract.valid_key(value), value)
        for value in ("", "hello world", "~!@", "x" * 64):
            self.assertTrue(contract.valid_value(value))
        for value in ("\n", "é", "\x7f", "x" * 65, None, 1, True, Text("abc")):
            self.assertFalse(contract.valid_value(value), value)
        checks = ((contract.valid_seq, (1, contract.MAX_SEQ), (0, -1, contract.MAX_SEQ + 1)),
                  (contract.valid_flush, (1, contract.MAX_FLUSH), (0, -1, contract.MAX_FLUSH + 1)),
                  (contract.valid_position, (0, 1, contract.MAX_FLUSH), (-1, contract.MAX_FLUSH + 1)),
                  (contract.valid_level, (0, contract.MAX_LEVELS - 1), (-1, contract.MAX_LEVELS)))
        for valid, good, bad in checks:
            for value in good:
                self.assertTrue(valid(value), value)
            for value in (*bad, True, False, Number(1), 1.0, None, "1"):
                self.assertFalse(valid(value), value)
    def test_entry_codec_every_malformed_case_and_detachment(self):
        for kind, value in (("put", "1"), ("del", None)):
            wire = entry(kind=kind, value=value)
            self.assertEqual(list(wire), ["key", "seq", "kind", "value"])
            decoded = contract.decode_entry(wire)
            self.assertEqual(decoded, contract.Entry("a", 1, kind, value))
            self.assertIs(type(decoded), contract.Entry)
            wire["key"] = "z"
            self.assertEqual(decoded.key, "a")
        base = entry()
        malformed = [None, [], Dict(base), {**base, "extra": 1}, {**base, "key": Text("a")},
                     {**base, "key": "A"}, {**base, "seq": True}, {**base, "seq": Number(1)},
                     {**base, "seq": 0}, {**base, "kind": Text("put")}, {**base, "kind": "bad"},
                     {**base, "value": Text("1")}, {**base, "value": None}, entry(kind="del", value=None) | {"value": "1"}]
        malformed += [{key: value for key, value in base.items() if key != missing} for missing in base]
        for value in malformed:
            with self.subTest(entry=value):
                refused(self, "malformed_entry", contract.decode_entry, value)
        args = ((Text("a"), 1, "put", "1"), ("A", 1, "put", "1"), ("a", True, "put", "1"),
                ("a", Number(1), "put", "1"), ("a", 0, "put", "1"), ("a", 1, Text("put"), "1"),
                ("a", 1, "bad", "1"), ("a", 1, "put", Text("1")), ("a", 1, "put", None),
                ("a", 1, "del", "1"))
        invalid(self, [(contract.encode_entry, row) for row in args])
    def test_table_digest_codec_malformed_order_and_detachment(self):
        entries = [entry(), entry("b", 2, value="2")]
        body = {"flush": 3, "level": 2, "entries": entries}
        self.assertEqual(contract.table_digest(3, 2, tuple(entries)), digest(body))
        wire = contract.encode_table(3, 2, entries)
        entries[0]["value"] = "changed"
        self.assertEqual(wire["entries"][0]["value"], "1")
        decoded = contract.decode_table(wire)
        self.assertIs(type(decoded.entries), tuple)
        self.assertIs(type(decoded.entries[0]), contract.Entry)
        wire["entries"][0]["value"] = "again"
        self.assertEqual(decoded.entries[0].value, "1")
        base = table()
        unsorted, duplicate = [entry("b"), entry("a")], [entry(), entry()]
        malformed = [None, [], Dict(base), {**base, "extra": 1}, {**base, "flush": True},
                     {**base, "level": Number(0)}, {**base, "level": 4}, {**base, "entries": ()},
                     {**base, "entries": List(base["entries"])}, {**base, "entries": []},
                     {**base, "entries": [Dict(entry())]}, {**base, "digest": Text(base["digest"])},
                     {**base, "digest": "0" * 64},
                     {**base, "entries": unsorted, "digest": contract.table_digest(1, 0, unsorted)},
                     {**base, "entries": duplicate, "digest": contract.table_digest(1, 0, duplicate)}]
        malformed += [{key: value for key, value in base.items() if key != missing} for missing in base]
        for value in malformed:
            with self.subTest(table=value):
                refused(self, "malformed_table", contract.decode_table, value)
        args = ((True, 0, [entry()]), (1, Number(0), [entry()]), (1, 4, [entry()]), (1, 0, None),
                (1, 0, []), (1, 0, [Dict(entry())]), (1, 0, [entry("b"), entry("a")]),
                (1, 0, [entry(str(index)) for index in range(contract.MAX_TABLE + 1)]))
        invalid(self, [(contract.encode_table, row) for row in args])
        invalid(self, [(contract.table_digest, row) for row in args[:4]])
    def test_batch_codec_malformed_sequences_levels_and_detachment(self):
        tables = [table(), table(2, entries=[entry("b", 2)])]
        wire = contract.encode_batch(0, 2, tuple(tables))
        tables[0]["entries"][0]["value"] = "changed"
        self.assertEqual(wire["tables"][0]["entries"][0]["value"], "1")
        decoded = contract.decode_batch(wire)
        self.assertEqual((decoded.base, decoded.head), (0, 2))
        self.assertIs(type(decoded.tables), tuple)
        self.assertIs(type(decoded.tables[0].entries), tuple)
        wire["tables"][0]["digest"] = "0" * 64
        self.assertNotEqual(decoded.tables[0].digest, "0" * 64)
        base = contract.encode_batch(0, 2, [table(), table(2)])
        malformed = [None, [], Dict(base), {**base, "extra": 1}, {**base, "base": True},
                     {**base, "head": Number(2)}, {**base, "base": 3}, {**base, "tables": ()},
                     {**base, "tables": List(base["tables"])}, {**base, "base": 1},
                     contract.encode_batch(0, 1, [table()]) | {"head": 0},
                     contract.encode_batch(0, 2, [table(), table(2)]) | {"head": 3, "tables": [table(), table(3)]},
                     contract.encode_batch(0, 3, [table(2), table(3)]) | {"head": 2},
                     contract.encode_batch(0, 2, [table(), table(2)]) | {"tables": [table(2), table()]},
                     contract.encode_batch(0, 1, [table()]) | {"tables": [table(level=1)]}]
        malformed += [{key: value for key, value in base.items() if key != missing} for missing in base]
        for value in malformed:
            with self.subTest(batch=value):
                refused(self, "malformed_batch", contract.decode_batch, value)
        args = ((-1, 0, []), (0, True, []), (2, 1, []), (0, 0, None), (1, 2, [table()]),
                (0, 1, [table(2)]), (0, 2, [table(), table(3)]), (0, 1, [table(level=1)]),
                (0, contract.MAX_BATCH, [table(index + 1) for index in range(contract.MAX_BATCH + 1)]))
        invalid(self, [(contract.encode_batch, row) for row in args])
    def test_checkpoint_and_state_digest_formulas_malformed_and_order(self):
        entries = [entry(), entry("b", 2, value="2")]
        self.assertEqual(contract.checkpoint_digest(7, tuple(entries)), digest({"position": 7, "entries": entries}))
        wire = contract.encode_checkpoint(7, entries)
        entries[0]["value"] = "changed"
        self.assertEqual(wire["entries"][0]["value"], "1")
        decoded = contract.decode_checkpoint(wire)
        self.assertIs(type(decoded.entries), tuple)
        wire["entries"][0]["value"] = "again"
        self.assertEqual(decoded.entries[0].value, "1")
        base = contract.encode_checkpoint(1, [entry()])
        unsorted = [entry("b"), entry("a")]
        malformed = [None, [], Dict(base), {**base, "extra": 1}, {**base, "position": True},
                     {**base, "position": Number(1)}, {**base, "entries": ()}, {**base, "entries": List(base["entries"])},
                     {**base, "entries": [entry("a", 1, "del", None)]}, {**base, "digest": Text(base["digest"])},
                     {**base, "digest": "0" * 64}, contract.encode_checkpoint(0, []) | {"entries": [entry()]},
                     {"position": 2, "entries": unsorted, "digest": contract.checkpoint_digest(2, unsorted)}]
        for value in malformed:
            with self.subTest(checkpoint=value):
                refused(self, "malformed_checkpoint", contract.decode_checkpoint, value)
        invalid(self, [(contract.encode_checkpoint, args) for args in ((-1, []), (True, []), (0, None),
                       (0, [entry()]), (1, [entry("a", 1, "del", None)]), (1, [entry("b"), entry("a")]))])
        view = {"z": "2", "a": "1"}
        self.assertEqual(contract.state_digest(7, view), digest({"position": 7, "view": view}))
        invalid(self, [(contract.state_digest, args) for args in ((-1, view), (True, view), (Number(1), view),
                       (1, Dict(view)), (1, {"A": "1"}), (1, {"a": Text("1")}), (1, {"a": None}))])
    def test_merge_conflicts_duplicates_drop_order_bounds_overlaps_classify(self):
        old, equal = contract.decode_entry(entry()), contract.decode_entry(entry())
        newer = contract.decode_entry(entry("a", 2, value="new"))
        deleted = contract.decode_entry(entry("b", 3, "del", None))
        other = contract.decode_entry(entry("c", 2, value="3"))
        merged = contract.merge(([other, old], (newer, equal, deleted)), False)
        self.assertEqual(merged, (newer, deleted, other))
        self.assertEqual(contract.merge(([old], [equal]), False), (old,))
        self.assertEqual(contract.merge(([old, deleted, other], [newer]), True), (newer, other))
        conflict = contract.decode_entry(entry("a", 1, value="different"))
        refused(self, "conflict", contract.merge, ([old], [conflict]), False)
        invalid(self, [(contract.merge, args) for args in ((Dict([]), False), ([List([old])], False),
                       ([[entry()]], False), ([], 1), ([], Number(0)), ([old], False),
                       ([old] * (contract.MAX_MERGE + 1), False))])
        self.assertTrue(contract.overlaps("a", "c", "c", "d"))
        self.assertFalse(contract.overlaps("a", "b", "c", "d"))
        invalid(self, [(contract.overlaps, args) for args in (("b", "a", "a", "c"), ("a", "c", "d", "c"),
                       (Text("a"), "c", "c", "d"), ("a", "c", "c", 1))])
        self.assertEqual((contract.classify(2, 1), contract.classify(2, 2), contract.classify(2, 3)),
                         ("stale", "stale", "next"))
        refused(self, "gap", contract.classify, 2, 4)
        invalid(self, [(contract.classify, args) for args in ((-1, 1), (True, 1), (Number(1), 1),
                       (1, 0), (1, True), (1, Number(1)))])
class TreeTest(unittest.TestCase):
    def test_constructor_memtable_capacity_put_delete_and_flush(self):
        invalid(self, [(tree.LsmTree, args) for args in ((0,), (contract.MAX_TABLE + 1,), (True,), (Number(1),),
                       (1, 0), (1, contract.MAX_LOG + 1), (1, True), (1, Number(1)))])
        target = tree.LsmTree(memtable=2)
        self.assertEqual(target.snapshot(), {"seq": 0, "head": 0, "base": 0, "retained": 0, "memtable": 0})
        self.assertEqual((target.checkpoint(), target.scan(), target.flush()), (None, {}, None))
        self.assertEqual(target.put("a", "1"), entry())
        self.assertEqual(target.put("b", "2"), entry("b", 2, value="2"))
        before = target.snapshot()
        refused(self, "capacity", target.put, "c", "3")
        self.assertEqual(target.snapshot(), before)
        self.assertEqual(target.put("a", "new")["seq"], 3)
        first = target.flush()
        self.assertEqual(first, contract.encode_table(1, 0, [entry("a", 3, value="new"), entry("b", 2, value="2")]))
        self.assertEqual(target.delete("a"), entry("a", 4, "del", None))
        self.assertIsNone(target.get("a"))
        self.assertEqual(target.put("c", "3")["seq"], 5)
        self.assertEqual(target.flush(), contract.encode_table(2, 0, [entry("a", 4, "del", None), entry("c", 5, value="3")]))
        self.assertEqual(target.scan(), {"b": "2", "c": "3"})
        empty = tree.LsmTree()
        self.assertEqual(empty.delete("missing"), entry("missing", 1, "del", None))
    def test_read_paging_trim_checkpoint_get_scan_snapshot_and_detachment(self):
        target = tree.LsmTree(memtable=1, capacity=4)
        for key in ("c", "a", "b"):
            target.put(key, key)
            target.flush()
        self.assertEqual(target.read(0, 2)["tables"], target.read(0)["tables"][:2])
        self.assertEqual(target.read(9)["tables"], [])
        page = target.read(0, 1)
        page["tables"][0]["entries"][0]["value"] = "bad"
        self.assertEqual(target.get("c"), "c")
        invalid(self, [(target.read, args) for args in ((-1, 1), (True, 1), (Number(0), 1),
                       (0, 0), (0, contract.MAX_BATCH + 1), (0, True), (0, Number(1)))])
        target.put("a", "new")
        self.assertEqual(target.get("a"), "new")
        target.flush()
        target.trim(2)
        refused(self, "compacted", target.read, 1)
        refused(self, "compacted", target.trim, 2)
        self.assertEqual(target.checkpoint()["position"], 2)
        self.assertEqual(target.get("c"), "c")
        target.delete("c")
        self.assertIsNone(target.get("c"))
        view = target.scan()
        view["a"] = "bad"
        self.assertNotEqual(target.scan().get("a"), "bad")
        saved = target.checkpoint()
        saved["entries"].clear()
        self.assertTrue(target.checkpoint()["entries"])
        self.assertEqual(list(target.scan()), sorted(target.scan()))
        invalid(self, [(target.get, (value,)) for value in ("A", Text("a"), None, 1)])
        invalid(self, [(target.trim, (value,)) for value in (-1, True, Number(1), 9)])
    def test_trim_capacity_and_flush_capacity_leave_state(self):
        target = tree.LsmTree(memtable=contract.MAX_TABLE)
        for index in range(contract.MAX_KEYS + 1):
            target.put(f"k{index:05d}", "v")
            if target.snapshot()["memtable"] == contract.MAX_TABLE:
                target.flush()
        if target.snapshot()["memtable"]:
            target.flush()
        before = target.snapshot()
        refused(self, "capacity", target.trim, before["head"])
        self.assertEqual(target.snapshot(), before)
        small = tree.LsmTree(memtable=1, capacity=1)
        small.put("a", "1")
        small.flush()
        small.put("b", "2")
        before = small.snapshot()
        refused(self, "capacity", small.flush)
        self.assertEqual(small.snapshot(), before)
class CompactorTest(unittest.TestCase):
    def test_constructor_ingest_stale_gap_malformed_level_and_capacity(self):
        invalid(self, [(compactor.Compactor, args) for args in ((0,), (contract.MAX_BATCH + 1,), (True,), (Number(1),),
                       (1, 0), (1, contract.MAX_TABLE + 1), (1, 1, 0), (1, 1, contract.MAX_TRIGGER + 1),
                       (1, 1, 1, 1), (1, 1, 1, contract.MAX_FANOUT + 1))])
        target = compactor.Compactor()
        self.assertIsNone(target.step())
        self.assertEqual(target.compact(), 0)
        self.assertEqual(target.snapshot(), {"position": 0, "generation": 0, "ingested": 0, "skipped": 0,
                         "compactions": 0, "dropped": 0, "tables": 0})
        self.assertTrue(target.ingest(table()))
        self.assertFalse(target.ingest(table()))
        before = (target.levels(), target.snapshot(), target.digest(), target.export())
        refused(self, "gap", target.ingest, table(3))
        refused(self, "malformed_table", target.ingest, {})
        refused(self, "malformed_table", target.ingest, table(2, level=1))
        self.assertEqual((target.levels(), target.snapshot(), target.digest(), target.export()), before)
        full = compactor.Compactor()
        for flush in range(1, contract.MAX_TABLES + 1):
            self.assertTrue(full.ingest(table(flush)))
        before = (full.levels(), full.snapshot())
        refused(self, "capacity", full.ingest, table(contract.MAX_TABLES + 1))
        self.assertEqual((full.levels(), full.snapshot()), before)
    def test_tail_atomic_capacity_malformed_reset_and_source_exception(self):
        target = compactor.Compactor(batch=2)
        self.assertTrue(target.ingest(table()))
        before = (target.levels(), target.snapshot(), target.digest(), target.export())
        refused(self, "malformed_batch", target.tail, QueueSource([{}]))
        refused(self, "reset", target.tail, QueueSource([contract.encode_batch(0, 0, [])]))
        with self.assertRaisesRegex(LookupError, "read"):
            target.tail(QueueSource([LookupError("read")]))
        self.assertEqual((target.levels(), target.snapshot(), target.digest(), target.export()), before)
        source = QueueSource([contract.encode_batch(1, 2, [table(2)])])
        self.assertEqual(target.tail(source), 1)
        self.assertEqual(source.calls, [(1, 2)])
        full = compactor.Compactor(batch=2, table_size=1)
        saved = contract.encode_checkpoint(1, [entry(f"k{index:05d}", index + 1) for index in range(contract.MAX_TABLES - 1)])
        full.rebuild(QueueSource([contract.encode_batch(1, 1, [])], saved))
        before = (full.levels(), full.snapshot())
        batch = contract.encode_batch(1, 3, [table(2), table(3)])
        refused(self, "capacity", full.tail, QueueSource([batch]))
        self.assertEqual((full.levels(), full.snapshot()), before)
    def test_sync_paging_bound_compacted_reset_and_rebuild(self):
        source = QueueSource([contract.encode_batch(0, 1, [])] * contract.MAX_PAGES)
        target = compactor.Compactor()
        refused(self, "capacity", target.sync, source)
        self.assertEqual(len(source.calls), contract.MAX_PAGES)
        for code in ("compacted", "reset"):
            source = QueueSource([ContractError(code), contract.encode_batch(0, 1, [table()])])
            target = compactor.Compactor()
            self.assertEqual(target.sync(source), {"position": 1, "generation": 1, "rebuilt": True})
            self.assertEqual(target.scan(), {"a": "1"})
        paged = QueueSource([contract.encode_batch(0, 2, [table()]), contract.encode_batch(1, 2, [table(2)])])
        target = compactor.Compactor(batch=1)
        self.assertEqual(target.sync(paged), {"position": 2, "generation": 0, "rebuilt": False})
        self.assertEqual(paged.calls, [(0, 1), (1, 1)])
    def test_rebuild_checkpoint_split_and_atomic_fault(self):
        saved = contract.encode_checkpoint(1, [entry(), entry("b", 2, value="2")])
        target = compactor.Compactor(batch=1, table_size=1)
        target.ingest(table(entries=[entry("old")]))
        before = (target.levels(), target.snapshot(), target.digest(), target.export())
        source = QueueSource([contract.encode_batch(1, 3, [table(2)]), LookupError("midway")], saved)
        with self.assertRaisesRegex(LookupError, "midway"):
            target.rebuild(source)
        self.assertEqual((target.levels(), target.snapshot(), target.digest(), target.export()), before)
        source = QueueSource([contract.encode_batch(1, 2, [table(2, entries=[entry("c", 3, value="3")])])], saved)
        self.assertEqual(target.rebuild(source), 2)
        self.assertEqual(target.shape(), [1, 0, 0, 2])
        self.assertEqual(target.scan(), {"a": "1", "b": "2", "c": "3"})
        self.assertEqual(target.snapshot()["generation"], 1)
        assert_levels(self, target)
    def test_compact_stops_at_max_steps_with_capacity(self):
        source = tree.LsmTree(memtable=contract.MAX_TABLE)
        for index in range(320): source.put(f"k{index:03d}", "v"); index % 64 == 63 and source.flush()
        target = compactor.Compactor(batch=contract.MAX_BATCH, table_size=1, trigger=5, fanout=2); target.sync(source)
        refused(self, "capacity", target.compact); self.assertEqual(target.snapshot()["compactions"], contract.MAX_STEPS)
        refused(self, "capacity", target.compact); self.assertLess(target.compact(), contract.MAX_STEPS)
        self.assertEqual(target.scan(), source.scan()); assert_levels(self, target)
    def test_spec_worked_example_verbatim_and_reset_backfill(self):
        source = tree.LsmTree(memtable=2)
        self.assertEqual(source.put("a", "1"), entry())
        self.assertEqual(source.put("b", "2"), entry("b", 2, value="2"))
        refused(self, "capacity", source.put, "c", "3")
        self.assertEqual(source.flush(), contract.encode_table(1, 0, [entry(), entry("b", 2, value="2")]))
        self.assertEqual(source.delete("a"), entry("a", 3, "del", None))
        self.assertEqual(source.put("c", "3"), entry("c", 4, value="3"))
        self.assertEqual(source.flush()["flush"], 2)
        target = compactor.Compactor(batch=1, table_size=1, trigger=2, fanout=2)
        self.assertEqual(target.sync(source), {"position": 2, "generation": 0, "rebuilt": False})
        self.assertEqual(target.compact(), 1)
        self.assertEqual(target.shape(), [0, 2, 0, 0])
        self.assertEqual(target.snapshot()["dropped"], 2)
        self.assertIsNone(target.get("a"))
        self.assertEqual(target.scan(), {"b": "2", "c": "3"})
        self.assertEqual(target.scan(), source.scan())
        self.assertEqual(target.digest(), contract.state_digest(2, source.scan()))
        source.trim(1)
        self.assertEqual([row["key"] for row in source.checkpoint()["entries"]], ["a", "b"])
        fresh = compactor.Compactor()
        self.assertEqual(fresh.sync(source), {"position": 2, "generation": 1, "rebuilt": True})
        self.assertIsNone(fresh.get("a"))
        target.reset()
        self.assertEqual((target.scan(), target.snapshot()["position"], target.snapshot()["generation"]), ({}, 0, 1))
        self.assertEqual(target.sync(source), {"position": 2, "generation": 2, "rebuilt": True})
        self.assertEqual(target.scan(), source.scan())
    def test_step_level_budget_tombstone_overlap_split_and_counts(self):
        target = compactor.Compactor(table_size=1, trigger=2, fanout=2)
        target.ingest(table(entries=[entry(), entry("b", 2, value="2")]))
        target.ingest(table(2, entries=[entry("c", 3, value="3")]))
        self.assertEqual(target.step(), {"level": 1, "inputs": 2, "outputs": 3, "dropped": 0})
        self.assertTrue(all(row["flush"] == 2 and len(row["entries"]) == 1 for row in target.levels()[1]))
        self.assertEqual(target.step(), {"level": 2, "inputs": 1, "outputs": 1, "dropped": 0})
        self.assertEqual(target.shape(), [0, 2, 1, 0])
        target.ingest(table(3, entries=[entry("a", 4, "del", None)]))
        target.ingest(table(4, entries=[entry("d", 5, value="5")]))
        result = target.step()
        self.assertEqual(result["level"], 1)
        self.assertTrue(any(row["kind"] == "del" and row["key"] == "a"
                            for wire in target.levels()[1] for row in wire["entries"]))
        self.assertIsNone(target.get("a"))
        self.assertNotIn("a", target.scan())
        assert_levels(self, target)
        empty = compactor.Compactor(trigger=1)
        empty.ingest(table(entries=[entry("a", 1, "del", None)]))
        self.assertEqual(empty.step()["dropped"], 1)
        self.assertEqual(empty.scan(), {})
    def test_get_scan_digest_export_levels_shape_snapshot_detachment(self):
        target = compactor.Compactor(table_size=1, trigger=2)
        target.ingest(table(entries=[entry("a", 2, value="2"), entry("z", 1, value="old")]))
        target.ingest(table(2, entries=[entry("z", 3, value="new")]))
        self.assertEqual(target.get("z"), "new")
        self.assertEqual(list(target.scan()), ["a", "z"])
        self.assertEqual(target.digest(), contract.state_digest(2, target.scan()))
        self.assertEqual(target.export(), contract.encode_checkpoint(2, [entry("a", 2, value="2"), entry("z", 3, value="new")]))
        self.assertEqual(target.compact(), 1)
        levels = target.levels()
        levels[1][0]["entries"].clear()
        self.assertTrue(target.levels()[1][0]["entries"])
        exported = target.export()
        exported["entries"].clear()
        self.assertTrue(target.export()["entries"])
        view = target.scan()
        view.clear()
        self.assertEqual(target.scan(), {"a": "2", "z": "new"})
        self.assertEqual(target.shape(), [len(rows) for rows in target.levels()])
        self.assertEqual(target.snapshot()["tables"], sum(target.shape()))
        invalid(self, [(target.get, (value,)) for value in ("A", Text("a"), None, 1)])
        assert_levels(self, target)
class CompactionSimulation:
    def __init__(self, seed):
        self.rng = random.Random(seed)
        self.tree = tree.LsmTree(memtable=6, capacity=16)
        self.model, self.deleted, self.serial = {}, set(), 0
        self.flushed, self.flushed_deleted = {}, set()
        self.targets = [compactor.Compactor(batch=1, table_size=2, trigger=2, fanout=2),
                        compactor.Compactor(batch=3, table_size=3, trigger=4, fanout=3)]
    def operate(self, step):
        operation = self.rng.choice(("put", "delete", "flush", "trim", "sync", "compact", "reset"))
        key = f"k{self.rng.randrange(12)}"
        current = self.tree.snapshot()
        if operation == "put":
            self.serial += 1
            self.tree.put(key, str(self.serial))
            self.model[key] = str(self.serial)
            self.deleted.discard(key)
        elif operation == "delete":
            self.tree.delete(key)
            self.model.pop(key, None)
            self.deleted.add(key)
        elif operation == "flush":
            if current["retained"] == 16 and current["memtable"]:
                self.tree.trim(current["head"])
            self.tree.flush()
            self.flushed, self.flushed_deleted = dict(self.model), set(self.deleted)
        elif operation == "trim" and current["head"] > current["base"]:
            self.tree.trim(self.rng.randrange(current["base"] + 1, current["head"] + 1))
        elif operation == "compact":
            self.targets[step % 2].compact()
        elif operation == "reset":
            self.targets[step % 2].reset()
        for target in self.targets:
            target.sync(self.tree)
        return operation
    def verify(self, operation):
        if self.tree.snapshot()["memtable"] == 0:
            self.assert_model(self.flushed)
        for target in self.targets:
            assert target.scan() == self.flushed
            assert target.digest() == contract.state_digest(self.tree.snapshot()["head"], self.flushed)
            assert target.export() == contract.encode_checkpoint(target.snapshot()["position"],
                    [entry(key, self.newest_seq(key), value=value) for key, value in sorted(self.flushed.items())])
            for key in self.flushed_deleted:
                assert key not in target.scan()
            assert_levels(self.case, target)
        assert self.targets[0].scan() == self.targets[1].scan()
        assert self.targets[0].digest() == self.targets[1].digest()
    def newest_seq(self, key):
        for flush in range(self.tree.snapshot()["head"], self.tree.snapshot()["base"], -1):
            batch = self.tree.read(flush - 1, 1)
            for wire in reversed(batch["tables"]):
                for row in reversed(wire["entries"]):
                    if row["key"] == key:
                        return row["seq"]
        saved = self.tree.checkpoint()
        if saved:
            for row in saved["entries"]:
                if row["key"] == key:
                    return row["seq"]
        raise AssertionError(key)
    def assert_model(self, view):
        assert view == self.model
    def run(self, case):
        self.case = case
        for step in range(40):
            operation = self.operate(step)
            self.verify(operation)
            if step % 10 == 9:
                fresh = compactor.Compactor(batch=2, table_size=1, trigger=3)
                fresh.sync(self.tree)
                assert fresh.scan() == self.targets[0].scan()
                assert fresh.digest() == self.targets[0].digest()
class SimulationTest(unittest.TestCase):
    def test_seeded_random_workloads_and_parameterisation_invariants(self):
        for seed in (0, 1, 7, 19):
            with self.subTest(seed=seed):
                CompactionSimulation(seed).run(self)
if __name__ == "__main__":
    unittest.main()
'''
