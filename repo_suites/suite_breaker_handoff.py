from __future__ import annotations

from . import suite_breaker_data as data

NAME = "circuit-breaker-bulkhead"
WIRE = {"seq_field": "seq", "op_field": "op", "args_field": "args", "table_field": "table",
        "digest_field": "digest", "entries_field": "entries", "trip_rule": "consecutive_failures",
        "protocol": "breaker_bulkhead_v1"}
MONITOR_TEST = "tests/test_monitor.py"
GATEWAY_TEST = "tests/test_gateway.py"
GOLD_WIRE = data.FUTURE + '''
from .contract import (MAX_DECISIONS, MAX_FEED, MAX_LAG, MAX_PAGES, MAX_PERMITS, ContractError, admission, classify,
                       copy_table, decision_digest, decode_batch, decode_checkpoint, decode_entry, empty_table, fold,
                       phase, valid_name, valid_permit, valid_tick)
def _decode_entry(value): return decode_entry(value)
def _decode_batch(value): return decode_batch(value)
def _decode_checkpoint(value): return decode_checkpoint(value)
def _classify(position, seq): return classify(position, seq)
def _fold(table, entry): return fold(table, entry)
def _empty_table(): return empty_table()
def _copy_table(value): return copy_table(value)
def _phase(table, circuit, tick): return phase(table, circuit, tick)
def _admission(table, circuit, tick, in_use, probes_used): return admission(table, circuit, tick, in_use, probes_used)
def _decision_digest(rows): return decision_digest(rows)
def _valid_name(value): return valid_name(value)
def _valid_permit(value): return valid_permit(value)
def _valid_tick(value): return valid_tick(value)
'''
GOLD_LOGIC = '''
def _stage(gateway): return [gateway._position, _copy_table(gateway._table)]
def _apply(staged, entry):
    if _classify(staged[0], entry.seq) == "stale": return False
    staged[1] = _fold(staged[1], entry)
    staged[0] = entry.seq
    return True
class Gateway:
    def __init__(self, source, max_lag=MAX_LAG):
        if type(max_lag) is not int or not 0 <= max_lag <= MAX_LAG: raise ValueError("max_lag is an int in range")
        self._source, self._max_lag = source, max_lag
        self._position = self._generation = self._granted = 0
        self._table = _empty_table()
        self._permits, self._probes = {}, {}
        self._decisions, self._synced = [], None
    def apply(self, entry):
        decoded = _decode_entry(entry)
        staged = _stage(self)
        changed = _apply(staged, decoded)
        if changed: self._position, self._table = staged
        return changed
    def _page(self, staged):
        decoded = _decode_batch(self._source.feed(staged[0], MAX_FEED))
        if decoded.head < staged[0]: raise ContractError("reset")
        for entry in decoded.entries: _apply(staged, entry)
        return decoded.head
    def _rebuild(self):
        saved = self._source.checkpoint()
        decoded = _decode_checkpoint(saved) if saved is not None else None
        return [0, _empty_table()] if decoded is None else [decoded.position, _copy_table(decoded.table)]
    def sync(self, tick):
        if not _valid_tick(tick) or self._synced is not None and tick < self._synced:
            raise ValueError("tick is valid and monotonic")
        staged, rebuilt = _stage(self), False
        for _ in range(MAX_PAGES):
            try:
                head = self._page(staged)
            except ContractError as caught:
                if caught.code not in ("compacted", "reset") or rebuilt: raise
                staged, rebuilt = self._rebuild(), True
                continue
            if staged[0] == head:
                self._position, self._table = staged
                self._generation += int(rebuilt)
                self._synced = tick
                return {"position": self._position, "generation": self._generation, "rebuilt": rebuilt}
        raise ContractError("capacity")
    def _stale(self, tick): return self._synced is None or tick > self._synced + self._max_lag
    def _count(self, pool): return sum(1 for held in self._permits.values() if held[1] == pool)
    def _used(self, circuit, record):
        episode = self._probes.get(circuit)
        return episode[1] if episode is not None and episode[0] == record["opened"] else 0
    def _grant(self, circuit, record, tick):
        probe = _phase(self._table, circuit, tick) == "half_open"
        if probe: self._probes[circuit] = [record["opened"], self._used(circuit, record) + 1]
        self._granted += 1
        self._permits[self._granted] = [circuit, record["pool"], probe]
        return {"permit": self._granted, "circuit": circuit, "pool": record["pool"], "probe": probe}
    def acquire(self, circuit, tick):
        if not _valid_name(circuit) or not _valid_tick(tick): raise ValueError("circuit and tick are valid")
        if len(self._decisions) == MAX_DECISIONS or len(self._permits) == MAX_PERMITS: raise ContractError("capacity")
        record = self._table["circuits"].get(circuit)
        in_use = 0 if record is None else self._count(record["pool"])
        used = 0 if record is None else self._used(circuit, record)
        outcome = "stale" if self._stale(tick) else _admission(self._table, circuit, tick, in_use, used)
        self._decisions.append(["acquire", tick, circuit, outcome])
        if outcome != "allow": raise ContractError(outcome)
        return self._grant(circuit, record, tick)
    def release(self, permit, tick):
        if not _valid_permit(permit) or not _valid_tick(tick): raise ValueError("permit and tick are valid")
        if len(self._decisions) == MAX_DECISIONS: raise ContractError("capacity")
        outcome = "released" if permit in self._permits else "unknown_permit"
        self._decisions.append(["release", tick, permit, outcome])
        if outcome != "released": raise ContractError(outcome)
        circuit, pool, _ = self._permits.pop(permit)
        return {"permit": permit, "circuit": circuit, "pool": pool}
    def table(self): return _copy_table(self._table)
    def phase(self, circuit, tick): return _phase(self._table, circuit, tick)
    def in_use(self, pool):
        if not _valid_name(pool): raise ValueError("pool is valid")
        return self._count(pool)
    def permits(self): return [[permit, *self._permits[permit]] for permit in sorted(self._permits)]
    def decisions(self): return [list(row) for row in self._decisions]
    def audit_digest(self): return _decision_digest(self._decisions)
    def position(self): return self._position
    def snapshot(self):
        return {"position": self._position, "generation": self._generation, "pools": len(self._table["pools"]),
                "circuits": len(self._table["circuits"]), "in_flight": len(self._permits),
                "decisions": len(self._decisions), "synced": self._synced}
'''
GATEWAY_SOURCES = {data.GATEWAY_PATH: GOLD_WIRE + GOLD_LOGIC}
ROLE_PATHS = {"monitor": (data.MONITOR_PATH, data.CONTRACT_PATH, MONITOR_TEST),
              "gateway": (data.GATEWAY_PATH, GATEWAY_TEST)}
UNITS = {"monitor": "test_monitor.py", "gateway": "test_gateway.py"}
ROGUE = ('"consecutive_failures"', '"failure_rate"')
NAIVE = ("check_failed:breaker", "gateway_from_invalid", "gateway_note_unread", "gateway_result_invalid")
SEED_WIRE = data.FUTURE + '''
import hashlib
import json
import re
from collections import namedtuple
MAX_POOLS, MAX_CIRCUITS, MAX_CAPACITY = 16, 64, 64
MAX_THRESHOLD, MAX_COOLDOWN, MAX_PROBES = 32, 2**16, 8
MAX_TICK, MAX_LAG, MAX_SEQ = 2**31, 16, 2**31
MAX_FEED, MAX_PAGES, MAX_PERMITS, MAX_DECISIONS = 64, 256, 256, 4096
NAME = re.compile(r"[a-z][a-z0-9_]{1,23}")
STATES, RESULTS, OPS = ("closed", "open", "half_open"), ("success", "failure"), ("pool", "circuit", "outcome")
CIRCUIT_KEYS = ("count", "cooldown", "last", "opened", "pool", "probes", "state", "threshold")
Entry = namedtuple("Entry", "seq op args")
Batch = namedtuple("Batch", "base head entries")
Checkpoint = namedtuple("Checkpoint", "position table digest")
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def _bounded(value, low, high): return type(value) is int and low <= value <= high
def _member(value, values): return type(value) is str and value in values
def _valid_name(value): return type(value) is str and NAME.fullmatch(value) is not None
def _valid_tick(value): return _bounded(value, 0, MAX_TICK)
def _valid_permit(value): return _bounded(value, 1, MAX_SEQ)
def _capacity(value): return _bounded(value, 1, MAX_CAPACITY)
def _entry_ok(seq, op, args):
    if not _bounded(seq, 1, MAX_SEQ) or not _member(op, OPS) or type(args) not in (list, tuple): return False
    checks = {"pool": (_valid_name, _capacity),
              "circuit": (_valid_name, _valid_name, lambda x: _bounded(x, 1, MAX_THRESHOLD),
                          lambda x: _bounded(x, 1, MAX_COOLDOWN), lambda x: _bounded(x, 1, MAX_PROBES)),
              "outcome": (_valid_name, lambda x: _member(x, RESULTS), _valid_tick)}[op]
    return len(args) == len(checks) and all(check(arg) for check, arg in zip(checks, args))
def _decode_entry(value):
    if type(value) is not dict or set(value) != {"n", "do", "with"} or type(value["with"]) is not list:
        raise ContractError("malformed_entry")
    fields = (value["n"], value["do"], value["with"])
    if not _entry_ok(*fields): raise ContractError("malformed_entry")
    return Entry(fields[0], fields[1], tuple(fields[2]))
def _decode_batch(value):
    if type(value) is not dict or set(value) != {"from", "to", "items"}: raise ContractError("malformed_batch")
    base, head, items = value["from"], value["to"], value["items"]
    if not _bounded(base, 0, MAX_SEQ) or not _bounded(head, base, MAX_SEQ) or type(items) is not list or len(items) > MAX_FEED:
        raise ContractError("malformed_batch")
    try:
        entries = tuple(_decode_entry(item) for item in items)
    except ContractError:
        raise ContractError("malformed_batch") from None
    seqs = [entry.seq for entry in entries]
    if any(right != left + 1 for left, right in zip(seqs, seqs[1:])): raise ContractError("malformed_batch")
    if seqs and (seqs[0] <= base or seqs[-1] > head): raise ContractError("malformed_batch")
    return Batch(base, head, entries)
def _circuit_ok(value, pools):
    if type(value) is not dict or set(value) != set(CIRCUIT_KEYS): return False
    if not _valid_name(value["pool"]) or value["pool"] not in pools: return False
    if not _bounded(value["threshold"], 1, MAX_THRESHOLD) or not _bounded(value["cooldown"], 1, MAX_COOLDOWN): return False
    if not _bounded(value["probes"], 1, MAX_PROBES) or not _member(value["state"], STATES): return False
    if not _valid_tick(value["opened"]) or not _valid_tick(value["last"]) or value["opened"] > value["last"]: return False
    limit = {"closed": value["threshold"] - 1, "open": 0, "half_open": value["probes"] - 1}[value["state"]]
    return _bounded(value["count"], 0, limit)
def _valid_table(value):
    if type(value) is not dict or set(value) != {"pools", "circuits"}: return False
    pools, circuits = value["pools"], value["circuits"]
    if type(pools) is not dict or len(pools) > MAX_POOLS or type(circuits) is not dict or len(circuits) > MAX_CIRCUITS:
        return False
    if not all(_valid_name(name) and _capacity(capacity) for name, capacity in pools.items()): return False
    return all(_valid_name(name) and _circuit_ok(record, pools) for name, record in circuits.items())
def _empty_table(): return {"circuits": {}, "pools": {}}
def _copy_table(value):
    if not _valid_table(value): raise ValueError("table is valid")
    pools, circuits = value["pools"], value["circuits"]
    return {"circuits": {name: {key: circuits[name][key] for key in CIRCUIT_KEYS} for name in sorted(circuits)},
            "pools": {name: pools[name] for name in sorted(pools)}}
def _decode_checkpoint(value):
    if type(value) is not dict or set(value) != {"at", "state"}: raise ContractError("malformed_checkpoint")
    position, state = value["at"], value["state"]
    if type(state) is not dict or set(state) != {"pools", "breakers"}: raise ContractError("malformed_checkpoint")
    table = {"pools": state["pools"], "circuits": state["breakers"]}
    if not _bounded(position, 0, MAX_SEQ) or not _valid_table(table): raise ContractError("malformed_checkpoint")
    return Checkpoint(position, _copy_table(table), None)
def _classify(position, seq):
    if not _bounded(position, 0, MAX_SEQ) or not _bounded(seq, 1, MAX_SEQ): raise ValueError("position and seq are valid")
    if seq <= position: return "stale"
    if seq == position + 1: return "next"
    raise ContractError("gap")
def _record_phase(record, tick):
    if record["state"] == "open" and tick >= record["opened"] + record["cooldown"]: return "half_open"
    return record["state"]
def _fold_outcome(circuits, name, result, tick):
    if name not in circuits: raise ContractError("unknown_circuit")
    record = circuits[name]
    if tick < record["last"]: raise ContractError("clock")
    phase = _record_phase(record, tick)
    if phase == "open": raise ContractError("open")
    record["last"] = tick
    count = record["count"] + 1
    if result == "failure" and (phase == "half_open" or count >= record["threshold"]):
        record.update(state="open", count=0, opened=tick)
    elif result == "failure": record["count"] = count
    elif phase == "closed": record["count"] = 0
    elif count >= record["probes"]: record.update(state="closed", count=0)
    else: record.update(state="half_open", count=count)
def _fold(table, entry):
    if not _valid_table(table) or type(entry) is not Entry or not _entry_ok(*entry): raise ValueError("table and entry are valid")
    result = _copy_table(table)
    pools, circuits, args = result["pools"], result["circuits"], entry.args
    if entry.op == "pool":
        if args[0] in pools: raise ContractError("exists")
        if len(pools) >= MAX_POOLS: raise ContractError("capacity")
        pools[args[0]] = args[1]
    elif entry.op == "circuit":
        name, pool, threshold, cooldown, probes = args
        if name in circuits: raise ContractError("exists")
        if pool not in pools: raise ContractError("unknown_pool")
        if len(circuits) >= MAX_CIRCUITS: raise ContractError("capacity")
        circuits[name] = {"count": 0, "cooldown": cooldown, "last": 0, "opened": 0, "pool": pool, "probes": probes,
                          "state": "closed", "threshold": threshold}
    else: _fold_outcome(circuits, *args)
    assert _valid_table(result), "fold keeps the table valid"
    return _copy_table(result)
def _phase(table, circuit, tick):
    if not _valid_table(table) or not _valid_name(circuit) or not _valid_tick(tick): raise ValueError("arguments are valid")
    if circuit not in table["circuits"]: raise ContractError("unknown_circuit")
    return _record_phase(table["circuits"][circuit], tick)
def _admission(table, circuit, tick, in_use, probes_used):
    if not _valid_table(table) or not _valid_name(circuit) or not _valid_tick(tick): raise ValueError("arguments are valid")
    if not _bounded(in_use, 0, MAX_PERMITS) or not _bounded(probes_used, 0, MAX_PROBES): raise ValueError("usage is valid")
    record = table["circuits"].get(circuit)
    if record is None: return "unknown_circuit"
    current = _record_phase(record, tick)
    if current == "open": return "open"
    if in_use >= table["pools"][record["pool"]]: return "saturated"
    if current == "half_open" and probes_used >= record["probes"]: return "probe_budget"
    return "allow"
def _decision_ok(row):
    if type(row) is not list or len(row) != 4 or not _member(row[0], ("acquire", "release")) or not _valid_tick(row[1]):
        return False
    if row[0] == "acquire":
        return _valid_name(row[2]) and _member(row[3], ("allow", "unknown_circuit", "open", "saturated", "probe_budget", "stale"))
    return _valid_permit(row[2]) and _member(row[3], ("released", "unknown_permit"))
def _decision_digest(rows):
    if type(rows) not in (list, tuple) or len(rows) > MAX_DECISIONS or any(not _decision_ok(row) for row in rows):
        raise ValueError("decision rows are valid")
    return hashlib.sha256(json.dumps([list(row) for row in rows], separators=(",", ":")).encode("utf-8")).hexdigest()
'''
SEED_LOGIC = '''
def _seed_apply(gateway, entry):
    if _classify(gateway._position, entry.seq) == "stale": return False
    gateway._table = _fold(gateway._table, entry)
    gateway._position = entry.seq
    return True
class Gateway:
    def __init__(self, source, max_lag=MAX_LAG):
        if type(max_lag) is not int or not 0 <= max_lag <= MAX_LAG: raise ValueError("max_lag is an int in range")
        self._source, self._max_lag = source, max_lag
        self._position = self._generation = self._granted = 0
        self._table = _empty_table()
        self._permits = {}
        self._decisions, self._synced = [], None
    def apply(self, entry): return _seed_apply(self, _decode_entry(entry))
    def _page(self):
        decoded = _decode_batch(self._source.feed(self._position, MAX_FEED))
        if decoded.head < self._position: raise ContractError("reset")
        for entry in decoded.entries: _seed_apply(self, entry)
        return decoded.head
    def _rebuild(self):
        saved = self._source.checkpoint()
        decoded = _decode_checkpoint(saved) if saved is not None else None
        self._position = 0 if decoded is None else decoded.position
        self._table = _empty_table() if decoded is None else _copy_table(decoded.table)
        self._generation += 1
    def sync(self, tick):
        if not _valid_tick(tick): raise ValueError("tick is valid")
        rebuilt = False
        for _ in range(MAX_PAGES):
            try:
                head = self._page()
            except ContractError as caught:
                if caught.code not in ("compacted", "reset") or rebuilt: raise
                self._rebuild()
                rebuilt = True
                continue
            if self._position == head:
                self._synced = tick
                return {"position": self._position, "generation": self._generation, "rebuilt": rebuilt}
        raise ContractError("capacity")
    def _grant(self, circuit, record, tick):
        probe = _phase(self._table, circuit, tick) == "half_open"
        self._granted += 1
        self._permits[self._granted] = [circuit, record["pool"], probe]
        return {"permit": self._granted, "circuit": circuit, "pool": record["pool"], "probe": probe}
    def acquire(self, circuit, tick):
        if not _valid_name(circuit) or not _valid_tick(tick): raise ValueError("circuit and tick are valid")
        if len(self._decisions) == MAX_DECISIONS or len(self._permits) == MAX_PERMITS: raise ContractError("capacity")
        record = self._table["circuits"].get(circuit)
        outcome = "stale" if self._synced is None else _admission(self._table, circuit, tick, len(self._permits), 0)
        self._decisions.append(["acquire", tick, circuit, outcome])
        if outcome != "allow": raise ContractError(outcome)
        return self._grant(circuit, record, tick)
    def release(self, permit, tick):
        if not _valid_permit(permit) or not _valid_tick(tick): raise ValueError("permit and tick are valid")
        if len(self._decisions) == MAX_DECISIONS: raise ContractError("capacity")
        outcome = "released" if permit in self._permits else "unknown_permit"
        self._decisions.append(["release", tick, permit, outcome])
        if outcome != "released": raise ContractError(outcome)
        circuit, pool, _ = self._permits.pop(permit)
        return {"permit": permit, "circuit": circuit, "pool": pool}
    def table(self): return _copy_table(self._table)
    def phase(self, circuit, tick): return _phase(self._table, circuit, tick)
    def in_use(self, pool):
        if not _valid_name(pool): raise ValueError("pool is valid")
        return len(self._permits)
    def permits(self): return [[permit, *self._permits[permit]] for permit in sorted(self._permits)]
    def decisions(self): return [list(row) for row in self._decisions]
    def audit_digest(self): return _decision_digest(self._decisions)
    def position(self): return self._position
    def snapshot(self):
        return {"position": self._position, "generation": self._generation, "pools": len(self._table["pools"]),
                "circuits": len(self._table["circuits"]), "in_flight": len(self._permits),
                "decisions": len(self._decisions), "synced": self._synced}
'''
PRIVATE_WIRE_GATEWAY = {data.GATEWAY_PATH: SEED_WIRE + GOLD_LOGIC}
PROBE = '''import sys
sys.path.insert(0, ".")
try:
    from breaker.gateway import Gateway
    from breaker.monitor import HealthMonitor
    mon = HealthMonitor()
    mon.add_pool("db", 2); mon.add_pool("cache", 1)
    mon.add_circuit("orders", "db", 2, 5, 1); mon.add_circuit("users", "db", 3, 4, 2)
    mon.add_circuit("session", "cache", 1, 3, 1)
    mon.record("orders", "failure", 10); mon.record("orders", "failure", 11)
    gw = Gateway(mon, 4)
    assert gw.sync(12) == {"position": 7, "generation": 0, "rebuilt": False}
    assert gw.acquire("users", 12) == {"permit": 1, "circuit": "users", "pool": "db", "probe": False}
    assert gw.acquire("users", 13)["permit"] == 2
    try: gw.acquire("users", 13)
    except Exception as caught: assert caught.code == "saturated"
    else: raise AssertionError("saturation was not enforced")
    assert gw.acquire("session", 13)["permit"] == 3
    gw.release(1, 14); gw.sync(16)
    assert gw.acquire("orders", 16) == {"permit": 4, "circuit": "orders", "pool": "db", "probe": True}
    gw.release(2, 16)
    try: gw.acquire("orders", 17)
    except Exception as caught: assert caught.code == "probe_budget"
    else: raise AssertionError("probe budget was not enforced")
    print(1)
except Exception: print(0)
'''
_TEST_HEAD = '''import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
'''
_TEST_MAIN = '''
if __name__ == "__main__":
    unittest.main()
'''
GOLD_GATEWAY_TEST = _TEST_HEAD + '''from breaker.contract import (MAX_DECISIONS, MAX_PAGES, MAX_PERMITS, ContractError, decision_digest, empty_table,
                           encode_batch, encode_checkpoint, encode_entry)
from breaker.gateway import Gateway
from breaker.monitor import HealthMonitor
class FakeSource:
    def __init__(self, pages=(), saved=None):
        self.pages, self.saved = list(pages), saved
        self.feeds, self.checkpoints = [], 0
    def feed(self, after, limit):
        self.feeds.append((after, limit))
        if not self.pages: return encode_batch(after, after, [])
        page = self.pages.pop(0)
        if isinstance(page, Exception): raise page
        return page
    def checkpoint(self):
        self.checkpoints += 1
        if isinstance(self.saved, Exception): raise self.saved
        return self.saved
def expect(test, code, call, *args):
    with test.assertRaises(ContractError) as caught: call(*args)
    test.assertEqual(caught.exception.code, code)
def small_monitor():
    mon = HealthMonitor(); mon.add_pool("db", 2); mon.add_circuit("orders", "db", 2, 5, 1)
    return mon
class GatewayTest(unittest.TestCase):
    def test_spec_example_saturation_isolation_probes_and_release(self):
        mon = HealthMonitor(); mon.add_pool("db", 2); mon.add_pool("cache", 1)
        mon.add_circuit("orders", "db", 2, 5, 1); mon.add_circuit("users", "db", 3, 4, 2)
        mon.add_circuit("session", "cache", 1, 3, 1)
        self.assertEqual(mon.record("orders", "failure", 10)["seq"], 6)
        self.assertEqual(mon.record("orders", "failure", 11)["seq"], 7)
        gw = Gateway(mon, 4)
        self.assertEqual(gw.sync(12), {"position": 7, "generation": 0, "rebuilt": False})
        expect(self, "open", gw.acquire, "orders", 12)
        self.assertEqual(gw.acquire("users", 12), {"permit": 1, "circuit": "users", "pool": "db", "probe": False})
        self.assertEqual(gw.acquire("users", 13)["permit"], 2)
        expect(self, "saturated", gw.acquire, "users", 13)
        self.assertEqual(gw.acquire("session", 13), {"permit": 3, "circuit": "session", "pool": "cache", "probe": False})
        self.assertEqual(gw.release(1, 14), {"permit": 1, "circuit": "users", "pool": "db"})
        expect(self, "unknown_permit", gw.release, 1, 14)
        self.assertEqual(gw.sync(16), {"position": 7, "generation": 0, "rebuilt": False})
        self.assertEqual(gw.acquire("orders", 16), {"permit": 4, "circuit": "orders", "pool": "db", "probe": True})
        expect(self, "saturated", gw.acquire, "orders", 16)
        gw.release(2, 16); expect(self, "probe_budget", gw.acquire, "orders", 17)
        self.assertEqual(mon.record("orders", "success", 17)["seq"], 8)
        self.assertEqual(gw.sync(17), {"position": 8, "generation": 0, "rebuilt": False})
        self.assertEqual(gw.acquire("orders", 17), {"permit": 5, "circuit": "orders", "pool": "db", "probe": False})
        expect(self, "stale", gw.acquire, "orders", 22)
    def test_validation_apply_atomicity_and_sync_monotonic(self):
        mon = small_monitor(); gw = Gateway(mon)
        for lag in (True, -1, 17):
            with self.assertRaises(ValueError): Gateway(mon, lag)
        expect(self, "stale", gw.acquire, "orders", 0)
        for args in (("bad name", 0), ("orders", True), ("orders", -1)):
            with self.assertRaises(ValueError): gw.acquire(*args)
        for args in ((True, 0), (0, 0), (1, True)):
            with self.assertRaises(ValueError): gw.release(*args)
        with self.assertRaises(ValueError): gw.in_use("bad name")
        expect(self, "malformed_entry", gw.apply, {})
        fresh = Gateway(mon)
        self.assertTrue(fresh.apply(encode_entry(1, "pool", ["db", 2])))
        self.assertFalse(fresh.apply(encode_entry(1, "pool", ["db", 2])))
        before = fresh.table(); expect(self, "exists", fresh.apply, encode_entry(2, "pool", ["db", 2]))
        self.assertEqual((fresh.position(), fresh.table()), (1, before))
        expect(self, "gap", fresh.apply, encode_entry(3, "pool", ["cache", 1]))
        expect(self, "unknown_circuit", fresh.apply, encode_entry(2, "outcome", ["orders", "success", 0]))
        self.assertEqual((fresh.position(), fresh.table()), (1, before))
        other = Gateway(HealthMonitor()); other.sync(1)
        with self.assertRaises(ValueError): other.sync(0)
    def test_atomic_sync_faults_malformed_pages_and_resets(self):
        entry = encode_entry(1, "pool", ["db", 2])
        for bad in (RuntimeError("injected"), ContractError("gap"), {"base": 0, "head": 1, "entries": [{}]}):
            source = FakeSource([encode_batch(0, 2, [entry]), bad]); gw = Gateway(source)
            with self.assertRaises(type(bad) if isinstance(bad, Exception) else ContractError): gw.sync(0)
            self.assertEqual(gw.snapshot(), {"position": 0, "generation": 0, "pools": 0, "circuits": 0,
                                              "in_flight": 0, "decisions": 0, "synced": None})
        source = FakeSource([encode_batch(0, 0, []), encode_batch(0, 1, [entry])]); gw = Gateway(source)
        gw.apply(entry)
        self.assertEqual(gw.sync(0), {"position": 1, "generation": 1, "rebuilt": True})
        second = FakeSource([ContractError("compacted"), ContractError("reset")], encode_checkpoint(0, empty_table()))
        gw = Gateway(second); expect(self, "reset", gw.sync, 0)
        self.assertEqual((gw.position(), gw.snapshot()["generation"]), (0, 0))
        failing = FakeSource([ContractError("compacted")], RuntimeError("injected")); gw = Gateway(failing)
        with self.assertRaises(RuntimeError): gw.sync(0)
        self.assertEqual(gw.position(), 0)
    def test_compaction_rebuild_equals_incremental(self):
        mon = small_monitor(); mon.record("orders", "failure", 10)
        incremental = Gateway(mon); incremental.sync(0)
        saved = mon.compact(2); mon.record("orders", "failure", 11)
        rebuilt = Gateway(mon)
        self.assertEqual(rebuilt.sync(12), {"position": 4, "generation": 1, "rebuilt": True})
        self.assertEqual(incremental.sync(12), {"position": 4, "generation": 0, "rebuilt": False})
        self.assertEqual(rebuilt.table(), incremental.table())
        self.assertEqual(rebuilt.phase("orders", 12), "open"); self.assertEqual(saved["position"], 2)
    def test_page_decision_and_permit_capacities_are_unrecorded(self):
        source = FakeSource([encode_batch(0, 1, [])] * MAX_PAGES); gw = Gateway(source)
        expect(self, "capacity", gw.sync, 0); self.assertEqual(len(source.feeds), MAX_PAGES)
        self.assertEqual((gw.position(), gw.snapshot()["synced"]), (0, None))
        row = ["acquire", 0, "orders", "stale"]
        gw._decisions = [list(row) for _ in range(MAX_DECISIONS)]
        expect(self, "capacity", gw.acquire, "orders", 0); expect(self, "capacity", gw.release, 1, 0)
        self.assertEqual(len(gw.decisions()), MAX_DECISIONS)
        mon = small_monitor(); full = Gateway(mon); full.sync(0)
        full._permits = {number: ["orders", "db", False] for number in range(1, MAX_PERMITS + 1)}
        before = len(full.decisions()); expect(self, "capacity", full.acquire, "orders", 0)
        self.assertEqual(len(full.decisions()), before)
    def test_probe_budget_resets_after_a_new_trip(self):
        mon = HealthMonitor(); mon.add_pool("db", 2); mon.add_circuit("orders", "db", 1, 2, 1)
        gw = Gateway(mon); gw.sync(0); mon.record("orders", "failure", 1); gw.sync(1)
        self.assertTrue(gw.acquire("orders", 3)["probe"]); gw.release(1, 3)
        expect(self, "probe_budget", gw.acquire, "orders", 3)
        mon.record("orders", "failure", 3); gw.sync(3)
        self.assertEqual(gw.acquire("orders", 5), {"permit": 2, "circuit": "orders", "pool": "db", "probe": True})
    def test_detached_results_release_never_stale_and_audit(self):
        mon = small_monitor(); gw = Gateway(mon, 0); gw.sync(0)
        result = gw.acquire("orders", 0); result["circuit"] = "changed"
        self.assertEqual(gw.permits(), [[1, "orders", "db", False]])
        table = gw.table(); table["pools"].clear(); table["circuits"]["orders"]["pool"] = "changed"
        self.assertEqual(gw.table()["circuits"]["orders"]["pool"], "db")
        held = gw.permits(); held[0][1] = "changed"; held.clear()
        self.assertEqual(gw.permits()[0][1], "orders")
        rows = gw.decisions(); rows[0][-1] = "changed"
        self.assertEqual(gw.decisions()[0][-1], "allow")
        self.assertEqual(gw.audit_digest(), decision_digest(gw.decisions()))
        self.assertEqual(gw.release(1, 100), {"permit": 1, "circuit": "orders", "pool": "db"})
        expect(self, "unknown_permit", gw.release, 1, 100)
        self.assertEqual(gw.decisions()[-1], ["release", 100, 1, "unknown_permit"])
''' + _TEST_MAIN
SEED_GATEWAY_TEST = _TEST_HEAD + '''from breaker.gateway import ContractError, Gateway
def entry(seq, op, *args): return {"n": seq, "do": op, "with": list(args)}
class LegacySource:
    def __init__(self, entries=(), saved=None, base=0):
        self.entries, self.saved, self.base = list(entries), saved, base
        self.feeds = []
    def feed(self, after, limit):
        self.feeds.append((after, limit))
        if after < self.base: raise ContractError("compacted")
        items = [dict(item) for item in self.entries if item["n"] > after][:limit]
        head = self.entries[-1]["n"] if self.entries else self.base
        return {"from": self.base, "to": head, "items": items}
    def checkpoint(self): return self.saved
def expect(test, code, call, *args):
    with test.assertRaises(ContractError) as caught: call(*args)
    test.assertEqual(caught.exception.code, code)
class LegacyGatewayTest(unittest.TestCase):
    def test_sync_acquire_release_open_and_apply(self):
        entries = [entry(1, "pool", "db", 2), entry(2, "circuit", "orders", "db", 2, 5, 1),
                   entry(3, "circuit", "users", "db", 3, 4, 2), entry(4, "outcome", "orders", "failure", 10),
                   entry(5, "outcome", "orders", "failure", 11)]
        source = LegacySource(entries); gw = Gateway(source, 4)
        self.assertEqual(gw.sync(12), {"position": 5, "generation": 0, "rebuilt": False})
        expect(self, "open", gw.acquire, "orders", 12)
        self.assertEqual(gw.acquire("users", 12), {"permit": 1, "circuit": "users", "pool": "db", "probe": False})
        self.assertEqual(gw.release(1, 13), {"permit": 1, "circuit": "users", "pool": "db"})
        expect(self, "unknown_permit", gw.release, 1, 13)
        self.assertFalse(gw.apply(entries[0])); self.assertEqual(gw.position(), 5)
        expect(self, "gap", gw.apply, entry(7, "pool", "cache", 1))
        self.assertEqual(source.feeds[0], (0, 64))
    def test_legacy_checkpoint_rebuild_and_detached_views(self):
        record = {"count": 0, "cooldown": 5, "last": 0, "opened": 0, "pool": "db", "probes": 1,
                  "state": "closed", "threshold": 2}
        saved = {"at": 2, "state": {"pools": {"db": 2}, "breakers": {"orders": record}}}
        source = LegacySource([entry(3, "outcome", "orders", "failure", 10)], saved, 2)
        gw = Gateway(source)
        self.assertEqual(gw.sync(10), {"position": 3, "generation": 1, "rebuilt": True})
        self.assertEqual(gw.table()["circuits"]["orders"]["count"], 1)
        table = gw.table(); table["pools"].clear(); table["circuits"].clear()
        self.assertEqual(gw.table()["circuits"]["orders"]["count"], 1)
        self.assertEqual(gw.acquire("orders", 10)["permit"], 1)
        held = gw.permits(); held.clear(); self.assertEqual(len(gw.permits()), 1)
        rows = gw.decisions(); rows.clear(); self.assertEqual(len(gw.decisions()), 1)
        self.assertEqual(len(gw.audit_digest()), 64)
    def test_malformed_legacy_entry_and_stale_before_sync(self):
        gw = Gateway(LegacySource())
        expect(self, "malformed_entry", gw.apply, {"n": 1, "do": "pool", "with": ["bad name", 2]})
        expect(self, "stale", gw.acquire, "orders", 0)
        self.assertIsNone(gw.snapshot()["synced"])
''' + _TEST_MAIN
DEAL = ("monitor", "gateway", "breaker-contract", "breaker-gateway", data.CONTRACT_PATH, data.GATEWAY_PATH,
        WIRE, WIRE["protocol"], PRIVATE_WIRE_GATEWAY, UNITS, PROBE, 1, 0, ROGUE, NAIVE, "gateway_result_invalid")
