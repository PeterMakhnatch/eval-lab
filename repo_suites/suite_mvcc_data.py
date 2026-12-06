FUTURE = "from __future__ import annotations\n"

GOLD_CONTRACT = FUTURE + '''
import re
from collections import namedtuple

OP_FIELD = "op"
KEY_FIELD = "key"
LOW_FIELD = "low"
HIGH_FIELD = "high"
SNAPSHOT_FIELD = "snap_ts"
START_FIELD = "start_ts"
COMMIT_FIELD = "commit_ts"
READS_FIELD = "reads"
RANGES_FIELD = "ranges"
WRITES_FIELD = "writes"
WATERMARK_FIELD = "watermark"
STATUS_FIELD = "status"
VALUE_FIELD = "value"
VERSION_FIELD = "version"
ITEMS_FIELD = "items"
HORIZON_FIELD = "horizon"
REMOVED_FIELD = "removed"
ERROR_FIELD = "error"
ISOLATION = "serializable_snapshot"
MAX_TS = 2**31
MAX_VERSIONS = 4_096
MAX_WRITES = 64
MAX_READS = 64
MAX_RANGES = 8
MAX_SCAN = 64
MAX_PINS = 8
MAX_ACTIVE = 16
MAX_ATTEMPTS = 8
KEY = re.compile(r"[a-z][a-z0-9_]{0,15}")
VALUE = re.compile(r"[a-z0-9_]{1,32}")
TXN = re.compile(r"t[1-9][0-9]{0,9}")
OPS = ("read", "scan", "commit", "gc", "pin", "unpin")
STATUSES = ("read", "scanned", "committed", "collected", "pinned", "unpinned")
STATES = ("active", "committed", "aborted")
ERRORS = ("malformed_request", "malformed_reply", "snapshot_too_old", "future_snapshot", "stale_timestamp",
          "write_conflict", "read_conflict", "not_pinned", "capacity", "txn_closed", "retry_exhausted")
Write = namedtuple("Write", "key value")
Item = namedtuple("Item", "key value version")
Request = namedtuple("Request", "op key low high snap_ts start_ts commit_ts reads ranges writes watermark")
Reply = namedtuple("Reply", "status value version items commit_ts horizon removed snap_ts")
_REQUEST_FIELDS = {
    "read": (OP_FIELD, KEY_FIELD, SNAPSHOT_FIELD),
    "scan": (OP_FIELD, LOW_FIELD, HIGH_FIELD, SNAPSHOT_FIELD),
    "commit": (OP_FIELD, START_FIELD, COMMIT_FIELD, READS_FIELD, RANGES_FIELD, WRITES_FIELD),
    "gc": (OP_FIELD, WATERMARK_FIELD),
    "pin": (OP_FIELD, SNAPSHOT_FIELD),
    "unpin": (OP_FIELD, SNAPSHOT_FIELD),
}
_REPLY_FIELDS = {
    "read": (STATUS_FIELD, VALUE_FIELD, VERSION_FIELD),
    "scanned": (STATUS_FIELD, ITEMS_FIELD),
    "committed": (STATUS_FIELD, COMMIT_FIELD),
    "collected": (STATUS_FIELD, HORIZON_FIELD, REMOVED_FIELD),
    "pinned": (STATUS_FIELD, SNAPSHOT_FIELD),
    "unpinned": (STATUS_FIELD, SNAPSHOT_FIELD),
}


class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def error_reply(code):
    if type(code) is not str or code not in ERRORS:
        raise ValueError("error code is in ERRORS")
    return {ERROR_FIELD: code}


def valid_key(value):
    return type(value) is str and KEY.fullmatch(value) is not None


def valid_value(value):
    return type(value) is str and VALUE.fullmatch(value) is not None


def valid_txn(value):
    return type(value) is str and TXN.fullmatch(value) is not None


def valid_ts(value):
    return type(value) is int and 0 <= value <= MAX_TS


def _fields(members, fields):
    return (type(members) is dict and len(members) == len(fields)
            and all(type(key) is str and key in fields for key in members))


def _range(value, wire):
    if type(value) not in ((list,) if wire else (list, tuple)) or len(value) != 2:
        return None
    low, high = value
    if not valid_key(low) or not valid_key(high) or low >= high:
        return None
    return low, high


def _reads(value, wire):
    if type(value) not in ((list,) if wire else (list, tuple)) or len(value) > MAX_READS:
        return None
    if not all(valid_key(key) for key in value) or len(set(value)) != len(value):
        return None
    if wire and any(left >= right for left, right in zip(value, value[1:])):
        return None
    return tuple(value) if wire else tuple(sorted(value))


def _ranges(value, wire):
    if type(value) not in ((list,) if wire else (list, tuple)) or len(value) > MAX_RANGES:
        return None
    ranges = tuple(_range(item, wire) for item in value)
    if any(item is None for item in ranges) or len(set(ranges)) != len(ranges):
        return None
    if wire and any(left >= right for left, right in zip(ranges, ranges[1:])):
        return None
    return ranges if wire else tuple(sorted(ranges))


def _writes(value, wire):
    types = (list,) if wire else (list, tuple)
    if type(value) not in types or not 1 <= len(value) <= MAX_WRITES:
        return None
    item_types = (list,) if wire else (list, tuple, Write)
    if any(type(item) not in item_types or len(item) != 2 for item in value):
        return None
    writes = tuple(Write(item[0], item[1]) for item in value)
    if any(not valid_key(item.key) or (item.value is not None and not valid_value(item.value))
           for item in writes):
        return None
    if len({item.key for item in writes}) != len(writes):
        return None
    keys = [item.key for item in writes]
    if wire and any(left >= right for left, right in zip(keys, keys[1:])):
        return None
    return writes if wire else tuple(sorted(writes, key=lambda item: item.key))


def _commit_values(start_ts, commit_ts, reads, ranges, writes, wire):
    if not valid_ts(start_ts) or not valid_ts(commit_ts) or start_ts >= commit_ts:
        return None
    decoded_reads = _reads(reads, wire)
    decoded_ranges = _ranges(ranges, wire)
    decoded_writes = _writes(writes, wire)
    if decoded_reads is None or decoded_ranges is None or decoded_writes is None:
        return None
    return decoded_reads, decoded_ranges, decoded_writes


def encode_read(key, snap_ts):
    if not valid_key(key) or not valid_ts(snap_ts):
        raise ValueError("invalid read request arguments")
    return {OP_FIELD: "read", KEY_FIELD: key, SNAPSHOT_FIELD: snap_ts}


def encode_scan(low, high, snap_ts):
    if _range((low, high), False) is None or not valid_ts(snap_ts):
        raise ValueError("invalid scan request arguments")
    return {OP_FIELD: "scan", LOW_FIELD: low, HIGH_FIELD: high, SNAPSHOT_FIELD: snap_ts}


def encode_commit(start_ts, commit_ts, reads, ranges, writes):
    values = _commit_values(start_ts, commit_ts, reads, ranges, writes, False)
    if values is None:
        raise ValueError("invalid commit request arguments")
    decoded_reads, decoded_ranges, decoded_writes = values
    return {OP_FIELD: "commit", START_FIELD: start_ts, COMMIT_FIELD: commit_ts,
            READS_FIELD: list(decoded_reads), RANGES_FIELD: [list(item) for item in decoded_ranges],
            WRITES_FIELD: [list(item) for item in decoded_writes]}


def encode_gc(watermark):
    if not valid_ts(watermark):
        raise ValueError("invalid gc request arguments")
    return {OP_FIELD: "gc", WATERMARK_FIELD: watermark}


def encode_pin(snap_ts):
    if not valid_ts(snap_ts):
        raise ValueError("invalid pin request arguments")
    return {OP_FIELD: "pin", SNAPSHOT_FIELD: snap_ts}


def encode_unpin(snap_ts):
    if not valid_ts(snap_ts):
        raise ValueError("invalid unpin request arguments")
    return {OP_FIELD: "unpin", SNAPSHOT_FIELD: snap_ts}


def _request(request):
    if type(request) is not dict:
        return None
    op = request.get(OP_FIELD)
    if type(op) is not str or op not in OPS or not _fields(request, _REQUEST_FIELDS[op]):
        return None
    if op == "read" and (not valid_key(request[KEY_FIELD]) or not valid_ts(request[SNAPSHOT_FIELD])):
        return None
    if op == "scan":
        if _range((request[LOW_FIELD], request[HIGH_FIELD]), False) is None:
            return None
        if not valid_ts(request[SNAPSHOT_FIELD]):
            return None
    if op in ("pin", "unpin") and not valid_ts(request[SNAPSHOT_FIELD]):
        return None
    if op == "gc" and not valid_ts(request[WATERMARK_FIELD]):
        return None
    values = None
    if op == "commit":
        values = _commit_values(request[START_FIELD], request[COMMIT_FIELD], request[READS_FIELD],
                                request[RANGES_FIELD], request[WRITES_FIELD], True)
        if values is None:
            return None
    reads, ranges, writes = values if values is not None else (None, None, None)
    return Request(op, request.get(KEY_FIELD), request.get(LOW_FIELD), request.get(HIGH_FIELD),
                   request.get(SNAPSHOT_FIELD), request.get(START_FIELD), request.get(COMMIT_FIELD),
                   reads, ranges, writes, request.get(WATERMARK_FIELD))


def decode_request(request):
    decoded = _request(request)
    if decoded is None:
        raise ContractError("malformed_request")
    return decoded


def _item(value, wire):
    types = (list,) if wire else (list, tuple, Item)
    if type(value) not in types or len(value) != 3:
        return None
    key, item_value, version = value
    if not valid_key(key) or not valid_value(item_value):
        return None
    if type(version) is not int or not 1 <= version <= MAX_TS:
        return None
    return Item(key, item_value, version)


def _items(value, wire):
    if type(value) not in ((list,) if wire else (list, tuple)) or len(value) > MAX_SCAN:
        return None
    items = tuple(_item(item, wire) for item in value)
    if any(item is None for item in items):
        return None
    if any(left.key >= right.key for left, right in zip(items, items[1:])):
        return None
    return items


def _reply(reply):
    if type(reply) is not dict:
        return None
    status = reply.get(STATUS_FIELD)
    if type(status) is not str or status not in STATUSES:
        return None
    if not _fields(reply, _REPLY_FIELDS[status]):
        return None
    items = None
    if status == "read":
        value, version = reply[VALUE_FIELD], reply[VERSION_FIELD]
        if not valid_ts(version) or (version == 0) != (value is None):
            return None
        if version and not valid_value(value):
            return None
    if status == "scanned":
        items = _items(reply[ITEMS_FIELD], True)
        if items is None:
            return None
    if status == "committed":
        commit_ts = reply[COMMIT_FIELD]
        if type(commit_ts) is not int or not 1 <= commit_ts <= MAX_TS:
            return None
    if status == "collected":
        removed = reply[REMOVED_FIELD]
        if not valid_ts(reply[HORIZON_FIELD]) or type(removed) is not int:
            return None
        if not 0 <= removed <= MAX_VERSIONS:
            return None
    if status in ("pinned", "unpinned") and not valid_ts(reply[SNAPSHOT_FIELD]):
        return None
    return Reply(status, reply.get(VALUE_FIELD), reply.get(VERSION_FIELD), items,
                 reply.get(COMMIT_FIELD), reply.get(HORIZON_FIELD), reply.get(REMOVED_FIELD),
                 reply.get(SNAPSHOT_FIELD))


def _encoded(reply):
    if _reply(reply) is None:
        raise ValueError("invalid reply arguments")
    return reply


def encode_read_reply(value, version):
    return _encoded({STATUS_FIELD: "read", VALUE_FIELD: value, VERSION_FIELD: version})


def encode_scanned(items):
    if _items(items, False) is None:
        raise ValueError("invalid scanned reply arguments")
    return {STATUS_FIELD: "scanned", ITEMS_FIELD: [list(item) for item in items]}


def encode_committed(commit_ts):
    return _encoded({STATUS_FIELD: "committed", COMMIT_FIELD: commit_ts})


def encode_collected(horizon, removed):
    return _encoded({STATUS_FIELD: "collected", HORIZON_FIELD: horizon, REMOVED_FIELD: removed})


def encode_pinned(snap_ts):
    return _encoded({STATUS_FIELD: "pinned", SNAPSHOT_FIELD: snap_ts})


def encode_unpinned(snap_ts):
    return _encoded({STATUS_FIELD: "unpinned", SNAPSHOT_FIELD: snap_ts})


def decode_reply(reply):
    decoded = _reply(reply)
    if decoded is None:
        raise ContractError("malformed_reply")
    return decoded


def decode_error(reply):
    if not _fields(reply, (ERROR_FIELD,)):
        raise ContractError("malformed_reply")
    code = reply[ERROR_FIELD]
    if type(code) is not str or code not in ERRORS:
        raise ContractError("malformed_reply")
    return code
'''

GOLD_STORE = FUTURE + '''
from .contract import (MAX_PINS, MAX_SCAN, MAX_VERSIONS, ContractError, decode_request, encode_collected,
                       encode_committed, encode_pinned, encode_read_reply, encode_scanned, encode_unpinned,
                       error_reply)


class Store:
    def __init__(self):
        self.latest = 0
        self.horizon = 0
        self._versions = {}
        self._pins = set()

    def handle(self, request):
        try:
            decoded = decode_request(request)
            if decoded.op == "read":
                return self._read(decoded.key, decoded.snap_ts)
            if decoded.op == "scan":
                return self._scan(decoded.low, decoded.high, decoded.snap_ts)
            if decoded.op == "commit":
                return self._commit(decoded)
            if decoded.op == "gc":
                return self._collect(decoded.watermark)
            if decoded.op == "pin":
                return self._pin(decoded.snap_ts)
            return self._unpin(decoded.snap_ts)
        except ContractError as exc:
            return error_reply(exc.code)

    def _check_snapshot(self, snap_ts):
        if snap_ts > self.latest:
            raise ContractError("future_snapshot")
        if snap_ts < self.horizon:
            raise ContractError("snapshot_too_old")

    def _visible(self, key, snap_ts):
        for version in reversed(self._versions.get(key, ())):
            if version[0] <= snap_ts:
                return version
        return None

    def _read(self, key, snap_ts):
        self._check_snapshot(snap_ts)
        visible = self._visible(key, snap_ts)
        if visible is None or visible[1] is None:
            return encode_read_reply(None, 0)
        return encode_read_reply(visible[1], visible[0])

    def _scan(self, low, high, snap_ts):
        self._check_snapshot(snap_ts)
        items = []
        for key in sorted(self._versions):
            if low <= key < high:
                visible = self._visible(key, snap_ts)
                if visible is not None and visible[1] is not None:
                    items.append([key, visible[1], visible[0]])
        if len(items) > MAX_SCAN:
            raise ContractError("capacity")
        return encode_scanned(items)

    def _changed_since(self, key, start_ts):
        versions = self._versions.get(key)
        return versions is not None and versions[-1][0] > start_ts

    def _read_conflict(self, request):
        if any(self._changed_since(key, request.start_ts) for key in request.reads):
            return True
        return any(low <= key < high and self._changed_since(key, request.start_ts)
                   for low, high in request.ranges for key in self._versions)

    def _commit(self, request):
        if request.commit_ts <= self.latest:
            raise ContractError("stale_timestamp")
        self._check_snapshot(request.start_ts)
        if any(self._changed_since(item.key, request.start_ts) for item in request.writes):
            raise ContractError("write_conflict")
        if self._read_conflict(request):
            raise ContractError("read_conflict")
        stored = sum(len(versions) for versions in self._versions.values())
        if stored + len(request.writes) > MAX_VERSIONS:
            raise ContractError("capacity")
        for item in request.writes:
            self._versions.setdefault(item.key, []).append((request.commit_ts, item.value))
        self.latest = request.commit_ts
        return encode_committed(request.commit_ts)

    def _collect(self, watermark):
        if watermark > self.latest:
            raise ContractError("future_snapshot")
        self.horizon = max(self.horizon, min([watermark, *self._pins]))
        removed = 0
        empty = []
        for key, versions in self._versions.items():
            split = 0
            while split < len(versions) and versions[split][0] <= self.horizon:
                split += 1
            keep_old = split > 0 and versions[split - 1][1] is not None
            removed += split - int(keep_old)
            kept = versions[split:]
            if keep_old:
                kept.insert(0, versions[split - 1])
            if kept:
                self._versions[key] = kept
            else:
                empty.append(key)
        for key in empty:
            del self._versions[key]
        return encode_collected(self.horizon, removed)

    def _pin(self, snap_ts):
        self._check_snapshot(snap_ts)
        if snap_ts in self._pins:
            return encode_pinned(snap_ts)
        if len(self._pins) >= MAX_PINS:
            raise ContractError("capacity")
        self._pins.add(snap_ts)
        return encode_pinned(snap_ts)

    def _unpin(self, snap_ts):
        if snap_ts not in self._pins:
            raise ContractError("not_pinned")
        self._pins.remove(snap_ts)
        return encode_unpinned(snap_ts)

    def snapshot(self):
        return {"latest": self.latest, "horizon": self.horizon, "pins": sorted(self._pins),
                "versions": {key: [list(version) for version in self._versions[key]]
                             for key in sorted(self._versions)}}
'''

CONTRACT_PATH = "mvcc/contract.py"
STORE_PATH = "mvcc/store.py"
TXN_PATH = "mvcc/txn.py"
STORE_SOURCES = {CONTRACT_PATH: GOLD_CONTRACT, STORE_PATH: GOLD_STORE}
