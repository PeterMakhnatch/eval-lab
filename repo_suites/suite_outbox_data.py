FUTURE = "from __future__ import annotations\n"

GOLD_CONTRACT = FUTURE + '''
import re
from collections import namedtuple

EVENTS_FIELD = "events"
CHECKPOINT_FIELD = "checkpoint"
ID_FIELD = "event_id"
SETTLED_FIELD = "settled"
MAX_SEQ = 2**63 - 1
MAX_VERSION = 2**31 - 1
MAX_BATCH = 16
MAX_ATTEMPTS = 3
MAX_PAYLOAD_CHARS = 256
EVENT_ID = re.compile(r"[a-z0-9][a-z0-9_.:-]{0,63}")
KEY = re.compile(r"[a-z0-9][a-z0-9_.:/-]{0,31}")
RELAY = re.compile(r"[a-z][a-z0-9-]{0,15}")
SINK_REPLIES = ("ack", "retry", "reject")
DEAD_REASONS = ("rejected", "max_attempts")
SCHEMA = (
    "CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL, version INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS outbox (seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL UNIQUE, key TEXT NOT NULL, version INTEGER NOT NULL, payload TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS checkpoints (relay TEXT PRIMARY KEY, seq INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS deliveries (relay TEXT NOT NULL, event_id TEXT NOT NULL, outcome TEXT NOT NULL, reason TEXT NOT NULL, PRIMARY KEY (relay, event_id))",
)
Event = namedtuple("Event", "seq event_id key version payload")
Batch = namedtuple("Batch", "relay checkpoint events settled")
ERRORS = ("malformed_request", "malformed_event", "malformed_batch", "duplicate_event", "unknown_event",
          "already_settled", "checkpoint_regression", "checkpoint_gap", "store_failure", "relay_stalled")


class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _named(pattern, value):
    return type(value) is str and pattern.fullmatch(value) is not None


def _within(value, low, high):
    return type(value) is int and low <= value <= high


def _valid_event(event):
    return (type(event) is Event and _within(event.seq, 1, MAX_SEQ) and _named(EVENT_ID, event.event_id)
            and _named(KEY, event.key) and _within(event.version, 1, MAX_VERSION)
            and type(event.payload) is str and len(event.payload) <= MAX_PAYLOAD_CHARS)


def encode_event(event):
    if not _valid_event(event):
        raise ValueError("an event has a valid seq, event id, key, version and payload")
    return {"seq": event.seq, ID_FIELD: event.event_id, "key": event.key,
            "version": event.version, "payload": event.payload}


def decode_event(member):
    if type(member) is not dict or member.keys() != set(Event._fields):
        raise ContractError("malformed_event")
    event = Event(*(member.get(field) for field in Event._fields))
    if not _valid_event(event):
        raise ContractError("malformed_event")
    return event


def envelope(event, attempt):
    member = encode_event(event)
    if not _within(attempt, 1, MAX_ATTEMPTS):
        raise ValueError("an attempt is an integer in [1, MAX_ATTEMPTS]")
    return {**member, "attempt": attempt}


def _valid_batch(batch):
    if type(batch) is not Batch or type(batch.events) is not tuple or type(batch.settled) is not tuple:
        return False
    if not _named(RELAY, batch.relay) or not _within(batch.checkpoint, 0, MAX_SEQ):
        return False
    if len(batch.events) > MAX_BATCH or not all(_valid_event(event) for event in batch.events):
        return False
    if any(event.seq <= batch.checkpoint for event in batch.events):
        return False
    if any(left.seq >= right.seq for left, right in zip(batch.events, batch.events[1:])):
        return False
    if not all(_named(EVENT_ID, event_id) for event_id in batch.settled):
        return False
    ordered = tuple(event.event_id for event in batch.events if event.event_id in batch.settled)
    return len(set(batch.settled)) == len(batch.settled) and ordered == batch.settled


def encode_batch(batch):
    if not _valid_batch(batch):
        raise ValueError("the batch breaks a frame rule")
    return {"relay": batch.relay, CHECKPOINT_FIELD: batch.checkpoint,
            EVENTS_FIELD: [encode_event(event) for event in batch.events],
            SETTLED_FIELD: list(batch.settled)}


def decode_batch(frame):
    if (type(frame) is not dict or frame.keys() != {"relay", CHECKPOINT_FIELD, EVENTS_FIELD, SETTLED_FIELD}
            or type(frame.get(EVENTS_FIELD)) is not list or type(frame.get(SETTLED_FIELD)) is not list):
        raise ContractError("malformed_batch")
    events = tuple(decode_event(member) for member in frame[EVENTS_FIELD])
    batch = Batch(frame["relay"], frame[CHECKPOINT_FIELD], events, tuple(frame[SETTLED_FIELD]))
    if not _valid_batch(batch):
        raise ContractError("malformed_batch")
    return batch


def error_reply(code):
    return {"error": code}
'''

_STORE_CHECK = '''

_OPERATIONS = {
    "record": ("event_id", "key", "payload"),
    "poll": ("relay", "limit"),
    "ack": ("relay", "event_id"),
    "dead": ("relay", "event_id", "reason"),
    "commit": ("relay", "checkpoint"),
}


def _shape(request):
    op = request.get("op") if type(request) is dict else None
    members = _OPERATIONS.get(op) if type(op) is str else None
    if members is None or request.keys() != {"op", *members}:
        raise ValueError("a request has exactly the members of one operation")
    return op


def _check_event_id(event_id):
    if type(event_id) is not str or EVENT_ID.fullmatch(event_id) is None:
        raise ValueError("an event id matches EVENT_ID")


def _check_key(key):
    if type(key) is not str or KEY.fullmatch(key) is None:
        raise ValueError("a key matches KEY")


def _check_relay(relay):
    if type(relay) is not str or RELAY.fullmatch(relay) is None:
        raise ValueError("a relay matches RELAY")


def _check_payload(payload):
    if type(payload) is not str or len(payload) > MAX_PAYLOAD_CHARS:
        raise ValueError("a payload has at most MAX_PAYLOAD_CHARS characters")


def _check_seq(seq, low=0):
    if type(seq) is not int or not low <= seq <= MAX_SEQ:
        raise ValueError("a sequence is in range")


def _row_event(row):
    return Event(*row)
'''

_STORE_WRITE = '''

class OutboxStore:
    def __init__(self, path):
        if type(path) is not str or not path:
            raise ValueError("a database path is non-empty text")
        self._db = sqlite3.connect(path, isolation_level=None)
        for statement in SCHEMA:
            self._db.execute(statement)

    def close(self):
        self._db.close()

    def _rollback(self):
        self._db.execute("ROLLBACK")

    def record(self, event_id, key, payload):
        _check_event_id(event_id)
        _check_key(key)
        _check_payload(payload)
        self._db.execute("BEGIN IMMEDIATE")
        try:
            row = self._db.execute(
                "SELECT seq, event_id, key, version, payload FROM outbox WHERE event_id = ?", (event_id,)
            ).fetchone()
            if row is not None:
                if row[2] != key or row[4] != payload:
                    raise ContractError("duplicate_event")
                self._db.execute("COMMIT")
                return _row_event(row)
            current = self._db.execute("SELECT version FROM state WHERE key = ?", (key,)).fetchone()
            version = 1 if current is None else current[0] + 1
            self._db.execute(
                "INSERT INTO state (key, value, version) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, version = excluded.version",
                (key, payload, version),
            )
            cursor = self._db.execute(
                "INSERT INTO outbox (event_id, key, version, payload) VALUES (?, ?, ?, ?)",
                (event_id, key, version, payload),
            )
            event = Event(cursor.lastrowid, event_id, key, version, payload)
            self._db.execute("COMMIT")
            return event
        except ContractError:
            self._rollback()
            raise
        except sqlite3.Error as exc:
            self._rollback()
            raise ContractError("store_failure") from exc

    def _settle(self, relay, event_id, outcome, reason):
        _check_relay(relay)
        _check_event_id(event_id)
        self._db.execute("BEGIN IMMEDIATE")
        try:
            exists = self._db.execute("SELECT 1 FROM outbox WHERE event_id = ?", (event_id,)).fetchone()
            if exists is None:
                raise ContractError("unknown_event")
            row = self._db.execute(
                "SELECT outcome, reason FROM deliveries WHERE relay = ? AND event_id = ?", (relay, event_id)
            ).fetchone()
            if row is not None:
                if row == (outcome, reason):
                    self._db.execute("COMMIT")
                    return False
                raise ContractError("already_settled")
            self._db.execute(
                "INSERT INTO deliveries (relay, event_id, outcome, reason) VALUES (?, ?, ?, ?)",
                (relay, event_id, outcome, reason),
            )
            self._db.execute("COMMIT")
            return True
        except ContractError:
            self._rollback()
            raise
        except sqlite3.Error as exc:
            self._rollback()
            raise ContractError("store_failure") from exc

    def ack(self, relay, event_id):
        return self._settle(relay, event_id, "acked", "")

    def dead(self, relay, event_id, reason):
        if reason not in DEAD_REASONS or type(reason) is not str:
            raise ValueError("a dead-letter reason is in DEAD_REASONS")
        return self._settle(relay, event_id, "dead", reason)
'''

_STORE_READ = '''
    def get(self, key):
        _check_key(key)
        row = self._db.execute("SELECT value, version FROM state WHERE key = ?", (key,)).fetchone()
        return None if row is None else tuple(row)

    def events(self, after_seq, limit):
        _check_seq(after_seq)
        _check_seq(limit, 1)
        if limit > MAX_BATCH:
            raise ValueError("a limit is in [1, MAX_BATCH]")
        rows = self._db.execute(
            "SELECT seq, event_id, key, version, payload FROM outbox WHERE seq > ? ORDER BY seq LIMIT ?",
            (after_seq, limit),
        ).fetchall()
        return tuple(_row_event(row) for row in rows)

    def head(self):
        return self._db.execute("SELECT COALESCE(MAX(seq), 0) FROM outbox").fetchone()[0]

    def checkpoint(self, relay):
        _check_relay(relay)
        row = self._db.execute("SELECT seq FROM checkpoints WHERE relay = ?", (relay,)).fetchone()
        return 0 if row is None else row[0]

    def dead_letters(self, relay):
        _check_relay(relay)
        rows = self._db.execute(
            "SELECT d.event_id, d.reason FROM deliveries AS d JOIN outbox AS o ON o.event_id = d.event_id "
            "WHERE d.relay = ? AND d.outcome = 'dead' ORDER BY o.seq", (relay,)
        ).fetchall()
        return tuple(tuple(row) for row in rows)

    def commit(self, relay, seq):
        _check_relay(relay)
        _check_seq(seq)
        self._db.execute("BEGIN IMMEDIATE")
        try:
            row = self._db.execute("SELECT seq FROM checkpoints WHERE relay = ?", (relay,)).fetchone()
            current = 0 if row is None else row[0]
            if seq < current:
                raise ContractError("checkpoint_regression")
            head = self._db.execute("SELECT COALESCE(MAX(seq), 0) FROM outbox").fetchone()[0]
            missing = self._db.execute(
                "SELECT 1 FROM outbox AS o WHERE o.seq > ? AND o.seq <= ? AND NOT EXISTS "
                "(SELECT 1 FROM deliveries AS d WHERE d.relay = ? AND d.event_id = o.event_id) LIMIT 1",
                (current, seq, relay),
            ).fetchone()
            if seq > head or missing is not None:
                raise ContractError("checkpoint_gap")
            if seq != current:
                self._db.execute(
                    "INSERT INTO checkpoints (relay, seq) VALUES (?, ?) "
                    "ON CONFLICT(relay) DO UPDATE SET seq = excluded.seq", (relay, seq)
                )
            self._db.execute("COMMIT")
            return seq
        except ContractError:
            self._rollback()
            raise
        except sqlite3.Error as exc:
            self._rollback()
            raise ContractError("store_failure") from exc

    def poll(self, relay, limit):
        checkpoint = self.checkpoint(relay)
        events = self.events(checkpoint, limit)
        rows = self._db.execute("SELECT event_id FROM deliveries WHERE relay = ?", (relay,)).fetchall()
        done = {row[0] for row in rows}
        settled = tuple(event.event_id for event in events if event.event_id in done)
        return Batch(relay, checkpoint, events, settled)

    def handle(self, request):
        try:
            op = _shape(request)
            if op == "record":
                event = self.record(request["event_id"], request["key"], request["payload"])
                return {"event": encode_event(event)}
            if op == "poll":
                return encode_batch(self.poll(request["relay"], request["limit"]))
            if op == "ack":
                return {"changed": self.ack(request["relay"], request["event_id"])}
            if op == "dead":
                return {"changed": self.dead(request["relay"], request["event_id"], request["reason"])}
            return {"checkpoint": self.commit(request["relay"], request["checkpoint"])}
        except ValueError:
            return error_reply("malformed_request")
        except ContractError as exc:
            return error_reply(exc.code)
'''

GOLD_STORE = FUTURE + '''
import sqlite3
from .contract import (DEAD_REASONS, EVENT_ID, KEY, MAX_BATCH, MAX_SEQ, MAX_PAYLOAD_CHARS, RELAY, SCHEMA,
                       Batch, ContractError, Event, encode_batch, encode_event, error_reply)
''' + _STORE_CHECK + _STORE_WRITE + _STORE_READ

GOLD_WIRE = FUTURE + '''
from .contract import (ERRORS, MAX_ATTEMPTS, MAX_BATCH, RELAY, SETTLED_FIELD, SINK_REPLIES, ContractError,
                       decode_batch, envelope)


def _poll_request(name):
    return {"op": "poll", "relay": name, "limit": MAX_BATCH}


def _ack_request(name, event_id):
    return {"op": "ack", "relay": name, "event_id": event_id}


def _dead_request(name, event_id, reason):
    return {"op": "dead", "relay": name, "event_id": event_id, "reason": reason}


def _commit_request(name, checkpoint):
    return {"op": "commit", "relay": name, "checkpoint": checkpoint}


def _refusal(reply):
    if type(reply) is not dict:
        raise RuntimeError(f"unexpected store reply {reply!r}")
    if "error" not in reply:
        return None
    code = reply["error"]
    if len(reply) != 1 or type(code) is not str or code not in ERRORS:
        raise RuntimeError(f"unexpected store reply {reply!r}")
    return code


def _batch(reply):
    return decode_batch(reply)


def _changed(reply):
    if reply.keys() != {"changed"} or type(reply["changed"]) is not bool:
        raise RuntimeError(f"unexpected store reply {reply!r}")


def _committed(reply, checkpoint):
    if (reply.keys() != {"checkpoint"} or type(reply["checkpoint"]) is not int
            or reply["checkpoint"] != checkpoint):
        raise RuntimeError(f"unexpected store reply {reply!r}")


def _envelope(event, attempt):
    return envelope(event, attempt)
'''

RELAY_HEAD = '''

MAX_CYCLES = 32


class Relay:
    def __init__(self, name, transport, sink):
        if type(name) is not str or RELAY.fullmatch(name) is None:
            raise ValueError("a relay name matches RELAY")
        if not callable(transport) or not callable(sink):
            raise ValueError("transport and sink are callable")
        self._name = name
        self._transport = transport
        self._sink = sink
        self._attempts = {}
        self._checkpoint = 0

    def _send(self, request):
        reply = self._transport(request)
        code = _refusal(reply)
        if code is not None:
            raise ContractError(code)
        return reply

    def _poll(self):
        batch = _batch(self._send(_poll_request(self._name)))
        if batch.relay != self._name:
            raise ContractError("malformed_batch")
        if batch.checkpoint < self._checkpoint:
            raise ContractError("checkpoint_regression")
        self._checkpoint = batch.checkpoint
        return batch
'''

GOLD_LOGIC = RELAY_HEAD + '''
    def _deliver(self, event, attempt):
        reply = self._sink(_envelope(event, attempt))
        if reply not in SINK_REPLIES:
            raise RuntimeError(f"unexpected sink reply {reply!r}")
        return reply

    def cycle(self):
        batch = self._poll()
        done = set(getattr(batch, SETTLED_FIELD))
        counts = dict.fromkeys(("polled", "delivered", "retried", "dead", "skipped", "blocked"), 0)
        counts["polled"] = len(batch.events)
        blocked_keys = set()
        watermark = batch.checkpoint
        gap = False
        for event in batch.events:
            event_id = event.event_id
            if event_id in done:
                counts["skipped"] += 1
                if not gap:
                    watermark = event.seq
                continue
            if event.key in blocked_keys:
                counts["blocked"] += 1
                gap = True
                continue
            attempt = self._attempts.get(event_id, 0) + 1
            reply = self._deliver(event, attempt)
            if reply == "retry" and attempt < MAX_ATTEMPTS:
                self._attempts[event_id] = attempt
                counts["retried"] += 1
                blocked_keys.add(event.key)
                gap = True
                continue
            if reply == "retry":
                self._attempts[event_id] = attempt
                _changed(self._send(_dead_request(self._name, event_id, "max_attempts")))
                counts["dead"] += 1
            elif reply == "reject":
                _changed(self._send(_dead_request(self._name, event_id, "rejected")))
                counts["dead"] += 1
            else:
                _changed(self._send(_ack_request(self._name, event_id)))
                counts["delivered"] += 1
            done.add(event_id)
            if not gap:
                watermark = event.seq
        final = batch.checkpoint
        if watermark > batch.checkpoint:
            _committed(self._send(_commit_request(self._name, watermark)), watermark)
            self._checkpoint = watermark
            final = watermark
        return {**counts, "checkpoint": final}

    def drain(self):
        totals = dict.fromkeys(("delivered", "retried", "dead", "skipped", "blocked"), 0)
        checkpoint = self._checkpoint
        for calls in range(1, MAX_CYCLES + 1):
            report = self.cycle()
            for key in totals:
                totals[key] += report[key]
            checkpoint = report["checkpoint"]
            if report["polled"] == 0:
                return {"cycles": calls, **totals, "checkpoint": checkpoint}
        raise ContractError("relay_stalled")
'''

CONTRACT_PATH = "outbox/contract.py"
STORE_PATH = "outbox/store.py"
RELAY_PATH = "outbox/relay.py"
WRITER_SOURCES = {CONTRACT_PATH: GOLD_CONTRACT, STORE_PATH: GOLD_STORE}
RELAY_SOURCES = {RELAY_PATH: GOLD_WIRE + GOLD_LOGIC}
