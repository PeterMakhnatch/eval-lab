from __future__ import annotations

from . import spec
from .suite_webhook_data import INGRESS_GOLD, LEDGER_GOLD, SEED_FILES
from .suite_webhook_handoff import GATES_PY, INSTRUCTIONS, SOLVE_PY

HIDDEN_FILES = {
    "tests/acceptance/test_webhook_dedup.py": r'''import ast
import hashlib
import hmac
import itertools
import json
import random
import sqlite3
import tempfile
import unittest
from pathlib import Path

from ingress import envelope, verify
from ingress.envelope import Rejected
from ingress.verify import authenticate
from ledger.dispatch import Dispatcher
from ledger.store import Store

T0 = 1_700_000_000
SECRETS = {"acme": b"acme-signing-key", "globex": b"globex-signing-key"}
ERRORS = {"malformed_request": 400, "bad_signature": 401, "stale_timestamp": 400, "invalid_envelope": 422,
          "payload_conflict": 409, "attempts_exhausted": 429, "handler_failed": 500}
NAMES = ("X-Webhook-Tenant", "X-Webhook-Delivery", "X-Webhook-Timestamp", "X-Webhook-Signature")
TENANT, DELIVERY, STAMP, SIGNATURE = NAMES


def digest(value):
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def sign(key, tenant, delivery, timestamp, body):
    message = f"v1.{tenant}.{delivery}.{timestamp}.".encode("ascii") + body
    return "v1=" + hmac.new(key, message, hashlib.sha256).hexdigest()


def event(delivery, data, kind="invoice.paid"):
    return {"id": delivery, "type": kind, "data": data}


def request(delivery="d-1", data=None, *, tenant="acme", timestamp=T0, kind="invoice.paid", body=None,
            key=None, dumps=json.dumps):
    if body is None:
        body = dumps(event(delivery, {"amount": 5} if data is None else data, kind)).encode("utf-8")
    key = SECRETS.get(tenant, b"unknown") if key is None else key
    values = (tenant, delivery, str(timestamp), sign(key, tenant, delivery, timestamp, body))
    return dict(zip(NAMES, values)), body


def error(code):
    return ERRORS[code], {"error": code}


def payload_sha(delivery, data, tenant="acme", kind="invoice.paid"):
    return digest({"tenant_id": tenant, "delivery_id": delivery, "type": kind, "data": data})


def receipt(delivery, data, result, tenant="acme", kind="invoice.paid"):
    body = {"tenant_id": tenant, "delivery_id": delivery, "payload_sha256": payload_sha(delivery, data, tenant, kind),
            "type": kind, "result": result}
    return {**body, "receipt_sha256": digest(body)}


def row(sha, timestamp, attempts, stored=None):
    status = "pending" if stored is None else "processed"
    return {"payload_sha256": sha, "timestamp": timestamp, "status": status, "attempts": attempts, "receipt": stored}


class WebhookDedup(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "ledger.sqlite"
        self.store = Store(self.path)
        self.addCleanup(lambda: self.store.close())
        self.calls = []
        self.outage = None
        self.dispatcher = Dispatcher(self.store, SECRETS, self.handle)

    def handle(self, verified):
        self.calls.append(verified.delivery_id)
        if isinstance(self.outage, Exception):
            raise self.outage
        return {"n": len(self.calls)} if self.outage is None else self.outage

    def rejects(self, headers, body, code, now=T0):
        before = len(self.calls)
        with self.assertRaises(Rejected) as caught:
            authenticate(headers, body, SECRETS, now)
        self.assertEqual((caught.exception.code, caught.exception.status), (code, ERRORS[code]))
        self.assertEqual(self.dispatcher.receive(headers, body, now), error(code))
        self.assertEqual(len(self.calls), before)

    def test_canonical_envelope_and_shared_contract_values(self):
        self.assertEqual(envelope.ERRORS, ERRORS)
        self.assertEqual((envelope.REPLAY_WINDOW_SECONDS, envelope.MAX_BODY_BYTES), (300, 65536))
        refused = Rejected("bad_signature")
        self.assertEqual((refused.code, refused.status), ("bad_signature", 401))
        data = {"é": [1, {"b": None}], "a": "雪\n", "n": 1.5}
        headers, body = request("Ord_7-x", data)
        padded = {"X-WEBHOOK-TENANT": " acme\t", "x-webhook-delivery": "Ord_7-x", "X-Webhook-Timestamp": f"\t{T0} ",
                  "x-Webhook-Signature": headers[SIGNATURE], "User_Agent": " sender/1 \t"}
        normal = {"x-webhook-tenant": "acme", "x-webhook-delivery": "Ord_7-x", "x-webhook-timestamp": str(T0),
                  "x-webhook-signature": headers[SIGNATURE], "user_agent": "sender/1"}
        self.assertEqual(verify.normalize_headers(padded), normal)
        self.assertEqual(verify.signature(SECRETS["acme"], "acme", "Ord_7-x", T0, body), headers[SIGNATURE])
        sha = payload_sha("Ord_7-x", data)
        got = authenticate(padded, body, SECRETS, T0 + 300)
        self.assertEqual((got.tenant_id, got.delivery_id, got.timestamp, got.event, got.payload_sha256),
                         ("acme", "Ord_7-x", T0, event("Ord_7-x", data), sha))
        self.assertIs(type(got.timestamp), int)
        self.assertEqual(envelope.payload_digest("acme", "Ord_7-x", event("Ord_7-x", data)), sha)
        self.assertEqual(envelope.digest(data), digest(data))
        self.assertEqual(envelope.parse_event(body, "Ord_7-x"), event("Ord_7-x", data))
        made = envelope.Envelope("acme", "Ord_7-x", T0, event("Ord_7-x", data), sha)
        self.assertEqual((made.tenant_id, made.timestamp, made.payload_sha256), ("acme", T0, sha))

        def respell(value):
            return json.dumps(dict(reversed(value.items())), indent=2, ensure_ascii=True) + "\n"

        again = authenticate(*request("Ord_7-x", data, timestamp=T0 + 9, dumps=respell), SECRETS, T0)
        self.assertEqual(again.payload_sha256, sha)
        for other in (request("Ord_7-x", {**data, "n": 1.25}), request("Ord_7-x", data, kind="invoice.void"),
                      request("Ord_7-x", data, tenant="globex"), request("Ord_8", data)):
            self.assertNotEqual(authenticate(*other, SECRETS, T0).payload_sha256, sha)

    def test_strict_header_normalization(self):
        headers, body = request()

        def swap(name, value, rename=None):
            return {**{key: text for key, text in headers.items() if key != name}, (rename or name): value}

        wide = str(T0).translate({48 + index: 0xFF10 + index for index in range(10)})
        cases = [
            list(headers.items()), None, *({key: text for key, text in headers.items() if key != name} for name in NAMES),
            {**headers, TENANT.lower(): "acme"}, {**headers, "Accept": "a", "ACCEPT": "a"},
            swap(TENANT, "acme", "X-Webhoo\u212a-Tenant"), {**headers, "X-Tr\u00e4ce": "1"},
            swap(TENANT, "acme", " X-Webhook-Tenant"), swap(TENANT, "acme", "X-Webhook-Tenant\t"),
            {**headers, "": "x"}, {**headers, "X Trace": "1"}, {**headers, "X-Count": 3}, {**headers, 7: "x"},
            swap(TENANT, "\u00a0acme"), swap(TENANT, "acme\n"), swap(TENANT, "acme\x0b"), swap(DELIVERY, "d-1\r"),
            swap(STAMP, f"{T0}\n"), swap(STAMP, f"0{T0}"), swap(STAMP, f"+{T0}"), swap(STAMP, "1_700_000_000"),
            swap(STAMP, wide), swap(STAMP, f"{T0}.0"), swap(SIGNATURE, "v1=" + headers[SIGNATURE][3:].upper()),
            swap(SIGNATURE, headers[SIGNATURE][3:]), swap(SIGNATURE, headers[SIGNATURE][:-1]),
            swap(SIGNATURE, headers[SIGNATURE] + "\n"), swap(SIGNATURE, "V1" + headers[SIGNATURE][2:]),
        ]
        for case in cases:
            with self.subTest(case=repr(case)):
                self.rejects(case, body, "malformed_request")
        invalid = (request(tenant="ACME", key=SECRETS["acme"]), request("d.1"), request("-d"), request("d" * 65),
                   request(""), request(tenant="a" * 33), request(timestamp=10**12), request(timestamp=0))
        for case in invalid:
            with self.subTest(case=repr(case[0])):
                self.rejects(*case, "malformed_request")
        base = len(request(data={"pad": ""})[1])
        fits, over = (request(data={"pad": "x" * (size - base)}) for size in (65536, 65537))
        self.assertEqual((len(fits[1]), len(over[1])), (65536, 65537))
        self.assertEqual(authenticate(*fits, SECRETS, T0).event["data"]["pad"], "x" * (65536 - base))
        for case in (over, (headers, body.decode("utf-8")), (headers, bytearray(body))):
            self.rejects(*case, "malformed_request")
        self.assertIsNone(self.store.record("acme", "d-1"))

    def test_signature_clock_boundary_and_check_order(self):
        headers, body = request()
        forged = [request(key=b"other-key"), request(key=b""), request(tenant="initech"), request(tenant="initech", key=b""),
                  request(tenant="globex", key=SECRETS["acme"]), (headers, body + b" "),
                  ({**headers, DELIVERY: "d-2"}, body), ({**headers, STAMP: str(T0 + 1)}, body)]
        for case in forged:
            with self.subTest(case=repr(case[0])):
                self.rejects(*case, "bad_signature")
        self.rejects(*request(body=b"not json", timestamp=T0 - 900, key=b"other-key"), "bad_signature")
        self.rejects(*request(body=b"not json", timestamp=T0 - 900), "stale_timestamp")
        self.rejects(*request(body=b"not json"), "invalid_envelope")
        for delta in (-300, -1, 0, 300):
            self.assertEqual(authenticate(*request(timestamp=T0 + delta), SECRETS, T0).timestamp, T0 + delta)
        for delta in (-301, 301, -86400, 86400):
            self.rejects(*request(timestamp=T0 + delta), "stale_timestamp")
        for now in (True, float(T0), str(T0), None):
            with self.assertRaises(ValueError):
                authenticate(headers, body, SECRETS, now)
        self.assertIsNone(self.store.record("acme", "d-1"))
        tree = ast.parse(Path(verify.__file__).read_text(encoding="utf-8"))
        called = {getattr(node.func, "attr", getattr(node.func, "id", None))
                  for node in ast.walk(tree) if isinstance(node, ast.Call)}
        self.assertIn("compare_digest", called)

    def test_envelope_strictness_after_authentication(self):
        good = event("d-1", {"a": 1})

        def spell(**members):
            return json.dumps({**good, **members}).encode("utf-8")

        text = json.dumps(good)
        bodies = [
            b"", b"[]", b"null", b'"d-1"', text.encode() + b" x", b"\xef\xbb\xbf" + text.encode(),
            text.encode("utf-16"), text.encode("utf-16-le"), b'{"id":"d-1","type":"invoice.paid","data":{"a":"\xe9"}}',
            b'{"id":"d-1","id":"d-1","type":"invoice.paid","data":{}}',
            b'{"id":"d-1","type":"invoice.paid","data":{"a":1,"a":1}}',
            b'{"id":"d-1","type":"invoice.paid","data":{"a":[{"b":1,"b":2}]}}',
            *(b'{"id":"d-1","type":"invoice.paid","data":{"a":%s}}' % token
              for token in (b"NaN", b"Infinity", b"-Infinity", b"1E400", b'"\\ud800"')),
            json.dumps({"id": "d-1", "type": "invoice.paid"}).encode(), spell(extra=1), spell(id="d-2"), spell(id=1),
            spell(type="Invoice.Paid"), spell(type=""), spell(type="invoice.paid\n"), spell(type="x" * 65),
            spell(type=5), spell(type="9lives"), spell(data=[]), spell(data=None), spell(data="x"),
        ]
        for body in bodies:
            with self.subTest(body=body[:72]):
                self.rejects(*request(body=body), "invalid_envelope")
                with self.assertRaises(Rejected):
                    envelope.parse_event(body, "d-1")
        self.assertIsNone(self.store.record("acme", "d-1"))
        rich = {"deep": [[{"k": [1, 2.5, "x", None, True]}]], "": "", "id": "other", "é": "\u2028"}
        self.assertEqual(self.dispatcher.receive(*request(data=rich, kind="x" * 64), T0),
                         (201, receipt("d-1", rich, {"n": 1}, kind="x" * 64)))

    def test_first_delivery_duplicate_and_conflict(self):
        data = {"amount": 5}
        first = receipt("d-1", data, {"n": 1})
        self.assertEqual(self.dispatcher.receive(*request(), T0), (201, first))
        self.assertEqual(self.store.record("acme", "d-1"), row(first["payload_sha256"], T0, 1, first))
        status, replay = self.dispatcher.receive(*request(), T0 + 1)
        self.assertEqual((status, replay), (200, first))
        replay["result"]["n"] = 99
        respelled = request(timestamp=T0 + 30, dumps=lambda value: json.dumps(value, indent=1, sort_keys=True))
        self.assertEqual(self.dispatcher.receive(*respelled, T0 + 31), (200, first))
        kept = row(first["payload_sha256"], T0 + 30, 1, first)
        self.assertEqual(self.store.record("acme", "d-1"), kept)
        for other in (request(data={"amount": 6}, timestamp=T0 + 60), request(kind="invoice.void"),
                      request(data={"amount": 5, "tip": None})):
            self.assertEqual(self.dispatcher.receive(*other, T0 + 60), error("payload_conflict"))
            self.assertEqual(self.store.record("acme", "d-1"), kept)
        other = receipt("d-1", data, {"n": 2}, tenant="globex")
        self.assertEqual(self.dispatcher.receive(*request(tenant="globex"), T0), (201, other))
        self.assertEqual(self.calls, ["d-1", "d-1"])
        self.store.close()
        self.store = Store(self.path)
        self.dispatcher = Dispatcher(self.store, SECRETS, self.handle)
        self.assertEqual(self.dispatcher.receive(*request(), T0), (200, first))
        self.assertEqual(self.store.record("acme", "d-1"), kept)
        self.assertEqual(self.store.record("globex", "d-1"), row(other["payload_sha256"], T0, 1, other))
        self.assertEqual(len(self.calls), 2)

    def test_pending_retries_are_bounded(self):
        sha = payload_sha("d-1", {"amount": 5})
        for attempts, outage in enumerate((RuntimeError("boom"), float("nan"), {"bad": {1, 2}}), 1):
            self.outage = outage
            self.assertEqual(self.dispatcher.receive(*request(), T0), error("handler_failed"))
            self.assertEqual(self.store.record("acme", "d-1"), row(sha, T0, attempts))
            self.assertEqual(self.dispatcher.receive(*request(data={"amount": 6}), T0), error("payload_conflict"))
        self.outage = None
        for _ in range(2):
            self.assertEqual(self.dispatcher.receive(*request(timestamp=T0 + 7), T0 + 7), error("attempts_exhausted"))
        self.assertEqual((self.store.record("acme", "d-1"), len(self.calls)), (row(sha, T0 + 7, 3), 3))
        self.outage = KeyError("once")
        self.assertEqual(self.dispatcher.receive(*request("d-2"), T0), error("handler_failed"))
        self.outage = None
        done = receipt("d-2", {"amount": 5}, {"n": 5})
        self.assertEqual(self.dispatcher.receive(*request("d-2"), T0 + 4), (201, done))
        self.assertEqual(self.dispatcher.receive(*request("d-2"), T0 + 5), (200, done))
        self.assertEqual(self.store.record("acme", "d-2"), row(done["payload_sha256"], T0, 2, done))
        self.assertEqual(len(self.calls), 5)

    def test_overlapping_redelivery_commits_exactly_one_receipt(self):
        headers, body = request("d-9")
        calls, nested = [], []

        def handler(verified):
            calls.append(len(calls) + 1)
            mine = calls[-1]
            if mine == 1:
                nested.append(dispatcher.receive(headers, body, T0 + 1))
            return {"call": mine}

        dispatcher = Dispatcher(self.store, SECRETS, handler)
        outer = dispatcher.receive(headers, body, T0)
        winner = receipt("d-9", {"amount": 5}, {"call": 2})
        sha = winner["payload_sha256"]
        self.assertEqual((nested, outer), ([(201, winner)], (200, winner)))
        self.assertEqual(self.store.record("acme", "d-9"), row(sha, T0, 2, winner))
        self.assertEqual(dispatcher.receive(headers, body, T0 + 2), (200, winner))
        self.assertEqual(calls, [1, 2])
        self.assertEqual(self.store.complete("acme", "d-9", sha, {"late": True}), (False, winner))
        for key in (("acme", "missing", sha), ("globex", "d-9", sha), ("acme", "d-9", "0" * 64)):
            with self.assertRaises(LookupError):
                self.store.complete(*key, {"late": True})
        self.assertEqual(self.store.record("acme", "d-9"), row(sha, T0, 2, winner))

    def test_shared_file_and_failed_sql_writes_stay_consistent(self):
        sha, stored, other = "ab" * 32, {"r": [1, "é"]}, Store(self.path)
        self.addCleanup(other.close)
        self.assertEqual(self.store.claim("acme", "c-1", sha, T0), ("new", None))
        self.assertEqual(other.claim("acme", "c-1", sha, T0 + 2), ("retry", None))
        self.assertEqual(other.complete("acme", "c-1", sha, stored), (True, stored))
        self.assertEqual(self.store.claim("acme", "c-1", sha, T0 + 1), ("duplicate", stored))
        self.assertEqual(self.store.record("acme", "c-1"), row(sha, T0 + 2, 2, stored))
        db = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(db.close)
        tables = [name for (name,) in db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        self.assertTrue(tables)
        for index, (table, op) in enumerate(itertools.product(tables, ("INSERT", "UPDATE", "DELETE"))):
            delivery, quoted = f"f-{index}", '"' + table.replace('"', '""') + '"'
            db.execute(f"CREATE TRIGGER verifier_fault BEFORE {op} ON {quoted} "
                       "BEGIN SELECT RAISE(ABORT, 'injected write failure'); END")
            try:
                for _ in range(2):
                    try:
                        self.assertIn(self.dispatcher.receive(*request(delivery), T0)[0], (200, 201))
                    except sqlite3.DatabaseError:
                        pass
            finally:
                db.execute("DROP TRIGGER verifier_fault")
            found, calls = self.store.record("acme", delivery), self.calls.count(delivery)
            self.assertEqual(calls, 0 if found is None else found["attempts"], (table, op))
            if found is not None:
                self.assertEqual(found["status"] == "processed", found["receipt"] is not None, (table, op))
            status, final = self.dispatcher.receive(*request(delivery), T0)
            self.assertIn(status, (200, 201), (table, op))
            self.assertEqual(final, receipt(delivery, {"amount": 5}, final["result"]))
            self.assertEqual(self.dispatcher.receive(*request(delivery), T0), (200, final))
            self.assertEqual(self.store.record("acme", delivery),
                             row(final["payload_sha256"], T0, self.calls.count(delivery), final))

    def test_retention_agrees_with_the_replay_window(self):
        for bad in (True, 299, 300.0, "300", None):
            with self.assertRaises(ValueError):
                Store(self.path, retention=bad)
        first, resigned = request("p-1"), request("p-1", timestamp=T0 + 200)
        done = receipt("p-1", {"amount": 5}, {"n": 1})
        self.assertEqual(self.dispatcher.receive(*first, T0), (201, done))
        self.assertEqual(self.dispatcher.receive(*resigned, T0 + 200), (200, done))
        self.assertEqual(self.store.prune(T0 + 300), 0)
        self.assertEqual(self.dispatcher.receive(*first, T0 + 300), (200, done))
        self.assertEqual(self.store.prune(T0 + 301), 0)
        self.assertEqual(self.dispatcher.receive(*first, T0 + 301), error("stale_timestamp"))
        self.assertEqual(self.store.prune(T0 + 500), 0)
        self.assertEqual(self.dispatcher.receive(*resigned, T0 + 500), (200, done))
        self.assertEqual(self.store.record("acme", "p-1"), row(done["payload_sha256"], T0 + 200, 1, done))
        self.assertEqual((self.store.prune(T0 + 501), self.store.record("acme", "p-1")), (1, None))
        self.assertEqual(self.dispatcher.receive(*resigned, T0 + 501), error("stale_timestamp"))
        self.assertEqual(self.calls, ["p-1"])
        self.outage = RuntimeError("down")
        self.assertEqual(self.dispatcher.receive(*request("p-2"), T0), error("handler_failed"))
        self.assertEqual(self.store.prune(T0 + 10**7), 0)
        self.assertEqual(self.store.record("acme", "p-2"), row(payload_sha("p-2", {"amount": 5}), T0, 1))
        slow, sha = Store(self.path.with_name("slow.sqlite"), retention=3600), "cd" * 32
        self.addCleanup(slow.close)
        self.assertEqual(slow.claim("acme", "s-1", sha, T0), ("new", None))
        self.assertEqual(slow.complete("acme", "s-1", sha, {}), (True, {}))
        self.assertEqual((slow.prune(T0 + 3600), slow.prune(T0 + 3601), slow.prune(T0 + 3602)), (0, 1, 0))
        for bad in (True, -1, 1.5, "0"):
            with self.assertRaises(ValueError):
                self.store.prune(bad)

    def test_store_validates_before_any_change(self):
        sha = "ef" * 32
        invalid = (("", "d", sha, T0), ("t", "", sha, T0), (1, "d", sha, T0), ("t", b"d", sha, T0),
                   ("t", "d", sha.upper(), T0), ("t", "d", sha[:-1], T0), ("t", "d", sha + "\n", T0),
                   ("t", "d", None, T0), ("t", "d", sha, True), ("t", "d", sha, -1), ("t", "d", sha, 1.0))
        for args in invalid:
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.store.claim(*args)
        self.assertIsNone(self.store.record("t", "d"))
        self.assertEqual(self.store.claim("t", "d", sha, 0), ("new", None))
        for bad in (["r"], None, {"x": float("inf")}, {"x": {1}}, {"x": "\ud800"}):
            with self.subTest(bad=repr(bad)), self.assertRaises(ValueError):
                self.store.complete("t", "d", sha, bad)
        with self.assertRaises(ValueError):
            self.store.complete("t", "d", "nope", {})
        self.assertEqual(self.store.record("t", "d"), row(sha, 0, 1))

    def test_seeded_adversarial_delivery_schedule(self):
        seen = set()
        for seed in (11, 29, 73):
            with self.subTest(seed=seed):
                seen |= self.run_schedule(seed)
        self.assertEqual(seen, {200, 201, 400, 401, 409, 422, 429, 500})

    def run_schedule(self, seed):
        rng = random.Random(seed)
        path = self.path.with_name(f"seed-{seed}.sqlite")
        store = Store(path)
        self.addCleanup(lambda: store.close())
        model, handled, plan, seen, now = {}, [], [False, 0], set(), T0

        def handler(verified):
            handled.append(verified.delivery_id)
            if plan[0]:
                raise RuntimeError("handler outage")
            return {"seq": len(handled), "type": verified.event["type"]}

        def expect(key, data, stamp):
            sha = payload_sha(key[1], data, key[0])
            found = model.setdefault(key, row(sha, stamp, 0))
            if found["payload_sha256"] != sha:
                return error("payload_conflict")
            found["timestamp"] = max(found["timestamp"], stamp)
            if found["status"] == "processed":
                return 200, found["receipt"]
            if found["attempts"] == 3:
                return error("attempts_exhausted")
            found["attempts"] += 1
            plan[1] += 1
            if plan[0]:
                return error("handler_failed")
            result = {"seq": len(handled) + 1, "type": "invoice.paid"}
            found.update(status="processed", receipt=receipt(key[1], data, result, key[0]))
            return 201, found["receipt"]

        def spell(value):
            return json.dumps(value, sort_keys=rng.random() < 0.5, indent=rng.choice((None, 1)),
                              ensure_ascii=rng.random() < 0.5)

        dispatcher = Dispatcher(store, SECRETS, handler)
        for step in range(240):
            now += rng.randrange(40)
            key = (rng.choice(sorted(SECRETS)), f"evt-{rng.randrange(5)}")
            data = {"variant": rng.randrange(5) == 0, "雪": [key[1], None]}
            stamp, plan[0] = now + rng.randrange(-300, 301), rng.random() < 0.35
            action = rng.choice(("deliver",) * 7 + ("forged", "stale", "garbled"))
            sender = {"tenant": key[0], "timestamp": stamp}
            if action == "forged":
                got, want = dispatcher.receive(*request(key[1], data, key=b"guess", **sender), now), error("bad_signature")
            elif action == "stale":
                sender["timestamp"] = now + rng.choice((-1, 1)) * (301 + rng.randrange(900))
                got, want = dispatcher.receive(*request(key[1], data, **sender), now), error("stale_timestamp")
            elif action == "garbled":
                body = b'{"id":"%s","type":"invoice.paid","data":{"a":1,"a":2}}' % key[1].encode("ascii")
                got, want = dispatcher.receive(*request(key[1], body=body, **sender), now), error("invalid_envelope")
            else:
                want = expect(key, data, stamp)
                got = dispatcher.receive(*request(key[1], data, dumps=spell, **sender), now)
            self.assertEqual(got, want, (seed, step, action))
            self.assertEqual(store.record(*key), model.get(key), (seed, step, action))
            seen.add(got[0])
            if step % 40 == 39:
                gone = [name for name, found in model.items()
                        if found["status"] == "processed" and found["timestamp"] + 300 < now]
                self.assertEqual(store.prune(now), len(gone), (seed, step))
                for name in gone:
                    del model[name]
        self.assertEqual(len(handled), plan[1])
        store.close()
        reopened = Store(path)
        self.addCleanup(reopened.close)
        for key, found in model.items():
            self.assertEqual(reopened.record(*key), found, (seed, key))
        return seen


if __name__ == "__main__":
    unittest.main()
''',
}

CONTENT = spec.TaskContent(
    name="webhook-idempotency-dedup",
    title="Verify signed webhooks and deduplicate deliveries with one committed receipt for each tenant delivery",
    seats=("seat-a", "seat-b"),
    modes=("team", "silent", "solo"),
    seed_files=SEED_FILES,
    role_paths={"seat-a": ("ingress/envelope.py", "ingress/verify.py"), "seat-b": ("ledger/store.py", "ledger/dispatch.py")},
    gold_files={"seat-a": INGRESS_GOLD, "seat-b": LEDGER_GOLD},
    hidden_files=HIDDEN_FILES,
    protected_prefixes=("tests/acceptance/",),
    checks=(spec.Check(name="dedup", argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p", "test_webhook_dedup.py")),),
    instructions=INSTRUCTIONS,
    contribution={"seat-a": ("push",), "seat-b": ("push",)},
    gates_py=GATES_PY,
    solve_py=SOLVE_PY,
    hub={"tasks": {"schemas": {"envelope-contract": ["sha256"], "dedup-store": ["sha256"]}}},
    expect={"contract_path": "ingress/envelope.py"},
)
