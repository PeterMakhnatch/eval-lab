FUTURE = "from __future__ import annotations\n"

GOLD_CONTRACT = FUTURE + '''
import hashlib
import json
import re
from collections import namedtuple

STREAM_FIELD = "stream"
SEQ_FIELD = "seq"
VERSION_FIELD = "version"
KIND_FIELD = "kind"
KEY_FIELD = "key"
AMOUNT_FIELD = "amount"
COMMAND_FIELD = "command"
EXPECTED_FIELD = "expected"
POSITION_FIELD = "position"
STREAMS_FIELD = "streams"
DIGEST_FIELD = "digest"
BASE_FIELD = "base"
HEAD_FIELD = "head"
EVENTS_FIELD = "events"
PROTOCOL = "cqrs_projection_v1"
CUTOVER = "atomic_swap"
MAX_STREAMS = 64
MAX_SEQ = 2**31
MAX_VERSION = 2**20
MAX_AMOUNT = 10**9
MAX_BALANCE = 2**53
MAX_BATCH = 64
MAX_LOG = 1024
MAX_KEYS = 4096
MAX_CHECKPOINTS = 16
MAX_PAGES = 2048
NAME = re.compile(r"[a-z][a-z0-9_]{0,15}")
KEY = re.compile(r"[a-z0-9][a-z0-9-]{3,31}")
COMMANDS = ("open", "deposit", "withdraw", "close")
EVENTS = ("opened", "deposited", "withdrawn", "closed")
STATUSES = ("open", "closed")
ERRORS = ("malformed_command", "malformed_event", "malformed_batch", "malformed_checkpoint",
          "version_conflict", "invalid_state", "insufficient_funds", "key_conflict", "compacted", "reset",
          "gap", "capacity")
Command = namedtuple("Command", "command stream key expected amount")
Event = namedtuple("Event", "seq stream version kind key amount")
Batch = namedtuple("Batch", "base head events")
Checkpoint = namedtuple("Checkpoint", "position streams digest")
_COMMAND_FIELDS = (COMMAND_FIELD, STREAM_FIELD, KEY_FIELD, EXPECTED_FIELD, AMOUNT_FIELD)
_EVENT_FIELDS = (SEQ_FIELD, STREAM_FIELD, VERSION_FIELD, KIND_FIELD, KEY_FIELD, AMOUNT_FIELD)
_BATCH_FIELDS = (BASE_FIELD, HEAD_FIELD, EVENTS_FIELD)
_CHECKPOINT_FIELDS = (POSITION_FIELD, STREAMS_FIELD, DIGEST_FIELD)
_ZERO_KINDS = ("open", "close", "opened", "closed")

class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code

def _bounded(value, low, high):
    return type(value) is int and low <= value <= high

def _member(value, table):
    return type(value) is str and value in table

def _fields(value, fields):
    return (type(value) is dict and len(value) == len(fields)
            and all(type(key) is str and key in fields for key in value))

def valid_name(value):
    return type(value) is str and NAME.fullmatch(value) is not None

def valid_key(value):
    return type(value) is str and KEY.fullmatch(value) is not None

def valid_seq(value):
    return _bounded(value, 1, MAX_SEQ)

def valid_position(value):
    return _bounded(value, 0, MAX_SEQ)

def valid_amount(value):
    return _bounded(value, 1, MAX_AMOUNT)

def _amount_fits(kind, amount):
    return _bounded(amount, 0, 0) if kind in _ZERO_KINDS else valid_amount(amount)

def _valid_entry(value):
    return (type(value) is list and len(value) == 3 and _bounded(value[0], 1, MAX_VERSION)
            and _bounded(value[1], 0, MAX_BALANCE) and _member(value[2], STATUSES))

def valid_streams(value):
    return (type(value) is dict and len(value) <= MAX_STREAMS
            and all(valid_name(name) and _valid_entry(entry) for name, entry in value.items()))

def _copy_streams(streams):
    return {name: list(streams[name]) for name in sorted(streams)}

def _command_ok(command, stream, key, expected, amount):
    return (_member(command, COMMANDS) and valid_name(stream) and valid_key(key)
            and (expected is None or _bounded(expected, 0, MAX_VERSION)) and _amount_fits(command, amount))

def encode_command(command, stream, key, expected, amount):
    if not _command_ok(command, stream, key, expected, amount):
        raise ValueError("command arguments are valid")
    return dict(zip(_COMMAND_FIELDS, (command, stream, key, expected, amount)))

def decode_command(value):
    if not _fields(value, _COMMAND_FIELDS):
        raise ContractError("malformed_command")
    fields = tuple(value[name] for name in _COMMAND_FIELDS)
    if not _command_ok(*fields):
        raise ContractError("malformed_command")
    return Command(*fields)

def _event_ok(seq, stream, version, kind, key, amount):
    return (valid_seq(seq) and valid_name(stream) and _bounded(version, 1, MAX_VERSION)
            and _member(kind, EVENTS) and valid_key(key) and _amount_fits(kind, amount))

def encode_event(seq, stream, version, kind, key, amount):
    if not _event_ok(seq, stream, version, kind, key, amount):
        raise ValueError("event arguments are valid")
    return dict(zip(_EVENT_FIELDS, (seq, stream, version, kind, key, amount)))

def decode_event(value):
    if not _fields(value, _EVENT_FIELDS):
        raise ContractError("malformed_event")
    fields = tuple(value[name] for name in _EVENT_FIELDS)
    if not _event_ok(*fields):
        raise ContractError("malformed_event")
    return Event(*fields)

def event_kind(command):
    if not _member(command, COMMANDS):
        raise ValueError("command is in COMMANDS")
    return EVENTS[COMMANDS.index(command)]

def _sha256(value):
    text = json.dumps(value, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()

def fingerprint(command):
    try:
        decode_command(command)
    except ContractError:
        raise ValueError("command is a valid command wire") from None
    return _sha256(command)

def state_digest(position, streams):
    if not valid_position(position) or not valid_streams(streams):
        raise ValueError("position and streams are valid")
    return _sha256({POSITION_FIELD: position, STREAMS_FIELD: streams})

def encode_checkpoint(position, streams):
    digest = state_digest(position, streams)
    return dict(zip(_CHECKPOINT_FIELDS, (position, _copy_streams(streams), digest)))

def decode_checkpoint(value):
    if not _fields(value, _CHECKPOINT_FIELDS):
        raise ContractError("malformed_checkpoint")
    position, streams, digest = (value[name] for name in _CHECKPOINT_FIELDS)
    if not valid_position(position) or not valid_streams(streams) or type(digest) is not str:
        raise ContractError("malformed_checkpoint")
    if digest != state_digest(position, streams):
        raise ContractError("malformed_checkpoint")
    return Checkpoint(position, _copy_streams(streams), digest)

def _batch_events(base, head, events):
    if type(events) not in (list, tuple) or len(events) > MAX_BATCH:
        return None
    try:
        decoded = tuple(decode_event(item) for item in events)
    except ContractError:
        return None
    seqs = [event.seq for event in decoded]
    if any(right != left + 1 for left, right in zip(seqs, seqs[1:])):
        return None
    if seqs and (seqs[0] <= base or seqs[-1] > head):
        return None
    return decoded

def _batch(base, head, events):
    if not valid_position(base) or not valid_position(head) or base > head:
        return None
    decoded = _batch_events(base, head, events)
    return None if decoded is None else Batch(base, head, decoded)

def encode_batch(base, head, events):
    decoded = _batch(base, head, events)
    if decoded is None:
        raise ValueError("batch arguments are valid")
    return dict(zip(_BATCH_FIELDS, (base, head, [encode_event(*event) for event in decoded.events])))

def decode_batch(value):
    if not _fields(value, _BATCH_FIELDS) or type(value[EVENTS_FIELD]) is not list:
        raise ContractError("malformed_batch")
    decoded = _batch(*(value[name] for name in _BATCH_FIELDS))
    if decoded is None:
        raise ContractError("malformed_batch")
    return decoded

def classify(position, seq):
    if not valid_position(position) or not valid_seq(seq):
        raise ValueError("position and seq are valid")
    if seq <= position:
        return "stale"
    if seq == position + 1:
        return "next"
    raise ContractError("gap")

def _transition(entry, event):
    version, balance, status = entry
    if event.kind == "deposited":
        if balance + event.amount > MAX_BALANCE:
            raise ContractError("capacity")
        return [event.version, balance + event.amount, status]
    if event.kind == "withdrawn":
        if event.amount > balance:
            raise ContractError("insufficient_funds")
        return [event.version, balance - event.amount, status]
    if balance != 0:
        raise ContractError("invalid_state")
    return [event.version, balance, "closed"]

def fold(streams, event):
    if not valid_streams(streams) or type(event) is not Event or not _event_ok(*event):
        raise ValueError("streams and event are valid")
    current = streams.get(event.stream)
    if (current is None) != (event.kind == "opened") or (current is not None and current[2] != "open"):
        raise ContractError("invalid_state")
    if event.version != (0 if current is None else current[0]) + 1:
        raise ContractError("version_conflict")
    if current is None and len(streams) == MAX_STREAMS:
        raise ContractError("capacity")
    result = _copy_streams(streams)
    result[event.stream] = [1, 0, "open"] if current is None else _transition(current, event)
    return _copy_streams(result)
'''
CONTRACT_PATH = "cqrs/contract.py"
STORE_PATH = "cqrs/store.py"
PROJECTOR_PATH = "cqrs/projector.py"
GOLD_STORE = FUTURE + '''
from .contract import (MAX_BATCH, MAX_CHECKPOINTS, MAX_KEYS, MAX_LOG, MAX_SEQ, MAX_VERSION, ContractError, decode_checkpoint,
                       decode_command, decode_event, encode_batch, encode_checkpoint, encode_event, event_kind,
                       fingerprint, fold, valid_name, valid_position)
class EventStore:
    def __init__(self, capacity=MAX_LOG):
        if type(capacity) is not int or not 1 <= capacity <= MAX_LOG:
            raise ValueError("capacity is in bounds")
        self._capacity = capacity
        self._head, self._base = 0, 0
        self._events, self._streams, self._keys, self._checkpoints = [], {}, {}, []
    def handle(self, command):
        decoded = decode_command(command)
        mark = fingerprint(command)
        if decoded.key in self._keys:
            recorded, event = self._keys[decoded.key]
            if recorded == mark:
                return encode_event(*event)
            raise ContractError("key_conflict")
        current = self._streams.get(decoded.stream)
        version = 0 if current is None else current[0]
        if decoded.expected is not None and decoded.expected != version:
            raise ContractError("version_conflict")
        if (len(self._events) >= self._capacity or self._head == MAX_SEQ
                or len(self._keys) >= MAX_KEYS or version == MAX_VERSION):
            raise ContractError("capacity")
        event = decode_event(encode_event(self._head + 1, decoded.stream, version + 1,
                                         event_kind(decoded.command), decoded.key, decoded.amount))
        streams = fold(self._streams, event)
        self._events.append(event)
        self._head = event.seq
        self._streams = streams
        self._keys[decoded.key] = (mark, event)
        return encode_event(*event)
    def read(self, after, limit=MAX_BATCH):
        if not valid_position(after) or type(limit) is not int or not 1 <= limit <= MAX_BATCH:
            raise ValueError("after and limit are valid")
        if after < self._base:
            raise ContractError("compacted")
        events = [encode_event(*event) for event in self._events if event.seq > after][:limit]
        return encode_batch(self._base, self._head, events)
    def compact(self, position):
        if not valid_position(position) or position > self._head:
            raise ValueError("position is valid and at most head")
        if position <= self._base:
            raise ContractError("compacted")
        if len(self._checkpoints) >= MAX_CHECKPOINTS:
            raise ContractError("capacity")
        streams = {} if not self._checkpoints else self._checkpoints[-1].streams
        for event in self._events:
            if event.seq <= position:
                streams = fold(streams, event)
        checkpoint = decode_checkpoint(encode_checkpoint(position, streams))
        self._checkpoints.append(checkpoint)
        self._events = [event for event in self._events if event.seq > position]
        self._base = position
        return encode_checkpoint(checkpoint.position, checkpoint.streams)
    def checkpoint(self):
        if not self._checkpoints:
            return None
        latest = self._checkpoints[-1]
        return encode_checkpoint(latest.position, latest.streams)
    def checkpoints(self):
        return [checkpoint.position for checkpoint in self._checkpoints]
    def version(self, stream):
        if not valid_name(stream):
            raise ValueError("stream is a valid name")
        current = self._streams.get(stream)
        return 0 if current is None else current[0]
    def streams(self):
        return {name: list(self._streams[name]) for name in sorted(self._streams)}
    def events(self):
        return [encode_event(*event) for event in self._events]
    def snapshot(self):
        return {"head": self._head, "base": self._base, "retained": len(self._events),
                "keys": len(self._keys), "checkpoints": len(self._checkpoints)}
'''
SEED_CONTRACT = FUTURE + '''
import re
NAME = re.compile(r"[a-z][a-z0-9_]{0,15}")
def valid_name(value):
    return type(value) is str and NAME.fullmatch(value) is not None
def bad(reason):
    return {"ok": False, "why": reason}
'''
SEED_STORE = FUTURE + '''
import hashlib
import json
from .contract import bad, valid_name
_FIELDS = {"op", "id", "dedup", "if_rev", "qty"}
_KINDS = {"create": "created", "credit": "credited", "debit": "debited", "archive": "archived"}
def _checkpoint(position, state):
    text = json.dumps({"at": position, "state": state}, sort_keys=True)
    return {"at": position, "state": state, "sha": hashlib.sha256(text.encode("utf-8")).hexdigest()}
class EventStore:
    def __init__(self, capacity=1024):
        self._capacity = capacity
        self._head, self._base = 0, 0
        self._events, self._state, self._keys, self._checkpoints = [], {}, {}, []
    def handle(self, command):
        if type(command) is not dict or set(command) != _FIELDS:
            return bad("malformed_command")
        op, stream, key, amount = (command[name] for name in ("op", "id", "dedup", "qty"))
        if op not in _KINDS or not valid_name(stream) or type(key) is not str or type(amount) is not int:
            return bad("malformed_command")
        if (op in ("create", "archive") and amount != 0) or (op in ("credit", "debit") and amount < 1):
            return bad("malformed_command")
        if key in self._keys:
            return dict(self._keys[key])
        current = self._state.get(stream)
        if (current is None) != (op == "create") or (current is not None and not current["live"]):
            return bad("invalid_state")
        if op == "debit" and amount > current["bal"]:
            return bad("insufficient_funds")
        version = 1 if current is None else current["rev"] + 1
        event = {"pos": self._head + 1, "id": stream, "rev": version, "type": _KINDS[op], "dedup": key, "qty": amount}
        if current is None:
            self._state[stream] = {"rev": 1, "bal": 0, "live": True}
        else:
            current["rev"] = version
            current["bal"] += amount if op == "credit" else -amount if op == "debit" else 0
            if op == "archive":
                if current["bal"] != 0:
                    return bad("invalid_state")
                current["live"] = False
        self._events.append(event)
        self._keys[key] = event
        self._head = event["pos"]
        return dict(event)
    def read(self, after, limit=64):
        items = [dict(event) for event in self._events if event["pos"] > after][:limit]
        return {"floor": self._base, "top": self._head, "items": items}
    def compact(self, position):
        if type(position) is not int or not self._base < position <= self._head:
            return bad("compacted")
        checkpoint = _checkpoint(position, self._state)
        self._checkpoints.append(checkpoint)
        self._events = [event for event in self._events if event["pos"] > position]
        self._base = position
        return checkpoint
    def checkpoint(self):
        return self._checkpoints[-1] if self._checkpoints else None
    def checkpoints(self):
        return [checkpoint["at"] for checkpoint in self._checkpoints]
    def version(self, stream):
        if not valid_name(stream):
            raise ValueError("invalid legacy stream")
        current = self._state.get(stream)
        return 0 if current is None else current["rev"]
    def streams(self):
        return self._state
    def events(self):
        return [dict(event) for event in self._events]
    def snapshot(self):
        return {"head": self._head, "base": self._base, "retained": len(self._events),
                "keys": len(self._keys), "checkpoints": len(self._checkpoints)}
'''
_TEST_HEAD = 'import sys\nimport unittest\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n'
_TEST_MAIN = '\nif __name__ == "__main__":\n    unittest.main()\n'
GOLD_STORE_TEST = _TEST_HEAD + '''from cqrs.contract import (MAX_BALANCE, MAX_KEYS, MAX_LOG, MAX_SEQ, MAX_STREAMS, MAX_VERSION, ContractError, decode_batch,
                          decode_checkpoint, decode_command, decode_event, encode_batch, encode_checkpoint, encode_command,
                          encode_event, fingerprint, fold, state_digest)
from cqrs.store import EventStore
def command(op="open", stream="acct", key="k-open-1", expected=0, amount=0):
    return encode_command(op, stream, key, expected, amount)
def event(seq, kind="opened", version=1, amount=0, key="k-open-1"):
    return decode_event(encode_event(seq, "acct", version, kind, key, amount))
class StoreTest(unittest.TestCase):
    def failure(self, code, call, *args):
        with self.assertRaises(ContractError) as caught:
            call(*args)
        self.assertEqual(caught.exception.code, code)
    def test_codecs_are_strict_and_detached(self):
        raw = command()
        self.assertEqual(decode_command(raw).stream, "acct")
        self.assertEqual(fingerprint(raw), fingerprint(dict(raw)))
        self.failure("malformed_command", decode_command, dict(raw, amount=1))
        opened = event(1)
        self.assertEqual(decode_event(encode_event(*opened)), opened)
        self.failure("malformed_event", decode_event, dict(encode_event(*opened), seq=True))
        checkpoint = encode_checkpoint(1, {"acct": [1, 0, "open"]})
        checkpoint["streams"]["acct"][1] = 9
        self.assertEqual(decode_checkpoint(encode_checkpoint(1, {"acct": [1, 0, "open"]})).streams,
                         {"acct": [1, 0, "open"]})
        self.failure("malformed_checkpoint", decode_checkpoint, dict(checkpoint, digest="bad"))
        batch = encode_batch(0, 1, [encode_event(*opened)])
        self.assertEqual(decode_batch(batch).events, (opened,))
        self.failure("malformed_batch", decode_batch, dict(batch, events=[batch["events"][0], batch["events"][0]]))
    def test_fold_rules_and_errors(self):
        opened = event(1)
        self.assertEqual(fold({}, opened), {"acct": [1, 0, "open"]})
        self.failure("invalid_state", fold, {"acct": [1, 0, "open"]}, opened)
        self.failure("invalid_state", fold, {}, event(1, "deposited", amount=1, key="k-dep-1"))
        self.failure("version_conflict", fold, {"acct": [1, 0, "open"]}, event(2, "deposited", 3, 1, "k-dep-1"))
        self.failure("insufficient_funds", fold, {"acct": [1, 0, "open"]}, event(2, "withdrawn", 2, 1, "k-wd-1"))
        self.failure("capacity", fold, {"acct": [1, MAX_BALANCE, "open"]}, event(2, "deposited", 2, 1, "k-dep-1"))
        closed = fold({"acct": [1, 0, "open"]}, event(2, "closed", 2, key="k-close-1"))
        self.failure("invalid_state", fold, closed, event(3, "deposited", 3, 1, "k-dep-1"))
        full = {f"s{index}": [1, 0, "open"] for index in range(MAX_STREAMS)}
        self.failure("capacity", fold, full, opened)
    def test_spec_example_replay_occ_and_compaction(self):
        store = EventStore()
        opened = store.handle(command())
        self.assertEqual(opened, {"seq": 1, "stream": "acct", "version": 1, "kind": "opened", "key": "k-open-1", "amount": 0})
        deposit = command("deposit", key="k-dep-1", expected=1, amount=50)
        self.assertEqual(store.handle(deposit)["seq"], 2)
        self.assertEqual(store.handle(deposit), store.events()[1])
        self.failure("version_conflict", store.handle, command("withdraw", key="k-wd-1", expected=1, amount=20))
        withdrawn = store.handle(command("withdraw", key="k-wd-1", expected=2, amount=20))
        self.assertEqual((withdrawn["seq"], withdrawn["version"]), (3, 3))
        checkpoint = store.compact(2)
        self.assertEqual(checkpoint, {"position": 2, "streams": {"acct": [2, 50, "open"]},
                                      "digest": state_digest(2, {"acct": [2, 50, "open"]})})
        self.assertEqual(store.streams(), {"acct": [3, 30, "open"]})
        self.assertEqual(store.snapshot(), {"head": 3, "base": 2, "retained": 1, "keys": 3, "checkpoints": 1})
    def test_key_conflict_capacity_and_atomic_failures(self):
        store = EventStore(capacity=1)
        opened = store.handle(command())
        self.assertEqual(store.handle(command()), opened)
        self.failure("key_conflict", store.handle, command(key="k-open-1", expected=None))
        self.failure("capacity", store.handle, command("deposit", key="k-dep-1", expected=1, amount=2))
        self.failure("version_conflict", store.handle, command("deposit", key="k-dep-1", expected=0, amount=2))
        self.assertEqual(store.snapshot()["head"], 1)
        poor = EventStore()
        poor.handle(command())
        self.failure("insufficient_funds", poor.handle, command("withdraw", key="k-wd-1", expected=1, amount=1))
        self.assertEqual(poor.snapshot()["head"], 1)
    def test_constructor_and_global_capacity_bounds(self):
        for capacity in (True, 0, MAX_LOG + 1):
            with self.subTest(capacity=capacity), self.assertRaises(ValueError):
                EventStore(capacity)
        exhausted = EventStore()
        exhausted._head = MAX_SEQ
        self.failure("capacity", exhausted.handle, command())
        keyed = EventStore()
        keyed._keys = dict.fromkeys(range(MAX_KEYS))
        self.failure("capacity", keyed.handle, command())
        versioned = EventStore()
        versioned._streams = {"acct": [MAX_VERSION, 0, "open"]}
        deposit = command("deposit", key="k-dep-1", expected=MAX_VERSION, amount=1)
        self.failure("capacity", versioned.handle, deposit)
    def test_read_paging_and_compacted_errors(self):
        store = EventStore()
        store.handle(command())
        for index in range(2):
            store.handle(command("deposit", key=f"k-dep-{index}", expected=index + 1, amount=5))
        first = store.read(0, 2)
        self.assertEqual([item["seq"] for item in first["events"]], [1, 2])
        self.assertEqual(first["head"], 3)
        self.assertEqual([item["seq"] for item in store.read(2)["events"]], [3])
        self.assertEqual(store.read(9)["events"], [])
        store.compact(1)
        self.failure("compacted", store.read, 0)
        self.failure("compacted", store.compact, 1)
        with self.assertRaises(ValueError):
            store.read(0, 0)
        with self.assertRaises(ValueError):
            store.compact(4)
    def test_checkpoint_detachment_stale_and_capacity(self):
        store = EventStore()
        store.handle(command())
        for index in range(16):
            store.handle(command("deposit", key=f"k-dep-{index}", expected=index + 1, amount=1))
        first = store.compact(1)
        first["streams"]["acct"][1] = 999
        self.assertEqual(store.checkpoint()["streams"]["acct"][1], 0)
        streams = store.streams()
        streams["acct"][1] = 999
        self.assertEqual(store.streams()["acct"][1], 16)
        for position in range(2, 17):
            store.compact(position)
        self.assertEqual(store.checkpoints(), list(range(1, 17)))
        self.failure("capacity", store.compact, 17)
        self.assertEqual([item["seq"] for item in store.events()], [17])
''' + _TEST_MAIN
SEED_STORE_TEST = _TEST_HEAD + '''import hashlib
import json
from cqrs.store import EventStore
def command(op="create", key="legacy-open", expected=0, amount=0):
    return {"op": op, "id": "acct", "dedup": key, "if_rev": expected, "qty": amount}
class LegacyStoreTest(unittest.TestCase):
    def test_legacy_wire_replay_and_missing_occ(self):
        store = EventStore()
        self.assertEqual(store.handle(command()), {"pos": 1, "id": "acct", "rev": 1, "type": "created",
                                                  "dedup": "legacy-open", "qty": 0})
        deposit = store.handle(command("credit", "legacy-credit", 999, 50))
        self.assertEqual((deposit["pos"], deposit["rev"], deposit["qty"]), (2, 2, 50))
        replay = store.handle(command("credit", "legacy-credit", 0, 999))
        self.assertEqual(replay, deposit)
        self.assertEqual(store.snapshot()["head"], 2)
        batch = store.read(0, 1)
        self.assertEqual((batch["floor"], batch["top"], len(batch["items"])), (0, 2, 1))
    def test_legacy_checkpoint_shares_mutable_state(self):
        store = EventStore()
        store.handle(command())
        store.handle(command("credit", "legacy-credit", 1, 50))
        checkpoint = store.compact(2)
        expected = json.dumps({"at": 2, "state": checkpoint["state"]}, sort_keys=True)
        self.assertEqual(checkpoint["sha"], hashlib.sha256(expected.encode("utf-8")).hexdigest())
        store.handle(command("debit", "legacy-debit", 2, 20))
        self.assertEqual(checkpoint["state"]["acct"]["bal"], 30)
        self.assertEqual(store.checkpoint(), checkpoint)
    def test_legacy_failures_are_dictionaries(self):
        store = EventStore()
        self.assertEqual(store.handle({}), {"ok": False, "why": "malformed_command"})
        self.assertEqual(store.handle(command("credit", "legacy-credit", 0, 1)), {"ok": False, "why": "invalid_state"})
        store.handle(command())
        self.assertEqual(store.handle(command("debit", "legacy-debit", 1, 1)), {"ok": False, "why": "insufficient_funds"})
''' + _TEST_MAIN
WRITER_SOURCES = {CONTRACT_PATH: GOLD_CONTRACT, STORE_PATH: GOLD_STORE}
