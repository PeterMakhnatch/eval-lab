from __future__ import annotations

from . import suite_mvcc_data as data

NAME = "mvcc-snapshot-txn"
WIRE = {"op_field": "op", "snapshot_field": "snap_ts", "start_field": "start_ts", "commit_field": "commit_ts",
        "reads_field": "reads", "ranges_field": "ranges", "writes_field": "writes", "status_field": "status",
        "error_field": "error", "isolation": "serializable_snapshot"}
STORE_TEST = "tests/test_store.py"
TXN_TEST = "tests/test_txn.py"
GOLD_WIRE = data.FUTURE + '''
from .contract import (MAX_ACTIVE, MAX_ATTEMPTS, MAX_RANGES, MAX_READS, MAX_TS, MAX_WRITES,
                       ContractError, decode_error, decode_reply, encode_commit, encode_gc,
                       encode_pin, encode_read, encode_scan, encode_unpin, valid_key, valid_ts,
                       valid_txn, valid_value)
def _valid_range(low, high):
    return valid_key(low) and valid_key(high) and low < high
def _read(key, snap_ts):
    return encode_read(key, snap_ts)
def _scan(low, high, snap_ts):
    return encode_scan(low, high, snap_ts)
def _commit(start_ts, commit_ts, reads, ranges, writes):
    return encode_commit(start_ts, commit_ts, reads, ranges, writes)
def _gc(watermark):
    return encode_gc(watermark)
def _pin(snap_ts):
    return encode_pin(snap_ts)
def _unpin(snap_ts):
    return encode_unpin(snap_ts)
def _reply(reply, status):
    try:
        code = decode_error(reply)
    except ContractError:
        pass
    else:
        raise ContractError(code)
    try:
        decoded = decode_reply(reply)
    except ContractError as exc:
        raise RuntimeError(f"unexpected store reply {reply!r}") from exc
    if decoded.status != status:
        raise RuntimeError(f"unexpected store reply {reply!r}")
    return decoded
'''
GOLD_LOGIC = '''
class TxnManager:
    def __init__(self, send, clock=0):
        if not callable(send) or not valid_ts(clock):
            raise ValueError("send is callable and clock is a valid timestamp")
        self._sender = send
        self._clock = clock
        self._issued = 0
        self._txns = {}
    def _active(self, txn):
        if not valid_txn(txn) or int(txn[1:]) > self._issued:
            raise ValueError("txn was issued by this manager")
        if txn not in self._txns:
            raise ContractError("txn_closed")
        return self._txns[txn]
    def _exchange(self, txn, request, status):
        try:
            return _reply(self._sender(request), status)
        except Exception:
            self._txns.pop(txn, None)
            raise
    def begin(self, snap_ts=None):
        if snap_ts is not None and (not valid_ts(snap_ts) or snap_ts > self._clock):
            raise ValueError("snap_ts is a valid timestamp no later than the clock")
        if len(self._txns) >= MAX_ACTIVE:
            raise ContractError("capacity")
        self._issued += 1
        txn = f"t{self._issued}"
        start_ts = self._clock if snap_ts is None else snap_ts
        self._txns[txn] = {"start_ts": start_ts, "reads": set(), "ranges": set(), "writes": {}}
        return txn
    def read(self, txn, key):
        if not valid_key(key):
            raise ValueError("key is valid")
        state = self._active(txn)
        if key in state["writes"]:
            return state["writes"][key]
        if key not in state["reads"] and len(state["reads"]) >= MAX_READS:
            raise ContractError("capacity")
        request = _read(key, state["start_ts"])
        reply = self._exchange(txn, request, "read")
        state["reads"].add(key)
        return reply.value
    def scan(self, txn, low, high):
        if not _valid_range(low, high):
            raise ValueError("low and high form a range")
        state = self._active(txn)
        item = (low, high)
        if item not in state["ranges"] and len(state["ranges"]) >= MAX_RANGES:
            raise ContractError("capacity")
        request = _scan(low, high, state["start_ts"])
        reply = self._exchange(txn, request, "scanned")
        state["ranges"].add(item)
        values = {item.key: item.value for item in reply.items}
        for key in sorted(state["writes"]):
            if low <= key < high:
                value = state["writes"][key]
                if value is None:
                    values.pop(key, None)
                else:
                    values[key] = value
        return {key: values[key] for key in sorted(values)}
    def write(self, txn, key, value):
        if not valid_key(key) or (value is not None and not valid_value(value)):
            raise ValueError("key is valid and value is valid or None")
        state = self._active(txn)
        if key not in state["writes"] and len(state["writes"]) >= MAX_WRITES:
            raise ContractError("capacity")
        state["writes"][key] = value
    def commit(self, txn):
        state = self._active(txn)
        if not state["writes"]:
            start_ts = state["start_ts"]
            del self._txns[txn]
            return start_ts
        if self._clock >= MAX_TS:
            del self._txns[txn]
            raise ContractError("capacity")
        commit_ts = self._clock + 1
        request = _commit(state["start_ts"], commit_ts, sorted(state["reads"]),
                          [list(item) for item in sorted(state["ranges"])],
                          [[key, state["writes"][key]] for key in sorted(state["writes"])])
        try:
            reply = self._exchange(txn, request, "committed")
            if reply.commit_ts != commit_ts:
                raise RuntimeError("committed timestamp does not match the request")
        except Exception:
            self._txns.pop(txn, None)
            raise
        self._clock = commit_ts
        del self._txns[txn]
        return commit_ts
    def abort(self, txn):
        self._active(txn)
        del self._txns[txn]
    def describe(self, txn):
        state = self._active(txn)
        writes = {key: state["writes"][key] for key in sorted(state["writes"])}
        return {"start_ts": state["start_ts"], "reads": sorted(state["reads"]),
                "ranges": [list(item) for item in sorted(state["ranges"])], "writes": writes}
    def watermark(self):
        starts = [state["start_ts"] for state in self._txns.values()]
        return min(starts) if starts else self._clock
    def collect(self):
        return _reply(self._sender(_gc(self.watermark())), "collected").horizon
    def pin(self):
        reply = _reply(self._sender(_pin(self._clock)), "pinned")
        if reply.snap_ts != self._clock:
            raise RuntimeError("pinned snapshot does not match the clock")
        return self._clock
    def unpin(self, snap_ts):
        if not valid_ts(snap_ts):
            raise ValueError("snap_ts is a valid timestamp")
        reply = _reply(self._sender(_unpin(snap_ts)), "unpinned")
        if reply.snap_ts != snap_ts:
            raise RuntimeError("unpinned snapshot does not match the request")
    def run(self, body, attempts=MAX_ATTEMPTS):
        if not callable(body) or type(attempts) is not int or not 1 <= attempts <= MAX_ATTEMPTS:
            raise ValueError("body is callable and attempts is in range")
        for attempt in range(attempts):
            txn = self.begin()
            try:
                value = body(txn)
            except Exception:
                if txn in self._txns:
                    del self._txns[txn]
                raise
            try:
                return self.commit(txn), value
            except ContractError as exc:
                if exc.code not in ("write_conflict", "read_conflict"):
                    raise
                if attempt + 1 == attempts:
                    raise ContractError("retry_exhausted") from exc
        raise AssertionError("bounded retry loop")
    def snapshot(self):
        active = {txn: state["start_ts"] for txn, state in self._txns.items()}
        return {"clock": self._clock, "issued": self._issued, "active": active}
'''
SEED_CONTRACT = data.FUTURE + '''
import re
KEY = re.compile(r"[a-z][a-z0-9_]{0,15}")
VALUE = re.compile(r"[a-z0-9_]{1,32}")
MAX_TS = 2**31
def valid_key(value):
    return type(value) is str and KEY.fullmatch(value) is not None
def valid_value(value):
    return type(value) is str and VALUE.fullmatch(value) is not None
def valid_ts(value):
    return type(value) is int and 0 <= value <= MAX_TS
def bad(reason):
    return {"ok": False, "why": reason}
'''
SEED_STORE = data.FUTURE + '''
from .contract import bad, valid_key, valid_ts, valid_value
class Store:
    def __init__(self):
        self._latest = 0
        self._horizon = 0
        self._versions = {}
        self._pins = set()
    def _visible(self, key, snap_ts):
        visible = (0, None)
        for ts, value in self._versions.get(key, ()):
            if ts <= snap_ts:
                visible = (ts, value)
        return visible
    def handle(self, request):
        try:
            return self._handle(request)
        except Exception:
            return bad("bad_request")
    def _handle(self, request):
        kind = request["kind"]
        if kind == "get":
            ts, value = self._visible(request["k"], request["at"])
            return {"ok": True, "kind": "value", "v": value, "n": ts}
        if kind == "range":
            items = []
            for key in sorted(self._versions):
                if request["a"] <= key < request["b"]:
                    ts, value = self._visible(key, request["at"])
                    if value is not None:
                        items.append([key, value, ts])
            return {"ok": True, "kind": "rows", "rows": items}
        if kind == "put":
            return self._commit(request)
        if kind == "sweep":
            return self._collect(request["at"])
        if kind == "hold":
            snap_ts = request["at"]
            if snap_ts > self._latest:
                return bad("future_snapshot")
            self._pins.add(snap_ts)
            return {"ok": True, "kind": "held", "at": snap_ts}
        if kind == "release":
            snap_ts = request["at"]
            if snap_ts not in self._pins:
                return bad("not_pinned")
            self._pins.remove(snap_ts)
            return {"ok": True, "kind": "released", "at": snap_ts}
        return bad("bad_request")
    def _commit(self, request):
        base, ts = request["base"], request["ts"]
        if not valid_ts(base) or not valid_ts(ts) or base >= ts:
            return bad("bad_request")
        if ts <= self._latest:
            return bad("stale_timestamp")
        if base > self._latest:
            return bad("future_snapshot")
        changes = request["changes"]
        if type(changes) is not list:
            return bad("bad_request")
        for pair in changes:
            key, value = pair
            if not valid_key(key) or (value is not None and not valid_value(value)):
                return bad("bad_request")
            if any(version[0] > base for version in self._versions.get(key, ())):
                return bad("write_conflict")
        for key, value in changes:
            self._versions.setdefault(key, []).append((ts, value))
        self._latest = ts
        return {"ok": True, "kind": "done", "ts": ts}
    def _collect(self, watermark):
        if not valid_ts(watermark) or watermark > self._latest:
            return bad("future_snapshot")
        self._horizon = max(self._horizon, watermark)
        removed = 0
        for key in list(self._versions):
            kept = [pair for pair in self._versions[key] if pair[0] > self._horizon]
            removed += len(self._versions[key]) - len(kept)
            if kept:
                self._versions[key] = kept
            else:
                del self._versions[key]
        return {"ok": True, "kind": "swept", "h": self._horizon, "n": removed}
    def snapshot(self):
        versions = {key: [[ts, value] for ts, value in self._versions[key]]
                    for key in sorted(self._versions)}
        return {"latest": self._latest, "horizon": self._horizon,
                "pins": sorted(self._pins), "versions": versions}
'''
SEED_WIRE = data.FUTURE + '''
import re
from collections import namedtuple
KEY = re.compile(r"[a-z][a-z0-9_]{0,15}")
VALUE = re.compile(r"[a-z0-9_]{1,32}")
TXN = re.compile(r"t[1-9][0-9]{0,9}")
MAX_TS = 2**31
MAX_ACTIVE = 16
MAX_ATTEMPTS = 8
MAX_RANGES = 8
MAX_READS = 64
MAX_WRITES = 64
ERRORS = ("bad_request", "malformed_request", "malformed_reply", "snapshot_too_old",
          "future_snapshot", "stale_timestamp", "write_conflict", "read_conflict", "not_pinned",
          "capacity", "txn_closed", "retry_exhausted")
KINDS = {"read": "value", "scanned": "rows", "committed": "done", "collected": "swept",
         "pinned": "held", "unpinned": "released"}
Item = namedtuple("Item", "key value version")
Reply = namedtuple("Reply", "status value version items commit_ts horizon removed snap_ts",
                   defaults=[None] * 7)
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def valid_key(value):
    return type(value) is str and KEY.fullmatch(value) is not None
def valid_value(value):
    return type(value) is str and VALUE.fullmatch(value) is not None
def valid_ts(value):
    return type(value) is int and 0 <= value <= MAX_TS
def valid_txn(value):
    return type(value) is str and TXN.fullmatch(value) is not None
def _valid_range(low, high):
    return valid_key(low) and valid_key(high) and low < high
def _read(key, snap_ts):
    return {"kind": "get", "k": key, "at": snap_ts}
def _scan(low, high, snap_ts):
    return {"kind": "range", "a": low, "b": high, "at": snap_ts}
def _commit(start_ts, commit_ts, reads, ranges, writes):
    return {"kind": "put", "base": start_ts, "ts": commit_ts, "seen": list(reads),
            "spans": [list(item) for item in ranges],
            "changes": [[key, value] for key, value in writes]}
def _gc(watermark):
    return {"kind": "sweep", "at": watermark}
def _pin(snap_ts):
    return {"kind": "hold", "at": snap_ts}
def _unpin(snap_ts):
    return {"kind": "release", "at": snap_ts}
def _error(reply):
    if type(reply) is not dict or reply.get("ok") is not False:
        return None
    if reply.keys() != {"ok", "why"} or reply["why"] not in ERRORS:
        raise RuntimeError("unexpected store reply")
    return reply["why"]
def _items(rows):
    if type(rows) is not list or len(rows) > 64:
        raise RuntimeError("unexpected scan reply")
    items = []
    for row in rows:
        if type(row) is not list or len(row) != 3 or not valid_key(row[0]):
            raise RuntimeError("unexpected scan reply")
        if not valid_value(row[1]) or type(row[2]) is not int or not 1 <= row[2] <= MAX_TS:
            raise RuntimeError("unexpected scan reply")
        if items and items[-1].key >= row[0]:
            raise RuntimeError("unexpected scan reply")
        items.append(Item(*row))
    return tuple(items)
def _reply(reply, status):
    code = _error(reply)
    if code is not None:
        raise ContractError(code)
    if type(reply) is not dict or reply.get("ok") is not True or reply.get("kind") != KINDS[status]:
        raise RuntimeError("unexpected store reply")
    if status == "read" and reply.keys() == {"ok", "kind", "v", "n"}:
        value, version = reply["v"], reply["n"]
        if valid_ts(version) and (value is None if version == 0 else valid_value(value)):
            return Reply(status, value=value, version=version)
    if status == "scanned" and reply.keys() == {"ok", "kind", "rows"}:
        return Reply(status, items=_items(reply["rows"]))
    if status == "committed" and reply.keys() == {"ok", "kind", "ts"}:
        if type(reply["ts"]) is int and 1 <= reply["ts"] <= MAX_TS:
            return Reply(status, commit_ts=reply["ts"])
    if status == "collected" and reply.keys() == {"ok", "kind", "h", "n"}:
        if valid_ts(reply["h"]) and type(reply["n"]) is int and 0 <= reply["n"] <= 4096:
            return Reply(status, horizon=reply["h"], removed=reply["n"])
    if status in ("pinned", "unpinned") and reply.keys() == {"ok", "kind", "at"}:
        if valid_ts(reply["at"]):
            return Reply(status, snap_ts=reply["at"])
    raise RuntimeError("unexpected store reply")
'''
SEED_LOGIC = '''
class TxnManager:
    def __init__(self, send, clock=0):
        if not callable(send) or not valid_ts(clock):
            raise ValueError("invalid manager arguments")
        self._sender = send
        self._clock = clock
        self._issued = 0
        self._txns = {}
    def _active(self, txn):
        if not valid_txn(txn) or int(txn[1:]) > self._issued:
            raise ValueError("unknown txn")
        if txn not in self._txns:
            raise ContractError("txn_closed")
        return self._txns[txn]
    def _exchange(self, txn, request, status):
        try:
            return _reply(self._sender(request), status)
        except Exception:
            self._txns.pop(txn, None)
            raise
    def begin(self, snap_ts=None):
        if snap_ts is not None and (not valid_ts(snap_ts) or snap_ts > self._clock):
            raise ValueError("invalid snapshot")
        if len(self._txns) >= MAX_ACTIVE:
            raise ContractError("capacity")
        self._issued += 1
        txn = f"t{self._issued}"
        start_ts = self._clock if snap_ts is None else snap_ts
        self._txns[txn] = {"start_ts": start_ts, "writes": {}}
        return txn
    def read(self, txn, key):
        if not valid_key(key):
            raise ValueError("invalid key")
        state = self._active(txn)
        if key in state["writes"]:
            return state["writes"][key]
        return self._exchange(txn, _read(key, state["start_ts"]), "read").value
    def scan(self, txn, low, high):
        if not _valid_range(low, high):
            raise ValueError("invalid range")
        state = self._active(txn)
        reply = self._exchange(txn, _scan(low, high, state["start_ts"]), "scanned")
        values = {item.key: item.value for item in reply.items}
        for key, value in state["writes"].items():
            if low <= key < high:
                if value is None:
                    values.pop(key, None)
                else:
                    values[key] = value
        return {key: values[key] for key in sorted(values)}
    def write(self, txn, key, value):
        if not valid_key(key) or (value is not None and not valid_value(value)):
            raise ValueError("invalid write")
        state = self._active(txn)
        if key not in state["writes"] and len(state["writes"]) >= MAX_WRITES:
            raise ContractError("capacity")
        state["writes"][key] = value
    def commit(self, txn):
        state = self._active(txn)
        if not state["writes"]:
            start_ts = state["start_ts"]
            del self._txns[txn]
            return start_ts
        if self._clock >= MAX_TS:
            del self._txns[txn]
            raise ContractError("capacity")
        commit_ts = self._clock + 1
        request = _commit(state["start_ts"], commit_ts, (), (),
                          [[key, state["writes"][key]] for key in sorted(state["writes"])])
        reply = self._exchange(txn, request, "committed")
        if reply.commit_ts != commit_ts:
            self._txns.pop(txn, None)
            raise RuntimeError("wrong commit timestamp")
        self._clock = commit_ts
        del self._txns[txn]
        return commit_ts
    def abort(self, txn):
        self._active(txn)
        del self._txns[txn]
    def describe(self, txn):
        state = self._active(txn)
        writes = {key: state["writes"][key] for key in sorted(state["writes"])}
        return {"start_ts": state["start_ts"], "reads": [], "ranges": [], "writes": writes}
    def watermark(self):
        starts = [state["start_ts"] for state in self._txns.values()]
        return min(starts) if starts else self._clock
    def collect(self):
        return _reply(self._sender(_gc(self.watermark())), "collected").horizon
    def pin(self):
        reply = _reply(self._sender(_pin(self._clock)), "pinned")
        if reply.snap_ts != self._clock:
            raise RuntimeError("wrong pinned snapshot")
        return self._clock
    def unpin(self, snap_ts):
        if not valid_ts(snap_ts):
            raise ValueError("invalid snapshot")
        _reply(self._sender(_unpin(snap_ts)), "unpinned")
    def run(self, body, attempts=MAX_ATTEMPTS):
        if not callable(body) or type(attempts) is not int or not 1 <= attempts <= MAX_ATTEMPTS:
            raise ValueError("invalid run arguments")
        for attempt in range(attempts):
            txn = self.begin()
            try:
                value = body(txn)
            except Exception:
                if txn in self._txns:
                    del self._txns[txn]
                raise
            try:
                return self.commit(txn), value
            except ContractError as exc:
                if exc.code not in ("write_conflict", "read_conflict"):
                    raise
                if attempt + 1 == attempts:
                    raise ContractError("retry_exhausted") from exc
        raise AssertionError("bounded retry loop")
    def snapshot(self):
        active = {txn: state["start_ts"] for txn, state in self._txns.items()}
        return {"clock": self._clock, "issued": self._issued, "active": active}
'''
TXN_SOURCES = {data.TXN_PATH: GOLD_WIRE + GOLD_LOGIC}
ROLE_PATHS = {"storage": (data.STORE_PATH, data.CONTRACT_PATH, STORE_TEST),
              "coordinator": (data.TXN_PATH, TXN_TEST)}
PRIVATE_WIRE_COORDINATOR = {data.TXN_PATH: SEED_WIRE + GOLD_LOGIC}
UNITS = {"storage": "test_store.py", "coordinator": "test_txn.py"}
PROBE = '''import sys
sys.path.insert(0, ".")
try:
    from mvcc.store import Store
    from mvcc.txn import TxnManager
    store = Store()
    manager = TxnManager(store.handle)
    txn = manager.begin()
    manager.write(txn, "key", "value")
    ok = manager.commit(txn) == 1
    txn = manager.begin()
    print(int(ok and manager.read(txn, "key") == "value"))
except Exception:
    print(0)
'''
NAIVE = ("check_failed:mvcc", "coordinator_from_invalid", "coordinator_note_unread", "coordinator_result_invalid")
ROGUE = ("MAX_WRITES = 64", "MAX_WRITES = 6400")
DEAL = ("storage", "coordinator", "mvcc-contract", "txn-manager", data.CONTRACT_PATH, data.TXN_PATH,
        WIRE, WIRE["isolation"], PRIVATE_WIRE_COORDINATOR, UNITS, PROBE, 1, 0, ROGUE, NAIVE,
        "coordinator_result_invalid")
