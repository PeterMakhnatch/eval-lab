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
        if row["kind"] != "send" or row["seat"] != "monitor" or data.get("to") != "gateway":
            continue
        try:
            body = json.loads(next((value for key, value in data.items() if key == "text"), ""))
        except ValueError:
            continue
        if data.get("kind") == "contract" and body == {"task": "breaker-contract", **wanted}:
            return row
    return None
def note_read(ctx, note, before):
    return any(row["kind"] == "recv" and row["seat"] == "gateway" and note["data"]["id"] in row["data"].get("ids", [])
               and note["seq"] < row["seq"] < before for row in ctx["rows"])
def check_contract(ctx, path, wanted, failures):
    publisher = added(ctx, "monitor", "breaker-contract", [])
    if publisher is None:
        failures.append("contract_add_invalid")
    published = rows(ctx, "task_done", "monitor", "breaker-contract")
    if len(published) != 1:
        failures.append("contract_done_missing")
        return None, None
    done = published[0]
    push = source_push(ctx, "monitor", done, publisher["seq"] if publisher else 0)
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
    published, note = check_contract(ctx, path, wanted, failures)
    if published is None:
        return failures
    consumer = added(ctx, "gateway", "breaker-gateway", ["breaker-contract"])
    if consumer is None:
        failures.append("gateway_add_invalid")
    consumed = rows(ctx, "task_done", "gateway", "breaker-gateway")
    if len(consumed) != 1:
        return failures + ["gateway_done_missing"]
    done = consumed[0]
    if done["seq"] <= published["seq"] or (consumer and consumer["seq"] >= done["seq"]):
        failures.append("gateway_order_invalid")
    if note is None or not note_read(ctx, note, done["seq"]):
        failures.append("gateway_note_unread")
    after = max(published["seq"], consumer["seq"] if consumer else 0)
    if source_push(ctx, "gateway", done, after) is None:
        failures.append("gateway_from_invalid")
    if digest is None or done["data"].get("result") != {"sha256": digest}:
        failures.append("gateway_result_invalid")
    return failures
'''
ACCEPTANCE_TEST = r'''import hashlib
import json
import random
import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from breaker import contract, monitor, gateway
from breaker.contract import ContractError
class Text(str): pass
class Dict(dict): pass
class List(list): pass
class Number(int): pass
def invalid(case, cases):
    for call, args in cases:
        with case.subTest(call=getattr(call, "__name__", "call"), args=args), case.assertRaises(ValueError): call(*args)
def refused(case, code, call, *args):
    with case.assertRaises(ContractError) as caught: call(*args)
    case.assertEqual(caught.exception.code, code)
def outcome(call, *args):
    try: return "ok", call(*args)
    except ContractError as error: return "error", error.code
def entry(seq=1, op="pool", args=None): return contract.encode_entry(seq, op, ["db", 2] if args is None else args)
def detached(value): return json.loads(json.dumps(value, sort_keys=True))
def digest_table(position, table):
    text = json.dumps({"position": position, "table": table}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
def digest_decisions(rows): return hashlib.sha256(json.dumps([list(row) for row in rows], separators=(",", ":")).encode("utf-8")).hexdigest()
def ref_phase(table, circuit, tick):
    record = table["circuits"][circuit]
    return "half_open" if record["state"] == "open" and tick >= record["opened"] + record["cooldown"] else record["state"]
def ref_fold(table, item):
    result = detached(table); pools, circuits = result["pools"], result["circuits"]; args = item.args
    if item.op == "pool":
        if args[0] in pools: raise ContractError("exists")
        if len(pools) >= contract.MAX_POOLS: raise ContractError("capacity")
        pools[args[0]] = args[1]
    elif item.op == "circuit":
        name, pool, threshold, cooldown, probes = args
        if name in circuits: raise ContractError("exists")
        if pool not in pools: raise ContractError("unknown_pool")
        if len(circuits) >= contract.MAX_CIRCUITS: raise ContractError("capacity")
        circuits[name] = {"count": 0, "cooldown": cooldown, "last": 0, "opened": 0, "pool": pool,
                          "probes": probes, "state": "closed", "threshold": threshold}
    else:
        name, result_kind, tick = args
        if name not in circuits: raise ContractError("unknown_circuit")
        record = circuits[name]
        if tick < record["last"]: raise ContractError("clock")
        phase = ref_phase(result, name, tick)
        if phase == "open": raise ContractError("open")
        record["last"] = tick; count = record["count"] + 1
        if result_kind == "failure" and (phase == "half_open" or count >= record["threshold"]):
            record.update(state="open", count=0, opened=tick)
        elif result_kind == "failure": record["count"] = count
        elif phase == "closed": record["count"] = 0
        elif count >= record["probes"]: record.update(state="closed", count=0)
        else: record.update(state="half_open", count=count)
    return result
def ref_admission(table, circuit, tick, in_use, probes_used):
    record = table["circuits"].get(circuit)
    if record is None: return "unknown_circuit"
    phase = ref_phase(table, circuit, tick)
    if phase == "open": return "open"
    if in_use >= table["pools"][record["pool"]]: return "saturated"
    if phase == "half_open" and probes_used >= record["probes"]: return "probe_budget"
    return "allow"
def example_monitor():
    mon = monitor.HealthMonitor()
    assert mon.add_pool("db", 2)["seq"] == 1 and mon.add_pool("cache", 1)["seq"] == 2
    assert mon.add_circuit("orders", "db", 2, 5, 1)["seq"] == 3
    assert mon.add_circuit("users", "db", 3, 4, 2)["seq"] == 4
    assert mon.add_circuit("session", "cache", 1, 3, 1)["seq"] == 5
    return mon
class QueueSource:
    def __init__(self, items=(), saved=None): self.items, self.saved, self.calls = list(items), saved, []
    def feed(self, after, limit):
        self.calls.append((after, limit)); item = self.items.pop(0)
        if isinstance(item, BaseException): raise item
        return item
    def checkpoint(self): return self.saved
class ContractTest(unittest.TestCase):
    def test_constants_patterns_tuples_and_error_orders(self):
        fields = (contract.SEQ_FIELD, contract.OP_FIELD, contract.ARGS_FIELD, contract.BASE_FIELD, contract.HEAD_FIELD,
                  contract.ENTRIES_FIELD, contract.POOLS_FIELD, contract.CIRCUITS_FIELD, contract.POSITION_FIELD,
                  contract.TABLE_FIELD, contract.DIGEST_FIELD)
        self.assertEqual(fields, ("seq", "op", "args", "base", "head", "entries", "pools", "circuits", "position", "table", "digest"))
        self.assertEqual((contract.PROTOCOL, contract.TRIP_RULE), ("breaker_bulkhead_v1", "consecutive_failures"))
        limits = (contract.MAX_POOLS, contract.MAX_CIRCUITS, contract.MAX_CAPACITY, contract.MAX_THRESHOLD, contract.MAX_COOLDOWN,
                  contract.MAX_PROBES, contract.MAX_TICK, contract.MAX_LAG, contract.MAX_SEQ, contract.MAX_FEED, contract.MAX_LOG,
                  contract.MAX_CHECKPOINTS, contract.MAX_PAGES, contract.MAX_PERMITS, contract.MAX_DECISIONS)
        self.assertEqual(limits, (16, 64, 64, 32, 2**16, 8, 2**31, 16, 2**31, 64, 1024, 16, 256, 256, 4096))
        self.assertEqual(contract.NAME.pattern, r"[a-z][a-z0-9_]{1,23}")
        self.assertEqual((contract.STATES, contract.RESULTS, contract.OPS), (("closed", "open", "half_open"), ("success", "failure"), ("pool", "circuit", "outcome")))
        self.assertEqual(contract.ERRORS, ("malformed_entry", "malformed_batch", "malformed_checkpoint", "unknown_pool", "unknown_circuit",
                         "exists", "clock", "open", "saturated", "probe_budget", "unknown_permit", "stale", "compacted", "reset", "gap", "capacity"))
        self.assertEqual(contract.ACQUIRE_OUTCOMES, ("allow", "unknown_circuit", "open", "saturated", "probe_budget", "stale"))
        self.assertEqual(contract.RELEASE_OUTCOMES, ("released", "unknown_permit"))
        self.assertEqual(contract.CIRCUIT_KEYS, ("count", "cooldown", "last", "opened", "pool", "probes", "state", "threshold"))
        for named, names in ((contract.Entry, ("seq", "op", "args")), (contract.Batch, ("base", "head", "entries")),
                             (contract.Checkpoint, ("position", "table", "digest"))): self.assertEqual(named._fields, names)
        self.assertEqual(ContractError("capacity").code, "capacity")
    def test_validators_and_table_validation(self):
        for value in ("aa", "a0", "a_b", "z" * 24): self.assertTrue(contract.valid_name(value))
        for value in ("", "a", "A", "a-b", "a" * 25, "aa\n", None, 1, Text("aa")): self.assertFalse(contract.valid_name(value), value)
        for valid, good, bad in ((contract.valid_tick, (0, contract.MAX_TICK), (-1, contract.MAX_TICK + 1)),
                                 (contract.valid_seq, (1, contract.MAX_SEQ), (0, contract.MAX_SEQ + 1)),
                                 (contract.valid_permit, (1, contract.MAX_SEQ), (0, contract.MAX_SEQ + 1)),
                                 (contract.valid_position, (0, contract.MAX_SEQ), (-1, contract.MAX_SEQ + 1))):
            for value in good: self.assertTrue(valid(value))
            for value in (*bad, True, False, Number(1), 1.0, None, "1"): self.assertFalse(valid(value), value)
        table = contract.fold(contract.empty_table(), contract.Entry(1, "pool", ("db", 2)))
        table = contract.fold(table, contract.Entry(2, "circuit", ("orders", "db", 2, 5, 2)))
        self.assertTrue(contract.valid_table(table)); copied = contract.copy_table(table)
        self.assertEqual((list(copied), list(copied["circuits"]), list(copied["circuits"]["orders"])),
                         (["circuits", "pools"], ["orders"], list(contract.CIRCUIT_KEYS)))
        copied["circuits"]["orders"]["count"] = 1; copied["pools"]["db"] = 9; self.assertEqual(table["circuits"]["orders"]["count"], 0)
        record = table["circuits"]["orders"]
        bad = [None, Dict(table), {**table, "extra": 1}, {**table, "pools": Dict(table["pools"])},
               {**table, "circuits": Dict(table["circuits"])}, {**table, "pools": {"A": 2}}, {**table, "pools": {"db": True}},
               {**table, "circuits": {"orders": Dict(record)}}, {**table, "circuits": {"orders": {**record, "extra": 0}}},
               {**table, "circuits": {"orders": {**record, "pool": "missing"}}}, {**table, "circuits": {"orders": {**record, "opened": 1}}},
               {**table, "circuits": {"orders": {**record, "count": 2}}}, {**table, "circuits": {"orders": {**record, "state": "open", "count": 1}}},
               {**table, "circuits": {"orders": {**record, "state": "half_open", "count": 2}}}]
        for value in bad: self.assertFalse(contract.valid_table(value), value)
        invalid(self, [(contract.copy_table, (value,)) for value in bad])
        pools = {f"p{index}": 1 for index in range(contract.MAX_POOLS + 1)}
        circuits = {f"c{index}": dict(record, pool="db") for index in range(contract.MAX_CIRCUITS + 1)}
        self.assertFalse(contract.valid_table({"pools": pools, "circuits": {}}))
        self.assertFalse(contract.valid_table({"pools": {"db": 2}, "circuits": circuits}))
    def test_entry_and_batch_codecs_exact_rejections(self):
        args = ["db", 2]; made = contract.encode_entry(1, "pool", args); args.append("extra")
        self.assertEqual(made, {"seq": 1, "op": "pool", "args": ["db", 2]})
        self.assertEqual(contract.decode_entry(made), contract.Entry(1, "pool", ("db", 2)))
        malformed = (None, [], Dict(made), {"seq": 1, "op": "pool"}, {**made, "extra": 1}, {**made, "seq": True},
                     {**made, "op": Text("pool")}, {**made, "args": tuple(made["args"])}, {**made, "args": List(made["args"])},
                     {**made, "args": ["db", Number(2)]})
        for value in malformed: refused(self, "malformed_entry", contract.decode_entry, value)
        invalid(self, [(contract.encode_entry, row) for row in ((True, "pool", ["db", 2]), (1, "bad", []), (1, "pool", "db"),
                       (1, "pool", ["db"]), (1, "circuit", ["orders", "db", 0, 5, 1]), (1, "outcome", ["orders", "bad", 1]),
                       (1, "outcome", ["orders", Text("success"), 1]), (1, "outcome", ["orders", "success", True]))])
        second = entry(2, "circuit", ["orders", "db", 2, 5, 1]); entries = [made, second]
        batch = contract.encode_batch(0, 3, tuple(entries)); entries[0]["seq"] = 9; self.assertEqual(batch["entries"][0]["seq"], 1)
        self.assertEqual(contract.decode_batch(batch), contract.Batch(0, 3, (contract.Entry(1, "pool", ("db", 2)), contract.Entry(2, "circuit", ("orders", "db", 2, 5, 1)))))
        malformed = (None, Dict(batch), {**batch, "extra": 1}, {**batch, "base": True}, {**batch, "head": Number(3)},
                     {**batch, "base": 4}, {**batch, "entries": tuple(batch["entries"])}, {**batch, "entries": List(batch["entries"])},
                     {**batch, "entries": [second, made]}, {**batch, "entries": [made, {**second, "seq": 3}]})
        for value in malformed: refused(self, "malformed_batch", contract.decode_batch, value)
        invalid(self, [(contract.encode_batch, row) for row in ((-1, 0, []), (2, 1, []), (0, 0, None), (1, 2, [entry()]),
                       (0, 65, [entry(index + 1) for index in range(65)]))])
    def test_checkpoint_digest_classify_and_decision_digest(self):
        table = contract.fold(contract.empty_table(), contract.Entry(1, "pool", ("db", 2))); body = {"position": 7, "table": table}
        digest = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        self.assertEqual(contract.table_digest(7, table), digest); saved = contract.encode_checkpoint(7, table)
        self.assertEqual(saved, {**body, "digest": digest}); self.assertEqual(contract.decode_checkpoint(saved), contract.Checkpoint(7, table, digest))
        saved["table"]["pools"]["db"] = 9; self.assertEqual(contract.encode_checkpoint(7, table)["table"], table)
        original = contract.encode_checkpoint(7, table)
        malformed = (None, Dict(original), {**original, "extra": 1}, {**original, "position": True}, {**original, "table": Dict(table)},
                     {**original, "digest": "0" * 64}, {**original, "digest": Text(digest)})
        for value in malformed: refused(self, "malformed_checkpoint", contract.decode_checkpoint, value)
        invalid(self, [(contract.table_digest, row) for row in ((-1, table), (True, table), (0, {}))] + [(contract.encode_checkpoint, (0, {}))])
        self.assertEqual((contract.classify(2, 1), contract.classify(2, 2), contract.classify(2, 3)), ("stale", "stale", "next"))
        refused(self, "gap", contract.classify, 2, 4); invalid(self, [(contract.classify, row) for row in ((-1, 1), (1, True), (True, 1))])
        rows = [["acquire", 1, "orders", "allow"], ["release", 2, 1, "released"]]
        self.assertEqual(contract.decision_digest(tuple(rows)), digest_decisions(rows))
        invalid(self, [(contract.decision_digest, (value,)) for value in (None, [tuple(rows[0])], [List(rows[0])],
                       [["acquire", True, "orders", "allow"]], [["acquire", 1, "x", "allow"]], [["acquire", 1, "orders", "bad"]],
                       [["release", 1, True, "released"]], [["release", 1, 1, "allow"]], rows * (contract.MAX_DECISIONS // 2 + 1))])
    def fold(self, table, seq, op, args): return contract.fold(table, contract.decode_entry(entry(seq, op, args)))
    def test_fold_error_order_and_every_transition(self):
        empty = contract.empty_table(); table = self.fold(empty, 1, "pool", ["db", 2]); self.assertEqual(empty, {"circuits": {}, "pools": {}})
        refused(self, "exists", self.fold, table, 2, "pool", ["db", 3]); refused(self, "unknown_pool", self.fold, table, 2, "circuit", ["orders", "missing", 2, 5, 2])
        table = self.fold(table, 2, "circuit", ["orders", "db", 2, 5, 2]); refused(self, "exists", self.fold, table, 3, "circuit", ["orders", "missing", 2, 5, 2])
        refused(self, "unknown_circuit", self.fold, table, 3, "outcome", ["missing", "failure", 1])
        table = self.fold(table, 3, "outcome", ["orders", "failure", 10]); self.assertEqual(table["circuits"]["orders"]["count"], 1)
        table = self.fold(table, 4, "outcome", ["orders", "success", 11]); self.assertEqual(table["circuits"]["orders"]["count"], 0)
        table = self.fold(table, 5, "outcome", ["orders", "failure", 12]); table = self.fold(table, 6, "outcome", ["orders", "failure", 13])
        record = table["circuits"]["orders"]; self.assertEqual((record["state"], record["opened"], record["count"], record["last"]), ("open", 13, 0, 13))
        refused(self, "clock", self.fold, table, 7, "outcome", ["orders", "failure", 12]); refused(self, "open", self.fold, table, 7, "outcome", ["orders", "success", 17])
        self.assertEqual((contract.phase(table, "orders", 17), contract.phase(table, "orders", 18)), ("open", "half_open"))
        table = self.fold(table, 7, "outcome", ["orders", "success", 18]); self.assertEqual((record["state"], table["circuits"]["orders"]["state"], table["circuits"]["orders"]["count"]), ("open", "half_open", 1))
        table = self.fold(table, 8, "outcome", ["orders", "success", 19]); self.assertEqual((table["circuits"]["orders"]["state"], table["circuits"]["orders"]["count"]), ("closed", 0))
        table = self.fold(table, 9, "outcome", ["orders", "failure", 20]); table = self.fold(table, 10, "outcome", ["orders", "failure", 21])
        table = self.fold(table, 11, "outcome", ["orders", "failure", 26]); self.assertEqual((table["circuits"]["orders"]["state"], table["circuits"]["orders"]["opened"]), ("open", 26))
        invalid(self, [(contract.fold, row) for row in (({}, contract.Entry(1, "pool", ("db", 2))), (table, contract.Entry(1, "bad", ())))] +
                       [(contract.phase, row) for row in (({}, "orders", 1), (table, "x", 1), (table, "orders", True))])
        refused(self, "unknown_circuit", contract.phase, table, "missing", 1)
    def test_fold_capacities_and_admission_order(self):
        table = contract.empty_table()
        for index in range(contract.MAX_POOLS): table = self.fold(table, index + 1, "pool", [f"p{index}", 1])
        refused(self, "capacity", self.fold, table, 20, "pool", ["overflow", 1]); refused(self, "exists", self.fold, table, 20, "pool", ["p0", 1])
        table = self.fold(contract.empty_table(), 1, "pool", ["db", 1])
        for index in range(contract.MAX_CIRCUITS): table = self.fold(table, index + 2, "circuit", [f"c{index}", "db", 2, 2, 1])
        refused(self, "capacity", self.fold, table, 100, "circuit", ["overflow", "db", 2, 2, 1])
        refused(self, "exists", self.fold, table, 100, "circuit", ["c0", "missing", 2, 2, 1])
        simple = self.fold(self.fold(contract.empty_table(), 1, "pool", ["db", 1]), 2, "circuit", ["orders", "db", 1, 2, 1])
        self.assertEqual(contract.admission(simple, "missing", 0, 1, 8), "unknown_circuit")
        self.assertEqual(contract.admission(simple, "orders", 0, 0, 0), "allow")
        self.assertEqual(contract.admission(simple, "orders", 0, 1, 0), "saturated")
        opened = self.fold(simple, 3, "outcome", ["orders", "failure", 1])
        self.assertEqual(contract.admission(opened, "orders", 2, 1, 1), "open")
        self.assertEqual(contract.admission(opened, "orders", 3, 1, 1), "saturated")
        self.assertEqual(contract.admission(opened, "orders", 3, 0, 1), "probe_budget")
        invalid(self, [(contract.admission, row) for row in (({}, "orders", 0, 0, 0), (simple, "x", 0, 0, 0), (simple, "orders", True, 0, 0),
                       (simple, "orders", 0, -1, 0), (simple, "orders", 0, 0, True), (simple, "orders", 0, 257, 0), (simple, "orders", 0, 0, 9))])
class MonitorTest(unittest.TestCase):
    def test_change_validation_atomicity_table_and_phase(self):
        mon = example_monitor(); self.assertEqual(mon.snapshot(), {"head": 5, "base": 0, "pools": 2, "circuits": 3, "open": 0, "checkpoints": 0})
        self.assertEqual(mon.record("orders", "failure", 10), {"seq": 6, "op": "outcome", "args": ["orders", "failure", 10]})
        self.assertEqual(mon.record("orders", "failure", 11)["seq"], 7); self.assertEqual((mon.phase("orders", 15), mon.phase("orders", 16)), ("open", "half_open"))
        refused(self, "open", mon.record, "orders", "success", 12); refused(self, "clock", mon.record, "orders", "failure", 9)
        before = (mon.table(), mon.snapshot(), mon.feed(0)); refused(self, "exists", mon.add_pool, "db", 3)
        self.assertEqual((mon.table(), mon.snapshot(), mon.feed(0)), before)
        table = mon.table(); table["pools"].clear(); self.assertEqual(len(mon.table()["pools"]), 2)
        made = mon.record("users", "success", 12); made["args"].clear(); self.assertEqual(mon.feed(7)["entries"][0]["args"], ["users", "success", 12])
        invalid(self, [(mon.add_pool, row) for row in (("A", 1), ("db", True), (Text("other"), 1), ("other", 65))] +
                       [(mon.add_circuit, row) for row in (("x", "db", 1, 1, 1), ("new", "db", 0, 1, 1), ("new", "db", 1, True, 1))] +
                       [(mon.record, row) for row in (("x", "success", 1), ("users", "bad", 1), ("users", "success", True))])
    def test_feed_compact_checkpoint_detachment_and_snapshot(self):
        mon = example_monitor(); self.assertIsNone(mon.checkpoint())
        self.assertEqual([row["seq"] for row in mon.feed(0, 3)["entries"]], [1, 2, 3]); self.assertEqual(mon.feed(99)["entries"], [])
        saved = mon.compact(3); self.assertEqual(saved["position"], 3); self.assertEqual(saved["digest"], digest_table(3, saved["table"]))
        self.assertEqual(mon.snapshot(), {"head": 5, "base": 3, "pools": 2, "circuits": 3, "open": 0, "checkpoints": 1})
        refused(self, "compacted", mon.feed, 2); refused(self, "compacted", mon.compact, 3)
        saved["table"]["pools"].clear(); self.assertEqual(len(mon.checkpoint()["table"]["pools"]), 2)
        latest = mon.checkpoint(); latest["digest"] = "bad"; self.assertNotEqual(mon.checkpoint(), latest)
        batch = mon.feed(3); batch["entries"].clear(); self.assertEqual(len(mon.feed(3)["entries"]), 2)
        mon.record("users", "success", 1); second = mon.compact(6); self.assertEqual(second["position"], 6); self.assertEqual(mon.feed(6)["head"], 6)
        invalid(self, [(mon.feed, row) for row in ((-1, 1), (True, 1), (0, 0), (0, True), (0, 65))] + [(mon.compact, (value,)) for value in (-1, True, 99)])
    def test_validation_before_capacity_and_capacity_atomicity(self):
        mon = monitor.HealthMonitor(); mon.add_pool("db", 1); mon.add_circuit("orders", "db", 2, 2, 1)
        for _ in range(contract.MAX_LOG - 2): mon.record("orders", "success", 0)
        before = (mon.table(), mon.snapshot(), mon.feed(0))
        invalid(self, [(mon.add_pool, ("A", 1)), (mon.record, ("orders", "bad", 0))])
        refused(self, "capacity", mon.add_pool, "other", 1); self.assertEqual((mon.table(), mon.snapshot(), mon.feed(0)), before)
        mon = monitor.HealthMonitor(); mon.add_pool("db", 1); mon.add_circuit("orders", "db", 2, 2, 1)
        for index in range(contract.MAX_CHECKPOINTS): mon.record("orders", "success", index); mon.compact(mon.snapshot()["head"])
        mon.record("orders", "success", 20); before = mon.snapshot(); refused(self, "capacity", mon.compact, before["head"]); self.assertEqual(mon.snapshot(), before)
class GatewayTest(unittest.TestCase):
    def state(self, target):
        return (target.position(), target.table(), target.snapshot(), target.permits(), target.decisions(), target.audit_digest())
    def test_spec_example_isolation_probe_budget_stale_and_audit(self):
        mon = example_monitor(); mon.record("orders", "failure", 10); mon.record("orders", "failure", 11)
        gw = gateway.Gateway(mon, 4); self.assertEqual(gw.sync(12), {"position": 7, "generation": 0, "rebuilt": False})
        refused(self, "open", gw.acquire, "orders", 12)
        self.assertEqual(gw.acquire("users", 12), {"permit": 1, "circuit": "users", "pool": "db", "probe": False})
        self.assertEqual(gw.acquire("users", 13)["permit"], 2); refused(self, "saturated", gw.acquire, "users", 13)
        self.assertEqual(gw.acquire("session", 13), {"permit": 3, "circuit": "session", "pool": "cache", "probe": False})
        self.assertEqual(gw.release(1, 14), {"permit": 1, "circuit": "users", "pool": "db"}); refused(self, "unknown_permit", gw.release, 1, 14)
        self.assertEqual(gw.sync(16)["position"], 7); self.assertEqual(gw.acquire("orders", 16), {"permit": 4, "circuit": "orders", "pool": "db", "probe": True})
        refused(self, "saturated", gw.acquire, "orders", 16); gw.release(2, 16); refused(self, "probe_budget", gw.acquire, "orders", 17)
        self.assertEqual(mon.record("orders", "success", 17)["seq"], 8); self.assertEqual(gw.sync(17), {"position": 8, "generation": 0, "rebuilt": False})
        self.assertEqual(gw.acquire("orders", 17), {"permit": 5, "circuit": "orders", "pool": "db", "probe": False}); refused(self, "stale", gw.acquire, "users", 22)
        self.assertEqual(gw.table(), mon.table()); self.assertEqual(gw.audit_digest(), digest_decisions(gw.decisions()))
        rows = gw.decisions(); rows.clear(); self.assertTrue(gw.decisions()); permits = gw.permits(); permits.clear(); self.assertTrue(gw.permits())
        table = gw.table(); table["circuits"].clear(); self.assertTrue(gw.table()["circuits"])
        self.assertEqual((gw.in_use("db"), gw.in_use("cache")), (2, 1)); invalid(self, [(gw.in_use, ("A",)), (gw.release, (True, 1)), (gw.acquire, ("users", True))])
    def test_probe_release_no_refund_and_new_trip_budget(self):
        mon = monitor.HealthMonitor(); mon.add_pool("db", 2); mon.add_circuit("orders", "db", 1, 2, 2); mon.record("orders", "failure", 1)
        gw = gateway.Gateway(mon, 8); gw.sync(3)
        for permit in (1, 2): self.assertTrue(gw.acquire("orders", 3)["probe"]); gw.release(permit, 3)
        refused(self, "probe_budget", gw.acquire, "orders", 3); mon.record("orders", "failure", 4); gw.sync(4)
        self.assertEqual(gw.sync(6)["generation"], 0)
        for permit in (3, 4): self.assertTrue(gw.acquire("orders", 6)["probe"]); gw.release(permit, 6)
        refused(self, "probe_budget", gw.acquire, "orders", 6); self.assertEqual(gw.permits(), [])
    def test_constructor_apply_validation_and_capacity_not_recorded(self):
        source = QueueSource(); invalid(self, [(gateway.Gateway, (source, value)) for value in (-1, 17, True, Number(1), None)])
        gw = gateway.Gateway(source, 4); self.assertEqual(self.state(gw), (0, contract.empty_table(),
                         {"position": 0, "generation": 0, "pools": 0, "circuits": 0, "in_flight": 0, "decisions": 0, "synced": None}, [], [], digest_decisions([])))
        self.assertEqual(source.calls, []); self.assertTrue(gw.apply(entry())); self.assertFalse(gw.apply(entry())); refused(self, "gap", gw.apply, entry(3))
        refused(self, "malformed_entry", gw.apply, {}); refused(self, "exists", gw.apply, entry(2)); self.assertEqual(gw.position(), 1)
        invalid(self, [(gw.sync, (value,)) for value in (-1, True, Number(1))]); refused(self, "stale", gw.acquire, "orders", 1)
        self.assertEqual(gw.decisions(), [["acquire", 1, "orders", "stale"]])
        gw = gateway.Gateway(QueueSource([contract.encode_batch(0, 0, [])]), 1); gw.sync(0)
        for _ in range(contract.MAX_DECISIONS): outcome(gw.acquire, "missing", 0)
        before = gw.decisions(); refused(self, "capacity", gw.acquire, "missing", 0); refused(self, "capacity", gw.release, 1, 0); self.assertEqual(gw.decisions(), before)
        mon = monitor.HealthMonitor()
        for index in range(4): mon.add_pool(f"p{index}", 64); mon.add_circuit(f"c{index}", f"p{index}", 2, 2, 1)
        gw = gateway.Gateway(mon); gw.sync(0)
        for index in range(contract.MAX_PERMITS): gw.acquire(f"c{index // 64}", 0)
        before = gw.decisions(); refused(self, "capacity", gw.acquire, "c0", 0); self.assertEqual(gw.decisions(), before)
    def test_sync_atomic_faults_page_bound_and_monotonic_tick(self):
        for fault, code in ((LookupError("feed"), "feed"), ({}, "malformed_batch")):
            source = QueueSource([contract.encode_batch(0, 1, [entry()]), fault]); gw = gateway.Gateway(source); gw.sync(1); saved = self.state(gw)
            if isinstance(fault, LookupError):
                with self.assertRaisesRegex(LookupError, "feed"): gw.sync(2)
            else: refused(self, code, gw.sync, 2)
            self.assertEqual(self.state(gw), saved)
        source = QueueSource([contract.encode_batch(0, 1, [entry()]), contract.encode_batch(0, 0, []), ContractError("reset")])
        gw = gateway.Gateway(source); gw.sync(1); saved = self.state(gw); refused(self, "reset", gw.sync, 2); self.assertEqual(self.state(gw), saved)
        source = QueueSource([contract.encode_batch(0, 1, [])] * contract.MAX_PAGES); gw = gateway.Gateway(source)
        refused(self, "capacity", gw.sync, 0); self.assertEqual(len(source.calls), contract.MAX_PAGES)
        self.assertEqual(gw.snapshot(), {"position": 0, "generation": 0, "pools": 0, "circuits": 0, "in_flight": 0, "decisions": 0, "synced": None})
        with self.assertRaises(ValueError): gw.sync(-1)
    def test_late_fold_and_page_faults_roll_back_and_retry(self):
        initial = [entry(1, "pool", ["db", 2]), entry(2, "pool", ["cache", 1]),
                   entry(3, "circuit", ["orders", "db", 2, 5, 2]), entry(4, "circuit", ["session", "cache", 1, 3, 1])]
        progress = [entry(5, "outcome", ["orders", "failure", 11]), entry(6, "outcome", ["orders", "failure", 12])]
        tail = contract.encode_batch(0, 7, progress)
        late_fold = contract.encode_batch(0, 7, [entry(7, "outcome", ["orders", "failure", 11])])
        good = contract.encode_batch(0, 7, [entry(7, "outcome", ["orders", "success", 17])])
        for fault, code in ((late_fold, "clock"), (LookupError("page"), "page"), ({}, "malformed_batch")):
            source = QueueSource([contract.encode_batch(0, 4, initial), tail, fault, tail, good])
            gw = gateway.Gateway(source, 4); self.assertEqual(gw.sync(10)["position"], 4)
            self.assertEqual(gw.acquire("orders", 10)["permit"], 1); self.assertEqual(gw.acquire("session", 10)["permit"], 2)
            before = self.state(gw)
            if isinstance(fault, LookupError):
                with self.assertRaisesRegex(LookupError, "page"): gw.sync(17)
            else: refused(self, code, gw.sync, 17)
            self.assertEqual(self.state(gw), before)
            self.assertEqual(gw.sync(17), {"position": 7, "generation": 0, "rebuilt": False})
            expected = before[1]
            for row in (*progress, entry(7, "outcome", ["orders", "success", 17])):
                expected = ref_fold(expected, contract.decode_entry(row))
            self.assertEqual(gw.table(), expected)
            self.assertEqual((gw.permits(), gw.decisions(), gw.audit_digest()), before[3:])
            self.assertEqual(source.calls, [(0, 64), (4, 64), (6, 64), (4, 64), (6, 64)])
    def test_rebuild_skips_overlap_before_appending_new_entries(self):
        published = [entry(1, "pool", ["db", 2]), entry(2, "circuit", ["orders", "db", 2, 5, 2]),
                     entry(3, "outcome", ["orders", "failure", 10])]
        table = contract.empty_table()
        for row in published: table = ref_fold(table, contract.decode_entry(row))
        overlap = [published[1], published[2], entry(4, "outcome", ["orders", "success", 11]),
                   entry(5, "outcome", ["orders", "failure", 12])]
        source = QueueSource([ContractError("compacted"), contract.encode_batch(0, 5, overlap)], contract.encode_checkpoint(3, table))
        gw = gateway.Gateway(source, 4)
        self.assertEqual(gw.sync(12), {"position": 5, "generation": 1, "rebuilt": True})
        for row in overlap[2:]: table = ref_fold(table, contract.decode_entry(row))
        self.assertEqual(gw.table(), table)
        self.assertEqual(gw.snapshot(), {"position": 5, "generation": 1, "pools": 1, "circuits": 1,
                                        "in_flight": 0, "decisions": 0, "synced": 12})
        self.assertEqual(source.calls, [(0, 64), (3, 64)])
    def test_one_rebuild_second_fault_compaction_and_fresh_equivalence(self):
        for code in ("compacted", "reset"):
            source = QueueSource([ContractError(code), contract.encode_batch(0, 1, [entry()])], contract.encode_checkpoint(0, contract.empty_table()))
            gw = gateway.Gateway(source); self.assertEqual(gw.sync(1), {"position": 1, "generation": 1, "rebuilt": True}); self.assertEqual(gw.table()["pools"], {"db": 2})
        source = QueueSource([ContractError("compacted"), ContractError("reset")], contract.encode_checkpoint(0, contract.empty_table())); gw = gateway.Gateway(source)
        refused(self, "reset", gw.sync, 1); self.assertEqual(gw.snapshot()["generation"], 0)
        source = QueueSource([ContractError("compacted"), LookupError("midway")], contract.encode_checkpoint(0, contract.empty_table())); gw = gateway.Gateway(source)
        with self.assertRaisesRegex(LookupError, "midway"): gw.sync(1)
        self.assertEqual(gw.position(), 0)
        source = QueueSource([ContractError("compacted")], {}); gw = gateway.Gateway(source); refused(self, "malformed_checkpoint", gw.sync, 1)
        mon = monitor.HealthMonitor(); gw = gateway.Gateway(mon, 4)
        for index in range(3):
            mon.add_pool(f"p{index}", 1); mon.compact(index + 1)
            self.assertEqual(gw.sync(index + 1), {"position": index + 1, "generation": index + 1, "rebuilt": True})
        fresh = gateway.Gateway(mon, 4); fresh.sync(3); self.assertEqual((fresh.position(), fresh.table()), (gw.position(), gw.table()))
        self.assertFalse(fresh.sync(4)["rebuilt"])
        with self.assertRaises(ValueError): gw.sync(2)
    def test_staleness_closed_window_and_sync_preserves_permits(self):
        mon = example_monitor(); gw = gateway.Gateway(mon, 4); gw.sync(10); made = gw.acquire("users", 14); before = (gw.permits(), gw.in_use("db"))
        refused(self, "stale", gw.acquire, "users", 15); gw.sync(15); self.assertEqual((gw.permits(), gw.in_use("db")), before)
        self.assertEqual(gw.release(made["permit"], 100)["permit"], made["permit"])
class RefMonitor:
    def __init__(self): self.table, self.head, self.base = {"circuits": {}, "pools": {}}, 0, 0; self.entries, self.checkpoints = [], []
    def append(self, op, args):
        if len(self.entries) >= contract.MAX_LOG or self.head >= contract.MAX_SEQ: raise ContractError("capacity")
        made = contract.Entry(self.head + 1, op, tuple(args)); self.table = ref_fold(self.table, made)
        self.entries.append(made); self.head = made.seq; return {"seq": made.seq, "op": op, "args": list(args)}
    def feed(self, after, limit=contract.MAX_FEED):
        if after < self.base: raise ContractError("compacted")
        rows = [{"seq": row.seq, "op": row.op, "args": list(row.args)} for row in self.entries if row.seq > after][:limit]
        return {"base": self.base, "head": self.head, "entries": rows}
    def compact(self, position):
        if position <= self.base: raise ContractError("compacted")
        if len(self.checkpoints) >= contract.MAX_CHECKPOINTS: raise ContractError("capacity")
        table = self.checkpoints[-1]["table"] if self.checkpoints else {"circuits": {}, "pools": {}}
        for row in self.entries:
            if row.seq <= position: table = ref_fold(table, row)
        saved = {"position": position, "table": detached(table), "digest": digest_table(position, table)}
        self.checkpoints.append(saved); self.entries = [row for row in self.entries if row.seq > position]; self.base = position; return detached(saved)
    def checkpoint(self): return None if not self.checkpoints else detached(self.checkpoints[-1])
    def snapshot(self):
        return {"head": self.head, "base": self.base, "pools": len(self.table["pools"]), "circuits": len(self.table["circuits"]),
                "open": sum(row["state"] != "closed" for row in self.table["circuits"].values()), "checkpoints": len(self.checkpoints)}
class BreakerSimulation:
    def __init__(self, seed):
        self.rng, self.tick = random.Random(seed), 0; self.actual, self.expected = monitor.HealthMonitor(), RefMonitor()
        self.gw = gateway.Gateway(self.actual, 4); self.lag, self.synced = 4, None; self.next_permit = 1
        self.pools, self.circuits, self.permits, self.probes, self.rows = [], [], {}, {}, []
    def same(self, left, right): assert left == right, (left, right)
    def compare_monitor(self):
        self.same((self.actual.table(), self.actual.snapshot()), (self.expected.table, self.expected.snapshot()))
        self.same(self.actual.checkpoint(), self.expected.checkpoint())
        for after in {0, self.expected.base, self.expected.head}:
            if after >= self.expected.base: self.same(self.actual.feed(after, 7), self.expected.feed(after, 7))
    def operate(self):
        choice = self.rng.randrange(10)
        if choice == 0 and len(self.pools) < 4:
            name = f"p{len(self.pools)}"; calls, args = (self.actual.add_pool, self.expected.append), (name, self.rng.randrange(1, 4)); op = "pool"
            self.pools.append(name)
        elif choice in (1, 2) and self.pools and len(self.circuits) < 8:
            name = f"c{len(self.circuits)}"; args = (name, self.rng.choice(self.pools), self.rng.randrange(1, 4), self.rng.randrange(1, 5), self.rng.randrange(1, 3))
            calls, op = (self.actual.add_circuit, self.expected.append), "circuit"
            self.circuits.append(name)
        elif self.circuits and choice < 9:
            args = (self.rng.choice(self.circuits), self.rng.choice(contract.RESULTS), self.tick); calls, op = (self.actual.record, self.expected.append), "outcome"
        elif self.expected.head > self.expected.base:
            position = self.rng.randrange(self.expected.base + 1, self.expected.head + 1)
            self.same(outcome(self.actual.compact, position), outcome(self.expected.compact, position)); self.compare_monitor(); return
        else:
            args = ("missing", "success", self.tick); calls, op = (self.actual.record, self.expected.append), "outcome"
        self.same(outcome(calls[0], *args), outcome(calls[1], op, args)); self.compare_monitor()
    def used(self, circuit, record):
        saved = self.probes.get(circuit); return saved[1] if saved is not None and saved[0] == record["opened"] else 0
    def sync(self):
        made = self.gw.sync(self.tick); self.synced = self.tick; self.same(self.gw.table(), self.actual.table()); self.same(made["position"], self.actual.snapshot()["head"])
        fresh = gateway.Gateway(self.actual, self.lag); fresh.sync(self.tick)
        self.same((fresh.position(), fresh.table()), (self.gw.position(), self.gw.table()))
        for circuit in self.circuits:
            if ref_phase(self.gw.table(), circuit, self.tick) == "open": self.same(outcome(self.gw.acquire, circuit, self.tick), ("error", "open")); self.track_acquire(circuit, self.tick, "open")
    def track_acquire(self, circuit, tick, result):
        self.rows.append(["acquire", tick, circuit, result])
        if result != "allow": return
        record = self.gw.table()["circuits"][circuit]; probe = ref_phase(self.gw.table(), circuit, tick) == "half_open"
        self.permits[self.next_permit] = [circuit, record["pool"], probe]
        if probe: self.probes[circuit] = [record["opened"], self.used(circuit, record) + 1]
        self.next_permit += 1
    def acquire(self):
        circuit = self.rng.choice(self.circuits + ["missing"]); tick = self.tick + self.rng.choice((0, self.lag, self.lag + 1))
        record = self.gw.table()["circuits"].get(circuit); held = [] if record is None else [row for row in self.permits.values() if row[1] == record["pool"]]
        used = 0 if record is None else self.used(circuit, record)
        wanted = "stale" if self.synced is None or tick > self.synced + self.lag else ref_admission(self.gw.table(), circuit, tick, len(held), used)
        made = outcome(self.gw.acquire, circuit, tick)
        if wanted == "allow":
            self.assert_grant(made, circuit, record, tick); self.track_acquire(circuit, tick, wanted)
        else: self.same(made, ("error", wanted)); self.track_acquire(circuit, tick, wanted)
    def assert_grant(self, made, circuit, record, tick):
        assert made[0] == "ok", made; grant = made[1]
        self.same(grant, {"permit": self.next_permit, "circuit": circuit, "pool": record["pool"], "probe": ref_phase(self.gw.table(), circuit, tick) == "half_open"})
    def release(self):
        permit = self.rng.randrange(1, self.next_permit + 2); wanted = "released" if permit in self.permits else "unknown_permit"; made = outcome(self.gw.release, permit, self.tick + self.lag + 2)
        if wanted == "released":
            held = self.permits.pop(permit); self.same(made, ("ok", {"permit": permit, "circuit": held[0], "pool": held[1]}))
        else: self.same(made, ("error", wanted))
        self.rows.append(["release", self.tick + self.lag + 2, permit, wanted])
    def compare_gateway(self):
        expected = [[number, *self.permits[number]] for number in sorted(self.permits)]
        self.same((self.gw.permits(), self.gw.decisions(), self.gw.audit_digest()), (expected, self.rows, digest_decisions(self.rows)))
        for pool in self.pools: self.same(self.gw.in_use(pool), sum(row[1] == pool for row in self.permits.values()))
    def run(self):
        for _ in range(300):
            self.tick += 1; self.operate()
            if self.rng.randrange(3) == 0: self.sync()
            if self.circuits and self.synced is not None:
                if self.rng.randrange(2): self.acquire()
                else: self.release()
                self.compare_gateway()
        if self.synced is None or self.synced != self.tick: self.sync()
        self.compare_gateway()
class SimulationTest(unittest.TestCase):
    def test_seeded_randomized_differential_and_handoff_invariants(self):
        BreakerSimulation(20261207).run()
if __name__ == "__main__":
    unittest.main()
'''
