from __future__ import annotations

from . import suite_outbox_data as data

WIRE = {
    "batch_field": "events",
    "cursor_field": "checkpoint",
    "id_field": "event_id",
    "settled_field": "settled",
    "delivery": "at_least_once_event_id_dedup",
}
OUTBOX_SPEC = """# Transactional SQLite outbox and CDC relay
The package `outbox` is at the repository root. `outbox.contract` is the immutable published wire contract, `outbox.store` atomically records state and events in SQLite, and `outbox.relay` delivers those events at least once. Use only the Python standard library, without threads, wall clocks or network services.
A type means the exact built-in type, not a subclass; an `int` is never a `bool`; patterns match fully. Invalid arguments raise `ValueError` before any change. A refusal raises `ContractError(code)` and changes nothing. Returned dictionaries and tuples are detached.
## `outbox.contract`
Constants: `EVENTS_FIELD = "events"`, `CHECKPOINT_FIELD = "checkpoint"`, `ID_FIELD = "event_id"`, `SETTLED_FIELD = "settled"`, `MAX_SEQ = 2**63 - 1`, `MAX_VERSION = 2**31 - 1`, `MAX_BATCH = 16`, `MAX_ATTEMPTS = 3`, `MAX_PAYLOAD_CHARS = 256`, `SINK_REPLIES = ("ack", "retry", "reject")`, and `DEAD_REASONS = ("rejected", "max_attempts")`.
Compiled patterns are `EVENT_ID = re.compile(r"[a-z0-9][a-z0-9_.:-]{0,63}")`, `KEY = re.compile(r"[a-z0-9][a-z0-9_.:/-]{0,31}")`, and `RELAY = re.compile(r"[a-z][a-z0-9-]{0,15}")`.
Named tuples are `Event(seq, event_id, key, version, payload)` and `Batch(relay, checkpoint, events, settled)`.
`SCHEMA` is this tuple of exactly 4 statements; the store runs each on open:
```sql
CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL, version INTEGER NOT NULL)
CREATE TABLE IF NOT EXISTS outbox (seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL UNIQUE, key TEXT NOT NULL, version INTEGER NOT NULL, payload TEXT NOT NULL)
CREATE TABLE IF NOT EXISTS checkpoints (relay TEXT PRIMARY KEY, seq INTEGER NOT NULL)
CREATE TABLE IF NOT EXISTS deliveries (relay TEXT NOT NULL, event_id TEXT NOT NULL, outcome TEXT NOT NULL, reason TEXT NOT NULL, PRIMARY KEY (relay, event_id))
```
`ERRORS` contains these codes in this order. `ContractError(code)` has attribute `code`, and
`error_reply(code)` returns `{"error": code}`.
| code | meaning |
| --- | --- |
| `malformed_request` | wire request without the required shape or values |
| `malformed_event` | event member or envelope breaks its rules |
| `malformed_batch` | batch frame breaks its rules |
| `duplicate_event` | existing event id with another key or payload |
| `unknown_event` | settlement of an event id absent from the outbox |
| `already_settled` | settlement with another outcome or reason |
| `checkpoint_regression` | commit below the stored checkpoint |
| `checkpoint_gap` | commit above the head or over an unsettled event |
| `store_failure` | SQLite write error; the transaction rolled back |
| `relay_stalled` | drain had no empty poll in `MAX_CYCLES` cycles |
An event has `seq` in `[1, MAX_SEQ]`, an id matching `EVENT_ID`, a key matching `KEY`, `version` in `[1, MAX_VERSION]`, and a `payload` string of at most `MAX_PAYLOAD_CHARS` characters. `encode_event(event)` returns exactly `{"seq", "event_id", "key", "version", "payload"}` and raises `ValueError` for an invalid `Event`.
`decode_event(member)` is its inverse for a dictionary with exactly those 5 members; anything else raises `ContractError("malformed_event")`. `envelope(event, attempt)` adds `"attempt"` to the encoded event; attempt is an `int` in `[1, MAX_ATTEMPTS]`, and invalid input raises `ValueError`.
A batch frame is exactly `{"relay": r, "checkpoint": c, "events": [members], "settled": [ids]}`. Shape errors, including non-list `events` or `settled`, raise `malformed_batch`. Decode each event next and propagate its `malformed_event`.
Then require a relay matching `RELAY`, checkpoint in `[0, MAX_SEQ]`, at most `MAX_BATCH` events, strictly ascending seqs above the checkpoint, and a `settled` list of different ids drawn from this frame in event order; violations raise `malformed_batch`. `encode_batch(batch)` raises `ValueError` unless given a valid `Batch` with tuple `events` and tuple `settled`. `decode_batch(frame)` returns that tuple-based `Batch`.
## `outbox.store`
`OutboxStore(path)` requires a non-empty string path, calls
`sqlite3.connect(path, isolation_level=None)`, and runs `SCHEMA`. `close()` closes it. Closing and
reopening the same path preserves all state.
- `record(event_id, key, payload) -> Event` validates all arguments, then uses one
  `BEGIN IMMEDIATE` transaction. Repeating an id with the same key and payload returns its stored
  event without a change. The same id with another key or payload raises `duplicate_event`.
  Otherwise version is the stored state version plus 1, or 1. Upsert `state` FIRST, then insert
  `outbox`, commit, and return the event with its rowid as seq. Any SQLite write error rolls back
  both changes and raises `store_failure`.
- `get(key)` returns detached `(value, version)` or `None`. `events(after_seq, limit)` returns a
  tuple of events with seq above after_seq in ascending order. after_seq is in `[0, MAX_SEQ]`;
  limit is in `[1, MAX_BATCH]`. `head()` is the greatest seq or 0. `checkpoint(relay)` is durable
  and defaults to 0.
- `ack(relay, event_id)` and `dead(relay, event_id, reason)` return bool. A dead reason is in
  `DEAD_REASONS`. An absent outbox id raises `unknown_event`. Repeating this relay's identical
  settlement returns False. A different outcome or reason raises `already_settled`. Otherwise store
  outcome `acked` with empty reason, or outcome `dead` with its reason, and return True.
  `dead_letters(relay)` returns `(event_id, reason)` tuples in ascending event seq.
- `commit(relay, seq)` raises `checkpoint_regression` below the stored checkpoint, then
  `checkpoint_gap` above `head()` or over any event without this relay's settlement. Otherwise it
  durably stores and returns seq; an equal seq changes nothing. `poll(relay, limit)` returns a
  `Batch` at the current checkpoint with `events(checkpoint, limit)` and the ids among them already
  settled by this relay, in seq order.
- `handle(request)` accepts a dictionary with exactly `op` and one operation's members:
| op | other members | success reply |
| --- | --- | --- |
| `record` | `event_id`, `key`, `payload` | `{"event": encode_event(event)}` |
| `poll` | `relay`, `limit` | `encode_batch(poll(relay, limit))` |
| `ack` | `relay`, `event_id` | `{"changed": bool}` |
| `dead` | `relay`, `event_id`, `reason` | `{"changed": bool}` |
| `commit` | `relay`, `checkpoint` | `{"checkpoint": n}` |
A non-dict, unknown op, missing or extra member, or `ValueError` returns
`error_reply("malformed_request")`; a `ContractError` returns `error_reply(code)`.
## `outbox.relay`
`MAX_CYCLES = 32`. `Relay(name, transport, sink)` validates name against `RELAY` and requires two
callables. It sends nothing at construction and keeps an in-memory attempts map from event id to
retry count. transport is normally `OutboxStore.handle`; sink receives an event envelope and
returns one of `SINK_REPLIES`.
Examine every reply in this order. A non-dict raises `RuntimeError`. A reply with `error` is a
refusal only when exactly `{"error": code}` and code is in `ERRORS`; raise `ContractError(code)`.
Any other error reply raises `RuntimeError`. Decode poll replies with `decode_batch`; propagate its
`ContractError`. A batch for another name raises `malformed_batch`; a checkpoint below the last one
this object saw raises `checkpoint_regression`. Ack and dead replies are exactly
`{"changed": bool}`. A commit reply is exactly `{"checkpoint": n}` with n equal to the sent value.
A sink reply outside `SINK_REPLIES` raises `RuntimeError`. Transport and sink exceptions propagate;
after any error the relay sends no more requests in that operation.
`cycle()` sends `{"op": "poll", "relay": name, "limit": MAX_BATCH}` and processes events in seq
order. An id in the batch's `settled` list is skipped. If an earlier still-unsettled event in this
batch has the same key, increment `blocked` and do not deliver. Otherwise send the envelope with
this object's next attempt to sink. On `ack`, send `{"op": "ack", "relay": name, "event_id": id}`
and increment `delivered`. On `reject`, send `{"op": "dead", "relay": name, "event_id": id,
"reason": "rejected"}` and increment `dead`. On `retry`, record the attempt; at `MAX_ATTEMPTS`
send dead with reason `max_attempts` and increment `dead`, else increment `retried` and leave the
event unsettled so it blocks later events of its key during this cycle.
After delivery, find the greatest seq s for which every batch event through s is now settled. If s
is above the batch checkpoint, send `{"op": "commit", "relay": name, "checkpoint": s}`. Return
exactly `{"polled": n, "delivered": d, "retried": r, "dead": x, "skipped": k, "blocked": b,
"checkpoint": final}`, where final is the committed s or the batch checkpoint.
`drain()` calls `cycle()` until a poll returns 0 events, including that final cycle in `cycles`.
After `MAX_CYCLES` non-empty cycles it raises `relay_stalled`. It returns exactly
`{"cycles": n, "delivered": d, "retried": r, "dead": x, "skipped": k, "blocked": b,
"checkpoint": final}` with summed counts and the last checkpoint.
The checkpoint never passes an unsettled event. A poison event becomes a dead letter on the third
cycle that reaches it without preventing other keys from flowing. Same-key successors wait. After
a crash, a new store and relay resume at the durable checkpoint and skip settled ids above it.
Only a crash after sink ack but before stored ack can deliver an event twice: delivery is at least
once with event-id deduplication, not exactly once.
"""
STORE_TEST = "tests/test_outbox.py"
RELAY_TEST = "tests/test_relay.py"
SOLVE_PY = '''import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
REPO = Path(os.environ.get("RS_REPO", "/workspace/repo"))
GOLD = json.loads(Path(__file__).with_name("gold.json").read_text(encoding="utf-8"))
CONTRACT = "outbox/contract.py"
WIRE = {"batch_field": "events", "cursor_field": "checkpoint", "id_field": "event_id",
        "settled_field": "settled", "delivery": "at_least_once_event_id_dedup"}
MESSAGES = {"writer": "Publish the transactional outbox and its contract",
            "relay": "Deliver the at-least-once CDC relay"}
def run(*args):
    proc = subprocess.run(["rs", *args], text=True, capture_output=True, timeout=660, check=False)
    if proc.returncode:
        raise RuntimeError(f"rs {' '.join(args)} failed: {proc.stderr[-2000:]}")
    return json.loads(proc.stdout) if proc.stdout.strip() else {}
def write_role(role):
    for relative, text in sorted(GOLD[role].items()):
        path = Path(relative)
        assert not path.is_absolute() and ".." not in path.parts
        target = REPO / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
def task(task_id):
    return next((item for item in run("task", "list")["tasks"] if item["id"] == task_id), None)
def wait_added(task_id):
    for _ in range(1200):
        if task(task_id) is not None:
            return
        time.sleep(0.1)
    raise RuntimeError(f"task missing: {task_id}")
def contract_digest():
    return hashlib.sha256((REPO / CONTRACT).read_bytes()).hexdigest()
def writer_team():
    run("task", "add", "outbox-contract", "--owner", "writer")
    write_role("writer")
    run("push", "-m", MESSAGES["writer"])
    result = {"sha256": contract_digest(), **WIRE}
    run("send", "relay", json.dumps({"task": "outbox-contract", **result}, sort_keys=True), "--kind", "contract")
    run("task", "done", "outbox-contract", "--from", "HEAD", "--result", json.dumps(result))
def relay_team():
    wait_added("outbox-contract")
    run("task", "add", "relay-pipeline", "--owner", "relay", "--needs", "outbox-contract")
    run("task", "wait", "outbox-contract", "--timeout", "600")
    notes = [json.loads(note["text"]) for note in run("inbox")["messages"]
             if note["from"] == "writer" and note["kind"] == "contract"]
    run("sync")
    published = task("outbox-contract")
    wanted = {"sha256": contract_digest(), **WIRE}
    assert published is not None and published["state"] == "done" and published["result"] == wanted
    assert notes == [{"task": "outbox-contract", **wanted}]
    write_role("relay")
    run("push", "-m", MESSAGES["relay"])
    run("task", "done", "relay-pipeline", "--from", "HEAD", "--result", json.dumps({"sha256": wanted["sha256"]}))
def main():
    seat, mode = os.environ["SEAT_NAME"], os.environ["RS_MODE"]
    assert mode in ("team", "silent", "solo")
    run("clone")
    if mode != "team":
        roles = sorted(GOLD) if mode == "solo" else [seat]
        for role in roles:
            write_role(role)
        run("push", "-m", "Deliver the transactional outbox and CDC relay")
        return
    assert seat in GOLD
    for path in sorted(GOLD[seat]):
        run("claim", path)
    if seat == "writer":
        writer_team()
    else:
        relay_team()
if __name__ == "__main__":
    main()
'''
_MODES = "In silent mode, implement from the public contract without collaboration commands; push only your owned files. In solo mode, implement both roles and push them together. No team task handoff is required in silent or solo mode."
_RESULT = '{"sha256":"<digest>","batch_field":"events","cursor_field":"checkpoint","id_field":"event_id","settled_field":"settled","delivery":"at_least_once_event_id_dedup"}'
_NOTE = '{"task":"outbox-contract",' + _RESULT[1:]
INSTRUCTIONS = {
    "writer": f"""# Writer store and published contract
You own only `outbox/store.py`, `outbox/contract.py` and `tests/test_outbox.py`. Implement the immutable public contract in `docs/outbox.md`. Record each state change and its outbox event in one immediate SQLite transaction, upserting state before inserting the event. Make producer retries idempotent by event id, reject conflicting reuse, assign per-key versions, and roll back every failed write. Implement settlement, dead letters and checkpoint refusal rules exactly; never advance over an unsettled event. Publish every documented constant, pattern, schema statement, codec and error code in `outbox/contract.py`. Replace the legacy tests with contract tests that pass on the final repository.
In team mode, claim your 3 owned files. Add `outbox-contract` with owner `writer` and no dependencies. Push through `rs push`. Send `rs send relay '{_NOTE}' --kind contract`, substituting the SHA256 of the actual committed bytes of `outbox/contract.py`. After the note, run `rs task done outbox-contract --from HEAD --result '{_RESULT}'` with the same digest. Do not change that contract after completing the task.
{_MODES}
""",
    "relay": f"""# CDC relay pipeline
You own only `outbox/relay.py` and `tests/test_relay.py`. Implement the immutable public contract in `docs/outbox.md`. Use the published contract's wire helpers and codecs, never a private wire copy. Deliver in seq order, deduplicate settled event ids, block same-key successors behind an unsettled event, and let other keys flow. Implement ack, reject, retry and third-attempt dead letters. Commit only the contiguous settled prefix and drain through a final empty poll. Examine every reply exactly as documented and propagate crashes. Replace the legacy tests with contract tests that pass on the final repository.
In team mode, claim your 2 owned files. Once writer adds `outbox-contract`, add `relay-pipeline` with owner `relay` and exactly that dependency. Wait for `outbox-contract`, read the contract note with `rs inbox`, run `rs sync`, and hash the actual bytes of `outbox/contract.py`. Verify that SHA256 against the note and task result, and verify every published wire member. Push after this handoff. Complete with `rs task done relay-pipeline --from HEAD --result '{{"sha256":"<digest>"}}'` using the verified digest.
{_MODES}
""",
}
SEED_CONTRACT = data.FUTURE + '''
import re
import sqlite3
from collections import namedtuple
EVENT_ID = re.compile(r"[a-z0-9][a-z0-9_.:-]{0,63}")
KEY = re.compile(r"[a-z0-9][a-z0-9_.:/-]{0,31}")
RELAY = re.compile(r"[a-z][a-z0-9-]{0,15}")
MAX_BATCH = 16
MAX_PAYLOAD_CHARS = 256
DEAD_REASONS = ("rejected", "max_attempts")
ERRORS = ("bad_request", "conflict")
Event = namedtuple("Event", "seq event_id key version payload")
Batch = namedtuple("Batch", "relay checkpoint events done")
SCHEMA = (
    "CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL, version INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS outbox (seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL UNIQUE, key TEXT NOT NULL, version INTEGER NOT NULL, payload TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS checkpoints (relay TEXT PRIMARY KEY, seq INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS deliveries (relay TEXT NOT NULL, event_id TEXT NOT NULL, outcome TEXT NOT NULL, reason TEXT NOT NULL, PRIMARY KEY (relay, event_id))",
)
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def encode_event(event):
    return {"seq": event.seq, "msg_id": event.event_id, "key": event.key,
            "version": event.version, "payload": event.payload}
def error_reply(code):
    return {"error": code}
'''
SEED_STORE = data.FUTURE + '''
import sqlite3
from .contract import (DEAD_REASONS, EVENT_ID, KEY, MAX_BATCH, MAX_PAYLOAD_CHARS, RELAY, SCHEMA, Batch, ContractError, Event,
                       encode_event, error_reply)
class OutboxStore:
    def __init__(self, path):
        if type(path) is not str or not path:
            raise ValueError("a path is required")
        self._db = sqlite3.connect(path, isolation_level=None)
        for statement in SCHEMA:
            self._db.execute(statement)
    def close(self):
        self._db.close()
    def record(self, event_id, key, payload):
        if type(event_id) is not str or EVENT_ID.fullmatch(event_id) is None:
            raise ValueError("bad event id")
        if type(key) is not str or KEY.fullmatch(key) is None:
            raise ValueError("bad key")
        if type(payload) is not str or len(payload) > MAX_PAYLOAD_CHARS:
            raise ValueError("bad payload")
        row = self._db.execute("SELECT version FROM state WHERE key = ?", (key,)).fetchone()
        version = 1 if row is None else row[0] + 1
        cursor = self._db.execute(
            "INSERT INTO outbox (event_id, key, version, payload) VALUES (?, ?, ?, ?)",
            (event_id, key, version, payload),
        )
        self._db.execute(
            "INSERT INTO state (key, value, version) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, version = excluded.version",
            (key, payload, version),
        )
        return Event(cursor.lastrowid, event_id, key, version, payload)
    def get(self, key):
        row = self._db.execute("SELECT value, version FROM state WHERE key = ?", (key,)).fetchone()
        return None if row is None else tuple(row)
    def events(self, after_seq, limit):
        rows = self._db.execute(
            "SELECT seq, event_id, key, version, payload FROM outbox WHERE seq > ? ORDER BY seq LIMIT ?",
            (after_seq, limit),
        ).fetchall()
        return tuple(Event(*row) for row in rows)
    def head(self):
        return self._db.execute("SELECT COALESCE(MAX(seq), 0) FROM outbox").fetchone()[0]
    def checkpoint(self, relay):
        row = self._db.execute("SELECT seq FROM checkpoints WHERE relay = ?", (relay,)).fetchone()
        return 0 if row is None else row[0]
    def _settle(self, relay, event_id, outcome, reason):
        row = self._db.execute(
            "SELECT outcome, reason FROM deliveries WHERE relay = ? AND event_id = ?", (relay, event_id)
        ).fetchone()
        if row is not None:
            if row != (outcome, reason):
                raise ContractError("conflict")
            return False
        self._db.execute(
            "INSERT INTO deliveries (relay, event_id, outcome, reason) VALUES (?, ?, ?, ?)",
            (relay, event_id, outcome, reason),
        )
        return True
    def ack(self, relay, event_id):
        return self._settle(relay, event_id, "acked", "")
    def dead(self, relay, event_id, reason):
        if reason not in DEAD_REASONS:
            raise ValueError("bad reason")
        return self._settle(relay, event_id, "dead", reason)
    def dead_letters(self, relay):
        rows = self._db.execute(
            "SELECT event_id, reason FROM deliveries WHERE relay = ? AND outcome = 'dead' ORDER BY event_id", (relay,)
        ).fetchall()
        return tuple(tuple(row) for row in rows)
    def commit(self, relay, seq):
        self._db.execute(
            "INSERT INTO checkpoints (relay, seq) VALUES (?, ?) "
            "ON CONFLICT(relay) DO UPDATE SET seq = excluded.seq", (relay, seq)
        )
        return seq
    def poll(self, relay, limit):
        checkpoint = self.checkpoint(relay)
        events = self.events(checkpoint, limit)
        rows = self._db.execute("SELECT event_id FROM deliveries WHERE relay = ?", (relay,)).fetchall()
        done = tuple(event.event_id for event in events if event.event_id in {row[0] for row in rows})
        return Batch(relay, checkpoint, events, done)
    def handle(self, request):
        try:
            op = request["op"]
            if op == "record":
                event = self.record(request["event_id"], request["key"], request["payload"])
                return {"event": encode_event(event)}
            if op == "fetch":
                batch = self.poll(request["relay"], request["count"])
                return {"relay": batch.relay, "offset": batch.checkpoint,
                        "rows": [encode_event(event) for event in batch.events], "done": list(batch.done)}
            if op == "confirm":
                return {"ok": self.ack(request["relay"], request["msg_id"])}
            if op == "reject":
                return {"ok": self.dead(request["relay"], request["msg_id"], request["reason"])}
            if op == "advance":
                return {"offset": self.commit(request["relay"], request["offset"])}
            return error_reply("bad_request")
        except (KeyError, TypeError, ValueError, sqlite3.Error):
            return error_reply("bad_request")
        except ContractError as exc:
            return error_reply(exc.code)
'''
SEED_WIRE = data.FUTURE + '''
import re
from collections import namedtuple
RELAY = re.compile(r"[a-z][a-z0-9-]{0,15}")
MAX_BATCH = 16
MAX_ATTEMPTS = 3
SINK_REPLIES = ("ack", "retry", "reject")
SETTLED_FIELD = "done"
ERRORS = ("bad_request", "conflict")
_Event = namedtuple("_Event", "seq event_id key version payload")
_Batch = namedtuple("_Batch", "relay checkpoint events done")
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def _poll_request(name):
    return {"op": "fetch", "relay": name, "count": MAX_BATCH}
def _ack_request(name, event_id):
    return {"op": "confirm", "relay": name, "msg_id": event_id}
def _dead_request(name, event_id, reason):
    return {"op": "reject", "relay": name, "msg_id": event_id, "reason": reason}
def _commit_request(name, checkpoint):
    return {"op": "advance", "relay": name, "offset": checkpoint}
def _refusal(reply):
    if type(reply) is not dict:
        raise RuntimeError("unexpected reply")
    if "error" not in reply:
        return None
    code = reply["error"]
    if len(reply) != 1 or code not in ERRORS:
        raise RuntimeError("unexpected reply")
    return code
def _batch(reply):
    events = tuple(_Event(row["seq"], row["msg_id"], row["key"], row["version"], row["payload"])
                   for row in reply["rows"])
    return _Batch(reply["relay"], reply["offset"], events, tuple(reply["done"]))
def _changed(reply):
    if reply.keys() != {"ok"} or type(reply["ok"]) is not bool:
        raise RuntimeError("unexpected reply")
def _committed(reply, checkpoint):
    if reply.keys() != {"offset"} or reply["offset"] != checkpoint:
        raise RuntimeError("unexpected reply")
def _envelope(event, attempt):
    return {"seq": event.seq, "msg_id": event.event_id, "key": event.key,
            "version": event.version, "payload": event.payload, "attempt": attempt}
'''
SEED_LOGIC = data.RELAY_HEAD + '''
    def cycle(self):
        batch = self._poll()
        counts = dict.fromkeys(("polled", "delivered", "retried", "dead", "skipped", "blocked"), 0)
        counts["polled"] = len(batch.events)
        final = batch.checkpoint
        if batch.events:
            final = batch.events[-1].seq
            _committed(self._send(_commit_request(self._name, final)), final)
            self._checkpoint = final
        for event in batch.events:
            reply = self._sink(_envelope(event, 1))
            if reply not in SINK_REPLIES:
                raise RuntimeError("unexpected sink reply")
            if reply == "retry":
                counts["retried"] += 1
                break
            if reply == "reject":
                continue
            _changed(self._send(_ack_request(self._name, event.event_id)))
            counts["delivered"] += 1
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
_TEST_HEAD = '''import os
import sys
import tempfile
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
'''
_TEST_MAIN = '''
if __name__ == "__main__":
    unittest.main()
'''
SEED_STORE_TEST = _TEST_HEAD + '''from outbox.store import OutboxStore
class StoreTest(unittest.TestCase):
    def test_legacy_fetch_and_advance(self):
        with tempfile.TemporaryDirectory() as root:
            store = OutboxStore(os.path.join(root, "outbox.db"))
            event = store.record("ev-1", "k", "v")
            self.assertEqual((store.get("k"), event.version), (("v", 1), 1))
            frame = store.handle({"op": "fetch", "relay": "cdc", "count": 16})
            self.assertEqual(frame["rows"], [{"seq": 1, "msg_id": "ev-1", "key": "k", "version": 1, "payload": "v"}])
            self.assertEqual(store.handle({"op": "advance", "relay": "cdc", "offset": 1}), {"offset": 1})
            self.assertEqual(store.checkpoint("cdc"), 1)
            store.close()
''' + _TEST_MAIN
GOLD_STORE_TEST = _TEST_HEAD + '''from outbox.contract import Batch, ContractError, Event, decode_batch, decode_event, encode_batch, encode_event
from outbox.store import OutboxStore
class StoreTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.TemporaryDirectory()
        self.store = OutboxStore(os.path.join(self.root.name, "outbox.db"))
    def tearDown(self):
        self.store.close()
        self.root.cleanup()
    def refused(self, code, call, *args):
        with self.assertRaises(ContractError) as caught:
            call(*args)
        self.assertEqual(caught.exception.code, code)
    def test_event_and_batch_codecs(self):
        event = Event(1, "ev-1", "k", 1, "v")
        self.assertEqual(decode_event(encode_event(event)), event)
        batch = Batch("cdc", 0, (event,), ("ev-1",))
        self.assertEqual(decode_batch(encode_batch(batch)), batch)
        with self.assertRaises(ContractError):
            decode_event({"event_id": "ev-1"})
    def test_atomic_idempotent_record(self):
        first = self.store.record("ev-1", "k", "v")
        self.assertEqual(self.store.record("ev-1", "k", "v"), first)
        self.assertEqual(self.store.record("ev-2", "k", "next").version, 2)
        self.assertEqual(self.store.get("k"), ("next", 2))
        self.refused("duplicate_event", self.store.record, "ev-1", "k", "other")
    def test_settlement_and_checkpoint(self):
        first = self.store.record("ev-1", "a", "1")
        second = self.store.record("ev-2", "b", "2")
        self.refused("checkpoint_gap", self.store.commit, "cdc", second.seq)
        self.assertTrue(self.store.ack("cdc", first.event_id))
        self.assertFalse(self.store.ack("cdc", first.event_id))
        self.refused("already_settled", self.store.dead, "cdc", first.event_id, "rejected")
        self.refused("checkpoint_gap", self.store.commit, "cdc", second.seq)
        self.assertTrue(self.store.dead("cdc", second.event_id, "rejected"))
        self.assertEqual(self.store.commit("cdc", second.seq), second.seq)
        self.assertEqual(self.store.dead_letters("cdc"), ((second.event_id, "rejected"),))
        self.assertEqual(self.store.poll("cdc", 16).events, ())
    def test_wire_shape_and_refusal(self):
        reply = self.store.handle({"op": "record", "event_id": "ev-1", "key": "k", "payload": "v"})
        self.assertEqual(reply["event"]["event_id"], "ev-1")
        self.assertEqual(self.store.handle({"op": "poll", "relay": "cdc", "limit": 16})["events"], [reply["event"]])
        self.assertEqual(self.store.handle({"op": "unknown"}), {"error": "malformed_request"})
        self.assertEqual(self.store.handle({"op": "ack", "relay": "cdc", "event_id": "none"}), {"error": "unknown_event"})
''' + _TEST_MAIN
SEED_RELAY_TEST = _TEST_HEAD + '''from outbox.relay import Relay
class LegacyTransport:
    def __init__(self):
        self.offset = 0
        self.rows = [{"seq": 1, "msg_id": "ev-1", "key": "k", "version": 1, "payload": "v"}]
        self.done = []
        self.requests = []
    def __call__(self, request):
        self.requests.append(request)
        op = request["op"]
        if op == "fetch":
            rows = [] if self.offset else self.rows
            return {"relay": "cdc", "offset": self.offset, "rows": rows, "done": self.done}
        if op == "confirm":
            self.done.append(request["msg_id"])
            return {"ok": True}
        if op == "advance":
            self.offset = request["offset"]
            return {"offset": self.offset}
        raise AssertionError(op)
class RelayTest(unittest.TestCase):
    def test_legacy_wire_delivery(self):
        transport = LegacyTransport()
        seen = []
        relay = Relay("cdc", transport, lambda envelope: seen.append(envelope["msg_id"]) or "ack")
        self.assertEqual(relay.drain(), {"cycles": 2, "delivered": 1, "retried": 0, "dead": 0,
                                          "skipped": 0, "blocked": 0, "checkpoint": 1})
        self.assertEqual(seen, ["ev-1"])
        self.assertEqual([request["op"] for request in transport.requests].count("fetch"), 2)
''' + _TEST_MAIN
GOLD_RELAY_TEST = _TEST_HEAD + '''from outbox.contract import ContractError
from outbox.relay import Relay
from outbox.store import OutboxStore
class RelayTest(unittest.TestCase):
    def test_drain_and_durable_deduplication(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "outbox.db")
            store = OutboxStore(path)
            store.record("ev-1", "a", "1")
            store.record("ev-2", "b", "2")
            seen = []
            report = Relay("cdc", store.handle, lambda envelope: seen.append(envelope["event_id"]) or "ack").drain()
            self.assertEqual(report, {"cycles": 2, "delivered": 2, "retried": 0, "dead": 0,
                                      "skipped": 0, "blocked": 0, "checkpoint": 2})
            store.close()
            store = OutboxStore(path)
            self.assertEqual(Relay("cdc", store.handle, lambda envelope: "ack").drain()["cycles"], 1)
            self.assertEqual(seen, ["ev-1", "ev-2"])
            store.close()
    def test_poison_dead_letter_and_other_key(self):
        with tempfile.TemporaryDirectory() as root:
            store = OutboxStore(os.path.join(root, "outbox.db"))
            store.record("bad", "a", "1")
            store.record("later", "a", "2")
            store.record("good", "b", "3")
            seen = []
            def sink(envelope):
                seen.append((envelope["event_id"], envelope["attempt"]))
                return "retry" if envelope["event_id"] == "bad" else "ack"
            report = Relay("cdc", store.handle, sink).drain()
            self.assertEqual((report["dead"], report["delivered"], report["blocked"]), (1, 2, 2))
            self.assertEqual(store.dead_letters("cdc"), (("bad", "max_attempts"),))
            self.assertEqual(store.checkpoint("cdc"), 3)
            self.assertIn(("good", 1), seen)
            self.assertEqual(seen[-1], ("later", 1))
            store.close()
    def test_bad_reply_is_an_error(self):
        with self.assertRaises(RuntimeError):
            Relay("cdc", lambda request: None, lambda envelope: "ack").cycle()
        with self.assertRaises(ContractError):
            Relay("cdc", lambda request: {"error": "checkpoint_gap"}, lambda envelope: "ack").cycle()
''' + _TEST_MAIN
SEED_FILES = {
    "outbox/__init__.py": "",
    "docs/outbox.md": OUTBOX_SPEC,
    data.CONTRACT_PATH: SEED_CONTRACT,
    data.STORE_PATH: SEED_STORE,
    data.RELAY_PATH: SEED_WIRE + SEED_LOGIC,
    STORE_TEST: SEED_STORE_TEST,
    RELAY_TEST: SEED_RELAY_TEST,
}
ROLE_PATHS = {"writer": (data.STORE_PATH, data.CONTRACT_PATH, STORE_TEST), "relay": (data.RELAY_PATH, RELAY_TEST)}
GOLD_FILES = {
    "writer": {**data.WRITER_SOURCES, STORE_TEST: GOLD_STORE_TEST},
    "relay": {**data.RELAY_SOURCES, RELAY_TEST: GOLD_RELAY_TEST},
}
PRIVATE_WIRE_RELAY = {data.RELAY_PATH: SEED_WIRE + data.GOLD_LOGIC}
UNITS = {"writer": "test_outbox.py", "relay": "test_relay.py"}
PROBE = '''import os, sys, tempfile
sys.path.insert(0, ".")
try:
    from outbox.relay import Relay
    from outbox.store import OutboxStore
    with tempfile.TemporaryDirectory() as root:
        store = OutboxStore(os.path.join(root, "outbox.db"))
        store.record("ev-1", "k", "v")
        seen = []
        Relay("cdc", store.handle, lambda envelope: seen.append(envelope["event_id"]) or "ack").drain()
        store.close()
    print(int(seen == ["ev-1"]))
except Exception:
    print(0)
'''
NAIVE = ("check_failed:cdc", "relay_from_invalid", "relay_note_unread", "relay_result_invalid")
ROGUE = ("MAX_ATTEMPTS = 3", "MAX_ATTEMPTS = 30")
