FUTURE = "from __future__ import annotations\n"
CONTRACT_PATH = "breaker/contract.py"
MONITOR_PATH = "breaker/monitor.py"
GATEWAY_PATH = "breaker/gateway.py"
GOLD_CONTRACT = FUTURE + '''
import hashlib
import json
import re
from collections import namedtuple
SEQ_FIELD, OP_FIELD, ARGS_FIELD = "seq", "op", "args"
BASE_FIELD, HEAD_FIELD, ENTRIES_FIELD = "base", "head", "entries"
POOLS_FIELD, CIRCUITS_FIELD = "pools", "circuits"
POSITION_FIELD, TABLE_FIELD, DIGEST_FIELD = "position", "table", "digest"
PROTOCOL, TRIP_RULE = "breaker_bulkhead_v1", "consecutive_failures"
MAX_POOLS, MAX_CIRCUITS, MAX_CAPACITY = 16, 64, 64
MAX_THRESHOLD, MAX_COOLDOWN, MAX_PROBES = 32, 2**16, 8
MAX_TICK, MAX_LAG, MAX_SEQ = 2**31, 16, 2**31
MAX_FEED, MAX_LOG, MAX_CHECKPOINTS = 64, 1024, 16
MAX_PAGES, MAX_PERMITS, MAX_DECISIONS = 256, 256, 4096
NAME = re.compile(r"[a-z][a-z0-9_]{1,23}")
STATES = ("closed", "open", "half_open")
RESULTS = ("success", "failure")
OPS = ("pool", "circuit", "outcome")
ERRORS = ("malformed_entry", "malformed_batch", "malformed_checkpoint", "unknown_pool", "unknown_circuit", "exists",
          "clock", "open", "saturated", "probe_budget", "unknown_permit", "stale", "compacted", "reset", "gap", "capacity")
ACQUIRE_OUTCOMES = ("allow", "unknown_circuit", "open", "saturated", "probe_budget", "stale")
RELEASE_OUTCOMES = ("released", "unknown_permit")
CIRCUIT_KEYS = ("count", "cooldown", "last", "opened", "pool", "probes", "state", "threshold")
Entry = namedtuple("Entry", "seq op args")
Batch = namedtuple("Batch", "base head entries")
Checkpoint = namedtuple("Checkpoint", "position table digest")
_ENTRY_FIELDS = (SEQ_FIELD, OP_FIELD, ARGS_FIELD)
_BATCH_FIELDS = (BASE_FIELD, HEAD_FIELD, ENTRIES_FIELD)
_TABLE_FIELDS = (POOLS_FIELD, CIRCUITS_FIELD)
_CHECKPOINT_FIELDS = (POSITION_FIELD, TABLE_FIELD, DIGEST_FIELD)
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def _bounded(value, low, high): return type(value) is int and low <= value <= high
def _member(value, table): return type(value) is str and value in table
def _fields(value, fields):
    return type(value) is dict and len(value) == len(fields) and all(type(key) is str and key in fields for key in value)
def valid_name(value): return type(value) is str and NAME.fullmatch(value) is not None
def valid_tick(value): return _bounded(value, 0, MAX_TICK)
def valid_seq(value): return _bounded(value, 1, MAX_SEQ)
def valid_position(value): return _bounded(value, 0, MAX_SEQ)
def valid_permit(value): return _bounded(value, 1, MAX_SEQ)
def _capacity(value): return _bounded(value, 1, MAX_CAPACITY)
def _threshold(value): return _bounded(value, 1, MAX_THRESHOLD)
def _cooldown(value): return _bounded(value, 1, MAX_COOLDOWN)
def _probes(value): return _bounded(value, 1, MAX_PROBES)
def _result(value): return _member(value, RESULTS)
def _circuit_ok(value, pools):
    if not _fields(value, CIRCUIT_KEYS) or not valid_name(value["pool"]) or value["pool"] not in pools: return False
    if not _threshold(value["threshold"]) or not _cooldown(value["cooldown"]) or not _probes(value["probes"]): return False
    if not _member(value["state"], STATES) or not valid_tick(value["opened"]) or not valid_tick(value["last"]): return False
    if value["opened"] > value["last"]: return False
    limit = {"closed": value["threshold"] - 1, "open": 0, "half_open": value["probes"] - 1}[value["state"]]
    return _bounded(value["count"], 0, limit)
def valid_table(value):
    if not _fields(value, _TABLE_FIELDS): return False
    pools, circuits = value[POOLS_FIELD], value[CIRCUITS_FIELD]
    if type(pools) is not dict or len(pools) > MAX_POOLS or type(circuits) is not dict or len(circuits) > MAX_CIRCUITS:
        return False
    if not all(valid_name(name) and _capacity(capacity) for name, capacity in pools.items()): return False
    return all(valid_name(name) and _circuit_ok(record, pools) for name, record in circuits.items())
def _copy(table):
    pools, circuits = table[POOLS_FIELD], table[CIRCUITS_FIELD]
    return {CIRCUITS_FIELD: {name: {key: circuits[name][key] for key in CIRCUIT_KEYS} for name in sorted(circuits)},
            POOLS_FIELD: {name: pools[name] for name in sorted(pools)}}
def empty_table(): return {CIRCUITS_FIELD: {}, POOLS_FIELD: {}}
def copy_table(value):
    if not valid_table(value): raise ValueError("table is valid")
    return _copy(value)
_ARITY = {"pool": (valid_name, _capacity), "circuit": (valid_name, valid_name, _threshold, _cooldown, _probes),
          "outcome": (valid_name, _result, valid_tick)}
def _entry_ok(seq, op, args):
    if not valid_seq(seq) or not _member(op, OPS) or type(args) not in (list, tuple): return False
    checks = _ARITY[op]
    return len(args) == len(checks) and all(check(arg) for check, arg in zip(checks, args))
def encode_entry(seq, op, args):
    if not _entry_ok(seq, op, args): raise ValueError("entry arguments are valid")
    return {SEQ_FIELD: seq, OP_FIELD: op, ARGS_FIELD: list(args)}
def decode_entry(value):
    if not _fields(value, _ENTRY_FIELDS) or type(value[ARGS_FIELD]) is not list: raise ContractError("malformed_entry")
    fields = tuple(value[name] for name in _ENTRY_FIELDS)
    if not _entry_ok(*fields): raise ContractError("malformed_entry")
    return Entry(fields[0], fields[1], tuple(fields[2]))
def _batch(base, head, entries):
    if not valid_position(base) or not valid_position(head) or base > head: return None
    if type(entries) not in (list, tuple) or len(entries) > MAX_FEED: return None
    try:
        decoded = tuple(decode_entry(item) for item in entries)
    except ContractError:
        return None
    seqs = [entry.seq for entry in decoded]
    if any(right != left + 1 for left, right in zip(seqs, seqs[1:])): return None
    if seqs and (seqs[0] <= base or seqs[-1] > head): return None
    return Batch(base, head, decoded)
def encode_batch(base, head, entries):
    decoded = _batch(base, head, entries)
    if decoded is None: raise ValueError("batch arguments are valid")
    return {BASE_FIELD: base, HEAD_FIELD: head, ENTRIES_FIELD: [encode_entry(*entry) for entry in decoded.entries]}
def decode_batch(value):
    if not _fields(value, _BATCH_FIELDS) or type(value[ENTRIES_FIELD]) is not list: raise ContractError("malformed_batch")
    decoded = _batch(*(value[name] for name in _BATCH_FIELDS))
    if decoded is None: raise ContractError("malformed_batch")
    return decoded
def table_digest(position, table):
    if not valid_position(position) or not valid_table(table): raise ValueError("position and table are valid")
    text = json.dumps({POSITION_FIELD: position, TABLE_FIELD: table}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
def encode_checkpoint(position, table):
    digest = table_digest(position, table)
    return {POSITION_FIELD: position, TABLE_FIELD: _copy(table), DIGEST_FIELD: digest}
def decode_checkpoint(value):
    if not _fields(value, _CHECKPOINT_FIELDS): raise ContractError("malformed_checkpoint")
    position, table, digest = (value[name] for name in _CHECKPOINT_FIELDS)
    try:
        expected = table_digest(position, table)
    except ValueError:
        raise ContractError("malformed_checkpoint") from None
    if type(digest) is not str or digest != expected: raise ContractError("malformed_checkpoint")
    return Checkpoint(position, _copy(table), digest)
def classify(position, seq):
    if not valid_position(position) or not valid_seq(seq): raise ValueError("position and seq are valid")
    if seq <= position: return "stale"
    if seq == position + 1: return "next"
    raise ContractError("gap")
def _phase(record, tick):
    if record["state"] == "open" and tick >= record["opened"] + record["cooldown"]: return "half_open"
    return record["state"]
def _fold_pool(pools, name, capacity):
    if name in pools: raise ContractError("exists")
    if len(pools) >= MAX_POOLS: raise ContractError("capacity")
    pools[name] = capacity
def _fold_circuit(pools, circuits, name, pool, threshold, cooldown, probes):
    if name in circuits: raise ContractError("exists")
    if pool not in pools: raise ContractError("unknown_pool")
    if len(circuits) >= MAX_CIRCUITS: raise ContractError("capacity")
    circuits[name] = {"count": 0, "cooldown": cooldown, "last": 0, "opened": 0, "pool": pool, "probes": probes,
                      "state": "closed", "threshold": threshold}
def _fold_outcome(circuits, name, result, tick):
    if name not in circuits: raise ContractError("unknown_circuit")
    record = circuits[name]
    if tick < record["last"]: raise ContractError("clock")
    phase = _phase(record, tick)
    if phase == "open": raise ContractError("open")
    record["last"] = tick
    count = record["count"] + 1
    if result == "failure" and (phase == "half_open" or count >= record["threshold"]):
        record.update(state="open", count=0, opened=tick)
    elif result == "failure": record["count"] = count
    elif phase == "closed": record["count"] = 0
    elif count >= record["probes"]: record.update(state="closed", count=0)
    else: record.update(state="half_open", count=count)
def fold(table, entry):
    if not valid_table(table) or type(entry) is not Entry or not _entry_ok(*entry): raise ValueError("table and entry are valid")
    result = _copy(table)
    pools, circuits, args = result[POOLS_FIELD], result[CIRCUITS_FIELD], entry.args
    if entry.op == "pool": _fold_pool(pools, *args)
    elif entry.op == "circuit": _fold_circuit(pools, circuits, *args)
    else: _fold_outcome(circuits, *args)
    assert valid_table(result), "fold keeps the table valid"
    return _copy(result)
def _need(table, circuit, tick):
    if not valid_table(table) or not valid_name(circuit) or not valid_tick(tick): raise ValueError("table, circuit and tick are valid")
def phase(table, circuit, tick):
    _need(table, circuit, tick)
    if circuit not in table[CIRCUITS_FIELD]: raise ContractError("unknown_circuit")
    return _phase(table[CIRCUITS_FIELD][circuit], tick)
def admission(table, circuit, tick, in_use, probes_used):
    _need(table, circuit, tick)
    if not _bounded(in_use, 0, MAX_PERMITS) or not _bounded(probes_used, 0, MAX_PROBES): raise ValueError("usage is valid")
    record = table[CIRCUITS_FIELD].get(circuit)
    if record is None: return "unknown_circuit"
    current = _phase(record, tick)
    if current == "open": return "open"
    if in_use >= table[POOLS_FIELD][record["pool"]]: return "saturated"
    if current == "half_open" and probes_used >= record["probes"]: return "probe_budget"
    return "allow"
def _decision_ok(row):
    if type(row) is not list or len(row) != 4 or not _member(row[0], ("acquire", "release")) or not valid_tick(row[1]):
        return False
    if row[0] == "acquire": return valid_name(row[2]) and _member(row[3], ACQUIRE_OUTCOMES)
    return valid_permit(row[2]) and _member(row[3], RELEASE_OUTCOMES)
def decision_digest(rows):
    if type(rows) not in (list, tuple) or len(rows) > MAX_DECISIONS or any(not _decision_ok(row) for row in rows):
        raise ValueError("decision rows are valid")
    return hashlib.sha256(json.dumps([list(row) for row in rows], separators=(",", ":")).encode("utf-8")).hexdigest()
'''
GOLD_MONITOR = FUTURE + '''
from .contract import (MAX_CHECKPOINTS, MAX_FEED, MAX_LOG, MAX_SEQ, ContractError, copy_table, decode_checkpoint,
                       decode_entry, empty_table, encode_batch, encode_checkpoint, encode_entry, fold, phase,
                       valid_position)
class HealthMonitor:
    def __init__(self):
        self._table = empty_table()
        self._head = self._base = 0
        self._entries, self._checkpoints = [], []
    def _append(self, op, args):
        try:
            entry = decode_entry(encode_entry(min(self._head + 1, MAX_SEQ), op, args))
        except ValueError:
            raise ValueError("change arguments are valid") from None
        if len(self._entries) >= MAX_LOG or self._head >= MAX_SEQ: raise ContractError("capacity")
        self._table = fold(self._table, entry)
        self._entries.append(entry)
        self._head = entry.seq
        return encode_entry(*entry)
    def add_pool(self, pool, capacity): return self._append("pool", [pool, capacity])
    def add_circuit(self, circuit, pool, threshold, cooldown, probes):
        return self._append("circuit", [circuit, pool, threshold, cooldown, probes])
    def record(self, circuit, result, tick): return self._append("outcome", [circuit, result, tick])
    def table(self): return copy_table(self._table)
    def phase(self, circuit, tick): return phase(self._table, circuit, tick)
    def feed(self, after, limit=MAX_FEED):
        if not valid_position(after) or type(limit) is not int or not 1 <= limit <= MAX_FEED:
            raise ValueError("after and limit are valid")
        if after < self._base: raise ContractError("compacted")
        entries = [encode_entry(*entry) for entry in self._entries if entry.seq > after][:limit]
        return encode_batch(self._base, self._head, entries)
    def compact(self, position):
        if not valid_position(position) or position > self._head: raise ValueError("position is valid and at most head")
        if position <= self._base: raise ContractError("compacted")
        if len(self._checkpoints) >= MAX_CHECKPOINTS: raise ContractError("capacity")
        table = self._checkpoints[-1].table if self._checkpoints else empty_table()
        for entry in self._entries:
            if entry.seq <= position: table = fold(table, entry)
        checkpoint = decode_checkpoint(encode_checkpoint(position, table))
        self._checkpoints.append(checkpoint)
        self._entries = [entry for entry in self._entries if entry.seq > position]
        self._base = position
        return encode_checkpoint(checkpoint.position, checkpoint.table)
    def checkpoint(self):
        if not self._checkpoints: return None
        latest = self._checkpoints[-1]
        return encode_checkpoint(latest.position, latest.table)
    def snapshot(self):
        circuits = self._table["circuits"]
        return {"head": self._head, "base": self._base, "pools": len(self._table["pools"]), "circuits": len(circuits),
                "open": sum(record["state"] != "closed" for record in circuits.values()),
                "checkpoints": len(self._checkpoints)}
'''
MONITOR_SOURCES = {CONTRACT_PATH: GOLD_CONTRACT, MONITOR_PATH: GOLD_MONITOR}
SEED_CONTRACT = FUTURE + '''
import re
NAME = re.compile(r"[a-z][a-z0-9_]{1,23}")
CIRCUIT_KEYS = ("count", "cooldown", "last", "opened", "pool", "probes", "state", "threshold")
def bad(reason): return {"ok": False, "why": reason}
def legacy_entry(seq, op, args): return {"n": seq, "do": op, "with": list(args)}
def legacy_table(): return {"pools": {}, "breakers": {}}
def legacy_copy(table):
    return {"pools": {name: table["pools"][name] for name in sorted(table["pools"])},
            "breakers": {name: {key: table["breakers"][name][key] for key in CIRCUIT_KEYS}
                         for name in sorted(table["breakers"])}}
def note_failure(record): record["count"] += 1
def cooled(record, tick): return tick + 1 >= record["opened"] + record["cooldown"]
'''
SEED_MONITOR = FUTURE + '''
from .contract import CIRCUIT_KEYS, bad, cooled, legacy_copy, legacy_entry, legacy_table, note_failure
class HealthMonitor:
    def __init__(self):
        self._table = legacy_table()
        self._head = self._base = 0
        self._entries, self._checkpoints = [], []
    def _append(self, op, args):
        self._head += 1
        entry = legacy_entry(self._head, op, args)
        self._entries.append(entry)
        return legacy_entry(self._head, op, args)
    def add_pool(self, pool, capacity):
        if pool in self._table["pools"]: return bad("exists")
        self._table["pools"][pool] = capacity
        return self._append("pool", [pool, capacity])
    def add_circuit(self, circuit, pool, threshold, cooldown, probes):
        if circuit in self._table["breakers"]: return bad("exists")
        if pool not in self._table["pools"]: return bad("unknown_pool")
        values = [0, cooldown, 0, 0, pool, probes, "closed", threshold]
        self._table["breakers"][circuit] = dict(zip(CIRCUIT_KEYS, values))
        return self._append("circuit", [circuit, pool, threshold, cooldown, probes])
    def record(self, circuit, result, tick):
        record = self._table["breakers"].get(circuit)
        if record is None: return bad("unknown_circuit")
        if tick < record["last"]: return bad("clock")
        if record["state"] == "open":
            if not cooled(record, tick): return bad("open")
            record["state"] = "closed"
        record["last"] = tick
        if result == "failure":
            note_failure(record)
            if record["count"] >= record["threshold"]:
                record.update(state="open", count=0, opened=tick)
        return self._append("outcome", [circuit, result, tick])
    def table(self): return legacy_copy(self._table)
    def phase(self, circuit, tick):
        record = self._table["breakers"].get(circuit)
        if record is None: return bad("unknown_circuit")
        if record["state"] == "open" and cooled(record, tick): return "closed"
        return record["state"]
    def feed(self, after, limit=64):
        items = [dict(entry) for entry in self._entries if entry["n"] > after][:limit]
        return {"from": self._base, "to": self._head, "items": items}
    def compact(self, position):
        saved = {"at": position, "state": legacy_copy(self._table)}
        self._checkpoints.append(saved)
        self._entries = [entry for entry in self._entries if entry["n"] > position]
        self._base = position
        return {"at": position, "state": legacy_copy(saved["state"])}
    def checkpoint(self):
        if not self._checkpoints: return None
        latest = self._checkpoints[-1]
        return {"at": latest["at"], "state": legacy_copy(latest["state"])}
    def snapshot(self):
        circuits = self._table["breakers"]
        return {"head": self._head, "base": self._base, "pools": len(self._table["pools"]), "circuits": len(circuits),
                "open": sum(record["state"] != "closed" for record in circuits.values()),
                "checkpoints": len(self._checkpoints)}
'''
_TEST_HEAD = 'import sys\nimport unittest\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n'
_TEST_MAIN = '\nif __name__ == "__main__":\n    unittest.main()\n'
GOLD_MONITOR_TEST = _TEST_HEAD + '''import hashlib
import json
from breaker import contract as c
from breaker.monitor import HealthMonitor
def example():
    mon = HealthMonitor()
    mon.add_pool("db", 2); mon.add_pool("cache", 1)
    mon.add_circuit("orders", "db", 2, 5, 1)
    mon.add_circuit("users", "db", 3, 4, 2)
    mon.add_circuit("session", "cache", 1, 3, 1)
    return mon
class MonitorTest(unittest.TestCase):
    def failure(self, code, call, *args):
        with self.assertRaises(c.ContractError) as caught: call(*args)
        self.assertEqual(caught.exception.code, code)
    def test_spec_example(self):
        mon = HealthMonitor()
        self.assertEqual(mon.add_pool("db", 2)["seq"], 1)
        self.assertEqual(mon.add_pool("cache", 1)["seq"], 2)
        entries = [mon.add_circuit("orders", "db", 2, 5, 1), mon.add_circuit("users", "db", 3, 4, 2),
                   mon.add_circuit("session", "cache", 1, 3, 1)]
        self.assertEqual([entry["seq"] for entry in entries], [3, 4, 5])
        self.assertEqual(mon.record("orders", "failure", 10), {"seq": 6, "op": "outcome", "args": ["orders", "failure", 10]})
        self.assertEqual(mon.record("orders", "failure", 11), {"seq": 7, "op": "outcome", "args": ["orders", "failure", 11]})
        self.assertEqual(mon.phase("orders", 15), "open"); self.assertEqual(mon.phase("orders", 16), "half_open")
        before = mon.feed(0)
        self.failure("open", mon.record, "orders", "success", 12)
        self.failure("clock", mon.record, "orders", "failure", 9)
        self.assertEqual(mon.feed(0), before)
        with self.assertRaises(ValueError): mon.add_pool("Bad", 1)
    def test_fold_transitions(self):
        table = c.fold(c.empty_table(), c.Entry(1, "pool", ("db", 2)))
        table = c.fold(table, c.Entry(2, "circuit", ("api", "db", 2, 5, 2)))
        table = c.fold(table, c.Entry(3, "outcome", ("api", "failure", 1)))
        self.assertEqual(table["circuits"]["api"]["count"], 1)
        table = c.fold(table, c.Entry(4, "outcome", ("api", "success", 2)))
        self.assertEqual(table["circuits"]["api"]["count"], 0)
        table = c.fold(table, c.Entry(5, "outcome", ("api", "failure", 3)))
        table = c.fold(table, c.Entry(6, "outcome", ("api", "failure", 4)))
        self.assertEqual(table["circuits"]["api"]["state"], "open")
        self.assertEqual(c.phase(table, "api", 8), "open"); self.assertEqual(c.phase(table, "api", 9), "half_open")
        self.failure("open", c.fold, table, c.Entry(7, "outcome", ("api", "success", 8)))
        table = c.fold(table, c.Entry(7, "outcome", ("api", "success", 9)))
        self.assertEqual(table["circuits"]["api"]["state"], "half_open")
        self.assertEqual(table["circuits"]["api"]["count"], 1)
        table = c.fold(table, c.Entry(8, "outcome", ("api", "success", 10)))
        self.assertEqual(table["circuits"]["api"]["state"], "closed")
        self.assertEqual(table["circuits"]["api"]["count"], 0)
        table = c.fold(table, c.Entry(9, "outcome", ("api", "failure", 11)))
        table = c.fold(table, c.Entry(10, "outcome", ("api", "failure", 12)))
        table = c.fold(table, c.Entry(11, "outcome", ("api", "failure", 17)))
        self.assertEqual(table["circuits"]["api"]["opened"], 17)
        self.assertEqual(table["circuits"]["api"]["state"], "open")
    def test_fold_error_order_and_capacity(self):
        table = c.fold(c.empty_table(), c.Entry(1, "pool", ("db", 2)))
        table = c.fold(table, c.Entry(2, "circuit", ("api", "db", 2, 5, 2)))
        self.failure("exists", c.fold, table, c.Entry(3, "circuit", ("api", "missing", 1, 1, 1)))
        self.failure("unknown_pool", c.fold, table, c.Entry(3, "circuit", ("other", "missing", 1, 1, 1)))
        pools = c.empty_table()
        for index in range(c.MAX_POOLS):
            pools = c.fold(pools, c.Entry(index + 1, "pool", (f"p{index:02d}", 1)))
        self.failure("capacity", c.fold, pools, c.Entry(17, "pool", ("overflow", 1)))
        circuits = c.fold(c.empty_table(), c.Entry(1, "pool", ("db", 1)))
        for index in range(c.MAX_CIRCUITS):
            circuits = c.fold(circuits, c.Entry(index + 2, "circuit", (f"c{index:02d}", "db", 1, 1, 1)))
        self.failure("capacity", c.fold, circuits, c.Entry(66, "circuit", ("overflow", "db", 1, 1, 1)))
    def test_codecs_and_digest(self):
        args = ["db", 2]; entry = c.encode_entry(1, "pool", args); args[0] = "cache"
        self.assertEqual(entry, {"seq": 1, "op": "pool", "args": ["db", 2]})
        decoded = c.decode_entry(entry)
        self.assertEqual(decoded, c.Entry(1, "pool", ("db", 2)))
        self.failure("malformed_entry", c.decode_entry, dict(entry, args=("db", 2)))
        self.failure("malformed_entry", c.decode_entry, dict(entry, extra=1))
        batch = c.encode_batch(0, 1, [entry])
        self.assertEqual(c.decode_batch(batch), c.Batch(0, 1, (decoded,)))
        self.failure("malformed_batch", c.decode_batch, dict(batch, entries=[dict(entry, seq=2)]))
        table = c.fold(c.empty_table(), decoded)
        body = json.dumps({"position": 1, "table": table}, sort_keys=True, separators=(",", ":"))
        self.assertEqual(c.table_digest(1, table), hashlib.sha256(body.encode("utf-8")).hexdigest())
        saved = c.encode_checkpoint(1, table); table["pools"]["db"] = 99
        self.assertEqual(c.decode_checkpoint(saved).table["pools"], {"db": 2})
        self.failure("malformed_checkpoint", c.decode_checkpoint, dict(saved, digest="0" * 64))
    def test_admission_order(self):
        table = c.fold(c.empty_table(), c.Entry(1, "pool", ("db", 1)))
        table = c.fold(table, c.Entry(2, "circuit", ("api", "db", 1, 5, 2)))
        self.assertEqual(c.admission(table, "api", 0, 0, 0), "allow")
        self.assertEqual(c.admission(table, "api", 0, 1, 0), "saturated")
        table = c.fold(table, c.Entry(3, "outcome", ("api", "failure", 1)))
        self.assertEqual(c.admission(table, "api", 2, 1, 2), "open")
        self.assertEqual(c.admission(table, "api", 6, 1, 2), "saturated")
        self.assertEqual(c.admission(table, "api", 6, 0, 2), "probe_budget")
        self.assertEqual(c.admission(table, "api", 6, 0, 1), "allow")
        self.assertEqual(c.admission(table, "missing", 6, 1, 2), "unknown_circuit")
    def test_feed_compact_checkpoint_and_snapshot(self):
        mon = HealthMonitor(); self.assertIsNone(mon.checkpoint())
        mon.add_pool("db", 1); mon.add_circuit("api", "db", 3, 5, 2)
        mon.record("api", "failure", 1); mon.record("api", "failure", 2); mon.record("api", "success", 3)
        entries = mon.feed(0)["entries"]
        expected = c.empty_table()
        for item in entries[:3]: expected = c.fold(expected, c.decode_entry(item))
        saved = mon.compact(3)
        self.assertEqual(saved, c.encode_checkpoint(3, expected))
        self.assertEqual(mon.feed(3), c.encode_batch(3, 5, entries[3:]))
        self.assertEqual(mon.feed(9), c.encode_batch(3, 5, []))
        self.failure("compacted", mon.feed, 2); self.failure("compacted", mon.compact, 3)
        page = mon.feed(3); page["entries"][0]["args"][0] = "changed"
        self.assertEqual(mon.feed(3)["entries"][0]["args"][0], "api")
        view = mon.table(); view["pools"].clear(); self.assertEqual(mon.table()["pools"], {"db": 1})
        saved["table"]["pools"].clear(); self.assertEqual(mon.checkpoint()["table"]["pools"], {"db": 1})
        mon.record("api", "failure", 4); mon.record("api", "failure", 5); mon.record("api", "failure", 6)
        self.assertEqual(mon.snapshot(), {"head": 8, "base": 3, "pools": 1, "circuits": 1, "open": 1, "checkpoints": 1})
        with self.assertRaises(ValueError): mon.feed(0, 0)
''' + _TEST_MAIN
SEED_MONITOR_TEST = _TEST_HEAD + '''from breaker.monitor import HealthMonitor
class LegacyMonitorTest(unittest.TestCase):
    def test_legacy_outcomes_phase_and_feed(self):
        mon = HealthMonitor()
        self.assertEqual(mon.add_pool("db", 2), {"n": 1, "do": "pool", "with": ["db", 2]})
        self.assertEqual(mon.add_circuit("orders", "db", 2, 5, 1),
                         {"n": 2, "do": "circuit", "with": ["orders", "db", 2, 5, 1]})
        self.assertEqual(mon.record("orders", "failure", 1)["n"], 3)
        self.assertEqual(mon.record("orders", "success", 2)["n"], 4)
        self.assertEqual(mon.record("orders", "failure", 3),
                         {"n": 5, "do": "outcome", "with": ["orders", "failure", 3]})
        self.assertEqual(mon.phase("orders", 6), "open"); self.assertEqual(mon.phase("orders", 7), "closed")
        self.assertEqual(mon.record("orders", "success", 6), {"ok": False, "why": "open"})
        self.assertEqual(mon.record("missing", "failure", 1), {"ok": False, "why": "unknown_circuit"})
        self.assertEqual(mon.add_pool("db", 3), {"ok": False, "why": "exists"})
        self.assertEqual(mon.feed(4), {"from": 0, "to": 5,
                                      "items": [{"n": 5, "do": "outcome", "with": ["orders", "failure", 3]}]})
        saved = mon.compact(5)
        self.assertEqual(saved["at"], 5); self.assertEqual(mon.checkpoint(), saved)
        self.assertEqual(saved["state"]["breakers"]["orders"]["state"], "open")
        self.assertEqual(mon.record("orders", "success", 8)["n"], 6)
        self.assertEqual(mon.snapshot(), {"head": 6, "base": 5, "pools": 1, "circuits": 1, "open": 0, "checkpoints": 1})
''' + _TEST_MAIN
