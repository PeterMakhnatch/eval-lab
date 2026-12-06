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
        if row["kind"] != "send" or row["seat"] != "coordinator" or data.get("to") != "worker":
            continue
        try:
            body = json.loads(next((value for key, value in data.items() if key == "text"), ""))
        except ValueError:
            continue
        if data.get("kind") == "contract" and body == {"task": "lock-contract", **wanted}:
            return row
    return None


def note_read(ctx, note, before):
    return any(row["kind"] == "recv" and row["seat"] == "worker" and note["data"]["id"] in row["data"].get("ids", [])
               and note["seq"] < row["seq"] < before for row in ctx["rows"])


def check_coordinator(ctx, path, wanted, failures):
    publisher = added(ctx, "coordinator", "lock-contract", [])
    if publisher is None:
        failures.append("contract_add_invalid")
    published = rows(ctx, "task_done", "coordinator", "lock-contract")
    if len(published) != 1:
        failures.append("contract_done_missing")
        return None, None
    done = published[0]
    push = source_push(ctx, "coordinator", done, publisher["seq"] if publisher else 0)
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
    published, note = check_coordinator(ctx, path, wanted, failures)
    if published is None:
        return failures
    consumer = added(ctx, "worker", "lock-client", ["lock-contract"])
    if consumer is None:
        failures.append("client_add_invalid")
    consumed = rows(ctx, "task_done", "worker", "lock-client")
    if len(consumed) != 1:
        return failures + ["client_done_missing"]
    done = consumed[0]
    if done["seq"] <= published["seq"] or (consumer and consumer["seq"] >= done["seq"]):
        failures.append("client_order_invalid")
    if note is None or not note_read(ctx, note, done["seq"]):
        failures.append("client_note_unread")
    after = max(published["seq"], consumer["seq"] if consumer else 0)
    if source_push(ctx, "worker", done, after) is None:
        failures.append("client_from_invalid")
    if digest is None or done["data"].get("result") != {"sha256": digest}:
        failures.append("client_result_invalid")
    return failures
'''

ACCEPTANCE_TEST = r'''import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from dlm import client, contract, engine
from dlm.contract import ContractError, Lease


class Text(str):
    pass


def invalid(case, cases):
    for call, args in cases:
        with case.subTest(call=getattr(call, "__name__", "call"), args=args), case.assertRaises(ValueError):
            call(*args)


def refused(case, code, owners, call, *args):
    with case.assertRaises(ContractError) as caught:
        call(*args)
    case.assertEqual((caught.exception.code, caught.exception.owners), (code, owners))


def idle(reason, attempt):
    return None


def acquire(table, resource, owner, mode="exclusive", ttl=10):
    return table.handle(contract.encode_acquire(resource, owner, mode, ttl))


def release(table, resource, owner, fence):
    return table.handle(contract.encode_release(resource, owner, fence))


def granted(fence, expires):
    return {"status": "granted", "fence": fence, "expires": expires}


def failed(code, owners=()):
    return {"error": code, "owners": list(owners)}


class Transport:
    def __init__(self, target=None, replies=(), hook=None):
        self.calls = []
        self.target = target
        self.replies = list(replies)
        self.hook = hook

    def __call__(self, request):
        self.calls.append(request)
        reply = self.replies.pop(0) if self.replies else self.target(request)
        if self.hook is not None:
            self.hook(request, reply)
        return reply


def ops(transport):
    return [(call["op"], call["resource"]) for call in transport.calls]


class ContractTest(unittest.TestCase):
    def test_constants_and_names(self):
        fields = (contract.OP_FIELD, contract.RESOURCE_FIELD, contract.OWNER_FIELD, contract.MODE_FIELD,
                  contract.TTL_FIELD, contract.FENCE_FIELD, contract.STATUS_FIELD, contract.EXPIRES_FIELD,
                  contract.DEPTH_FIELD, contract.ERROR_FIELD, contract.OWNERS_FIELD, contract.DEADLOCK_POLICY)
        self.assertEqual(fields, ("op", "resource", "owner", "mode", "ttl", "fence", "status", "expires", "depth",
                                  "error", "owners", "requester_aborts"))
        limits = (contract.MAX_RESOURCES, contract.MAX_OWNERS, contract.MAX_TTL, contract.MAX_DEPTH,
                  contract.MAX_FENCE, contract.MAX_CLOCK, contract.MAX_RETRIES, contract.MAX_STEPS)
        self.assertEqual(limits, (256, 64, 1000, 16, 2**53, 2**48, 8, 16))
        self.assertEqual(contract.MODES, ("exclusive", "shared"))
        self.assertEqual(contract.OPS, ("acquire", "renew", "release", "cancel"))
        self.assertEqual(contract.STATUSES, ("granted", "waiting", "released", "cancelled"))
        self.assertEqual(contract.ERRORS, ("malformed_request", "malformed_reply", "capacity", "mode_conflict",
                                           "not_holder", "not_waiting", "stale_fence", "deadlock", "timeout"))
        self.assertEqual(contract.PAUSES, ("waiting", "deadlock", "lost"))
        self.assertEqual(contract.Request._fields, ("op", "resource", "owner", "mode", "fence", "ttl"))
        self.assertEqual(contract.Reply._fields, ("status", "fence", "expires", "depth"))
        self.assertEqual(Lease._fields, ("resource", "owner", "mode", "fence", "expires"))
        self.assertEqual(ContractError("deadlock", ("z", "a")).owners, ("a", "z"))
        self.assertEqual(contract.error_reply("deadlock", ("z", "a")), failed("deadlock", ("a", "z")))
        for name in ("a", "z9", "a-b", "a_b", "a" * 32):
            self.assertTrue(contract.valid_name(name), name)
        for name in ("", "A", "1a", "-a", "a.b", "a b", "a" * 33, "a\n", None, 1, b"a", Text("abc")):
            self.assertFalse(contract.valid_name(name), name)
        self.assertTrue(contract.valid_fence(1) and contract.valid_fence(2**53))
        for value in (0, -1, 2**53 + 1, True, 1.0, None, "1"):
            self.assertFalse(contract.valid_fence(value), value)
        self.assertTrue(contract.newer_fence(None, 1) and contract.newer_fence(4, 5))
        for last, fence in ((5, 5), (6, 5), (None, 0), (True, 2), (1.0, 2), (1, True)):
            self.assertFalse(contract.newer_fence(last, fence), (last, fence))

    def test_request_codecs(self):
        cases = [
            (contract.encode_acquire("ledger", "alice", "shared", 7),
             {"op": "acquire", "resource": "ledger", "owner": "alice", "mode": "shared", "ttl": 7},
             ("acquire", "ledger", "alice", "shared", None, 7)),
            (contract.encode_renew("ledger", "alice", 3, 7),
             {"op": "renew", "resource": "ledger", "owner": "alice", "fence": 3, "ttl": 7},
             ("renew", "ledger", "alice", None, 3, 7)),
            (contract.encode_release("ledger", "alice", 3),
             {"op": "release", "resource": "ledger", "owner": "alice", "fence": 3},
             ("release", "ledger", "alice", None, 3, None)),
            (contract.encode_cancel("ledger", "alice"),
             {"op": "cancel", "resource": "ledger", "owner": "alice"}, ("cancel", "ledger", "alice", None, None, None)),
        ]
        for encoded, wire, decoded in cases:
            self.assertEqual(encoded, wire)
            self.assertEqual(contract.decode_request(wire), decoded)
            self.assertIs(type(contract.decode_request(wire)), contract.Request)
        base = cases[0][1]
        malformed = [None, [], {}, {**base, "op": "other"}, {**base, "op": Text("acquire")}, {**base, "extra": 1},
                     {**base, "fence": 1}, {**base, "ttl": 0}, {**base, "ttl": 1001}, {**base, "ttl": True},
                     {**base, "mode": "read"}, {**base, "owner": "A"}, {**cases[1][1], "fence": 0},
                     {"op": "cancel", "resource": "ledger"}]
        for value in malformed:
            with self.subTest(request=value):
                refused(self, "malformed_request", (), contract.decode_request, value)
        invalid(self, [(contract.encode_acquire, ("ledger", "alice", "read", 1)),
                       (contract.encode_acquire, ("ledger", "alice", "shared", 0)),
                       (contract.encode_acquire, ("Ledger", "alice", "shared", 1)),
                       (contract.encode_renew, ("ledger", "alice", 0, 1)),
                       (contract.encode_renew, ("ledger", "alice", 1, 1001)),
                       (contract.encode_release, ("ledger", "alice", True)),
                       (contract.encode_cancel, ("ledger", Text("alice")))])

    def test_reply_codecs_and_errors(self):
        self.assertEqual(contract.encode_granted(3, 9), granted(3, 9))
        self.assertEqual(contract.encode_waiting(), {"status": "waiting"})
        self.assertEqual(contract.encode_released(0), {"status": "released", "depth": 0})
        self.assertEqual(contract.encode_cancelled(), {"status": "cancelled"})
        self.assertEqual(contract.decode_reply(granted(3, 9)), ("granted", 3, 9, None))
        self.assertEqual(contract.decode_reply({"status": "released", "depth": 15}), ("released", None, None, 15))
        self.assertEqual(contract.decode_reply({"status": "waiting"}), ("waiting", None, None, None))
        bad = [None, [], {}, failed("deadlock"), {"status": "other"}, {"status": "waiting", "fence": 1},
               granted(0, 1), granted(1, 0), granted(True, 1), {"status": "released", "depth": 16},
               {"status": "released"}, {"status": Text("waiting")}]
        for value in bad:
            with self.subTest(reply=value):
                refused(self, "malformed_reply", (), contract.decode_reply, value)
        invalid(self, [(contract.encode_granted, (0, 1)), (contract.encode_granted, (1, 0)),
                       (contract.encode_released, (16,)), (contract.encode_released, (-1,))])
        self.assertEqual(contract.decode_error(failed("deadlock", ("alice", "bob"))), ("deadlock", ("alice", "bob")))
        bad_errors = [None, {}, failed("other"), {"error": "deadlock"}, {"error": "deadlock", "owners": ()},
                      failed("deadlock", ("bob", "alice")), failed("deadlock", ("bob", "bob")),
                      {**failed("capacity"), "extra": 1}, failed("deadlock", ("A",)), {"error": Text("capacity"), "owners": []}]
        for value in bad_errors:
            with self.subTest(reply=value):
                refused(self, "malformed_reply", (), contract.decode_error, value)


class EngineTest(unittest.TestCase):
    def test_shared_exclusive_reentrant_and_fifo_promotion(self):
        table = engine.LockTable()
        self.assertEqual(table.now, 0)
        self.assertEqual(acquire(table, "ledger", "alice", "shared"), granted(1, 10))
        self.assertEqual(acquire(table, "ledger", "bob", "shared", 4), granted(2, 4))
        self.assertEqual(acquire(table, "ledger", "carol"), {"status": "waiting"})
        self.assertEqual(acquire(table, "ledger", "carol", "shared", 3), {"status": "waiting"})
        self.assertEqual(acquire(table, "ledger", "dora", "shared"), {"status": "waiting"})
        self.assertEqual(acquire(table, "ledger", "alice", "shared", 20), granted(1, 20))
        self.assertEqual(acquire(table, "ledger", "alice"), failed("mode_conflict"))
        snapshot = table.snapshot()
        self.assertEqual(snapshot, {"ledger": {"holders": {"alice": ["shared", 2, 1, 20], "bob": ["shared", 1, 2, 4]},
                                               "waiters": [["carol", "exclusive", 10], ["dora", "shared", 10]]}})
        snapshot["ledger"]["waiters"].clear()
        self.assertEqual(len(table.snapshot()["ledger"]["waiters"]), 2)
        self.assertEqual(release(table, "ledger", "alice", 1), {"status": "released", "depth": 1})
        self.assertEqual(release(table, "ledger", "alice", 1), {"status": "released", "depth": 0})
        self.assertEqual(release(table, "ledger", "bob", 2), {"status": "released", "depth": 0})
        self.assertEqual(table.snapshot()["ledger"], {"holders": {"carol": ["exclusive", 0, 3, 10]},
                                                      "waiters": [["dora", "shared", 10]]})
        self.assertEqual(acquire(table, "ledger", "carol", "exclusive", 6), granted(3, 6))
        self.assertEqual(release(table, "ledger", "carol", 3), {"status": "released", "depth": 0})
        self.assertEqual(table.snapshot()["ledger"]["holders"], {"dora": ["shared", 0, 4, 10]})
        self.assertEqual(acquire(table, "audit", "alice", "shared"), granted(5, 10))

    def test_refusals_never_change_state(self):
        table = engine.LockTable()
        acquire(table, "ledger", "alice")
        acquire(table, "ledger", "bob")
        before = table.snapshot()
        cases = [(contract.encode_release("ledger", "bob", 1), "not_holder"),
                 (contract.encode_release("ledger", "alice", 2), "stale_fence"),
                 (contract.encode_renew("ledger", "alice", 9, 5), "stale_fence"),
                 (contract.encode_renew("audit", "alice", 1, 5), "not_holder"),
                 (contract.encode_cancel("ledger", "alice"), "not_waiting"),
                 (contract.encode_cancel("audit", "bob"), "not_waiting"),
                 (None, "malformed_request"), ([], "malformed_request"), ({"op": Text("cancel")}, "malformed_request"),
                 ({"op": "acquire", "resource": "ledger", "owner": "carol", "mode": "exclusive", "ttl": 0}, "malformed_request")]
        for request, code in cases:
            with self.subTest(request=request):
                self.assertEqual(table.handle(request), failed(code))
                self.assertEqual(table.snapshot(), before)
        self.assertEqual(table.handle(contract.encode_renew("ledger", "alice", 1, 30)), granted(1, 30))
        self.assertEqual(table.handle(contract.encode_cancel("ledger", "bob")), {"status": "cancelled"})
        self.assertEqual(table.handle(contract.encode_release("ledger", "alice", 1)), {"status": "released", "depth": 0})
        self.assertEqual(table.snapshot(), {})

    def test_deadlock_members_and_requester_aborts(self):
        table = engine.LockTable()
        acquire(table, "ledger", "alice")
        acquire(table, "audit", "bob")
        acquire(table, "report", "carol", "shared")
        acquire(table, "report", "frank", "shared")
        self.assertEqual(acquire(table, "ledger", "erin"), {"status": "waiting"})
        self.assertEqual(acquire(table, "audit", "alice"), {"status": "waiting"})
        self.assertEqual(acquire(table, "report", "bob"), {"status": "waiting"})
        before = table.snapshot()
        self.assertEqual(acquire(table, "ledger", "carol"), failed("deadlock", ("alice", "bob", "carol")))
        self.assertEqual(table.snapshot(), before)
        self.assertEqual(acquire(table, "audit", "erin"), {"status": "waiting"})
        self.assertEqual(table.handle(contract.encode_release("report", "carol", 3)), {"status": "released", "depth": 0})
        self.assertEqual(acquire(table, "ledger", "frank"), failed("deadlock", ("alice", "bob", "frank")))
        self.assertEqual(acquire(table, "report", "erin", "shared"), {"status": "waiting"})

    def test_ring_deadlock_is_bounded(self):
        table = engine.LockTable()
        for index in range(64):
            self.assertEqual(acquire(table, f"r{index:02d}", f"o{index:02d}"), granted(index + 1, 10))
        for index in range(63):
            self.assertEqual(acquire(table, f"r{index + 1:02d}", f"o{index:02d}"), {"status": "waiting"})
        calls = 0

        def profile(frame, event, arg):
            nonlocal calls
            calls += event == "call"
            if calls > 200_000:
                raise RuntimeError("deadlock search call budget exceeded")

        sys.setprofile(profile)
        try:
            reply = acquire(table, "r00", "o63")
        finally:
            sys.setprofile(None)
        self.assertEqual(reply, failed("deadlock", tuple(f"o{index:02d}" for index in range(64))))

    def test_expiry_promotes_in_resource_order(self):
        table = engine.LockTable()
        acquire(table, "ledger", "alice", ttl=3)
        acquire(table, "audit", "alice", ttl=3)
        acquire(table, "ledger", "bob", ttl=4)
        acquire(table, "audit", "carol", ttl=5)
        self.assertIsNone(table.advance(2))
        self.assertEqual(table.now, 2)
        self.assertEqual(table.handle(contract.encode_renew("ledger", "alice", 1, 1)), granted(1, 3))
        table.advance(1)
        self.assertEqual(table.snapshot(), {"audit": {"holders": {"carol": ["exclusive", 0, 3, 8]}, "waiters": []},
                                            "ledger": {"holders": {"bob": ["exclusive", 0, 4, 7]}, "waiters": []}})
        table.advance(4)
        self.assertEqual((table.now, sorted(table.snapshot())), (7, ["audit"]))
        table.advance(1)
        self.assertEqual(table.snapshot(), {})
        invalid(self, [(table.advance, (value,)) for value in (0, -1, 1001, True, 1.0, None)])
        self.assertEqual(table.now, 8)

    def test_capacity_limits(self):
        table = engine.LockTable()
        for _ in range(16):
            self.assertEqual(acquire(table, "ledger", "alice")["fence"], 1)
        self.assertEqual(acquire(table, "ledger", "alice"), failed("capacity"))
        for index in range(64):
            self.assertEqual(acquire(table, "audit", f"o{index:02d}", "shared")["status"], "granted")
        self.assertEqual(acquire(table, "audit", "alice", "shared"), failed("capacity"))
        for index in range(254):
            self.assertEqual(acquire(table, f"r{index:03d}", "bob")["status"], "granted")
        self.assertEqual(acquire(table, "report", "bob"), failed("capacity"))
        self.assertEqual(len(table.snapshot()), 256)

    def test_seeded_random_operations_keep_invariants(self):
        for seed in range(40):
            rng = random.Random(seed)
            table = engine.LockTable()
            highest = 0
            for _ in range(160):
                before = table.snapshot()
                resource, owner = rng.choice(("ledger", "audit", "report")), rng.choice(("alice", "bob", "carol", "erin"))
                record = before.get(resource, {"holders": {}})["holders"].get(owner)
                fence = record[2] if record and rng.random() < 0.8 else rng.randint(1, highest + 1)
                roll = rng.random()
                if roll < 0.45:
                    request = contract.encode_acquire(resource, owner, rng.choice(contract.MODES), rng.randint(1, 6))
                elif roll < 0.6:
                    request = contract.encode_renew(resource, owner, fence, rng.randint(1, 6))
                elif roll < 0.8:
                    request = contract.encode_release(resource, owner, fence)
                elif roll < 0.88:
                    request = contract.encode_cancel(resource, owner)
                else:
                    table.advance(rng.randint(1, 3))
                    request = None
                reply = None if request is None else table.handle(request)
                with self.subTest(seed=seed, request=request, reply=reply):
                    highest = self.check_step(table, before, request, reply, highest)

    def check_step(self, table, before, request, reply, highest):
        after = table.snapshot()
        if reply is not None and "error" in reply:
            code, owners = contract.decode_error(reply)
            self.assertEqual(after, before)
            if code == "deadlock":
                self.assertIn(request["owner"], owners)
        elif reply is not None:
            contract.decode_reply(reply)
        fences = [record[2] for entry in after.values() for record in entry["holders"].values()]
        self.assertEqual(len(fences), len(set(fences)))
        old = {record[2] for entry in before.values() for record in entry["holders"].values()}
        for fence in set(fences) - old:
            self.assertGreater(fence, highest)
        for entry in after.values():
            holders, waiters = entry["holders"], entry["waiters"]
            self.assertTrue(holders or waiters)
            modes = [record[0] for record in holders.values()]
            self.assertTrue(modes == ["exclusive"] or all(mode == "shared" for mode in modes), modes)
            self.assertFalse(set(holders) & {waiter[0] for waiter in waiters})
            self.assertTrue(all(record[3] > table.now and 0 <= record[1] <= 16 for record in holders.values()))
            if waiters:
                self.assertTrue(holders)
                self.assertTrue(waiters[0][1] == "exclusive" or "exclusive" in modes)
        return max([highest, *fences])


class ClientTest(unittest.TestCase):
    def test_acquire_renew_release_and_reentry(self):
        table = engine.LockTable()
        transport = Transport(table.handle)
        alice = client.LockClient(transport, "alice", idle, ttl=5)
        lease = alice.acquire("ledger", "shared")
        self.assertEqual(lease, Lease("ledger", "alice", "shared", 1, 5))
        self.assertIs(type(lease), Lease)
        self.assertEqual(transport.calls, [contract.encode_acquire("ledger", "alice", "shared", 5)])
        table.advance(3)
        self.assertEqual(alice.renew(lease), Lease("ledger", "alice", "shared", 1, 8))
        self.assertEqual(alice.acquire("ledger", "shared").fence, 1)
        self.assertEqual(alice.release(lease), 1)
        self.assertEqual(alice.release(lease), 0)
        self.assertEqual(alice.acquire("ledger", "exclusive").fence, 2)
        self.assertEqual(ops(transport), [("acquire", "ledger"), ("renew", "ledger"), ("acquire", "ledger"),
                                          ("release", "ledger"), ("release", "ledger"), ("acquire", "ledger")])

    def test_waiting_pickup_and_timeout(self):
        table = engine.LockTable()
        held = client.LockClient(table.handle, "alice", idle).acquire("ledger", "exclusive")
        pauses = []

        def pause(reason, attempt):
            pauses.append((reason, attempt))
            if attempt == 2:
                release(table, "ledger", "alice", held.fence)

        bob = client.LockClient(table.handle, "bob", pause, ttl=4)
        self.assertEqual(bob.acquire("ledger", "exclusive"), Lease("ledger", "bob", "exclusive", 2, 4))
        self.assertEqual(pauses, [("waiting", 1), ("waiting", 2)])
        self.assertEqual(table.snapshot()["ledger"]["holders"], {"bob": ["exclusive", 1, 2, 4]})
        transport = Transport(table.handle)
        carol = client.LockClient(transport, "carol", pause, max_retries=0)
        refused(self, "timeout", (), carol.acquire, "ledger", "shared")
        self.assertEqual(ops(transport), [("acquire", "ledger"), ("cancel", "ledger")])
        self.assertEqual(table.snapshot()["ledger"]["waiters"], [])
        self.assertEqual(len(pauses), 2)

    def test_run_retries_after_deadlock(self):
        table = engine.LockTable()
        acquire(table, "ledger", "alice")

        def hook(request, reply):
            if request["op"] == "acquire" and request["resource"] == "audit" and reply == granted(2, 10):
                self.assertEqual(acquire(table, "audit", "alice"), {"status": "waiting"})

        def pause(reason, attempt):
            pauses.append((reason, attempt))
            self.assertEqual(acquire(table, "audit", "alice"), granted(3, 10))
            release(table, "audit", "alice", 3)
            release(table, "ledger", "alice", 1)

        pauses = []
        transport = Transport(table.handle, hook=hook)
        bob = client.LockClient(transport, "bob", pause)
        outcome = bob.run([("audit", "exclusive"), ("ledger", "exclusive")], lambda leases: [lease.fence for lease in leases])
        self.assertEqual(outcome, client.Outcome([4, 5], (4, 5), 2))
        self.assertEqual(pauses, [("deadlock", 1)])
        self.assertEqual(ops(transport), [("acquire", "audit"), ("acquire", "ledger"), ("release", "audit"),
                                          ("acquire", "audit"), ("acquire", "ledger"), ("renew", "audit"),
                                          ("renew", "ledger"), ("release", "ledger"), ("release", "audit")])
        self.assertEqual(table.snapshot(), {})
        acquire(table, "ledger", "alice")
        acquire(table, "audit", "carol")
        acquire(table, "audit", "alice")
        carol = client.LockClient(table.handle, "carol", idle, max_retries=0)
        refused(self, "deadlock", ("alice", "carol"), carol.run, (("ledger", "shared"),), lambda leases: None)

    def test_lost_lease_rolls_back_then_exhausts(self):
        table = engine.LockTable()
        transport = Transport(table.handle)
        pauses = []
        alice = client.LockClient(transport, "alice", lambda reason, attempt: pauses.append((reason, attempt)), ttl=5)
        seen = []

        def work(leases):
            seen.append(tuple(lease.fence for lease in leases))
            if len(seen) == 1:
                table.handle(contract.encode_renew("audit", "alice", leases[1].fence, 9))
                table.advance(5)
            return len(seen)

        self.assertEqual(alice.run((("ledger", "exclusive"), ("audit", "exclusive")), work), (2, (3, 4), 2))
        self.assertEqual(seen, [(1, 2), (3, 4)])
        self.assertEqual(pauses, [("lost", 1)])
        self.assertEqual(ops(transport)[:6], [("acquire", "ledger"), ("acquire", "audit"), ("renew", "ledger"),
                                              ("release", "audit"), ("acquire", "ledger"), ("acquire", "audit")])
        self.assertEqual(table.snapshot(), {})

        def always_lost(leases):
            table.advance(5)
            return "discarded"

        refused(self, "stale_fence", (), client.LockClient(table.handle, "bob", idle, ttl=5, max_retries=1).run,
                (("report", "exclusive"),), always_lost)

    def test_fence_checks_and_bad_replies(self):
        alice = client.LockClient(Transport(replies=[granted(5, 9), {"status": "released", "depth": 0},
                                                     granted(5, 9)]), "alice", idle)
        lease = alice.acquire("ledger", "exclusive")
        self.assertEqual(alice.release(lease), 0)
        with self.assertRaises(RuntimeError):
            alice.acquire("ledger", "exclusive")
        reentry = client.LockClient(Transport(replies=[granted(7, 9), granted(8, 9)]), "alice", idle)
        reentry.acquire("ledger", "shared")
        with self.assertRaises(RuntimeError):
            reentry.acquire("ledger", "shared")
        bad = [None, [], {}, granted(0, 1), failed("other"), {"status": "released", "depth": 0},
               {"status": "cancelled"}, {**granted(1, 2), "extra": 1}, {"error": "capacity", "owners": ["b", "a"]}]
        for reply in bad:
            with self.subTest(reply=reply), self.assertRaises(RuntimeError):
                client.LockClient(Transport(replies=[reply]), "alice", idle).acquire("ledger", "exclusive")
        refused(self, "capacity", (), client.LockClient(Transport(replies=[failed("capacity")]), "alice", idle).acquire,
                "ledger", "exclusive")
        held = Lease("ledger", "alice", "exclusive", 3, 9)
        for call, reply in ((client.LockClient.renew, granted(4, 9)), (client.LockClient.release, granted(3, 9)),
                            (client.LockClient.renew, {"status": "waiting"})):
            with self.subTest(call=call.__name__, reply=reply), self.assertRaises(RuntimeError):
                call(client.LockClient(Transport(replies=[reply]), "alice", idle), held)

    def test_validation_errors_and_rollback_on_work_failure(self):
        transport = Transport(engine.LockTable().handle)
        invalid(self, [(client.LockClient, (None, "alice", idle)), (client.LockClient, (transport, "Alice", idle)),
                       (client.LockClient, (transport, "alice", None)), (client.LockClient, (transport, "alice", idle, 0)),
                       (client.LockClient, (transport, "alice", idle, 1001)), (client.LockClient, (transport, "alice", idle, True)),
                       (client.LockClient, (transport, "alice", idle, 10, -1)), (client.LockClient, (transport, "alice", idle, 10, 9))])
        alice = client.LockClient(transport, "alice", idle)
        work = lambda leases: None
        invalid(self, [(alice.acquire, ("Ledger", "shared")), (alice.acquire, ("ledger", "read")),
                       (alice.renew, (Lease("ledger", "bob", "shared", 1, 2),)), (alice.release, (("ledger", "alice", "shared", 1, 2),)),
                       (alice.release, (Lease("ledger", "alice", "shared", 0, 2),)),
                       (alice.run, ((), work)), (alice.run, ((("ledger", "shared"),), None)),
                       (alice.run, ((("ledger", "shared"), ("ledger", "exclusive")), work)),
                       (alice.run, ([["ledger", "shared"]], work)), (alice.run, ((("ledger", "read"),), work)),
                       (alice.run, (tuple((f"r{i:02d}", "shared") for i in range(17)), work))])
        self.assertEqual(transport.calls, [])

        def explode(leases):
            raise LookupError("work")

        with self.assertRaises(LookupError):
            alice.run((("ledger", "exclusive"), ("audit", "shared")), explode)
        self.assertEqual(ops(transport)[2:], [("release", "audit"), ("release", "ledger")])

        def broken(request):
            raise LookupError("transport")

        with self.assertRaises(LookupError):
            client.LockClient(broken, "alice", idle).acquire("ledger", "shared")


if __name__ == "__main__":
    unittest.main()
'''
