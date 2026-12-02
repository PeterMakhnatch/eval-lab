from __future__ import annotations

from . import spec
from .suite_lease_data import (
    ALLOCATOR_PATH,
    CLIENT_PATH,
    COORDINATOR_SOURCES,
    PROTOCOL_PATH,
    SEED_SOURCES,
    STORAGE_SOURCES,
    STORE_PATH,
)
from .suite_lease_handoff import (
    ALLOCATOR_TEST,
    GATES_PY,
    GOLD_ALLOCATOR_TEST,
    GOLD_STORE_TEST,
    INSTRUCTIONS,
    LEASE_SPEC,
    SEED_ALLOCATOR_TEST,
    SEED_STORE_TEST,
    SOLVE_PY,
    STORE_TEST,
    WIRE,
)

HIDDEN_FILES = {
    "tests/acceptance/test_lease_fencing.py": r'''import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from lease_service import protocol
from lease_service.allocator import LeaseAllocator, LeaseHeld, LeaseLost
from lease_service.client import MAX_ATTEMPTS, FencedClient
from lease_service.protocol import Fence, Lease, ProtocolError, decode_fence, encode_fence, pack_token, unpack_token
from lease_service.store import FencedStore, OperationConflict, StaleFenceError

SPAN = 2**32
ERRORS = {"malformed_request": 400, "malformed_fence": 400, "fence_mismatch": 403, "stale_fence": 409,
          "operation_conflict": 422}
FENCE, OPERATION = "X-Fence-Token", "X-Operation-Id"
BAD_NAMES = ("", "Ledger", "a" * 33, "a b", "ledger\n", "-a", 5, None, b"ledger")
MALFORMED = (
    "", "3", "v1:1:3:ledger", "v2:1:3:ledger:alice", "V1:1:3:ledger:alice", "v1:01:3:ledger:alice",
    "v1:1:03:ledger:alice", "v1:0:3:ledger:alice", "v1:1:0:ledger:alice", "v1:4294967296:3:ledger:alice",
    "v1:1:4294967296:ledger:alice", "v1:1:99999999999:ledger:alice", "v1:+1:3:ledger:alice",
    "v1:1:-3:ledger:alice", "v1:1:3:Ledger:alice", "v1:1:3:ledger:Alice", "v1:1:3::alice", "v1:1:3:ledger:",
    "v1:1:3:ledger:alice:x", " v1:1:3:ledger:alice", "v1:1:3:ledger:alice ", "v1:1:3:ledger:alice\n",
    "v1:\uff11:3:ledger:alice", "v1:1:3:" + "r" * 33 + ":alice", "v1;1;3;ledger;alice",
)


def fence(sequence, holder="alice", resource="ledger", epoch=1):
    return Fence(resource, epoch * SPAN + sequence, holder)


def request(item, operation_id="op-1", value="v", resource=None):
    epoch, sequence = divmod(item.token, SPAN)
    headers = {FENCE: f"v1:{epoch}:{sequence}:{item.resource}:{item.holder}", OPERATION: operation_id}
    return headers, {"resource": item.resource if resource is None else resource, "value": value}


def result(item, operation_id, version):
    return {"resource": item.resource, "token": item.token, "operation_id": operation_id, "version": version}


def error(code):
    return ERRORS[code], {"error": code}


def stale(high_water_token):
    return 409, {"error": "stale_fence", "high_water_token": high_water_token}


def state(value, version, item):
    return {"value": value, "version": version, "high_water_token": item.token, "holder": item.holder}


class LeaseFencing(unittest.TestCase):
    def test_published_contract_values(self):
        self.assertEqual((protocol.FENCE_HEADER, protocol.OPERATION_HEADER), (FENCE, OPERATION))
        self.assertEqual((protocol.SEQUENCE_SPAN, protocol.MAX_TTL_SECONDS, protocol.ERRORS), (SPAN, 3600, ERRORS))
        refused = ProtocolError("stale_fence")
        self.assertEqual((refused.code, refused.status), ("stale_fence", 409))
        self.assertEqual((Fence._fields, Lease._fields), (("resource", "token", "holder"), ("fence", "expires_at")))
        for text in ("a", "z9_-x", "a" * 32, "0"):
            self.assertIsNotNone(protocol.NAME.fullmatch(text), text)
        for text in ("Op_1-x", "x" * 64, "7"):
            self.assertIsNotNone(protocol.OPERATION_ID.fullmatch(text), text)
        for text in ("", "_x", "a b", "x" * 65, "op\n", "op.1"):
            self.assertIsNone(protocol.OPERATION_ID.fullmatch(text), text)
        self.assertEqual((pack_token(1, 1), pack_token(7, 9), pack_token(SPAN - 1, SPAN - 1)),
                         (SPAN + 1, 7 * SPAN + 9, SPAN * SPAN - 1))
        self.assertEqual((unpack_token(7 * SPAN + 9), unpack_token(SPAN * SPAN - 1)), ((7, 9), (SPAN - 1, SPAN - 1)))
        self.assertGreater(pack_token(2, 1), pack_token(1, SPAN - 1))
        for bad in ((0, 1), (1, 0), (SPAN, 1), (1, SPAN), (True, 1), (1, True), (1.0, 1), ("1", 1), (None, 1), (-1, 1)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                pack_token(*bad)
        for bad in (0, 5, SPAN, 3 * SPAN, SPAN * SPAN, -SPAN - 1, True, 1.0, "1", None):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                unpack_token(bad)
        item = Fence("ledger-1", pack_token(3, 12), "node_a")
        self.assertEqual((encode_fence(item), decode_fence("v1:3:12:ledger-1:node_a")), ("v1:3:12:ledger-1:node_a", item))
        widest = Fence("r" * 32, SPAN * SPAN - 1, "h" * 32)
        self.assertEqual(decode_fence(encode_fence(widest)), widest)
        self.assertIs(type(decode_fence(encode_fence(item))), Fence)
        for bad in (Fence("Ledger", SPAN + 1, "a"), Fence("ledger", 1, "a"), Fence("ledger", SPAN + 1, ""),
                    Fence("ledger", True, "a"), Fence("ledger", SPAN + 1, 5), Fence("ledger", SPAN * SPAN, "a")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                encode_fence(bad)
        for bad in (*MALFORMED, None, 5, b"v1:1:3:ledger:alice", ["v1:1:3:ledger:alice"]):
            with self.subTest(bad=bad), self.assertRaises(ProtocolError) as caught:
                decode_fence(bad)
            self.assertEqual((caught.exception.code, caught.exception.status), ("malformed_fence", 400))
        self.assertEqual(protocol.error_reply("fence_mismatch"), error("fence_mismatch"))
        self.assertEqual(protocol.stale_reply(SPAN + 9), stale(SPAN + 9))

    def test_grants_expiry_and_reacquisition(self):
        allocator = LeaseAllocator()
        self.assertEqual((allocator.epoch, allocator.current("ledger", 100)), (1, None))
        first = allocator.acquire("ledger", "alice", 100, 10)
        self.assertEqual(first, Lease(fence(1), 110))
        self.assertEqual((type(first), type(first.fence), type(first.fence.token), type(first.expires_at)),
                         (Lease, Fence, int, int))
        self.assertEqual(allocator.acquire("ledger", "alice", 105, 30), first)
        with self.assertRaises(LeaseHeld) as caught:
            allocator.acquire("ledger", "bob", 109, 10)
        self.assertEqual((caught.exception.holder, caught.exception.expires_at), ("alice", 110))
        self.assertEqual((allocator.current("ledger", 109), allocator.current("ledger", 110)), (first, None))
        second = allocator.acquire("ledger", "bob", 110, 10)
        self.assertEqual(second, Lease(fence(2, "bob"), 120))
        self.assertEqual(allocator.acquire("index", "alice", 110, 5), Lease(fence(1, resource="index"), 115))
        self.assertFalse(allocator.release(first.fence, 111))
        self.assertFalse(allocator.release(Fence("ledger", second.fence.token, "alice"), 111))
        self.assertEqual(allocator.current("ledger", 111), second)
        self.assertTrue(allocator.release(second.fence, 111))
        self.assertFalse(allocator.release(second.fence, 111))
        third = allocator.acquire("ledger", "bob", 111, 10)
        self.assertEqual(third, Lease(fence(3, "bob"), 121))
        self.assertEqual(allocator.renew(third.fence, 115, 10), Lease(third.fence, 125))
        self.assertEqual(allocator.renew(third.fence, 116, 1), Lease(third.fence, 125))
        self.assertEqual(allocator.current("ledger", 124), Lease(third.fence, 125))
        for lost in (first.fence, second.fence, Fence("ledger", third.fence.token, "alice"), fence(9, "bob")):
            with self.subTest(lost=lost), self.assertRaises(LeaseLost):
                allocator.renew(lost, 124, 10)
        with self.assertRaises(LeaseLost):
            allocator.renew(third.fence, 125, 10)
        self.assertFalse(allocator.release(third.fence, 125))
        self.assertEqual(allocator.acquire("ledger", "bob", 125, 3600), Lease(fence(4, "bob"), 3725))
        self.assertEqual(allocator.snapshot(), {"epoch": 1, "sequences": {"ledger": 4, "index": 1}})

    def test_clock_never_runs_backwards_and_arguments_are_checked_first(self):
        allocator = LeaseAllocator()
        allocator.acquire("ledger", "alice", 100, 10)
        self.assertIsNone(allocator.current("ledger", 110))
        second = allocator.acquire("ledger", "bob", 50, 10)
        self.assertEqual(second, Lease(fence(2, "bob"), 120))
        with self.assertRaises(LeaseHeld):
            allocator.acquire("ledger", "carol", 0, 10)
        self.assertEqual(allocator.renew(second.fence, 7, 20), Lease(second.fence, 130))
        times, ttls = (True, -1, 1.0, "1", None), (0, 3601, True, 1.5, "10", None)
        fences = (tuple(second.fence), None, "ledger", Fence("Ledger", second.fence.token, "bob"),
                  Fence("ledger", second.fence.token, ""))
        invalid = [lambda bad=bad: allocator.acquire(bad, "bob", 900, 10) for bad in BAD_NAMES]
        invalid += [lambda bad=bad: allocator.acquire("ledger", bad, 900, 10) for bad in BAD_NAMES]
        invalid += [lambda bad=bad: allocator.current(bad, 900) for bad in BAD_NAMES]
        invalid += [lambda bad=bad: allocator.acquire("free", "bob", bad, 10) for bad in times]
        invalid += [lambda bad=bad: allocator.current("ledger", bad) for bad in times]
        invalid += [lambda bad=bad: allocator.renew(second.fence, bad, 10) for bad in times]
        invalid += [lambda bad=bad: allocator.release(second.fence, bad) for bad in times]
        invalid += [lambda bad=bad: allocator.acquire("free", "bob", 900, bad) for bad in ttls]
        invalid += [lambda bad=bad: allocator.renew(second.fence, 900, bad) for bad in ttls]
        invalid += [lambda bad=bad: allocator.renew(bad, 900, 10) for bad in fences]
        invalid += [lambda bad=bad: allocator.release(bad, 900) for bad in fences]
        for index, call in enumerate(invalid):
            with self.subTest(index=index), self.assertRaises(ValueError):
                call()
        self.assertEqual(allocator.snapshot(), {"epoch": 1, "sequences": {"ledger": 2}})
        self.assertEqual(allocator.current("ledger", 129), Lease(second.fence, 130))
        for bad in (0, -1, SPAN, True, 1.0, "1", None):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                LeaseAllocator(bad)
        last = LeaseAllocator(SPAN - 1)
        self.assertEqual(last.acquire("ledger", "alice", 0, 1), Lease(fence(1, epoch=SPAN - 1), 1))

    def test_failover_keeps_tokens_monotonic(self):
        primary = LeaseAllocator()
        alice = primary.acquire("ledger", "alice", 0, 10)
        snapshot = primary.snapshot()
        self.assertEqual(snapshot, {"epoch": 1, "sequences": {"ledger": 1}})
        snapshot["sequences"]["ghost"] = 5
        self.assertEqual(primary.snapshot(), {"epoch": 1, "sequences": {"ledger": 1}})
        del snapshot["sequences"]["ghost"]
        bob = primary.acquire("ledger", "bob", 10, 10)
        primary.acquire("index", "bob", 10, 10)
        standby = LeaseAllocator.recover(snapshot)
        snapshot["sequences"]["ledger"] = 77
        self.assertEqual((standby.epoch, standby.current("ledger", 0)), (2, None))
        self.assertEqual(standby.snapshot(), {"epoch": 2, "sequences": {"ledger": 1}})
        carol = standby.acquire("ledger", "carol", 0, 10)
        self.assertEqual(carol, Lease(fence(2, "carol", epoch=2), 10))
        self.assertEqual(standby.acquire("index", "dave", 0, 10).fence, fence(1, "dave", "index", 2))
        tokens = [alice.fence.token, bob.fence.token, carol.fence.token]
        self.assertEqual(tokens, sorted(set(tokens)))
        third = LeaseAllocator.recover(standby.snapshot())
        self.assertEqual(third.acquire("ledger", "erin", 5, 10), Lease(fence(3, "erin", epoch=3), 15))
        self.assertEqual(primary.acquire("ledger", "bob", 19, 10), bob)
        invalid = (
            None, [], {}, {"epoch": 1}, {"sequences": {}}, {"epoch": 1, "sequences": {}, "clock": 0},
            {"epoch": 0, "sequences": {}}, {"epoch": True, "sequences": {}}, {"epoch": "1", "sequences": {}},
            {"epoch": SPAN - 1, "sequences": {}}, {"epoch": 1, "sequences": []}, {"epoch": 1, "sequences": {"Ledger": 1}},
            {"epoch": 1, "sequences": {"ledger": 0}}, {"epoch": 1, "sequences": {"ledger": SPAN}},
            {"epoch": 1, "sequences": {"ledger": True}}, {"epoch": 1, "sequences": {"ledger": "1"}},
            {"epoch": 1, "sequences": {1: 1}},
        )
        for bad in invalid:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                LeaseAllocator.recover(bad)
        full = LeaseAllocator.recover({"epoch": 1, "sequences": {"ledger": SPAN - 1}})
        with self.assertRaises(OverflowError):
            full.acquire("ledger", "alice", 0, 10)
        self.assertEqual((full.snapshot(), full.current("ledger", 0)),
                         ({"epoch": 2, "sequences": {"ledger": SPAN - 1}}, None))
        self.assertEqual(full.acquire("index", "alice", 0, 10).fence, fence(1, resource="index", epoch=2))

    def test_store_rejects_superseded_fences(self):
        store = FencedStore()
        self.assertIsNone(store.read("ledger"))
        old, new = fence(1), fence(2, "bob")
        self.assertEqual(store.write(old, "op-1", "a1"), (True, result(old, "op-1", 1)))
        self.assertEqual(store.write(old, "op-2", "a2"), (True, result(old, "op-2", 2)))
        self.assertEqual(store.write(new, "op-1", "b1"), (True, result(new, "op-1", 3)))
        refused = ((old, "op-3", "a3"), (old, "op-1", "a1"), (old, "op-2", "a2"),
                   (Fence("ledger", new.token, "mallory"), "op-9", "x"), (Fence("ledger", new.token, "alice"), "op-1", "b1"))
        for case in refused:
            with self.subTest(case=case), self.assertRaises(StaleFenceError) as caught:
                store.write(*case)
            self.assertEqual(caught.exception.high_water_token, new.token)
            self.assertEqual(store.read("ledger"), state("b1", 3, new))
        failover = fence(1, "carol", epoch=2)
        self.assertEqual(store.write(failover, "op-1", "c1"), (True, result(failover, "op-1", 4)))
        with self.assertRaises(StaleFenceError) as caught:
            store.write(fence(SPAN - 1, "bob"), "op-5", "late")
        self.assertEqual(caught.exception.high_water_token, failover.token)
        other = fence(1, "bob", "index")
        self.assertEqual(store.write(other, "op-1", "i1"), (True, result(other, "op-1", 1)))
        self.assertEqual((store.read("ledger"), store.read("index")), (state("c1", 4, failover), state("i1", 1, other)))

    def test_idempotent_replay_under_the_active_fence(self):
        store, item = FencedStore(), fence(4)
        created = store.write(item, "op-1", "a")
        self.assertEqual(created, (True, result(item, "op-1", 1)))
        created[1]["version"] = 99
        replay = store.write(item, "op-1", "a")
        self.assertEqual(replay, (False, result(item, "op-1", 1)))
        replay[1]["version"] = 98
        self.assertEqual(store.write(item, "op-2", "b"), (True, result(item, "op-2", 2)))
        self.assertEqual(store.write(item, "op-1", "a"), (False, result(item, "op-1", 1)))
        self.assertEqual(store.read("ledger"), state("b", 2, item))
        for operation_id, value in (("op-1", "b"), ("op-2", "a"), ("op-1", "")):
            with self.subTest(operation_id=operation_id, value=value), self.assertRaises(OperationConflict):
                store.write(item, operation_id, value)
        self.assertEqual(store.read("ledger"), state("b", 2, item))
        newer = fence(5)
        self.assertEqual(store.write(newer, "op-1", "other"), (True, result(newer, "op-1", 3)))
        self.assertEqual(store.write(newer, "op-1", "other"), (False, result(newer, "op-1", 3)))
        plain = Fence("ledger", newer.token + 1, "alice")
        invalid = [(Fence(bad, plain.token, "alice"), "op-9", "x") for bad in BAD_NAMES]
        invalid += [(Fence("ledger", plain.token, bad), "op-9", "x") for bad in BAD_NAMES]
        invalid += [(Fence("ledger", bad, "alice"), "op-9", "x") for bad in (0, -1, True, "9", 1.0, None)]
        invalid += [(plain, bad, "x") for bad in ("", "a b", "x" * 65, "-op", "op\n", 5, None)]
        invalid += [(plain, "op-9", bad) for bad in (None, 5, b"x", ["x"])]
        invalid += [(tuple(plain), "op-9", "x"), (None, "op-9", "x"), ("ledger", "op-9", "x")]
        for case in invalid:
            with self.subTest(case=case), self.assertRaises(ValueError):
                store.write(*case)
        self.assertEqual(store.read("ledger"), state("other", 3, newer))
        self.assertEqual(store.write(plain, "op-1", "x"), (True, result(plain, "op-1", 4)))
        low = Fence("index", 1, "alice")
        self.assertEqual(store.write(low, "op-1", "x"), (True, result(low, "op-1", 1)))

    def test_wire_requests_and_replies(self):
        store, item = FencedStore(), fence(3)
        headers, body = request(item, "op-1", "a")
        self.assertEqual(store.handle(headers, body), (201, result(item, "op-1", 1)))
        folded = {"x-fence-token": headers[FENCE], "X-OPERATION-ID": "op-1", "Accept": "*/*"}
        self.assertEqual(store.handle(folded, dict(body)), (200, result(item, "op-1", 1)))
        self.assertEqual(store.handle(*request(item, "op-1", "z")), error("operation_conflict"))
        for late in (request(fence(2, "bob"), "op-7"), request(fence(2, "bob"), "op-1", "a"),
                     request(Fence("ledger", item.token, "bob"), "op-1", "a")):
            self.assertEqual(store.handle(*late), stale(item.token))
        for other in (fence(2, "bob"), fence(9)):
            self.assertEqual(store.handle(*request(other, "op-7", resource="index")), error("fence_mismatch"))
        shapes = [
            (None, body), (list(headers.items()), body), (headers, None), (headers, list(body.items())),
            ({OPERATION: "op-2"}, body), ({FENCE: headers[FENCE]}, body),
            ({**headers, FENCE.lower(): headers[FENCE]}, body), ({**headers, OPERATION.upper(): "op-2"}, body),
            ({**headers, "X-Trace": 5}, body), ({**headers, 7: "x"}, body), ({**headers, FENCE: None}, body),
            ({FENCE.replace("k", "\u212a"): headers[FENCE], OPERATION: "op-2"}, body),
            (headers, {"resource": "ledger"}), (headers, {"value": "a"}), (headers, {**body, "holder": "alice"}),
            (headers, {"resource": 5, "value": "a"}), (headers, {"resource": "ledger", "value": 5}),
            (headers, {"resource": "ledger", "value": None}),
            *(({**headers, OPERATION: bad}, body) for bad in ("", "a b", "x" * 65, "-op", "op\n")),
            ({FENCE: "garbage", OPERATION: "a b"}, body), ({FENCE: "garbage", OPERATION: "op-2"}, {"resource": "ledger"}),
        ]
        for index, case in enumerate(shapes):
            with self.subTest(index=index):
                self.assertEqual(store.handle(*case), error("malformed_request"))
        for text in MALFORMED:
            with self.subTest(text=text):
                self.assertEqual(store.handle({FENCE: text, OPERATION: "op-2"}, body), error("malformed_fence"))
        mixed = {"resource": "index", "value": "a"}
        self.assertEqual(store.handle({FENCE: "garbage", OPERATION: "op-2"}, mixed), error("malformed_fence"))
        self.assertEqual((store.read("ledger"), store.read("index")), (state("a", 1, item), None))
        widest = Fence("r" * 32, SPAN * SPAN - 1, "h" * 32)
        self.assertEqual(store.handle(*request(widest, "x" * 64, "")), (201, result(widest, "x" * 64, 1)))

    def test_client_requests_retries_and_fencing(self):
        store, calls, plan = FencedStore(), [], []

        def transport(headers, body):
            calls.append((headers, body))
            step = plan.pop(0) if plan else "deliver"
            if step == "drop":
                raise TimeoutError("request lost")
            reply = store.handle(headers, body)
            if step == "lose":
                raise TimeoutError("reply lost")
            return reply

        item = fence(1)
        client, name = FencedClient(transport, item), f"alice-{item.token}-"
        self.assertEqual((MAX_ATTEMPTS, client.fence, client.high_water_token), (3, item, None))
        self.assertEqual(client.write("a"), result(item, name + "1", 1))
        self.assertEqual(calls, [request(item, name + "1", "a")])
        plan[:] = ["lose", "drop"]
        self.assertEqual(client.write("b"), result(item, name + "2", 2))
        self.assertEqual(calls[1:], [request(item, name + "2", "b")] * 3)
        plan[:] = ["drop"] * 3
        with self.assertRaises(TimeoutError):
            client.write("c")
        self.assertEqual((len(calls), plan, store.read("ledger")), (7, [], state("b", 2, item)))
        plan[:] = ["drop", "drop"]
        self.assertEqual(client.write("c", "manual-1"), result(item, "manual-1", 3))
        self.assertEqual(client.write("c", "manual-1"), result(item, "manual-1", 3))
        with self.assertRaises(ProtocolError) as refused:
            client.write("d", "manual-1")
        self.assertEqual((refused.exception.code, refused.exception.status), ("operation_conflict", 422))
        self.assertEqual((client.write("e"), client.high_water_token), (result(item, name + "4", 4), None))
        newer = fence(2, "bob")
        self.assertEqual(FencedClient(transport, newer).write("b1"), result(newer, f"bob-{newer.token}-1", 5))
        with self.assertRaises(StaleFenceError) as caught:
            client.write("z")
        self.assertEqual((caught.exception.high_water_token, client.high_water_token), (newer.token, newer.token))
        sent = len(calls)
        for operation_id in (None, name + "1"):
            with self.assertRaises(StaleFenceError) as caught:
                client.write("a", operation_id)
            self.assertEqual(caught.exception.high_water_token, newer.token)
        self.assertEqual((len(calls), store.read("ledger")), (sent, state("b1", 5, newer)))
        for bad in (newer, item, fence(9, resource="index"), tuple(fence(3)), None):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                client.adopt(bad)
        self.assertEqual((client.fence, client.high_water_token), (item, newer.token))
        regained = fence(3)
        client.adopt(regained)
        self.assertEqual((client.fence, client.high_water_token), (regained, None))
        self.assertEqual(client.write("back"), result(regained, f"alice-{regained.token}-6", 6))
        replies = (((500, {"error": "boom"}), RuntimeError), ((409, {"error": "operation_conflict"}), RuntimeError),
                   ((422, {"error": "stale_fence", "high_water_token": 9}), RuntimeError), ((204, None), RuntimeError),
                   ((403, {"error": "fence_mismatch"}), ProtocolError), ((400, {"error": "malformed_fence"}), ProtocolError))
        for reply, expected in replies:
            with self.subTest(reply=reply), self.assertRaises(expected):
                FencedClient(lambda headers, body, reply=reply: reply, item).write("x")

    def test_split_brain_after_expiry_and_failover(self):
        primary, store = LeaseAllocator(), FencedStore()
        alice_lease = primary.acquire("ledger", "alice", 0, 10)
        alice = FencedClient(store.handle, alice_lease.fence)
        alice.write("a1")
        snapshot = primary.snapshot()
        bob_lease = primary.acquire("ledger", "bob", 10, 10)
        bob = FencedClient(store.handle, bob_lease.fence)
        zombie = alice.write("a2")
        self.assertEqual((zombie["version"], bob.write("b1")["version"]), (2, 3))
        with self.assertRaises(StaleFenceError) as caught:
            alice.write("a2", zombie["operation_id"])
        self.assertEqual(caught.exception.high_water_token, bob_lease.fence.token)
        standby = LeaseAllocator.recover(snapshot)
        carol_lease = standby.acquire("ledger", "carol", 0, 10)
        carol = FencedClient(store.handle, carol_lease.fence)
        self.assertEqual(carol.write("c1"), result(carol_lease.fence, f"carol-{carol_lease.fence.token}-1", 4))
        with self.assertRaises(StaleFenceError) as caught:
            bob.write("b2")
        self.assertEqual((caught.exception.high_water_token, bob.high_water_token), (carol_lease.fence.token,) * 2)
        with self.assertRaises(LeaseHeld):
            standby.acquire("ledger", "bob", 9, 10)
        regained = standby.acquire("ledger", "bob", 10, 10)
        self.assertEqual(regained.fence, fence(3, "bob", epoch=2))
        bob.adopt(regained.fence)
        self.assertEqual(bob.write("b3")["version"], 5)
        with self.assertRaises(StaleFenceError):
            carol.write("c2")
        self.assertEqual(store.read("ledger"), state("b3", 5, regained.fence))
        self.assertEqual(store.handle(*request(alice_lease.fence, "late-1", "a9")), stale(regained.fence.token))

    def test_seeded_holder_schedule_matches_a_model(self):
        seen = set()
        for seed in (5, 23, 71):
            with self.subTest(seed=seed):
                seen |= self.run_schedule(seed)
        self.assertEqual(seen, {200, 201, 409, 422})

    def run_schedule(self, seed):
        rng = random.Random(seed)
        allocator, store, now, seen, held, model = LeaseAllocator(), FencedStore(), 0, set(), {}, {}
        for step in range(300):
            now += rng.randrange(4)
            key = (rng.choice(("ledger", "index")), rng.choice(("alice", "bob", "carol")))
            if rng.random() < 0.05:
                allocator = LeaseAllocator.recover(allocator.snapshot())
            try:
                held[key] = allocator.acquire(*key, now, rng.randrange(1, 6)).fence
            except LeaseHeld:
                pass
            if key not in held:
                continue
            item, operation_id, value = held[key], f"op-{rng.randrange(4)}", f"v{rng.randrange(2)}"
            record = model.setdefault(key[0], {"fence": None, "value": None, "version": 0, "applied": {}})
            want = self.expect(record, item, operation_id, value)
            got = store.handle(*request(item, operation_id, value))
            self.assertEqual(got, want, (seed, step))
            seen.add(got[0])
            known = None if record["fence"] is None else state(record["value"], record["version"], record["fence"])
            self.assertEqual(store.read(key[0]), known, (seed, step))
        return seen

    def expect(self, record, item, operation_id, value):
        newest = record["fence"]
        if newest is not None and (item.token < newest.token or (item.token == newest.token and item != newest)):
            return stale(newest.token)
        if newest is None or item.token > newest.token:
            record.update(fence=item, applied={})
        applied = record["applied"]
        if operation_id in applied:
            known, original = applied[operation_id]
            return (200, original) if known == value else error("operation_conflict")
        record["version"] += 1
        record["value"] = value
        applied[operation_id] = (value, result(item, operation_id, record["version"]))
        return 201, applied[operation_id][1]


if __name__ == "__main__":
    unittest.main()
''',
}

CONTENT = spec.TaskContent(
    name="lease-fencing-coordination",
    title="Fence storage writes with monotonic lease tokens and reject split-brain holders after expiry and failover",
    seats=("coordinator", "storage"),
    modes=("team", "silent", "solo"),
    seed_files={
        "docs/leases.md": LEASE_SPEC, **SEED_SOURCES,
        ALLOCATOR_TEST: SEED_ALLOCATOR_TEST, STORE_TEST: SEED_STORE_TEST,
    },
    role_paths={"coordinator": (ALLOCATOR_PATH, PROTOCOL_PATH, ALLOCATOR_TEST), "storage": (STORE_PATH, CLIENT_PATH, STORE_TEST)},
    gold_files={
        "coordinator": {**COORDINATOR_SOURCES, ALLOCATOR_TEST: GOLD_ALLOCATOR_TEST},
        "storage": {**STORAGE_SOURCES, STORE_TEST: GOLD_STORE_TEST},
    },
    hidden_files=HIDDEN_FILES,
    protected_prefixes=("tests/acceptance/",),
    checks=(
        spec.Check(name="fencing", argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p", "test_lease_fencing.py")),
        spec.Check(name="unit", argv=("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")),
    ),
    instructions=INSTRUCTIONS,
    contribution={"coordinator": ("push",), "storage": ("push",)},
    gates_py=GATES_PY,
    solve_py=SOLVE_PY,
    hub={"tasks": {"schemas": {"fence-contract": ["sha256", "header", "stale_code", "stale_status"], "fenced-store": ["sha256"]}}},
    expect={"contract_path": PROTOCOL_PATH, "wire": WIRE},
)
