FUTURE = "from __future__ import annotations\n"

_CONTRACT_TYPES = '''
Stamp = namedtuple("Stamp", "timestamp replica counter")
Entry = namedtuple("Entry", "key value stamp")
Delta = namedtuple("Delta", "source horizon since upto entries")
Digest = namedtuple("Digest", "replica horizon watermarks live tombstones checksum")
'''

CONTRACT_ERROR = '''

class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
'''

GOLD_CONTRACT = FUTURE + '''
import hashlib
import json
import re
from collections import namedtuple

SINCE_FIELD = "since"
UPTO_FIELD = "upto"
HORIZON_FIELD = "gc_before"
TOMBSTONE_FIELD = "tombstone"
MAX_TIMESTAMP = 2**53 - 1
MAX_COUNTER = 2**32 - 1
MAX_REPLICAS = 8
MAX_VALUE_CHARS = 64
ERRORS = ("malformed_request", "malformed_delta", "malformed_digest", "unknown_replica", "delta_gap",
          "stale_write", "stale_tombstone", "invalid_horizon", "digest_mismatch")
REPLICA = re.compile(r"[a-z][a-z0-9-]{0,15}")
KEY = re.compile(r"[a-z0-9][a-z0-9_.:/-]{0,31}")
_STAMP_TEXT = re.compile(r"s1:(0|[1-9][0-9]{0,15}):(%s):([1-9][0-9]{0,9})" % REPLICA.pattern)
_CHECKSUM = re.compile(r"[0-9a-f]{64}")
_DELTA_MEMBERS = {"source", "horizon", SINCE_FIELD, UPTO_FIELD, "entries"}
''' + _CONTRACT_TYPES + CONTRACT_ERROR + '''

def _named(pattern, value):
    return type(value) is str and pattern.fullmatch(value) is not None


def _within(value, low, high):
    return type(value) is int and low <= value <= high


def is_watermarks(value):
    return (type(value) is dict and 1 <= len(value) <= MAX_REPLICAS
            and all(_named(REPLICA, replica) and _within(mark, 0, MAX_COUNTER) for replica, mark in value.items()))


def encode_stamp(stamp):
    valid = type(stamp) is Stamp and _within(stamp.timestamp, 0, MAX_TIMESTAMP)
    if not (valid and _named(REPLICA, stamp.replica) and _within(stamp.counter, 1, MAX_COUNTER)):
        raise ValueError("a stamp has a timestamp, a replica id and a counter")
    return f"s1:{stamp.timestamp}:{stamp.replica}:{stamp.counter}"


def decode_stamp(text):
    match = _STAMP_TEXT.fullmatch(text) if type(text) is str else None
    if match is None or int(match[1]) > MAX_TIMESTAMP or int(match[3]) > MAX_COUNTER:
        raise ContractError("malformed_delta")
    return Stamp(int(match[1]), match[2], int(match[3]))


def _is_value(value):
    return type(value) is str and len(value) <= MAX_VALUE_CHARS


def encode_entry(entry):
    if type(entry) is not Entry or not _named(KEY, entry.key):
        raise ValueError("an entry has a key, a value or None, and a stamp")
    if entry.value is not None and not _is_value(entry.value):
        raise ValueError("a value is a text of at most MAX_VALUE_CHARS characters")
    text = encode_stamp(entry.stamp)
    if entry.value is None:
        return {"key": entry.key, "stamp": text, TOMBSTONE_FIELD: True}
    return {"key": entry.key, "stamp": text, "value": entry.value}


def decode_entry(member):
    if type(member) is not dict or len(member) != 3 or not _named(KEY, member.get("key")):
        raise ContractError("malformed_delta")
    stamp = decode_stamp(member.get("stamp"))
    if member.get(TOMBSTONE_FIELD) is True:
        return Entry(member["key"], None, stamp)
    if "value" not in member or not _is_value(member["value"]):
        raise ContractError("malformed_delta")
    return Entry(member["key"], member["value"], stamp)


def _shaped(delta):
    since, upto = delta.since, delta.upto
    keys = [entry.key for entry in delta.entries]
    return (_named(REPLICA, delta.source) and _within(delta.horizon, 0, MAX_TIMESTAMP)
            and is_watermarks(since) and is_watermarks(upto) and since.keys() == upto.keys()
            and delta.source in upto and all(since[replica] <= upto[replica] for replica in upto)
            and all(left < right for left, right in zip(keys, keys[1:])))


def _entry_fault(delta):
    for entry in delta.entries:
        replica, counter = entry.stamp.replica, entry.stamp.counter
        if replica not in delta.upto:
            return "unknown_replica"
        if not delta.since[replica] < counter <= delta.upto[replica]:
            return "malformed_delta"
        if entry.value is None and entry.stamp.timestamp < delta.horizon:
            return "stale_tombstone"
    return None


def encode_delta(delta):
    if type(delta) is not Delta or type(delta.entries) is not tuple:
        raise ValueError("a delta is a Delta with a tuple of entries")
    members = [encode_entry(entry) for entry in delta.entries]
    if not _shaped(delta) or _entry_fault(delta) is not None:
        raise ValueError("the delta breaks a frame rule")
    return {"source": delta.source, "horizon": delta.horizon, SINCE_FIELD: dict(delta.since),
            UPTO_FIELD: dict(delta.upto), "entries": members}


def decode_delta(frame):
    if type(frame) is not dict or frame.keys() != _DELTA_MEMBERS or type(frame["entries"]) is not list:
        raise ContractError("malformed_delta")
    entries = tuple([decode_entry(member) for member in frame["entries"]])
    delta = Delta(frame["source"], frame["horizon"], frame[SINCE_FIELD], frame[UPTO_FIELD], entries)
    if not _shaped(delta):
        raise ContractError("malformed_delta")
    fault = _entry_fault(delta)
    if fault is not None:
        raise ContractError(fault)
    return delta._replace(since=dict(delta.since), upto=dict(delta.upto))


def _digest_valid(digest):
    return (_named(REPLICA, digest.replica) and _within(digest.horizon, 0, MAX_TIMESTAMP)
            and is_watermarks(digest.watermarks) and digest.replica in digest.watermarks
            and all(type(count) is int and count >= 0 for count in (digest.live, digest.tombstones))
            and _named(_CHECKSUM, digest.checksum))


def encode_digest(digest):
    if type(digest) is not Digest or not _digest_valid(digest):
        raise ValueError("the digest breaks a digest rule")
    return {**digest._asdict(), "watermarks": dict(digest.watermarks)}


def decode_digest(frame):
    if type(frame) is not dict or frame.keys() != set(Digest._fields):
        raise ContractError("malformed_digest")
    digest = Digest(**frame)
    if not _digest_valid(digest):
        raise ContractError("malformed_digest")
    return digest._replace(watermarks=dict(digest.watermarks))


def checksum(horizon, entries):
    members = [encode_entry(entry) for entry in entries]
    if not _within(horizon, 0, MAX_TIMESTAMP) or len({member["key"] for member in members}) != len(members):
        raise ValueError("a state has a horizon and 1 entry for each key")
    rows = sorted([member["key"], member["stamp"], member.get("value")] for member in members)
    text = json.dumps([horizon, rows], ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("ascii")).hexdigest()


def error_reply(code):
    return {"error": code}
'''

_STORE_CHECKS = '''

_OPERATIONS = {"digest": (), "delta": (SINCE_FIELD,), "apply": ("delta",), "compact": (HORIZON_FIELD,)}


def _is_timestamp(value):
    return type(value) is int and 0 <= value <= MAX_TIMESTAMP


def _check_key(key):
    if type(key) is not str or KEY.fullmatch(key) is None:
        raise ValueError("a key is a text that matches KEY")


def _check_cluster(replica, replicas):
    if type(replicas) is not tuple or not 1 <= len(replicas) <= MAX_REPLICAS:
        raise ValueError("a cluster is a tuple of 1 to MAX_REPLICAS replica ids")
    if not all(type(item) is str and REPLICA.fullmatch(item) is not None for item in replicas):
        raise ValueError("a replica id is a text that matches REPLICA")
    if len(set(replicas)) != len(replicas) or type(replica) is not str or replica not in replicas:
        raise ValueError("the replica is a member of a cluster of different replica ids")


def _shape(request):
    op = request.get("op") if type(request) is dict else None
    members = _OPERATIONS.get(op) if type(op) is str else None
    if members is None or request.keys() != {"op", *members}:
        raise ValueError("a request has exactly the members of 1 operation")
    return op
'''

_STORE_STATE = '''

class Store:
    def __init__(self, replica, replicas):
        _check_cluster(replica, replicas)
        self._replica = replica
        self._marks = dict.fromkeys(sorted(replicas), 0)
        self._entries = {}
        self._horizon = 0

    def _merge(self, entry):
        current = self._entries.get(entry.key)
        if current is not None and current.stamp >= entry.stamp:
            return 0
        self._entries[entry.key] = entry
        return 1

    def _write(self, key, value, timestamp):
        _check_key(key)
        if not _is_timestamp(timestamp):
            raise ValueError("a timestamp is an integer in [0, MAX_TIMESTAMP]")
        if timestamp < self._horizon:
            raise ContractError("stale_write")
        counter = self._marks[self._replica] + 1
        assert counter <= MAX_COUNTER
        stamp = Stamp(timestamp, self._replica, counter)
        self._marks[self._replica] = counter
        self._merge(Entry(key, value, stamp))
        return stamp

    def put(self, key, value, timestamp):
        if type(value) is not str or len(value) > MAX_VALUE_CHARS:
            raise ValueError("a value is a text of at most MAX_VALUE_CHARS characters")
        return self._write(key, value, timestamp)

    def delete(self, key, timestamp):
        return self._write(key, None, timestamp)

    def get(self, key):
        _check_key(key)
        entry = self._entries.get(key)
        return None if entry is None else entry.value

    def entries(self):
        return tuple(sorted(self._entries.values()))

    def digest(self):
        entries = self.entries()
        live = sum(entry.value is not None for entry in entries)
        return Digest(self._replica, self._horizon, dict(self._marks), live, len(entries) - live,
                      checksum(self._horizon, entries))
'''

_STORE_SYNC = '''
    def delta(self, since):
        if not is_watermarks(since):
            raise ValueError("since is a watermark map")
        if since.keys() != self._marks.keys():
            raise ContractError("unknown_replica")
        upto = {replica: max(mark, since[replica]) for replica, mark in self._marks.items()}
        entries = tuple(entry for entry in self.entries() if entry.stamp.counter > since[entry.stamp.replica])
        return Delta(self._replica, self._horizon, dict(since), upto, entries)

    def apply(self, delta):
        encode_delta(delta)
        if delta.upto.keys() != self._marks.keys():
            raise ContractError("unknown_replica")
        if delta.horizon != self._horizon:
            raise ContractError("invalid_horizon")
        if any(delta.since[replica] > mark for replica, mark in self._marks.items()):
            raise ContractError("delta_gap")
        applied = sum([self._merge(entry) for entry in delta.entries])
        for replica, mark in delta.upto.items():
            self._marks[replica] = max(self._marks[replica], mark)
        return applied

    def compact(self, gc_before):
        if not _is_timestamp(gc_before):
            raise ValueError("a horizon is an integer in [0, MAX_TIMESTAMP]")
        if gc_before < self._horizon:
            raise ContractError("invalid_horizon")
        stale = [key for key, entry in self._entries.items()
                 if entry.value is None and entry.stamp.timestamp < gc_before]
        for key in stale:
            del self._entries[key]
        self._horizon = gc_before
        return len(stale)

    def handle(self, request):
        try:
            op = _shape(request)
            if op == "digest":
                return encode_digest(self.digest())
            if op == "delta":
                return encode_delta(self.delta(request[SINCE_FIELD]))
            if op == "compact":
                return {"collected": self.compact(request[HORIZON_FIELD])}
            return {"applied": self.apply(decode_delta(request["delta"]))}
        except ValueError:
            return error_reply("malformed_request")
        except ContractError as exc:
            return error_reply(exc.code)
'''

GOLD_STORE = FUTURE + '''
from .contract import (HORIZON_FIELD, KEY, MAX_COUNTER, MAX_REPLICAS, MAX_TIMESTAMP, MAX_VALUE_CHARS, REPLICA,
                       SINCE_FIELD, ContractError, Delta, Digest, Entry, Stamp, checksum, decode_delta,
                       encode_delta, encode_digest, error_reply, is_watermarks)
''' + _STORE_CHECKS + _STORE_STATE + _STORE_SYNC

GOLD_WIRE = FUTURE + '''
from .contract import (ERRORS, HORIZON_FIELD, MAX_REPLICAS, MAX_TIMESTAMP, REPLICA, SINCE_FIELD, ContractError,
                       decode_delta, decode_digest)


def _check_cluster(transports):
    if type(transports) is not dict or not 1 <= len(transports) <= MAX_REPLICAS:
        raise ValueError("a cluster is a dict of 1 to MAX_REPLICAS replica ids to transports")
    for replica, transport in transports.items():
        if type(replica) is not str or REPLICA.fullmatch(replica) is None or not callable(transport):
            raise ValueError("a transport is a callable under its replica id")


def _check_horizon(gc_before):
    if type(gc_before) is not int or not 0 <= gc_before <= MAX_TIMESTAMP:
        raise ValueError("a horizon is an integer in [0, MAX_TIMESTAMP]")


def _digest_request():
    return {"op": "digest"}


def _delta_request(since):
    return {"op": "delta", SINCE_FIELD: dict(since)}


def _apply_request(frame):
    return {"op": "apply", "delta": frame}


def _compact_request(gc_before):
    return {"op": "compact", HORIZON_FIELD: gc_before}


def _refusal(reply):
    if type(reply) is not dict:
        raise RuntimeError(f"unexpected replica reply {reply!r}")
    if "error" not in reply:
        return None
    code = reply["error"]
    if len(reply) != 1 or type(code) is not str or code not in ERRORS:
        raise RuntimeError(f"unexpected replica reply {reply!r}")
    return code


def _summary(reply):
    return decode_digest(reply)


def _frame(reply):
    return decode_delta(reply)


def _count(reply, member):
    count = reply.get(member) if len(reply) == 1 else None
    if type(count) is not int or count < 0:
        raise RuntimeError(f"unexpected replica reply {reply!r}")
    return count
'''

RECONCILER_HEAD = '''

MAX_ROUNDS = 3


class Reconciler:
    def __init__(self, transports):
        _check_cluster(transports)
        self._transports = dict(transports)
        self._replicas = tuple(sorted(transports))

    def _send(self, replica, request):
        reply = self._transports[replica](request)
        code = _refusal(reply)
        if code is not None:
            raise ContractError(code)
        return reply
'''

GOLD_LOGIC = RECONCILER_HEAD + '''
    def _view(self, replica):
        view = _summary(self._send(replica, _digest_request()))
        if view.replica != replica or set(view.watermarks) != set(self._replicas):
            raise ContractError("unknown_replica")
        return view

    def digests(self):
        return {replica: self._view(replica) for replica in self._replicas}

    def _transfer(self, source, target, view):
        reply = self._send(source, _delta_request(view.watermarks))
        frame = _frame(reply)
        if frame.source != source or set(frame.since) != set(self._replicas):
            raise ContractError("unknown_replica")
        if frame.since != view.watermarks:
            raise ContractError("delta_gap")
        if frame.horizon != view.horizon:
            raise ContractError("invalid_horizon")
        return _count(self._send(target, _apply_request(reply)), "applied")

    def sync(self, source, target):
        members = [replica for replica in (source, target) if type(replica) is str and replica in self._replicas]
        if len(members) != 2 or source == target:
            raise ValueError("the source and the target are different replicas of the cluster")
        return self._transfer(source, target, self._view(target))

    def _plan(self, views):
        marks = {replica: view.watermarks for replica, view in views.items()}
        return [(source, target) for source in self._replicas for target in self._replicas
                if any(marks[source][replica] > marks[target][replica] for replica in self._replicas)]

    def converge(self):
        transfers = applied = 0
        for rounds in range(MAX_ROUNDS + 1):
            views = self.digests()
            if len({view.horizon for view in views.values()}) != 1:
                raise ContractError("invalid_horizon")
            plan = self._plan(views)
            if not plan and len({view.checksum for view in views.values()}) == 1:
                return {"rounds": rounds, "transfers": transfers, "applied": applied,
                        "checksum": views[self._replicas[0]].checksum}
            if not plan or rounds == MAX_ROUNDS:
                break
            for source, target in plan:
                applied += self._transfer(source, target, views[target])
                transfers += 1
        raise ContractError("digest_mismatch")

    def compact(self, gc_before):
        _check_horizon(gc_before)
        views = self.digests()
        states = {(view.horizon, tuple(sorted(view.watermarks.items())), view.checksum) for view in views.values()}
        if len(states) != 1:
            raise ContractError("digest_mismatch")
        if gc_before < views[self._replicas[0]].horizon:
            raise ContractError("invalid_horizon")
        return {replica: _count(self._send(replica, _compact_request(gc_before)), "collected")
                for replica in self._replicas}
'''

CONTRACT_PATH = "crdt/contract.py"
STORE_PATH = "crdt/store.py"
RECONCILER_PATH = "crdt/reconciler.py"
REPLICA_SOURCES = {CONTRACT_PATH: GOLD_CONTRACT, STORE_PATH: GOLD_STORE}
SYNC_SOURCES = {RECONCILER_PATH: GOLD_WIRE + GOLD_LOGIC}

SEED_CONTRACT = FUTURE + '''
from collections import namedtuple

TOMBSTONE_FIELD = "deleted"
ERRORS = ("bad_request", "conflict")
''' + _CONTRACT_TYPES + CONTRACT_ERROR + '''

def encode_stamp(stamp):
    return f"{stamp.timestamp}@{stamp.replica}@{stamp.counter}"


def decode_stamp(text):
    timestamp, replica, counter = text.split("@")
    return Stamp(int(timestamp), replica, int(counter))


def encode_entry(entry):
    member = {"key": entry.key, "stamp": encode_stamp(entry.stamp)}
    if entry.value is None:
        return {**member, TOMBSTONE_FIELD: True}
    return {**member, "value": entry.value}


def decode_entry(member):
    value = None if member.get(TOMBSTONE_FIELD) else member["value"]
    return Entry(member["key"], value, decode_stamp(member["stamp"]))


def error_reply(code):
    return {"error": code}
'''

SEED_STORE = FUTURE + '''
from .contract import Delta, Digest, Entry, Stamp, decode_entry, encode_entry, error_reply


class Store:
    def __init__(self, replica, replicas):
        self._replica = replica
        self._marks = dict.fromkeys(replicas, 0)
        self._entries = {}

    def _merge(self, entry):
        current = self._entries.get(entry.key)
        if current is not None and current.stamp.timestamp >= entry.stamp.timestamp:
            return 0
        self._entries[entry.key] = entry
        return 1

    def _write(self, key, value, timestamp):
        counter = self._marks[self._replica] + 1
        self._marks[self._replica] = counter
        stamp = Stamp(timestamp, self._replica, counter)
        self._merge(Entry(key, value, stamp))
        return stamp

    def put(self, key, value, timestamp):
        return self._write(key, value, timestamp)

    def delete(self, key, timestamp):
        return self._write(key, None, timestamp)

    def get(self, key):
        entry = self._entries.get(key)
        return None if entry is None else entry.value

    def entries(self):
        return tuple(sorted(self._entries.values()))

    def digest(self):
        entries = self.entries()
        live = sum(entry.value is not None for entry in entries)
        return Digest(self._replica, 0, dict(self._marks), live, len(entries) - live, str(len(entries)))

    def delta(self, since):
        entries = tuple(entry for entry in self.entries() if entry.stamp.counter > since[entry.stamp.replica])
        return Delta(self._replica, 0, dict(since), dict(self._marks), entries)

    def apply(self, delta):
        applied = sum([self._merge(entry) for entry in delta.entries])
        for replica, mark in delta.upto.items():
            self._marks[replica] = max(self._marks[replica], mark)
        return applied

    def compact(self, gc_before):
        stale = [key for key, entry in self._entries.items()
                 if entry.value is None and entry.stamp.timestamp <= gc_before]
        for key in stale:
            del self._entries[key]
        return len(stale)

    def handle(self, request):
        try:
            op = request["op"]
            if op == "summary":
                view = self.digest()
                return {"node": view.replica, "floor": 0, "vv": view.watermarks, "hash": view.checksum}
            if op == "pull":
                frame = self.delta(request["vv"])
                rows = [encode_entry(entry) for entry in frame.entries]
                return {"node": frame.source, "floor": 0, "vv": frame.since, "seen": frame.upto, "rows": rows}
            if op == "push":
                batch = request["batch"]
                entries = tuple([decode_entry(row) for row in batch["rows"]])
                return {"applied": self.apply(Delta(batch["node"], 0, batch["vv"], batch["seen"], entries))}
            if op == "gc":
                return {"collected": self.compact(request["before"])}
            return error_reply("bad_request")
        except (KeyError, TypeError, ValueError):
            return error_reply("conflict")
'''

SEED_SOURCES = {"crdt/__init__.py": "", CONTRACT_PATH: SEED_CONTRACT, STORE_PATH: SEED_STORE}
