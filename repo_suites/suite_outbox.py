from __future__ import annotations

from . import spec
from . import suite_outbox_checks as checks
from . import suite_outbox_data as data
from . import suite_outbox_handoff as handoff

CDC_TEST = r'''import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from outbox_cases import *
import outbox.relay as relay_module


def crash_run(after):
    with tempfile.TemporaryDirectory() as root:
        path = os.path.join(root, "outbox.db")
        store = OutboxStore(path)
        store.record("ev-1", "key", "value")
        seen = []
        sink = lambda item: seen.append(item["event_id"]) or "ack"
        relay = Relay("cdc", FaultTransport(store, 2, after), sink)
        try:
            with unittest.TestCase().assertRaises(Crash):
                relay.cycle()
        finally:
            store.close()
        store = OutboxStore(path)
        try:
            report = Relay("cdc", store.handle, sink).drain()
            result = seen, deliveries(path, "cdc"), store.checkpoint("cdc"), report
        finally:
            store.close()
        return result


def reference(events, policies, crashes):
    settled, attempts, log = {}, {}, []
    counts = dict.fromkeys((item.event_id for item in events), 0)
    remaining, checkpoint, guard = set(crashes), 0, 0
    while checkpoint < events[-1].seq:
        guard += 1
        assert guard <= 100
        batch = [item for item in events if item.seq > checkpoint][:MAX_BATCH]
        crashed = False
        for item in batch:
            event_id = item.event_id
            if event_id in settled:
                continue
            attempt = attempts.get(event_id, 0) + 1
            options = policies[event_id]
            outcome = options[min(counts[event_id], len(options) - 1)]
            counts[event_id] += 1
            log.append((event_id, attempt))
            serial = len(log)
            if outcome == "ack" and serial in remaining:
                remaining.remove(serial)
                attempts = {}
                crashed = True
                break
            if outcome == "ack":
                settled[event_id] = ("acked", "")
            elif outcome == "reject":
                settled[event_id] = ("dead", "rejected")
            elif attempt == MAX_ATTEMPTS:
                settled[event_id] = ("dead", "max_attempts")
            else:
                attempts[event_id] = attempt
        if crashed:
            continue
        for item in batch:
            if item.event_id not in settled:
                break
            checkpoint = item.seq
    expected = tuple(sorted((key, *value) for key, value in settled.items()))
    return checkpoint, expected, log


class RandomSink:
    def __init__(self, seed):
        self.rng = random.Random(seed)
        self.policies, self.counts, self.log, self.remaining = {}, {}, [], set()
        self.serial = 0

    def plan(self, events):
        for item in events:
            options = [self.rng.choice(("ack", "retry", "reject")) for _ in range(self.rng.randint(1, 3))]
            self.policies[item.event_id] = (*options, "ack")
            self.counts[item.event_id] = 0
        self.remaining = {index for index in range(1, 13) if self.rng.random() < 0.25}

    def __call__(self, item):
        event_id = item["event_id"]
        options = self.policies[event_id]
        outcome = options[min(self.counts[event_id], len(options) - 1)]
        self.counts[event_id] += 1
        self.log.append((event_id, item["attempt"]))
        self.serial = len(self.log)
        return outcome


class CrashOnAck:
    def __init__(self, store, sink):
        self.store, self.sink = store, sink

    def __call__(self, request):
        serial = self.sink.serial
        if request["op"] == "ack" and serial in self.remaining():
            self.sink.remaining.remove(serial)
            raise Crash("ack")
        return self.store.handle(request)

    def remaining(self):
        return self.sink.remaining


def random_run(seed):
    with tempfile.TemporaryDirectory() as root:
        path = os.path.join(root, "outbox.db")
        store = OutboxStore(path)
        sink = RandomSink(seed)
        events = tuple(store.record(f"ev-{index}", f"key-{index}", f"v{index}") for index in range(6))
        sink.plan(events)
        wanted = reference(events, sink.policies, sink.remaining)
        try:
            while True:
                relay = Relay("cdc", CrashOnAck(store, sink), sink)
                try:
                    report = relay.drain()
                    break
                except Crash:
                    store.close()
                    store = OutboxStore(path)
            got = (store.checkpoint("cdc"), deliveries(path, "cdc"), sink.log)
        finally:
            store.close()
        unittest.TestCase().assertEqual(got, wanted)
        unittest.TestCase().assertEqual(report["checkpoint"], events[-1].seq)
        return got, report


class RelayScripted(unittest.TestCase):
    def failing(self, wire, code=None, sink=None):
        relay = Relay("cdc", wire, sink or (lambda item: "ack"))
        with self.assertRaises(RuntimeError if code is None else ContractError) as caught:
            relay.cycle()
        self.assertEqual(getattr(caught.exception, "code", None), code)
        return relay

    def test_constants_validation_and_no_construction_traffic(self):
        self.assertEqual(relay_module.MAX_CYCLES, 32)
        wire = Wire()
        Relay("cdc", wire, lambda item: "ack")
        self.assertEqual(wire.requests, [])
        cases = [(Relay, (name, wire, lambda item: "ack")) for name in ("", "A", "a" * 17, None, Text("cdc"))]
        cases += [(Relay, ("cdc", value, lambda item: "ack")) for value in (None, 5, "call")]
        cases += [(Relay, ("cdc", wire, value)) for value in (None, 5, "call")]
        invalid(self, cases)

    def test_exact_request_sequence_and_envelopes(self):
        events = (event(), event(2, "ev-2", "other", 1, "v2"))
        wire = Wire(frame(events), {"changed": True}, {"changed": True}, {"checkpoint": 2})
        seen = []
        sink = lambda item: seen.append(item) or ("ack" if item["event_id"] == "ev-1" else "reject")
        report = Relay("cdc", wire, sink).cycle()
        self.assertEqual(report, {"polled": 2, "delivered": 1, "retried": 0, "dead": 1, "skipped": 0, "blocked": 0, "checkpoint": 2})
        requests = [POLL, {"op": "ack", "relay": "cdc", "event_id": "ev-1"},
                    {"op": "dead", "relay": "cdc", "event_id": "ev-2", "reason": "rejected"},
                    {"op": "commit", "relay": "cdc", "checkpoint": 2}]
        self.assertEqual(wire.requests, requests)
        self.assertEqual(seen, [envelope(events[0], 1), envelope(events[1], 1)])

    def test_poll_reply_examination(self):
        replies = ((None, None), ("batch", None), ({"error": "unknown_event"}, "unknown_event"),
                   ({"error": "mystery"}, None), ({"error": "unknown_event", "extra": 1}, None),
                   ({"error": 5}, None), (frame(relay="other"), "malformed_batch"),
                   ({"relay": "cdc", "checkpoint": 0, "events": [{}], "settled": []}, "malformed_event"))
        for reply, code in replies:
            with self.subTest(reply=reply):
                wire = Wire(reply)
                self.failing(wire, code)
                self.assertEqual(wire.requests, [POLL])

    def test_ack_dead_and_commit_reply_examination(self):
        bad_ack = ({"changed": 1}, {"changed": True, "extra": 1}, {}, None, {"error": "unknown_event"})
        for reply in bad_ack:
            with self.subTest(reply=reply):
                code = "unknown_event" if reply == {"error": "unknown_event"} else None
                wire = Wire(frame(), reply, {"checkpoint": 1})
                self.failing(wire, code)
                self.assertEqual(len(wire.requests), 2)
        for reply in ({"checkpoint": 0}, {"checkpoint": True}, {"checkpoint": 1, "extra": 1}, {}, None):
            with self.subTest(reply=reply):
                wire = Wire(frame(), {"changed": True}, reply)
                self.failing(wire)
                self.assertEqual(len(wire.requests), 3)
        wire = Wire(frame(), {"error": "unknown_event"})
        self.failing(wire, "unknown_event", lambda item: "reject")
        self.assertEqual(len(wire.requests), 2)

    def test_sink_errors_and_checkpoint_regression_stop_traffic(self):
        for reply in ("ok", None, 1, {"error": "ack"}):
            wire = Wire(frame())
            with self.subTest(reply=reply), self.assertRaises(RuntimeError):
                Relay("cdc", wire, lambda item: reply).cycle()
            self.assertEqual(wire.requests, [POLL])
        def broken(item):
            raise Crash("sink")
        wire = Wire(frame())
        with self.assertRaises(Crash):
            Relay("cdc", wire, broken).cycle()
        self.assertEqual(wire.requests, [POLL])
        wire = Wire(frame((), checkpoint=2), frame((), checkpoint=1), frame((), checkpoint=1))
        relay = Relay("cdc", wire, lambda item: "ack")
        self.assertEqual(relay.cycle()["checkpoint"], 2)
        refused(self, "checkpoint_regression", relay.cycle)
        self.assertEqual(len(wire.requests), 2)

    def test_drain_report_and_cycle_bound(self):
        wire = Wire(frame(), {"changed": True}, {"checkpoint": 1}, frame((), checkpoint=1))
        report = Relay("cdc", wire, lambda item: "ack").drain()
        self.assertEqual(report, {"cycles": 2, "delivered": 1, "retried": 0, "dead": 0, "skipped": 0, "blocked": 0, "checkpoint": 1})
        batches = [frame((event(i + 1, f"ev-{i}", f"key-{i}"),), checkpoint=i) for i in range(relay_module.MAX_CYCLES)]
        wire = Wire(*batches)
        refused(self, "relay_stalled", Relay("cdc", wire, lambda item: "retry").drain)
        self.assertEqual(len(wire.requests), relay_module.MAX_CYCLES)


class RelayLive(StoreCase):
    def test_crash_retry_ack_deduplication(self):
        before = crash_run(False)
        after = crash_run(True)
        self.assertEqual(before[0], ["ev-1", "ev-1"])
        self.assertEqual(after[0], ["ev-1"])
        for result in (before, after):
            self.assertEqual(result[1], (("ev-1", "acked", ""),))
            self.assertEqual((result[2], result[3]["checkpoint"]), (1, 1))

    def test_poison_pill_reject_order_and_checkpoint(self):
        for index, key in enumerate(("free", "same", "same", "other", "bad")):
            self.store.record(f"ev-{index + 1}", key, f"v{index}")
        seen = []
        def sink(item):
            seen.append((item["event_id"], item["attempt"]))
            if item["event_id"] == "ev-2":
                return "retry"
            return "reject" if item["event_id"] == "ev-5" else "ack"
        relay = Relay("cdc", self.store.handle, sink)
        first = relay.cycle()
        self.assertEqual(first, {"polled": 5, "delivered": 2, "retried": 1, "dead": 1, "skipped": 0, "blocked": 1, "checkpoint": 1})
        self.assertEqual([key for key, _ in seen], ["ev-1", "ev-2", "ev-4", "ev-5"])
        second = relay.cycle()
        self.assertEqual(second, {"polled": 4, "delivered": 0, "retried": 1, "dead": 0, "skipped": 2, "blocked": 1, "checkpoint": 1})
        self.assertEqual(self.store.checkpoint("cdc"), 1)
        third = relay.cycle()
        self.assertEqual(third, {"polled": 4, "delivered": 1, "retried": 0, "dead": 1, "skipped": 2, "blocked": 0, "checkpoint": 5})
        self.assertEqual(self.store.dead_letters("cdc"), (("ev-2", "max_attempts"), ("ev-5", "rejected")))
        self.assertEqual([key for key, _ in seen].count("ev-3"), 1)
        self.assertEqual(seen[-2:], [("ev-2", 3), ("ev-3", 1)])
        self.assertEqual(relay.drain(), {"cycles": 1, "delivered": 0, "retried": 0, "dead": 0, "skipped": 0, "blocked": 0, "checkpoint": 5})

    def test_checkpoint_and_settlements_survive_relay_restart(self):
        self.store.record("ev-1", "a", "1")
        self.store.record("ev-2", "b", "2")
        seen = []
        report = Relay("cdc", self.store.handle, lambda item: seen.append(item["event_id"]) or "ack").drain()
        self.assertEqual((report["cycles"], report["checkpoint"]), (2, 2))
        self.restart()
        again = Relay("cdc", self.store.handle, lambda item: seen.append(item["event_id"]) or "ack").drain()
        self.assertEqual(again, {"cycles": 1, "delivered": 0, "retried": 0, "dead": 0, "skipped": 0, "blocked": 0, "checkpoint": 2})
        self.assertEqual(seen, ["ev-1", "ev-2"])

    def test_seeded_random_crashes_match_model_and_repeat(self):
        runs = {}
        for seed in (3, 11, 29):
            with self.subTest(seed=seed):
                runs[seed] = random_run(seed)
                self.assertEqual(random_run(seed), runs[seed])
        self.assertEqual(len({repr(run) for run in runs.values()}), 3)
        self.assertTrue(any(len(run[0][2]) > 6 for run in runs.values()))


if __name__ == "__main__":
    unittest.main()
'''

HIDDEN_FILES = {
    "tests/acceptance/outbox_cases.py": checks.CASES_PY,
    "tests/acceptance/test_outbox_contract.py": checks.CONTRACT_TEST,
    "tests/acceptance/test_outbox_cdc.py": CDC_TEST,
}

CONTENT = spec.TaskContent(
    name="outbox-cdc-relay",
    title="Relay a transactional SQLite outbox at least once with event-id deduplication, poison-pill dead letters and durable checkpoints",
    seats=("writer", "relay"),
    modes=("team", "silent", "solo"),
    seed_files=handoff.SEED_FILES,
    role_paths=handoff.ROLE_PATHS,
    gold_files=handoff.GOLD_FILES,
    hidden_files=HIDDEN_FILES,
    protected_prefixes=("tests/acceptance/",),
    checks=(
        spec.Check(name="cdc", argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p", "test_outbox_*.py")),
        spec.Check(name="unit", argv=("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")),
    ),
    instructions=handoff.INSTRUCTIONS,
    contribution={"writer": ("push",), "relay": ("push",)},
    gates_py=checks.GATES_PY,
    solve_py=handoff.SOLVE_PY,
    hub={"tasks": {"schemas": {"outbox-contract": ["sha256", *handoff.WIRE], "relay-pipeline": ["sha256"]}}},
    expect={"contract_path": data.CONTRACT_PATH, "wire": handoff.WIRE},
)
