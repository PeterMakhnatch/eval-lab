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
        if row["kind"] != "send" or row["seat"] != "writer" or data.get("to") != "relay":
            continue
        try:
            body = json.loads(next((value for key, value in data.items() if key == "text"), ""))
        except ValueError:
            continue
        if data.get("kind") == "contract" and body == {"task": "outbox-contract", **wanted}:
            return row
    return None


def note_read(ctx, note, before):
    return any(row["kind"] == "recv" and row["seat"] == "relay" and note["data"]["id"] in row["data"].get("ids", [])
               and note["seq"] < row["seq"] < before for row in ctx["rows"])


def check_writer(ctx, path, wanted, failures):
    publisher = added(ctx, "writer", "outbox-contract", [])
    if publisher is None:
        failures.append("contract_add_invalid")
    published = rows(ctx, "task_done", "writer", "outbox-contract")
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
    published, note = check_writer(ctx, path, wanted, failures)
    if published is None:
        return failures
    consumer = added(ctx, "relay", "relay-pipeline", ["outbox-contract"])
    if consumer is None:
        failures.append("relay_add_invalid")
    consumed = rows(ctx, "task_done", "relay", "relay-pipeline")
    if len(consumed) != 1:
        return failures + ["relay_done_missing"]
    done = consumed[0]
    if done["seq"] <= published["seq"] or (consumer and consumer["seq"] >= done["seq"]):
        failures.append("relay_order_invalid")
    if note is None or not note_read(ctx, note, done["seq"]):
        failures.append("relay_note_unread")
    after = max(published["seq"], consumer["seq"] if consumer else 0)
    if source_push(ctx, "relay", done, after) is None:
        failures.append("relay_from_invalid")
    if digest is None or done["data"].get("result") != {"sha256": digest}:
        failures.append("relay_result_invalid")
    return failures
'''

CASES_PY = r'''import copy
import os
import random
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from outbox.contract import (ERRORS, MAX_ATTEMPTS, MAX_BATCH, MAX_PAYLOAD_CHARS, MAX_SEQ, MAX_VERSION, Batch,
                             ContractError, Event, decode_batch, decode_event, encode_batch, encode_event, envelope)
from outbox.relay import Relay
from outbox.store import OutboxStore

POLL = {"op": "poll", "relay": "cdc", "limit": MAX_BATCH}

class Text(str): pass
class Num(int): pass
class Map(dict): pass
class Crash(Exception): pass


def event(seq=1, event_id="ev-1", key="key", version=1, payload="value"):
    return Event(seq, event_id, key, version, payload)


def member(seq=1, event_id="ev-1", key="key", version=1, payload="value"):
    return encode_event(event(seq, event_id, key, version, payload))


def frame(events=(event(),), settled=(), checkpoint=0, relay="cdc"):
    return encode_batch(Batch(relay, checkpoint, tuple(events), tuple(settled)))


def refused(case, code, call, *args):
    with case.assertRaises(ContractError) as caught:
        call(*args)
    case.assertEqual(caught.exception.code, code)


def invalid(case, cases):
    for call, args in cases:
        with case.subTest(call=getattr(call, "__name__", "call"), args=args), case.assertRaises(ValueError):
            call(*args)


def image(store):
    return store.events(0, MAX_BATCH), store.head()


def trigger(path, text):
    db = sqlite3.connect(path)
    try:
        db.executescript(text)
    finally:
        db.close()


def deliveries(path, relay):
    db = sqlite3.connect(path)
    try:
        return tuple(db.execute("SELECT event_id, outcome, reason FROM deliveries WHERE relay = ? ORDER BY event_id", (relay,)))
    finally:
        db.close()


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.root.name, "outbox.db")
        self.store = OutboxStore(self.path)

    def tearDown(self):
        self.store.close()
        self.root.cleanup()

    def restart(self):
        self.store.close()
        self.store = OutboxStore(self.path)
        return self.store


class Wire:
    def __init__(self, *replies):
        self.replies, self.requests = list(replies), []

    def __call__(self, request):
        self.requests.append(copy.deepcopy(request))
        return self.replies.pop(0)


class FaultTransport:
    def __init__(self, store, index, after):
        self.store, self.index, self.after = store, index, after
        self.calls, self.requests = 0, []

    def __call__(self, request):
        self.calls += 1
        if self.calls == self.index and not self.after:
            raise Crash("before")
        reply = self.store.handle(copy.deepcopy(request))
        self.requests.append(copy.deepcopy(request))
        if self.calls == self.index and self.after:
            raise Crash("after")
        return reply
'''

CONTRACT_TEST = r'''import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from outbox_cases import *
from outbox import contract

BAD_IDS = ("", "A", "_a", ".a", "a b", "a" * 65, "a\n", "é")
BAD_KEYS = ("", "K", "_k", ".k", "k k", "k" * 33, "k\n", "é")
BAD_RELAYS = ("", "A", "9a", "-a", "a_b", "a" * 17, "a\n", "é")
BOOM = "boom"
MISSING = "none"


class ContractCodec(unittest.TestCase):
    def test_constants_patterns_schema_and_errors(self):
        names = (contract.EVENTS_FIELD, contract.CHECKPOINT_FIELD, contract.ID_FIELD, contract.SETTLED_FIELD)
        limits = (contract.MAX_SEQ, contract.MAX_VERSION, contract.MAX_BATCH, contract.MAX_ATTEMPTS, contract.MAX_PAYLOAD_CHARS)
        self.assertEqual(names, ("events", "checkpoint", "event_id", "settled"))
        self.assertEqual(limits, (2**63 - 1, 2**31 - 1, 16, 3, 256))
        self.assertEqual((contract.SINK_REPLIES, contract.DEAD_REASONS), (("ack", "retry", "reject"), ("rejected", "max_attempts")))
        expected_errors = ("malformed_request", "malformed_event", "malformed_batch", "duplicate_event", "unknown_event",
                           "already_settled", "checkpoint_regression", "checkpoint_gap", "store_failure", "relay_stalled")
        self.assertEqual((contract.ERRORS, type(contract.ERRORS)), (expected_errors, tuple))
        self.assertEqual((Event._fields, Batch._fields), (("seq", "event_id", "key", "version", "payload"), ("relay", "checkpoint", "events", "settled")))
        statements = (
            "CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL, version INTEGER NOT NULL)",
            "CREATE TABLE IF NOT EXISTS outbox (seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL UNIQUE, key TEXT NOT NULL, version INTEGER NOT NULL, payload TEXT NOT NULL)",
            "CREATE TABLE IF NOT EXISTS checkpoints (relay TEXT PRIMARY KEY, seq INTEGER NOT NULL)",
            "CREATE TABLE IF NOT EXISTS deliveries (relay TEXT NOT NULL, event_id TEXT NOT NULL, outcome TEXT NOT NULL, reason TEXT NOT NULL, PRIMARY KEY (relay, event_id))")
        self.assertEqual(contract.SCHEMA, statements)
        for pattern, good, bad in ((contract.EVENT_ID, ("a", "0", "a_b.c:d-e", "a" * 64), BAD_IDS),
                                   (contract.KEY, ("k", "0", "a_b.c:d/e-f", "k" * 32), BAD_KEYS),
                                   (contract.RELAY, ("a", "z9", "a-b", "a" * 16), BAD_RELAYS)):
            for text in good:
                self.assertIsNotNone(pattern.fullmatch(text), text)
            for text in bad:
                self.assertIsNone(pattern.fullmatch(text), text)
        for code in ERRORS:
            self.assertEqual((ContractError(code).code, contract.error_reply(code)), (code, {"error": code}))

    def test_event_codec_and_envelope(self):
        item = event(MAX_SEQ, "a" * 64, "k" * 32, MAX_VERSION, "é" * MAX_PAYLOAD_CHARS)
        wire = member(MAX_SEQ, "a" * 64, "k" * 32, MAX_VERSION, "é" * MAX_PAYLOAD_CHARS)
        decoded = decode_event(dict(wire))
        self.assertEqual((encode_event(item), decoded, type(decoded)), (wire, item, Event))
        self.assertEqual(envelope(event(), MAX_ATTEMPTS), {**member(), "attempt": MAX_ATTEMPTS})
        bad = [None, member(), (1, "ev-1", "key", 1, "value")]
        bad += [event(seq) for seq in (0, -1, MAX_SEQ + 1, True, 1.0, Num(1))]
        bad += [event(event_id=value) for value in (*BAD_IDS, 5, None, Text("a"))]
        bad += [event(key=value) for value in (*BAD_KEYS, 5, None, Text("key"))]
        bad += [event(version=value) for value in (0, -1, MAX_VERSION + 1, True, 1.0, Num(1))]
        bad += [event(payload=value) for value in (None, 5, Text("value"), "v" * 257)]
        invalid(self, [(encode_event, (value,)) for value in bad])
        partial = [{key: value for key, value in member().items() if key != name} for name in member()]
        broken = [None, [], Map(member()), {**member(), "extra": 1}, *partial]
        broken += [{**member(), "seq": value} for value in (0, True, MAX_SEQ + 1)]
        broken += [{**member(), "event_id": value} for value in BAD_IDS]
        broken += [{**member(), "payload": "v" * 257}]
        for value in broken:
            with self.subTest(member=value):
                refused(self, "malformed_event", decode_event, value)
        invalid(self, [(envelope, (event(), value)) for value in (0, -1, 4, True, 1.0, Num(1))])
        invalid(self, [(envelope, (bad, 1)) for bad in (None, event(0))])

    def test_batch_round_trip_and_frame_rules(self):
        events = (event(), event(2, "ev-2", "other", 1, "v2"))
        batch = Batch("cdc", 0, events, ("ev-2",))
        wire = frame(events, ("ev-2",))
        decoded = decode_batch(dict(wire))
        self.assertEqual((encode_batch(batch), decoded), (wire, batch))
        self.assertEqual((type(decoded.events), type(decoded.settled)), (tuple, tuple))
        shape = [None, [], Map(wire), {**wire, "extra": 1}, {**wire, "events": ()}, {**wire, "settled": ()}]
        shape += [{key: value for key, value in wire.items() if key != name} for name in wire]
        rules = [{**wire, "checkpoint": -1}, {**wire, "checkpoint": True}, {**wire, "checkpoint": MAX_SEQ + 1},
                 {**wire, "relay": "A"}, {**wire, "checkpoint": 1},
                 {**wire, "events": [member(2), member(1, "ev-2")]},
                 {**wire, "events": [member(), member(1, "ev-2")]},
                 {**wire, "settled": ["ev-1", "ev-1"]}, {**wire, "settled": ["missing"]},
                 {**wire, "settled": ["ev-2", "ev-1"]},
                 {**wire, "events": [member(i + 1, f"ev-{i}") for i in range(17)]}]
        for value in shape + rules:
            with self.subTest(frame=value):
                refused(self, "malformed_batch", decode_batch, value)
        invalid(self, [(encode_batch, (value,)) for value in (None, wire, Batch("cdc", 0, list(events), ()),
                       Batch("cdc", 0, events, ["ev-1"]), Batch("A", 0, events, ()),
                       Batch("cdc", 1, events, ()), Batch("cdc", 0, events, ("missing",)))])

    def test_malformed_event_precedes_other_batch_rules(self):
        bad = {**member(), "version": 0}
        for value in ({"relay": "A", "checkpoint": -1, "events": [bad], "settled": []},
                      {"relay": "cdc", "checkpoint": 9, "events": [bad], "settled": ["unknown"]},
                      {"relay": "cdc", "checkpoint": 0, "events": [bad] * 17, "settled": []}):
            refused(self, "malformed_event", decode_batch, value)


class StoreContract(StoreCase):
    def test_record_retry_events_and_validation(self):
        first = self.store.record("ev-1", "key", "v1")
        second = self.store.record("ev-2", "key", "v2")
        self.assertEqual((first, second, self.store.get("key")), (event(payload="v1"), event(2, "ev-2", "key", 2, "v2"), ("v2", 2)))
        before = image(self.store)
        self.assertEqual((self.store.record("ev-1", "key", "v1"), image(self.store)), (first, before))
        refused(self, "duplicate_event", self.store.record, "ev-1", "key", "other")
        refused(self, "duplicate_event", self.store.record, "ev-1", "other", "v1")
        self.assertEqual(image(self.store), before)
        self.assertEqual((self.store.events(1, 1), self.store.head(), self.store.get(MISSING)), ((second,), 2, None))
        cases = [(OutboxStore, (value,)) for value in ("", None, 5, Text("db"))]
        cases += [(self.store.record, (value, "key", "v")) for value in (*BAD_IDS, None, Text("a"))]
        cases += [(self.store.record, ("new", value, "v")) for value in (*BAD_KEYS, None, Text("key"))]
        cases += [(self.store.record, ("new", "key", value)) for value in (None, 5, Text("v"), "v" * 257)]
        cases += [(self.store.events, (value, 1)) for value in (-1, True, MAX_SEQ + 1)]
        cases += [(self.store.events, (0, value)) for value in (0, 17, True, 1.0)]
        invalid(self, cases)

    def test_state_write_failure_rolls_back(self):
        original = self.store.record("ev-1", "key", "v1")
        trigger(self.path, "CREATE TRIGGER fail_state BEFORE INSERT ON state WHEN NEW.key = 'boom' BEGIN SELECT RAISE(ABORT, 'injected'); END;")
        before = image(self.store)
        refused(self, "store_failure", self.store.record, "ev-2", "boom", "v2")
        self.assertEqual((image(self.store), self.store.get(BOOM)), (before, None))
        later = self.store.record("ev-3", "other", "v3")
        self.assertEqual((later.seq, self.store.get("key")), (2, ("v1", 1)))
        trigger(self.path, "DROP TRIGGER fail_state;")
        self.assertEqual(self.store.record("ev-2", "boom", "v2").seq, 3)
        self.assertEqual(self.store.events(0, MAX_BATCH)[0], original)

    def test_outbox_write_failure_rolls_back_state(self):
        first = self.store.record("ev-1", "key", "v1")
        trigger(self.path, "CREATE TRIGGER fail_outbox BEFORE INSERT ON outbox WHEN NEW.key = 'boom' BEGIN SELECT RAISE(ABORT, 'injected'); END;")
        before = image(self.store)
        refused(self, "store_failure", self.store.record, "ev-2", "boom", "v2")
        self.assertEqual((image(self.store), self.store.get(BOOM), self.store.get("key")), (before, None, ("v1", 1)))
        self.assertEqual(self.store.record("ev-3", "other", "v3").seq, 2)
        trigger(self.path, "DROP TRIGGER fail_outbox;")
        self.assertEqual(self.store.record("ev-2", "boom", "v2").seq, 3)
        self.assertEqual(self.store.events(0, 1), (first,))

    def test_settlements_checkpoints_and_restart(self):
        first = self.store.record("ev-1", "a", "1")
        second = self.store.record("ev-2", "b", "2")
        refused(self, "unknown_event", self.store.ack, "cdc", "missing")
        refused(self, "unknown_event", self.store.dead, "cdc", "missing", "rejected")
        refused(self, "checkpoint_gap", self.store.commit, "cdc", 1)
        self.assertEqual((self.store.ack("cdc", first.event_id), self.store.ack("cdc", first.event_id)), (True, False))
        refused(self, "already_settled", self.store.dead, "cdc", first.event_id, "rejected")
        self.assertEqual((self.store.commit("cdc", 1), self.store.checkpoint("cdc")), (1, 1))
        refused(self, "checkpoint_regression", self.store.commit, "cdc", 0)
        refused(self, "checkpoint_gap", self.store.commit, "cdc", 3)
        refused(self, "checkpoint_gap", self.store.commit, "cdc", 2)
        self.assertEqual((self.store.dead("cdc", second.event_id, "rejected"), self.store.commit("cdc", 2)), (True, 2))
        self.assertEqual(self.store.dead("cdc", second.event_id, "rejected"), False)
        refused(self, "already_settled", self.store.dead, "cdc", second.event_id, "max_attempts")
        self.restart()
        self.assertEqual((self.store.checkpoint("cdc"), self.store.dead_letters("cdc")), (2, (("ev-2", "rejected"),)))
        self.assertEqual(self.store.poll("cdc", MAX_BATCH), Batch("cdc", 2, (), ()))
        self.assertEqual(self.store.poll("other", MAX_BATCH).settled, ())

    def test_failed_record_after_existing_state_update_rolls_back(self):
        self.store.record("ev-1", "key", "v1")
        trigger(self.path, "CREATE TRIGGER fail_existing_outbox AFTER INSERT ON outbox WHEN NEW.event_id = 'ev-2' "
                          "AND EXISTS (SELECT 1 FROM state WHERE key = NEW.key AND version = 2 AND value = 'v2') "
                          "BEGIN SELECT RAISE(FAIL, 'injected'); END;")
        before = image(self.store)
        refused(self, "store_failure", self.store.record, "ev-2", "key", "v2")
        self.assertEqual((image(self.store), self.store.get("key")), (before, ("v1", 1)))
        self.restart()
        self.assertEqual((image(self.store), self.store.get("key")), (before, ("v1", 1)))
        trigger(self.path, "DROP TRIGGER fail_existing_outbox;")
        second = self.store.record("ev-2", "key", "v2")
        self.assertEqual((second, self.store.get("key")), (event(2, "ev-2", "key", 2, "v2"), ("v2", 2)))

    def test_failed_settlement_insert_rolls_back_and_retries(self):
        self.store.record("ev-1", "key", "v1")
        trigger(self.path, "CREATE TRIGGER fail_settlement AFTER INSERT ON deliveries WHEN NEW.event_id = 'ev-1' "
                          "BEGIN SELECT RAISE(FAIL, 'injected'); END;")
        refused(self, "store_failure", self.store.ack, "cdc", "ev-1")
        self.assertEqual((deliveries(self.path, "cdc"), self.store.poll("cdc", MAX_BATCH).settled), ((), ()))
        refused(self, "checkpoint_gap", self.store.commit, "cdc", 1)
        self.restart()
        self.assertEqual((deliveries(self.path, "cdc"), self.store.checkpoint("cdc")), ((), 0))
        trigger(self.path, "DROP TRIGGER fail_settlement;")
        self.assertTrue(self.store.ack("cdc", "ev-1"))
        self.assertEqual(self.store.commit("cdc", 1), 1)
        self.restart()
        self.assertEqual((deliveries(self.path, "cdc"), self.store.checkpoint("cdc")), ((("ev-1", "acked", ""),), 1))

    def test_failed_checkpoint_update_rolls_back_and_retries(self):
        self.store.record("ev-1", "a", "1")
        self.store.record("ev-2", "b", "2")
        self.store.ack("cdc", "ev-1")
        self.store.ack("cdc", "ev-2")
        self.assertEqual(self.store.commit("cdc", 1), 1)
        for op in ("INSERT", "UPDATE"):
            trigger(self.path, f"CREATE TRIGGER fail_{op} AFTER {op} ON checkpoints WHEN NEW.seq = 2 "
                               "BEGIN SELECT RAISE(FAIL, 'injected'); END;")
        refused(self, "store_failure", self.store.commit, "cdc", 2)
        self.assertEqual(self.store.checkpoint("cdc"), 1)
        self.assertEqual(self.store.commit("cdc", 1), 1)
        self.restart()
        self.assertEqual(self.store.checkpoint("cdc"), 1)
        trigger(self.path, "DROP TRIGGER fail_INSERT; DROP TRIGGER fail_UPDATE;")
        self.assertEqual(self.store.commit("cdc", 2), 2)
        self.restart()
        self.assertEqual(self.store.checkpoint("cdc"), 2)

    def test_two_connections_interleave_stale_polls_and_settlements(self):
        other = OutboxStore(self.path)
        try:
            first = self.store.record("ev-1", "a", "1")
            second = self.store.record("ev-2", "b", "2")
            stale = self.store.poll("cdc", MAX_BATCH)
            self.assertEqual(other.poll("cdc", MAX_BATCH), stale)
            self.assertTrue(self.store.ack("cdc", first.event_id))
            refused(self, "already_settled", other.dead, "cdc", first.event_id, "rejected")
            self.assertFalse(other.ack("cdc", first.event_id))
            self.assertEqual(self.store.commit("cdc", first.seq), first.seq)
            refused(self, "checkpoint_regression", other.commit, "cdc", 0)
            self.assertEqual(other.commit("cdc", first.seq), first.seq)
            self.assertEqual(other.poll("cdc", MAX_BATCH), Batch("cdc", first.seq, (second,), ()))
            self.assertTrue(other.dead("cdc", second.event_id, "rejected"))
            self.assertEqual(self.store.commit("cdc", second.seq), second.seq)
            self.assertEqual(stale, Batch("cdc", 0, (first, second), ()))
            self.assertEqual(self.store.poll("cdc", MAX_BATCH), Batch("cdc", second.seq, (), ()))
        finally:
            other.close()
        self.restart()
        self.assertEqual((self.store.checkpoint("cdc"), self.store.dead_letters("cdc")), (2, (("ev-2", "rejected"),)))

    def test_sparse_sequences_use_seq_not_event_id_order(self):
        first = self.store.record("m-middle", "a", "1")
        trigger(self.path, "UPDATE sqlite_sequence SET seq = 6 WHERE name = 'outbox';")
        second = self.store.record("z-last", "b", "7")
        third = self.store.record("a-first", "c", "8")
        self.assertEqual((first.seq, second.seq, third.seq), (1, 7, 8))
        self.assertEqual((self.store.events(0, MAX_BATCH), self.store.head()), ((first, second, third), 8))
        self.assertTrue(self.store.dead("cdc", "a-first", "rejected"))
        refused(self, "checkpoint_gap", self.store.commit, "cdc", 7)
        self.assertTrue(self.store.ack("cdc", "m-middle"))
        refused(self, "checkpoint_gap", self.store.commit, "cdc", 7)
        self.assertEqual(self.store.commit("cdc", 4), 4)
        self.assertTrue(self.store.dead("cdc", "z-last", "max_attempts"))
        self.assertEqual(self.store.poll("cdc", MAX_BATCH), Batch("cdc", 4, (second, third), ("z-last", "a-first")))
        self.assertEqual(self.store.dead_letters("cdc"), (("z-last", "max_attempts"), ("a-first", "rejected")))
        report = Relay("cdc", self.store.handle, self.fail).cycle()
        self.assertEqual(report, {"polled": 2, "delivered": 0, "retried": 0, "dead": 0,
                                  "skipped": 2, "blocked": 0, "checkpoint": 8})
        self.assertEqual(self.store.poll("cdc", MAX_BATCH), Batch("cdc", 8, (), ()))

    def test_handle_replies_and_malformed_requests(self):
        recorded = self.store.handle({"op": "record", "event_id": "ev-1", "key": "key", "payload": "v"})
        self.assertEqual(recorded, {"event": member(payload="v")})
        self.assertEqual(self.store.handle({"op": "poll", "relay": "cdc", "limit": 1}), frame((event(payload="v"),)))
        self.assertEqual(self.store.handle({"op": "ack", "relay": "cdc", "event_id": "ev-1"}), {"changed": True})
        self.assertEqual(self.store.handle({"op": "commit", "relay": "cdc", "checkpoint": 1}), {"checkpoint": 1})
        self.assertEqual(self.store.handle({"op": "ack", "relay": "cdc", "event_id": "none"}), {"error": "unknown_event"})
        self.assertEqual(self.store.handle({"op": "record", "event_id": "ev-1", "key": "key", "payload": "x"}), {"error": "duplicate_event"})
        requests = [None, [], "poll", {}, Map(op="poll"), {"op": "unknown"}, {"op": "poll"},
                    {"op": "poll", "relay": "cdc"}, {"op": "poll", "relay": "cdc", "limit": 1, "extra": 1},
                    {"op": "poll", "relay": "A", "limit": 1}, {"op": "poll", "relay": "cdc", "limit": True},
                    {"op": "record", "event_id": "ev-2", "key": "key"}, {"op": "ack", "relay": "cdc"},
                    {"op": "dead", "relay": "cdc", "event_id": "ev-1", "reason": "bad"},
                    {"op": "commit", "relay": "cdc", "checkpoint": -1}]
        for request in requests:
            with self.subTest(request=request):
                self.assertEqual(self.store.handle(request), {"error": "malformed_request"})


if __name__ == "__main__":
    unittest.main()
'''
