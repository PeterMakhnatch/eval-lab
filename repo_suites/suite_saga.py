from __future__ import annotations

from . import spec
from . import suite_saga_data as data
from . import suite_saga_handoff as handoff

HIDDEN_FILES = {
    "tests/acceptance/test_saga_compensation.py": r'''import random
import sys
import unittest
from collections import Counter, OrderedDict, deque
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import saga.checkout as checkout_module
from saga import contract
from saga.checkout import Checkout, OrderConflict, PaymentDeclined
from saga.contract import ContractError, Hold, Token, decode_token, encode_token, error_reply
from saga.inventory import Inventory

TOKEN_FIELD, KEY_FIELD, TOK = "reservation_token", "idempotency_key", "h1:1:a:o1"
ERRORS = {"malformed_request": 400, "malformed_token": 400, "unknown_hold": 404, "insufficient_stock": 409, "stale_token": 409,
          "already_confirmed": 409, "already_released": 409, "hold_expired": 410, "idempotency_conflict": 422}

class Text(str): pass
class Num(int): pass

BAD_NAME_TEXTS = ("", "A", "a b", "-a", "_a", "a" * 33, "a\n", "\u00e9", "a.b")
BAD_KEY_TEXTS = ("", "_k", ".k", "-k", "k k", "k" * 65, "k\n", "\u00e9", "k/1")
BAD_NAMES = (*BAD_NAME_TEXTS, 5, None, True, b"a", Text("a"))
BAD_KEYS = (*BAD_KEY_TEXTS, 5, None, True, b"k", Text("k"))
BAD_NUMBERS = (-1, True, 1.0, "1", None, Num(1))
BAD_TOKENS = (None, TOK, ("a", 1, "o1"), Token("A", 1, "o1"), Token("a", 0, "o1"), Token("a", True, "o1"),
              Token("a", 2**32, "o1"), Token("a", 1, "o" * 33), Token("a", 1.0, "o1"), Token(Text("a"), 1, "o1"))
MALFORMED = (
    "", "h1", "h1:1:a", "h2:1:a:b", "H1:1:a:b", "x:1:a:b", "h1:01:a:b", "h1:0:a:b", "h1:4294967296:a:b", "h1:+1:a:b",
    "h1:-1:a:b", "h1:1_0:a:b", "h1: 1:a:b", "h1:1 :a:b", "h1:1.0:a:b", "h1:\uff11:a:b", "h1::a:b", "h1:1:A:b", "h1:1:a:B",
    "h1:1::b", "h1:1:a:", "h1:1:a:b:c", " h1:1:a:b", "h1:1:a:b ", "h1:1:a:b\n", "h1:1:a:b\x00", "h1:1:" + "a" * 33 + ":b",
    "h1:1:a:" + "b" * 33, "h1;1;a;b", "h1:1:a-b:c:d",
)
RESERVE = {"op": "reserve", "order_id": "o1", "sku": "a", "quantity": 2, "ttl": 10, "now": 100}
CONFIRM = {"op": "confirm", TOKEN_FIELD: TOK, "now": 100}
RELEASE = {"op": "release", TOKEN_FIELD: TOK, KEY_FIELD: "k1", "now": 100}
PLACE = ("o1", "a", 2, 500)
PAID = "pay-o1:capture"
stocked = lambda: Inventory({"a": 5, "b": 3})
shape = lambda available, held, sold: {"available": available, "held": held, "sold": sold}
reserved = lambda text=TOK, quantity=2, status=201: (status, {TOKEN_FIELD: text, "quantity": quantity, "expires_at": 400})
confirmed = lambda text=TOK: (200, {TOKEN_FIELD: text, "state": "confirmed"})
released = lambda text=TOK: (200, {TOKEN_FIELD: text, "state": "released"})
refusal = lambda code, **details: (ERRORS[code], {"error": code, **details})
reserve_request = lambda now=100, quantity=2: {"op": "reserve", "order_id": "o1", "sku": "a", "quantity": quantity, "ttl": 300, "now": now}
confirm_request = lambda text=TOK, now=100: {"op": "confirm", TOKEN_FIELD: text, "now": now}
release_request = lambda text=TOK, now=100: {"op": "release", TOKEN_FIELD: text, KEY_FIELD: "o1:release", "now": now}
outcome = lambda status, reason, text, payment: {"order_id": "o1", "status": status, "reason": reason, "reservation_token": text, "payment_id": payment}

def refused(case, code, method, *args, **details):
    with case.assertRaises(ContractError) as caught:
        method(*args)
    error = caught.exception
    case.assertEqual((error.code, error.status, error.details), (code, ERRORS[code], details))

def invalid(case, cases):
    for method, args in cases:
        with case.subTest(method=method.__name__, args=args), case.assertRaises(ValueError):
            method(*args)

def call(inv, request):
    status, payload = inv.handle(request)
    assert type(payload) is dict
    return status, payload

class Faults:
    def __init__(self, plan=(), rng=None, rate=0.0):
        self.plan, self.rng, self.rate = deque(plan), rng, rate
    def next(self):
        if self.plan:
            return self.plan.popleft()
        return self.rng.choice(("drop", "lose")) if self.rng is not None and self.rng.random() < self.rate else "ok"

class Gateway:
    def __init__(self, log, faults, declined, after_capture):
        self.log, self.faults, self.declined, self.after_capture = log, faults, set(declined), after_capture
        self.open, self.closed, self.charges = {}, set(), []
    def begin(self, *entry):
        self.log.append(entry)
        fault = self.faults.next()
        if fault == "drop":
            raise TimeoutError("lost request")
        return fault
    def capture(self, key, amount):
        fault = self.begin("capture", key, amount)
        declined = key in self.declined or key in self.closed
        if not declined and key not in self.open:
            self.open[key] = (amount, "pay-" + key)
            self.charges.append(key)
        self.after_capture(key)
        if declined:
            raise PaymentDeclined(key)
        if fault == "lose":
            raise TimeoutError("lost reply")
        return self.open[key][1]
    def refund(self, key):
        fault = self.begin("refund", key)
        self.open.pop(key, None)
        self.closed.add(key)
        if fault == "lose":
            raise TimeoutError("lost reply")

class Rig:
    def __init__(self, replies=None, wire_plan=(), pay_plan=(), declined=(), slow=(), tick=0, stock=None, rng=None, rate=0.0):
        self.log, self.requests, self.slow, self.now, self.tick = [], [], set(slow), 100, tick
        self.replies, self.inventory = deque(replies or ()), Inventory(stock or {"a": 5, "b": 3})
        self.scripted = replies is not None
        self.wire_faults, self.pay_faults = Faults(wire_plan, rng, rate), Faults(pay_plan, rng, rate)
        self.gateway = Gateway(self.log, self.pay_faults, declined, self.slow_down)
        self.checkout = Checkout(self.transport, self.gateway, self.clock)
    def clock(self):
        value, self.now = self.now, self.now + self.tick
        return value
    def slow_down(self, key):
        self.now += 400 if key in self.slow else 0
    def transport(self, request):
        self.requests.append(dict(request))
        self.log.append(("send", dict(request)))
        fault = self.wire_faults.next()
        if fault == "drop":
            raise TimeoutError("lost request")
        reply = self.replies.popleft() if self.scripted else self.inventory.handle(dict(request))
        if isinstance(reply, BaseException):
            raise reply
        if fault == "lose":
            raise TimeoutError("lost reply")
        return reply
    def place(self, *values):
        return self.checkout.place(*(values or PLACE))
    def ops(self):
        return [request["op"] for request in self.requests]
    def kinds(self):
        return [entry[0] for entry in self.log]

class Contract(unittest.TestCase):
    def test_published_contract(self):
        self.assertEqual((contract.TOKEN_FIELD, contract.KEY_FIELD), (TOKEN_FIELD, KEY_FIELD))
        self.assertEqual((contract.MAX_QUANTITY, contract.MAX_TTL_SECONDS, contract.MAX_VERSION), (1000, 3600, 2**32 - 1))
        self.assertEqual(contract.ERRORS, ERRORS)
        self.assertEqual((Token._fields, Hold._fields), (("sku", "version", "order_id"), ("token", "quantity", "expires_at")))
        for text in ("a", "0", "z9_-x", "a" * 32, "9a"):
            self.assertIsNotNone(contract.NAME.fullmatch(text), text)
        for text in ("k", "K1", "o1:release", "a.b_c-d:e", "9", "K" + "x" * 63):
            self.assertIsNotNone(contract.KEY.fullmatch(text), text)
        for pattern, texts in ((contract.NAME, BAD_NAME_TEXTS), (contract.KEY, BAD_KEY_TEXTS)):
            for text in texts:
                self.assertIsNone(pattern.fullmatch(text), text)
    def test_contract_error_and_replies(self):
        error = ContractError("stale_token", current_version=3)
        self.assertIsInstance(error, Exception)
        self.assertEqual((error.code, error.status, error.details), ("stale_token", 409, {"current_version": 3}))
        for code, status in ERRORS.items():
            bare = ContractError(code)
            self.assertEqual((bare.code, bare.status, bare.details), (code, status, {}))
            self.assertEqual(tuple(error_reply(code)), (status, {"error": code}))
        self.assertEqual(tuple(error_reply("stale_token", current_version=3)), (409, {"error": "stale_token", "current_version": 3}))
        self.assertEqual(tuple(error_reply("insufficient_stock", available=0)), (409, {"error": "insufficient_stock", "available": 0}))
    def test_token_codec(self):
        item = Token("widget", 7, "ord-1")
        self.assertEqual(encode_token(item), "h1:7:widget:ord-1")
        self.assertEqual(decode_token("h1:7:widget:ord-1"), item)
        self.assertIs(type(decode_token("h1:7:widget:ord-1")), Token)
        widest = Token("s" * 32, 2**32 - 1, "o_-" + "9" * 29)
        self.assertEqual(decode_token(encode_token(widest)), widest)
        self.assertEqual((encode_token(Token("a", 2**32 - 1, "b")), encode_token(Token("0", 10, "0"))), ("h1:4294967295:a:b", "h1:10:0:0"))
        for bad in (*MALFORMED, None, 5, True, b"h1:1:a:b", ["h1:1:a:b"], Token("a", 1, "b"), Text("h1:1:a:b")):
            with self.subTest(text=bad), self.assertRaises(ContractError) as caught:
                decode_token(bad)
            self.assertEqual((caught.exception.code, caught.exception.status), ("malformed_token", 400))
        refusals = (Token("A", 1, "b"), Token("a", 1, "B"), Token("a", 0, "b"), Token("a", -1, "b"), Token("a", 2**32, "b"),
                    Token("a", True, "b"), Token("a", "1", "b"), Token("a", 1.0, "b"), Token("a", Num(1), "b"), Token("", 1, "b"),
                    Token("a", 1, ""), Token("a" * 33, 1, "b"), Token("a", 1, "b" * 33), Token(None, 1, "b"), Token("a", 1, 5),
                    Token(b"a", 1, "b"), Token(Text("a"), 1, "b"), Token("a", 1, Text("b")), Token("a\n", 1, "b"), Token("a:b", 1, "c"))
        invalid(self, [(encode_token, (bad,)) for bad in refusals])

class InventoryHolds(unittest.TestCase):
    def test_grants_and_bounded_stock(self):
        inv = stocked()
        created, hold = inv.reserve("o1", "a", 2, 100, 10)
        self.assertEqual((created, hold, type(hold), type(hold.token)), (True, Hold(Token("a", 1, "o1"), 2, 110), Hold, Token))
        self.assertEqual(inv.reserve("o2", "a", 3, 100, 10), (True, Hold(Token("a", 2, "o2"), 3, 110)))
        self.assertEqual(inv.reserve("p1", "b", 1, 100, 20), (True, Hold(Token("b", 1, "p1"), 1, 120)))
        self.assertEqual(inv.levels(100), {"a": shape(0, 5, 0), "b": shape(2, 1, 0)})
        refused(self, "insufficient_stock", inv.reserve, "o3", "a", 1, 100, 10, available=0)
        refused(self, "insufficient_stock", inv.reserve, "o4", "b", 3, 100, 10, available=2)
        refused(self, "insufficient_stock", inv.reserve, "o5", "zz", 1, 100, 10, available=0)
        refused(self, "insufficient_stock", Inventory({"z": 0}).reserve, "o1", "z", 1, 0, 5, available=0)
        self.assertEqual(inv.levels(100), {"a": shape(0, 5, 0), "b": shape(2, 1, 0)})
        self.assertEqual(inv.reserve("o4", "b", 2, 100, 10), (True, Hold(Token("b", 2, "o4"), 2, 110)))
    def test_repeated_reserve_and_order_binding(self):
        inv = stocked()
        _, first = inv.reserve("o1", "a", 2, 100, 10)
        inv.reserve("o9", "a", 3, 100, 10)
        self.assertEqual(inv.reserve("o1", "a", 2, 105, 50), (False, first))
        for sku, quantity in (("a", 3), ("b", 2), ("a", 1)):
            refused(self, "idempotency_conflict", inv.reserve, "o1", sku, quantity, 106, 10)
        self.assertIs(inv.confirm(first.token, 106), True)
        self.assertEqual(inv.reserve("o1", "a", 2, 500, 10), (False, first))
        self.assertEqual(inv.levels(500)["a"], shape(3, 0, 2))
        refused(self, "idempotency_conflict", inv.reserve, "o9", "a", 2, 500, 10)
    def test_expiry_clock_and_versions(self):
        inv = stocked()
        inv.reserve("o1", "a", 5, 100, 10)
        self.assertEqual((inv.levels(109)["a"], inv.levels(110)["a"]), (shape(0, 5, 0), shape(5, 0, 0)))
        self.assertEqual(inv.reserve("o1", "a", 5, 110, 10), (True, Hold(Token("a", 2, "o1"), 5, 120)))
        inv.levels(50)
        self.assertEqual(inv.reserve("o2", "b", 1, 5, 10), (True, Hold(Token("b", 1, "o2"), 1, 120)))
        self.assertIs(inv.release(Token("a", 2, "o1"), "k1", 100), True)
        self.assertEqual(inv.reserve("o1", "a", 5, 100, 10), (True, Hold(Token("a", 3, "o1"), 5, 120)))
        inv.levels(300)
        refused(self, "hold_expired", inv.confirm, Token("a", 3, "o1"), 100)
        refused(self, "hold_expired", inv.release, Token("b", 1, "o2"), "k", 100)

class InventoryStateMachine(unittest.TestCase):
    def test_confirm_release_and_returned_stock(self):
        inv = stocked()
        t1, t2, t3 = (inv.reserve(name, "a", size, 100, 100)[1].token for name, size in (("o1", 2), ("o2", 2), ("o3", 1)))
        self.assertEqual((inv.confirm(t1, 101), inv.confirm(t1, 102)), (True, False))
        self.assertEqual(inv.levels(102)["a"], shape(0, 3, 2))
        refused(self, "already_confirmed", inv.release, t1, "k1", 103)
        self.assertIs(inv.release(t2, "k2", 103), True)
        self.assertEqual(inv.levels(103)["a"], shape(2, 1, 2))
        self.assertIs(inv.release(t2, "k2", 104), False)
        refused(self, "already_released", inv.release, t2, "k3", 104)
        refused(self, "already_released", inv.confirm, t2, 104)
        self.assertEqual(inv.levels(104)["a"], shape(2, 1, 2))
        self.assertEqual(inv.reserve("o4", "a", 2, 105, 10)[0], True)
        refused(self, "insufficient_stock", inv.reserve, "o5", "a", 1, 105, 10, available=0)
        self.assertIs(inv.release(t3, "k4", 106), True)
        self.assertEqual((inv.release(t3, "k4", 500), inv.confirm(t1, 500)), (False, False))
        refused(self, "already_confirmed", inv.release, t1, "k1", 500)
        self.assertEqual(inv.levels(500)["a"], shape(3, 0, 2))
    def test_expired_holds_refuse_confirm_and_release(self):
        inv = stocked()
        t1, t2 = (inv.reserve(name, "a", 2, 100, ttl)[1].token for name, ttl in (("o1", 10), ("o2", 20)))
        refused(self, "hold_expired", inv.release, t1, "k", 110)
        refused(self, "hold_expired", inv.confirm, t2, 120)
        refused(self, "hold_expired", inv.confirm, t1, 400)
        refused(self, "hold_expired", inv.release, t2, "k", 400)
        self.assertEqual(inv.levels(400)["a"], shape(5, 0, 0))
        self.assertEqual(inv.reserve("o3", "a", 5, 401, 10)[0], True)
        self.assertEqual(inv.levels(401)["a"], shape(0, 5, 0))
        self.assertIs(inv.confirm(inv.reserve("o4", "b", 1, 500, 10)[1].token, 509), True)
    def test_unknown_and_stale_tokens(self):
        inv = stocked()
        inv.reserve("o1", "a", 2, 100, 10)
        for bad in (Token("a", 1, "ghost"), Token("b", 1, "o1"), Token("a", 2, "o1"), Token("a", 9, "o1")):
            refused(self, "unknown_hold", inv.confirm, bad, 101)
            refused(self, "unknown_hold", inv.release, bad, "k", 101)
        self.assertEqual(inv.levels(101)["a"], shape(3, 2, 0))
        old, new = Token("a", 1, "o1"), inv.reserve("o1", "a", 2, 200, 10)[1].token
        self.assertEqual(new, Token("a", 2, "o1"))
        refused(self, "unknown_hold", inv.confirm, Token("b", 1, "o1"), 201)
        refused(self, "stale_token", inv.confirm, old, 201, current_version=2)
        refused(self, "stale_token", inv.release, old, "k", 201, current_version=2)
        self.assertEqual(inv.levels(201)["a"], shape(3, 2, 0))
        self.assertIs(inv.confirm(new, 202), True)
        refused(self, "stale_token", inv.release, old, "o1:release", 203, current_version=2)

class InventoryValidation(unittest.TestCase):
    def test_invalid_arguments_change_nothing(self):
        inv = stocked()
        token = inv.reserve("o1", "a", 2, 100, 10)[1].token
        cases = [(inv.reserve, ("o9", "a", bad, 500, 10)) for bad in (0, 1001, *BAD_NUMBERS)]
        cases += [(inv.reserve, ("o9", "a", 1, 500, bad)) for bad in (0, 3601, *BAD_NUMBERS)]
        for bad in BAD_NAMES:
            cases += [(inv.reserve, (bad, "a", 1, 500, 10)), (inv.reserve, ("o9", bad, 1, 500, 10))]
        for bad in BAD_NUMBERS:
            cases += [(inv.reserve, ("o9", "a", 1, bad, 10)), (inv.confirm, (token, bad)), (inv.release, (token, "k", bad)), (inv.levels, (bad,))]
        for bad in BAD_TOKENS:
            cases += [(inv.confirm, (bad, 500)), (inv.release, (bad, "k", 500))]
        cases += [(inv.release, (token, bad, 500)) for bad in BAD_KEYS]
        invalid(self, cases)
        self.assertEqual(inv.levels(105)["a"], shape(3, 2, 0))
        self.assertEqual(inv.reserve("o9", "a", 3, 105, 10)[1].token, Token("a", 2, "o9"))
    def test_boundaries_stock_validation_and_detached_levels(self):
        inv = Inventory({"a": 1000})
        _, hold = inv.reserve("o1", "a", 1000, 0, 3600)
        key = "K" + "x" * 63
        self.assertEqual((hold.expires_at, inv.release(hold.token, key, 0), inv.release(hold.token, key, 1)), (3600, True, False))
        self.assertEqual(inv.reserve("o1", "a", 1000, 2, 1)[1], Hold(Token("a", 2, "o1"), 1000, 3))
        stock = {"a": 2, "b": 0}
        inv = Inventory(stock)
        stock["a"], stock["c"] = 9, 1
        levels = inv.levels(0)
        levels["a"]["available"], levels["c"] = 0, {}
        self.assertEqual(inv.levels(0), {"a": shape(2, 0, 0), "b": shape(0, 0, 0)})
        self.assertEqual(Inventory({}).levels(0), {})
        bad_stocks = (None, [], [("a", 1)], "a", 5, {"A": 1}, {"": 1}, {"a b": 1}, {"a": -1}, {"a": True}, {"a": 1.0}, {"a": "1"},
                      {"a": None}, {1: 1}, {"a": 1, "B": 2}, {Text("a"): 1}, {"a": Num(1)}, OrderedDict(a=1))
        invalid(self, [(Inventory, (bad,)) for bad in bad_stocks])

class WireForm(unittest.TestCase):
    def test_success_and_refusal_replies(self):
        inv = stocked()
        body = {TOKEN_FIELD: TOK, "quantity": 2, "expires_at": 110}
        self.assertEqual(call(inv, RESERVE), (201, body))
        self.assertEqual(call(inv, {**RESERVE, "now": 101, "ttl": 50}), (200, body))
        done = {TOKEN_FIELD: TOK, "state": "confirmed"}
        self.assertEqual((call(inv, {**CONFIRM, "now": 102}), call(inv, CONFIRM)), ((200, done), (200, done)))
        body = {TOKEN_FIELD: "h1:2:a:o2", "quantity": 3, "expires_at": 113}
        self.assertEqual(call(inv, {**RESERVE, "order_id": "o2", "quantity": 3, "now": 103}), (201, body))
        self.assertEqual(call(inv, {**RESERVE, "order_id": "o3", "quantity": 1, "now": 104}), (409, {"error": "insufficient_stock", "available": 0}))
        self.assertEqual(call(inv, {**RESERVE, "quantity": 3, "now": 104}), (422, {"error": "idempotency_conflict"}))
        self.assertEqual(call(inv, RELEASE), (409, {"error": "already_confirmed"}))
        second = {**RELEASE, TOKEN_FIELD: "h1:2:a:o2", "now": 105}
        freed = {TOKEN_FIELD: "h1:2:a:o2", "state": "released"}
        self.assertEqual((call(inv, second), call(inv, second)), ((200, freed), (200, freed)))
        self.assertEqual(call(inv, {**second, KEY_FIELD: "k2"}), (409, {"error": "already_released"}))
        self.assertEqual(call(inv, {**CONFIRM, TOKEN_FIELD: "h1:2:a:o2"}), (409, {"error": "already_released"}))
        self.assertEqual(call(inv, {**CONFIRM, TOKEN_FIELD: "h1:1:a:ghost"}), (404, {"error": "unknown_hold"}))
        call(inv, {**RESERVE, "order_id": "o4", "quantity": 3, "now": 106})
        old = {TOKEN_FIELD: "h1:3:a:o4"}
        self.assertEqual(call(inv, {"op": "confirm", **old, "now": 116}), (410, {"error": "hold_expired"}))
        self.assertEqual(call(inv, {"op": "release", **old, KEY_FIELD: "k", "now": 116}), (410, {"error": "hold_expired"}))
        self.assertEqual(call(inv, {**RESERVE, "order_id": "o4", "quantity": 3, "now": 120})[1][TOKEN_FIELD], "h1:4:a:o4")
        stale = (409, {"error": "stale_token", "current_version": 4})
        self.assertEqual(call(inv, {"op": "confirm", **old, "now": 121}), stale)
        self.assertEqual(call(inv, {"op": "release", **old, KEY_FIELD: "k", "now": 121}), stale)
    def test_malformed_requests_change_nothing(self):
        inv = stocked()
        inv.reserve("o1", "a", 2, 100, 10)
        bases = tuple({**base, "now": 1000} for base in (RESERVE, CONFIRM, RELEASE))
        requests = [None, [], (), "reserve", 5, [("op", "confirm")], {}, {"op": None}, {"op": "cancel"}, {"op": 5}, {**bases[0], "op": "Reserve"},
                    {**bases[0], "op": "confirm"}, {**bases[1], "op": "release"}, {**bases[2], "op": "confirm"}, {**bases[2], "op": "reserve"}]
        for base in bases:
            requests += [{key: value for key, value in base.items() if key != member} for member in base] + [{**base, "extra": 1}]
        edits = (("order_id", "Bad"), ("order_id", 5), ("sku", "A"), ("sku", None), ("quantity", 0), ("quantity", 1001), ("quantity", True),
                 ("quantity", "2"), ("ttl", 0), ("ttl", 3601), ("ttl", 1.5), ("now", -1), ("now", True), ("now", None))
        requests += [{**bases[0], key: value} for key, value in edits]
        for base in bases[1:]:
            requests += [{**base, TOKEN_FIELD: bad} for bad in (None, 5, b"h1:1:a:o1", Token("a", 1, "o1"))]
            requests += [{**base, "now": bad} for bad in (-1, True, 1.0, "1", None)]
        requests += [{**bases[2], KEY_FIELD: bad} for bad in ("", "bad key", 5, None, Text("k"))]
        junk = {TOKEN_FIELD: "junk"}
        requests += [{"op": "confirm", **junk, "now": -1}, {"op": "confirm", **junk, "now": 5, "extra": 1}, {"op": "confirm", **junk},
                     {"op": "release", **junk, KEY_FIELD: "", "now": 5}, {"op": "release", **junk, "now": 5}]
        for request in requests:
            with self.subTest(request=request):
                self.assertEqual(call(inv, request), (400, {"error": "malformed_request"}))
        for text in MALFORMED:
            for base in bases[1:]:
                with self.subTest(text=text):
                    self.assertEqual(call(inv, {**base, TOKEN_FIELD: text}), (400, {"error": "malformed_token"}))
        self.assertEqual(inv.levels(105)["a"], shape(3, 2, 0))
        self.assertEqual(call(inv, {**CONFIRM, "now": 105}), (200, {TOKEN_FIELD: TOK, "state": "confirmed"}))

class CheckoutScripted(unittest.TestCase):
    def failing(self, replies, error, last, **options):
        rig = Rig(replies, **options)
        with self.assertRaises(error) as caught:
            rig.place()
        self.assertIsNone(rig.checkout.outcome("o1"))
        if error is ContractError:
            self.assertEqual((caught.exception.code, caught.exception.status), (last, ERRORS[last]))
        return rig
    def test_constants_and_happy_path(self):
        self.assertEqual((checkout_module.MAX_ATTEMPTS, checkout_module.HOLD_TTL_SECONDS), (3, 300))
        self.assertTrue(issubclass(OrderConflict, Exception) and issubclass(PaymentDeclined, Exception))
        rig = Rig([reserved("h1:4:a:o1"), confirmed("h1:4:a:o1")], tick=1)
        result = rig.place()
        self.assertEqual((result, type(result)), (outcome("completed", None, "h1:4:a:o1", PAID), dict))
        self.assertEqual(rig.log, [("send", reserve_request(100)), ("capture", "o1:capture", 500), ("send", confirm_request("h1:4:a:o1", 101))])
        self.assertEqual(rig.checkout.outcome("o1"), result)
        self.assertIsNone(rig.checkout.outcome("o2"))
    def test_lost_remote_calls_repeat_the_same_call(self):
        rig = Rig([TimeoutError(), TimeoutError(), reserved(), TimeoutError(), confirmed()], pay_plan=["drop", "lose"], tick=1)
        self.assertEqual(rig.place()["status"], "completed")
        self.assertEqual(rig.log, [("send", reserve_request(100)), ("send", reserve_request(101)), ("send", reserve_request(102)),
                                   ("capture", "o1:capture", 500), ("capture", "o1:capture", 500), ("capture", "o1:capture", 500),
                                   ("send", confirm_request(TOK, 103)), ("send", confirm_request(TOK, 104))])
        self.assertEqual(rig.gateway.charges, ["o1:capture"])
    def test_last_attempt_propagates_and_nothing_is_recorded(self):
        rig = self.failing([TimeoutError()] * 3, TimeoutError, None)
        self.assertEqual(rig.ops(), ["reserve"] * 3)
        rig.replies.extend([reserved(), confirmed()])
        self.assertEqual(rig.place()["status"], "completed")
        self.assertEqual(rig.requests[3:], [reserve_request(100), confirm_request()])
        rig = self.failing([reserved()] + [TimeoutError()] * 3, TimeoutError, None)
        self.assertEqual(rig.log[1:], [("capture", "o1:capture", 500)] + [("send", confirm_request())] * 3)
        rig = self.failing([reserved()] + [TimeoutError()] * 3, TimeoutError, None, declined=["o1:capture"])
        self.assertEqual(rig.ops(), ["reserve"] + ["release"] * 3)
        rig = self.failing([reserved()], TimeoutError, None, pay_plan=["drop"] * 6)
        self.assertEqual(rig.kinds(), ["send"] + ["capture"] * 3 + ["refund"] * 3)
    def test_refusals_and_replies_outside_the_steps(self):
        for code, details in (("idempotency_conflict", {}), ("malformed_request", {}), ("unknown_hold", {}), ("hold_expired", {})):
            self.failing([refusal(code, **details)], ContractError, code)
        for code, details in (("already_released", {}), ("unknown_hold", {}), ("stale_token", {"current_version": 2}), ("insufficient_stock", {"available": 0})):
            rig = self.failing([reserved(), refusal(code, **details)], ContractError, code)
            self.assertEqual((rig.ops(), rig.kinds().count("refund")), (["reserve", "confirm"], 0))
        for code in ("already_confirmed", "stale_token", "unknown_hold", "already_released"):
            rig = self.failing([reserved(), refusal(code, **({"current_version": 2} if code == "stale_token" else {}))], ContractError, code, declined=["o1:capture"])
            self.assertEqual(rig.ops(), ["reserve", "release"])
        odd = ((500, {"error": "boom"}), (204, "text"), (204, None), (202, reserved()[1]), (400, {}), (409, {"error": "mystery"}), (409, {"error": 5}),
               (404, {"error": "insufficient_stock", "available": 0}))
        for reply in odd:
            self.assertEqual(self.failing([reply], RuntimeError, None).ops(), ["reserve"])
            self.assertEqual(self.failing([reserved(), reply], RuntimeError, None).ops(), ["reserve", "confirm"])
            self.assertEqual(self.failing([reserved(), reply], RuntimeError, None, declined=["o1:capture"]).ops(), ["reserve", "release"])
        for reply in ((201, confirmed()[1]), (201, released()[1])):
            self.assertEqual(self.failing([reserved(), reply], RuntimeError, None).ops(), ["reserve", "confirm"])
        self.assertEqual(self.failing([reserved(), (201, released()[1])], RuntimeError, None, declined=["o1:capture"]).ops(), ["reserve", "release"])
        self.assertEqual(Rig([reserved(status=200), confirmed()]).place()["status"], "completed")
    def test_rejected_and_payment_declined(self):
        rig = Rig([refusal("insufficient_stock", available=1)])
        self.assertEqual(rig.place(), outcome("rejected", "insufficient_stock", None, None))
        self.assertEqual(rig.log, [("send", reserve_request())])
        rig = Rig([reserved(), released()], declined=["o1:capture"])
        result = rig.place()
        self.assertEqual(result, outcome("compensated", "payment_declined", TOK, None))
        self.assertEqual(rig.log, [("send", reserve_request()), ("capture", "o1:capture", 500), ("send", release_request())])
        self.assertEqual(Rig([reserved(), refusal("hold_expired")], declined=["o1:capture"]).place(), result)
    def test_rejection_refunds_only_after_an_unfinished_capture(self):
        rig = self.failing([reserved()] + [TimeoutError()] * 3, TimeoutError, None)
        rig.replies.append(refusal("insufficient_stock", available=0))
        self.assertEqual(rig.place(), outcome("rejected", "insufficient_stock", None, None))
        self.assertEqual((rig.log[-2:], rig.gateway.open), ([("send", reserve_request()), ("refund", "o1:capture")], {}))
        rig = self.failing([reserved()] + [TimeoutError()] * 3, TimeoutError, None, declined=["o1:capture"])
        rig.replies.append(refusal("insufficient_stock", available=0))
        self.assertEqual((rig.place()["status"], rig.kinds()[-2:]), ("rejected", ["send", "refund"]))
    def test_payment_timeout_refunds_then_releases(self):
        rig = Rig([reserved("h1:3:a:o1"), released("h1:3:a:o1")], pay_plan=["lose"] * 3)
        self.assertEqual(rig.place(), outcome("compensated", "payment_timeout", "h1:3:a:o1", None))
        self.assertEqual(rig.log, [("send", reserve_request()), ("capture", "o1:capture", 500), ("capture", "o1:capture", 500),
                                   ("capture", "o1:capture", 500), ("refund", "o1:capture"), ("send", release_request("h1:3:a:o1"))])
        self.assertEqual(rig.gateway.open, {})
        rig = Rig([reserved(), TimeoutError(), released()], pay_plan=["drop"] * 4)
        self.assertEqual(rig.place()["reason"], "payment_timeout")
        self.assertEqual(rig.kinds(), ["send", "capture", "capture", "capture", "refund", "refund", "send", "send"])
    def test_recorded_outcome_is_returned_detached_without_remote_calls(self):
        scripts = (([reserved(), confirmed()], ()), ([reserved(), released()], ["o1:capture"]), ([refusal("insufficient_stock", available=0)], ()))
        for replies, declined in scripts:
            rig = Rig(replies, declined=declined)
            first = rig.place()
            expected, before = dict(first), len(rig.log)
            first["status"] = "changed"
            again = rig.place()
            self.assertEqual((again, len(rig.log)), (expected, before))
            again["payment_id"] = "changed"
            rig.checkout.outcome("o1")["reason"] = "changed"
            self.assertEqual((rig.checkout.outcome("o1"), rig.place(), len(rig.log)), (expected, expected, before))
    def test_order_conflict_and_validation(self):
        rig = self.failing([TimeoutError()] * 3, TimeoutError, None)
        for values in (("o1", "b", 2, 500), ("o1", "a", 3, 500), ("o1", "a", 2, 501)):
            with self.subTest(values=values), self.assertRaises(OrderConflict):
                rig.place(*values)
        self.assertEqual(len(rig.requests), 3)
        rig.replies.extend([reserved(), confirmed()])
        self.assertEqual(rig.place()["status"], "completed")
        before = len(rig.log)
        with self.assertRaises(OrderConflict):
            rig.place("o1", "a", 2, 1)
        cases = [(bad, "a", 1, 5) for bad in BAD_NAMES] + [("o2", bad, 1, 5) for bad in BAD_NAMES]
        cases += [("o2", "a", bad, 5) for bad in (0, 1001, *BAD_NUMBERS)]
        cases += [("o2", "a", 1, bad) for bad in (0, 10**9 + 1, -1, True, 1.0, "5", None, Num(5))]
        invalid(self, [(rig.place, values) for values in cases])
        self.assertEqual(len(rig.log), before)
        rig.replies.extend([reserved(quantity=1000), confirmed()])
        self.assertEqual(rig.place("o2", "a", 1000, 10**9)["status"], "completed")
        self.assertEqual((rig.requests[-2], rig.log[-2]), ({**reserve_request(quantity=1000), "order_id": "o2"}, ("capture", "o2:capture", 10**9)))
class CheckoutLive(unittest.TestCase):
    def test_lost_replies_never_double_charge_or_hold(self):
        rig = Rig(wire_plan=["lose", "ok", "lose"], pay_plan=["lose"])
        self.assertEqual(rig.place(), outcome("completed", None, TOK, PAID))
        self.assertEqual(rig.ops(), ["reserve", "reserve", "confirm", "confirm"])
        self.assertEqual((rig.gateway.charges, rig.gateway.open), (["o1:capture"], {"o1:capture": (500, PAID)}))
        self.assertEqual(rig.inventory.levels(100)["a"], shape(3, 0, 2))
        self.assertEqual(rig.inventory.reserve("o2", "a", 1, 100, 10)[1].token, Token("a", 2, "o2"))
    def test_declined_and_unknown_payments_leave_no_hold(self):
        rig = Rig(declined=["o1:capture"], wire_plan=["ok", "lose"])
        self.assertEqual(rig.place(), outcome("compensated", "payment_declined", TOK, None))
        self.assertEqual((rig.ops(), rig.gateway.charges, rig.gateway.open), (["reserve", "release", "release"], [], {}))
        self.assertEqual(rig.inventory.levels(100)["a"], shape(5, 0, 0))
        rig = Rig(pay_plan=["lose"] * 3, wire_plan=["ok", "lose"])
        self.assertEqual(rig.place(), outcome("compensated", "payment_timeout", TOK, None))
        self.assertEqual((rig.ops(), rig.gateway.charges, rig.gateway.open), (["reserve", "release", "release"], ["o1:capture"], {}))
        self.assertEqual(rig.inventory.levels(100)["a"], shape(5, 0, 0))
    def test_hold_expiring_before_confirm_is_refunded_only(self):
        rig = Rig(slow=["o1:capture"])
        self.assertEqual(rig.place(), outcome("compensated", "hold_expired", TOK, None))
        self.assertEqual((rig.ops(), rig.gateway.charges, rig.gateway.open), (["reserve", "confirm"], ["o1:capture"], {}))
        self.assertEqual(rig.inventory.levels(500)["a"], shape(5, 0, 0))
        rig = Rig(slow=["o1:capture"], declined=["o1:capture"])
        self.assertEqual(rig.place(), outcome("compensated", "payment_declined", TOK, None))
        self.assertEqual((rig.ops(), rig.inventory.levels(500)["a"]), (["reserve", "release"], shape(5, 0, 0)))
    def test_resume_after_expiry_charges_once_and_holds_once(self):
        rig = Rig(wire_plan=["ok", "drop", "drop", "drop"])
        with self.assertRaises(TimeoutError):
            rig.place()
        rig.now = 400
        self.assertEqual(rig.place(), outcome("completed", None, "h1:2:a:o1", PAID))
        self.assertEqual((rig.gateway.charges, rig.inventory.levels(400)["a"]), (["o1:capture"], shape(3, 0, 2)))
    def test_rejection_after_an_unfinished_capture_leaves_no_charge(self):
        rig = Rig(wire_plan=["ok", "drop", "drop", "drop"], stock={"a": 2})
        with self.assertRaises(TimeoutError):
            rig.place()
        self.assertEqual(rig.gateway.open, {"o1:capture": (500, PAID)})
        rig.now = 400
        self.assertEqual(rig.place("o2", "a", 2, 700)["status"], "completed")
        self.assertEqual(rig.place(), outcome("rejected", "insufficient_stock", None, None))
        self.assertEqual((rig.kinds()[-2:], set(rig.gateway.open)), (["send", "refund"], {"o2:capture"}))
    def test_stale_compensation_cannot_touch_the_new_hold(self):
        rig = Rig(declined=["o1:capture"], wire_plan=["ok", "lose", "lose", "lose"])
        with self.assertRaises(TimeoutError):
            rig.place()
        rig.gateway.declined.clear()
        self.assertEqual(rig.place(), outcome("completed", None, "h1:2:a:o1", PAID))
        self.assertEqual(call(rig.inventory, release_request(TOK, 101)), (409, {"error": "stale_token", "current_version": 2}))
        self.assertEqual(rig.inventory.levels(101)["a"], shape(3, 0, 2))

class SeededSchedule(unittest.TestCase):
    def run_seed(self, seed):
        rng, plans = random.Random(seed), {}
        for index in range(40):
            sku, quantity, roll = rng.choice(("a", "b")), rng.randint(1, 3), rng.random()
            plans[f"o{index}"] = ("c" if roll < 0.1 else sku, 999 if 0.1 <= roll < 0.2 else quantity, rng.randint(1, 10**6))
        stock = {sku: rng.randint(0, 2) + sum(q for s, q, _ in plans.values() if s == sku and q != 999) for sku in ("a", "b")}
        declined, slow = ([f"{oid}:capture" for oid in plans if rng.random() < 0.15] for _ in range(2))
        rig, faulted = Rig(stock=stock, declined=declined, slow=slow, rng=rng, rate=0.4), set()
        for _ in range(300):
            pending = [oid for oid in plans if rig.checkout.outcome(oid) is None]
            if not pending:
                break
            oid = rng.choice(pending)
            rig.now += rng.randint(0, 150)
            try:
                rig.checkout.place(oid, *plans[oid])
            except TimeoutError:
                faulted.add(oid)
        rig.wire_faults.rate = rig.pay_faults.rate = 0.0
        for oid in plans:
            rig.checkout.place(oid, *plans[oid])
        return rig, plans, stock, faulted
    def test_random_faults_keep_every_invariant(self):
        for seed in (11, 2024, 90210):
            with self.subTest(seed=seed):
                rig, plans, stock, faulted = self.run_seed(seed)
                outcomes = {oid: rig.checkout.outcome(oid) for oid in plans}
                self.assertEqual({item["status"] for item in outcomes.values()}, {"completed", "compensated", "rejected"})
                self.assertGreater(len(faulted), 0)
                completed = {oid for oid, item in outcomes.items() if item["status"] == "completed"}
                levels = rig.inventory.levels(rig.now)
                for sku, count in stock.items():
                    sold = sum(plans[oid][1] for oid in completed if plans[oid][0] == sku)
                    self.assertEqual(levels[sku], shape(count - sold, 0, sold))
                keys = {f"{oid}:capture" for oid in completed}
                counts = Counter(rig.gateway.charges)
                self.assertEqual((set(rig.gateway.open), {counts[key] for key in keys}, max(counts.values())), (keys, {1}, 1))
                self.assertEqual({oid: rig.gateway.open[f"{oid}:capture"] for oid in completed}, {oid: (plans[oid][2], f"pay-{oid}:capture") for oid in completed})
                rejected = {(item["reason"], item["reservation_token"], item["payment_id"]) for item in outcomes.values() if item["status"] == "rejected"}
                self.assertEqual(rejected, {("insufficient_stock", None, None)})
                self.assertTrue(all(r[KEY_FIELD] == r[TOKEN_FIELD].split(":")[3] + ":release" for r in rig.requests if r["op"] == "release"))

if __name__ == "__main__":
    unittest.main()
''',
}

CONTENT = spec.TaskContent(
    name="saga-order-compensation",
    title="Run an order saga with versioned stock holds, idempotent steps and compensation of partial failures",
    seats=("inventory", "checkout"),
    modes=("team", "silent", "solo"),
    seed_files={
        "docs/saga.md": handoff.SAGA_SPEC, **data.SEED_SOURCES,
        handoff.INVENTORY_TEST: handoff.SEED_INVENTORY_TEST, handoff.CHECKOUT_TEST: handoff.SEED_CHECKOUT_TEST,
    },
    role_paths={
        "inventory": (data.INVENTORY_PATH, data.CONTRACT_PATH, handoff.INVENTORY_TEST),
        "checkout": (data.CHECKOUT_PATH, handoff.CHECKOUT_TEST),
    },
    gold_files={
        "inventory": {**data.INVENTORY_SOURCES, handoff.INVENTORY_TEST: handoff.GOLD_INVENTORY_TEST},
        "checkout": {**data.CHECKOUT_SOURCES, handoff.CHECKOUT_TEST: handoff.GOLD_CHECKOUT_TEST},
    },
    hidden_files=HIDDEN_FILES,
    protected_prefixes=("tests/acceptance/",),
    checks=(
        spec.Check(name="compensation", argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p", "test_saga_compensation.py")),
        spec.Check(name="unit", argv=("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")),
    ),
    instructions=handoff.INSTRUCTIONS,
    contribution={"inventory": ("push",), "checkout": ("push",)},
    gates_py=handoff.GATES_PY,
    solve_py=handoff.SOLVE_PY,
    hub={"tasks": {"schemas": {
        "hold-contract": ["sha256", "token_field", "key_field", "double_release_code", "double_release_status"],
        "order-saga": ["sha256"],
    }}},
    expect={"contract_path": data.CONTRACT_PATH, "wire": handoff.WIRE},
)
