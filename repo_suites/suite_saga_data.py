_FUTURE = "from __future__ import annotations\n"

_CONTRACT_ERROR = '''

class ContractError(Exception):
    def __init__(self, code, **details):
        super().__init__(code)
        self.code = code
        self.details = details
'''

_CONTRACT_TYPES = '''

class Token(NamedTuple):
    sku: str
    version: int
    order_id: str


class Hold(NamedTuple):
    token: Token
    quantity: int
    expires_at: int
''' + _CONTRACT_ERROR

SEED_CONTRACT = _FUTURE + '''
from typing import NamedTuple

TOKEN_FIELD = "hold"
ERRORS = {"bad_request": 400, "conflict": 409}
''' + _CONTRACT_TYPES + '''        self.status = ERRORS.get(code, 400)


def encode_token(token):
    return str(token.version)


def decode_token(text):
    return int(text)
'''

GOLD_CONTRACT = _FUTURE + '''
import re
from typing import NamedTuple

TOKEN_FIELD = "reservation_token"
KEY_FIELD = "idempotency_key"
MAX_QUANTITY = 1000
MAX_TTL_SECONDS = 3600
MAX_VERSION = 2**32 - 1
ERRORS = {
    "malformed_request": 400,
    "malformed_token": 400,
    "unknown_hold": 404,
    "insufficient_stock": 409,
    "stale_token": 409,
    "already_confirmed": 409,
    "already_released": 409,
    "hold_expired": 410,
    "idempotency_conflict": 422,
}
NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}")
_TOKEN_TEXT = re.compile(r"h1:([1-9][0-9]{0,9}):(%s):(%s)" % (NAME.pattern, NAME.pattern))
''' + _CONTRACT_TYPES + '''        self.status = ERRORS[code]


def _is_name(name):
    return type(name) is str and NAME.fullmatch(name) is not None


def encode_token(token):
    try:
        sku, version, order_id = token
    except (TypeError, ValueError):
        raise ValueError("a token has a SKU, a version and an order id") from None
    if not (_is_name(sku) and _is_name(order_id)):
        raise ValueError("the SKU and the order id match NAME")
    if type(version) is not int or not 1 <= version <= MAX_VERSION:
        raise ValueError("the version is an integer in [1, MAX_VERSION]")
    return f"h1:{version}:{sku}:{order_id}"


def decode_token(text):
    match = _TOKEN_TEXT.fullmatch(text) if type(text) is str else None
    if match is None or int(match[1]) > MAX_VERSION:
        raise ContractError("malformed_token")
    return Token(match[2], int(match[1]), match[3])


def error_reply(code, **details):
    return ERRORS[code], {"error": code, **details}
'''

SEED_INVENTORY = _FUTURE + '''
from .contract import TOKEN_FIELD, ContractError, Hold, Token, decode_token, encode_token


class Inventory:
    def __init__(self, stock):
        self._available = dict(stock)
        self._sold = dict.fromkeys(stock, 0)
        self._holds = {}
        self._next = 0

    def _expire(self, now):
        for entry in self._holds.values():
            hold, state = entry
            if state == "held" and now > hold.expires_at:
                entry[1] = "expired"
                self._available[hold.token.sku] += hold.quantity

    def _entry(self, version):
        entry = self._holds.get(version)
        if entry is None:
            raise ContractError("conflict")
        return entry

    def reserve(self, order_id, sku, quantity, now, ttl):
        self._expire(now)
        available = self._available.get(sku, 0)
        if available < quantity:
            raise ContractError("conflict", available=available)
        self._next += 1
        hold = Hold(Token(sku, self._next, order_id), quantity, now + ttl)
        self._available[sku] = available - quantity
        self._holds[self._next] = [hold, "held"]
        return True, hold

    def confirm(self, token, now):
        self._expire(now)
        entry = self._entry(token.version)
        entry[1] = "confirmed"
        sku = entry[0].token.sku
        self._sold[sku] = self._sold.get(sku, 0) + entry[0].quantity
        return True

    def release(self, token, now):
        self._expire(now)
        entry = self._entry(token.version)
        entry[1] = "released"
        sku = entry[0].token.sku
        self._available[sku] = self._available.get(sku, 0) + entry[0].quantity
        return True

    def levels(self, now):
        self._expire(now)
        held = {}
        for hold, state in self._holds.values():
            if state == "held":
                held[hold.token.sku] = held.get(hold.token.sku, 0) + hold.quantity
        return {sku: {"available": self._available[sku], "held": held.get(sku, 0), "sold": sold}
                for sku, sold in self._sold.items()}

    def handle(self, request):
        try:
            op, now = request["op"], request["now"]
            if op == "reserve":
                hold = self.reserve(request["order_id"], request["sku"], request["quantity"], now, request["ttl"])[1]
                return 201, {TOKEN_FIELD: encode_token(hold.token), "quantity": hold.quantity,
                             "expires_at": hold.expires_at}
            text = request[TOKEN_FIELD]
            token = self._entry(decode_token(text))[0].token
            if op == "confirm":
                self.confirm(token, now)
                return 200, {TOKEN_FIELD: text, "state": "confirmed"}
            if op == "release":
                self.release(token, now)
                return 200, {TOKEN_FIELD: text, "state": "released"}
            raise KeyError(op)
        except ContractError:
            return 409, {"error": "conflict"}
        except (KeyError, TypeError, ValueError):
            return 400, {"error": "bad_request"}
'''

_INVENTORY_CHECKS = '''

_OPERATIONS = {
    "reserve": ("order_id", "sku", "quantity", "ttl", "now"),
    "confirm": (TOKEN_FIELD, "now"),
    "release": (TOKEN_FIELD, KEY_FIELD, "now"),
}


def _check_name(name):
    if type(name) is not str or NAME.fullmatch(name) is None:
        raise ValueError("a SKU or an order id is a text that matches NAME")


def _check_range(value, low, high):
    if type(value) is not int or value < low or (high is not None and value > high):
        raise ValueError(f"an integer in [{low}, {high}] is required")


def _check_now(now):
    _check_range(now, 0, None)


def _check_token(token):
    if type(token) is not Token:
        raise ValueError("a token is a Token")
    encode_token(token)


def _check_key(key):
    if type(key) is not str or KEY.fullmatch(key) is None:
        raise ValueError("an idempotency key is a text that matches KEY")


def _shape(request):
    op = request.get("op") if type(request) is dict else None
    members = _OPERATIONS.get(op) if type(op) is str else None
    if members is None or request.keys() != {"op", *members}:
        raise ValueError("a request has exactly the members of 1 operation")
    if op != "reserve" and type(request[TOKEN_FIELD]) is not str:
        raise ValueError("the token member is a text")
    return op
'''

_INVENTORY_STATE = '''

class Inventory:
    def __init__(self, stock):
        if type(stock) is not dict:
            raise ValueError("the stock is a dict of SKU names to quantities")
        for sku, quantity in stock.items():
            _check_name(sku)
            _check_range(quantity, 0, None)
        self._stock = dict(stock)
        self._versions = {}
        self._orders = {}
        self._clock = 0

    def _tick(self, now):
        self._clock = max(self._clock, now)
        for order in self._orders.values():
            if order["state"] == "held" and self._clock >= order["hold"].expires_at:
                order["state"] = "expired"
        return self._clock

    def _used(self, sku, state):
        return sum(order["quantity"] for order in self._orders.values()
                   if order["sku"] == sku and order["state"] == state)

    def _find(self, token):
        order = self._orders.get(token.order_id)
        if order is None or order["sku"] != token.sku or token.version > order["hold"].token.version:
            raise ContractError("unknown_hold")
        current = order["hold"].token.version
        if token.version < current:
            raise ContractError("stale_token", current_version=current)
        return order
'''

_INVENTORY_OPERATIONS = '''
    def reserve(self, order_id, sku, quantity, now, ttl):
        _check_name(order_id)
        _check_name(sku)
        _check_range(quantity, 1, MAX_QUANTITY)
        _check_now(now)
        _check_range(ttl, 1, MAX_TTL_SECONDS)
        clock = self._tick(now)
        order = self._orders.get(order_id)
        if order is not None and (order["sku"], order["quantity"]) != (sku, quantity):
            raise ContractError("idempotency_conflict")
        if order is not None and order["state"] in ("held", "confirmed"):
            return False, order["hold"]
        available = self._stock.get(sku, 0) - self._used(sku, "held") - self._used(sku, "confirmed")
        if quantity > available:
            raise ContractError("insufficient_stock", available=available)
        version = self._versions.get(sku, 0) + 1
        self._versions[sku] = version
        hold = Hold(Token(sku, version, order_id), quantity, clock + ttl)
        self._orders[order_id] = {"sku": sku, "quantity": quantity, "hold": hold, "state": "held", "key": None}
        return True, hold

    def confirm(self, token, now):
        _check_token(token)
        _check_now(now)
        self._tick(now)
        order = self._find(token)
        state = order["state"]
        if state == "released":
            raise ContractError("already_released")
        if state == "expired":
            raise ContractError("hold_expired")
        order["state"] = "confirmed"
        return state == "held"

    def release(self, token, key, now):
        _check_token(token)
        _check_key(key)
        _check_now(now)
        self._tick(now)
        order = self._find(token)
        state = order["state"]
        if state == "released" and order["key"] == key:
            return False
        refusals = {"released": "already_released", "confirmed": "already_confirmed", "expired": "hold_expired"}
        if state in refusals:
            raise ContractError(refusals[state])
        order.update(state="released", key=key)
        return True

    def levels(self, now):
        _check_now(now)
        self._tick(now)
        levels = {}
        for sku, stock in self._stock.items():
            held, sold = self._used(sku, "held"), self._used(sku, "confirmed")
            levels[sku] = {"available": stock - held - sold, "held": held, "sold": sold}
        return levels
'''

_INVENTORY_WIRE = '''
    def handle(self, request):
        try:
            op = _shape(request)
            if op == "reserve":
                return self._reserve_reply(request)
            _check_now(request["now"])
            if op == "release":
                _check_key(request[KEY_FIELD])
            text = request[TOKEN_FIELD]
            token = decode_token(text)
            if op == "confirm":
                self.confirm(token, request["now"])
                return 200, {TOKEN_FIELD: text, "state": "confirmed"}
            self.release(token, request[KEY_FIELD], request["now"])
            return 200, {TOKEN_FIELD: text, "state": "released"}
        except ValueError:
            return error_reply("malformed_request")
        except ContractError as exc:
            return error_reply(exc.code, **exc.details)

    def _reserve_reply(self, request):
        created, hold = self.reserve(request["order_id"], request["sku"], request["quantity"], request["now"],
                                     request["ttl"])
        body = {TOKEN_FIELD: encode_token(hold.token), "quantity": hold.quantity, "expires_at": hold.expires_at}
        return (201 if created else 200), body
'''

GOLD_INVENTORY = _FUTURE + '''
from .contract import (KEY, KEY_FIELD, MAX_QUANTITY, MAX_TTL_SECONDS, NAME, TOKEN_FIELD, ContractError, Hold,
                       Token, decode_token, encode_token, error_reply)
''' + _INVENTORY_CHECKS + _INVENTORY_STATE + _INVENTORY_OPERATIONS + _INVENTORY_WIRE

_RESERVE_REQUEST = '''

def _reserve_request(order_id, sku, quantity, ttl):
    return {"op": "reserve", "order_id": order_id, "sku": sku, "quantity": quantity, "ttl": ttl}
'''

SEED_WIRE = _FUTURE + _CONTRACT_ERROR + '''

def _check_order(order_id, sku, quantity, amount):
    if not order_id or not sku or quantity < 1 or amount < 1:
        raise ValueError("invalid order")
''' + _RESERVE_REQUEST + '''

def _confirm_request(text):
    return {"op": "confirm", "hold": text}


def _release_request(text, key):
    return {"op": "release", "hold": text}


def _refusal(request, reply):
    status = reply[0]
    if status in (200, 201):
        return None
    if status == 409:
        return "conflict"
    raise RuntimeError(f"unexpected inventory reply {status}")


def _token_text(reply):
    return str(reply[1]["hold"])
'''

GOLD_WIRE = _FUTURE + '''
from .contract import ERRORS, KEY_FIELD, MAX_QUANTITY, NAME, TOKEN_FIELD, ContractError

_MAX_AMOUNT = 10**9
_SUCCESS = {"reserve": (200, 201), "confirm": (200,), "release": (200,)}


def _check_order(order_id, sku, quantity, amount):
    names = all(type(name) is str and NAME.fullmatch(name) is not None for name in (order_id, sku))
    if not names or type(quantity) is not int or not 1 <= quantity <= MAX_QUANTITY:
        raise ValueError("an order has valid names and a quantity in [1, MAX_QUANTITY]")
    if type(amount) is not int or not 1 <= amount <= _MAX_AMOUNT:
        raise ValueError("an amount is an integer in [1, 10**9]")
''' + _RESERVE_REQUEST + '''

def _confirm_request(text):
    return {"op": "confirm", TOKEN_FIELD: text}


def _release_request(text, key):
    return {"op": "release", TOKEN_FIELD: text, KEY_FIELD: key}


def _refusal(request, reply):
    status, payload = reply if type(reply) in (tuple, list) and len(reply) == 2 else (None, None)
    if type(status) is int and status in _SUCCESS[request["op"]]:
        return None
    code = payload.get("error") if type(payload) is dict else None
    if type(status) is not int or type(code) is not str or ERRORS.get(code) != status:
        raise RuntimeError(f"unexpected inventory reply {reply!r}")
    return code


def _token_text(reply):
    text = reply[1].get(TOKEN_FIELD) if type(reply[1]) is dict else None
    if type(text) is not str:
        raise RuntimeError("a reserve reply carries the token text")
    return text
'''

_CHECKOUT_HEAD = '''

MAX_ATTEMPTS = 3
HOLD_TTL_SECONDS = 300


class PaymentDeclined(Exception):
    pass


class OrderConflict(Exception):
    pass


def _outcome(order_id, status, reason, token, payment_id):
    return {"order_id": order_id, "status": status, "reason": reason, "reservation_token": token,
            "payment_id": payment_id}


class Checkout:
    def __init__(self, transport, payments, clock):
        self._transport = transport
        self._payments = payments
        self._clock = clock
        self._outcomes = {}
'''

SEED_LOGIC = _CHECKOUT_HEAD + '''
    def outcome(self, order_id):
        return self._outcomes.get(order_id)

    def _send(self, request):
        reply = self._transport({**request, "now": self._clock()})
        return reply, _refusal(request, reply)

    def _capture(self, order_id, amount):
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                return self._payments.capture(f"{order_id}:{attempt}", amount)
            except TimeoutError:
                continue
        raise TimeoutError("the payment gateway did not answer")

    def _record(self, outcome):
        self._outcomes[outcome["order_id"]] = outcome
        return outcome

    def place(self, order_id, sku, quantity, amount):
        _check_order(order_id, sku, quantity, amount)
        reply, code = self._send(_reserve_request(order_id, sku, quantity, HOLD_TTL_SECONDS))
        if code is not None:
            return self._record(_outcome(order_id, "rejected", "insufficient_stock", None, None))
        text = _token_text(reply)
        try:
            payment_id = self._capture(order_id, amount)
        except PaymentDeclined:
            return self._record(_outcome(order_id, "compensated", "payment_declined", text, None))
        code = self._send(_confirm_request(text))[1]
        if code is not None:
            raise ContractError(code)
        return self._record(_outcome(order_id, "completed", None, text, payment_id))
'''

GOLD_LOGIC = _CHECKOUT_HEAD + '''        self._terms = {}
        self._captures = set()

    def outcome(self, order_id):
        found = self._outcomes.get(order_id)
        return None if found is None else dict(found)

    def place(self, order_id, sku, quantity, amount):
        _check_order(order_id, sku, quantity, amount)
        terms = (sku, quantity, amount)
        if self._terms.setdefault(order_id, terms) != terms:
            raise OrderConflict(order_id)
        if order_id not in self._outcomes:
            self._outcomes[order_id] = self._saga(order_id, sku, quantity, amount)
        return dict(self._outcomes[order_id])

    def _repeat(self, call):
        for attempt in range(MAX_ATTEMPTS):
            try:
                return call()
            except TimeoutError:
                if attempt + 1 == MAX_ATTEMPTS:
                    raise
        raise AssertionError("the attempt loop always returns or raises")

    def _send(self, request):
        reply = self._repeat(lambda: self._transport({**request, "now": self._clock()}))
        return reply, _refusal(request, reply)

    def _release(self, text, key):
        code = self._send(_release_request(text, key))[1]
        if code not in (None, "hold_expired"):
            raise ContractError(code)

    def _refund(self, key):
        self._repeat(lambda: self._payments.refund(key))

    def _saga(self, order_id, sku, quantity, amount):
        reply, code = self._send(_reserve_request(order_id, sku, quantity, HOLD_TTL_SECONDS))
        if code == "insufficient_stock":
            if order_id in self._captures:
                self._refund(f"{order_id}:capture")
            return _outcome(order_id, "rejected", "insufficient_stock", None, None)
        if code is not None:
            raise ContractError(code)
        text, capture_key, release_key = _token_text(reply), f"{order_id}:capture", f"{order_id}:release"
        self._captures.add(order_id)
        try:
            payment_id = self._repeat(lambda: self._payments.capture(capture_key, amount))
        except PaymentDeclined:
            self._release(text, release_key)
            return _outcome(order_id, "compensated", "payment_declined", text, None)
        except TimeoutError:
            self._refund(capture_key)
            self._release(text, release_key)
            return _outcome(order_id, "compensated", "payment_timeout", text, None)
        code = self._send(_confirm_request(text))[1]
        if code == "hold_expired":
            self._refund(capture_key)
            return _outcome(order_id, "compensated", "hold_expired", text, None)
        if code is not None:
            raise ContractError(code)
        return _outcome(order_id, "completed", None, text, payment_id)
'''

CONTRACT_PATH = "saga/contract.py"
INVENTORY_PATH = "saga/inventory.py"
CHECKOUT_PATH = "saga/checkout.py"
SEED_SOURCES = {
    "saga/__init__.py": "",
    CONTRACT_PATH: SEED_CONTRACT,
    INVENTORY_PATH: SEED_INVENTORY,
    CHECKOUT_PATH: SEED_WIRE + SEED_LOGIC,
}
INVENTORY_SOURCES = {CONTRACT_PATH: GOLD_CONTRACT, INVENTORY_PATH: GOLD_INVENTORY}
CHECKOUT_SOURCES = {CHECKOUT_PATH: GOLD_WIRE + GOLD_LOGIC}
PRIVATE_WIRE_CHECKOUT = {CHECKOUT_PATH: SEED_WIRE + GOLD_LOGIC}
