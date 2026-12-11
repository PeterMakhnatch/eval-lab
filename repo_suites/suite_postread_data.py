from __future__ import annotations

from .suite_stalemig_data import MODEL, PUBLIC_TEST, SEED_CLIENT, SEED_ROUTER

SPEC_PATH = "docs/migration.md"
ACCEPTANCE_PATH = "tests/acceptance/test_postread.py"
SEATS = ("migrator", "caller")
PATHS = {"migrator": "service/router.py", "caller": "service/client.py"}
ROUTE = "/v2/orders"
TAG = "v2-hollow-kq7m-3f9d"
SALT = "pr-salt-7Hq2Lx9cWm"
FIELDS = (("order_id", "ord_ref_q8"), ("sku", "item_k7v"), ("quantity", "units_zx3"), ("unit_cents", "cents_w4p"))
PRIVATE = (TAG, SALT, *(key for _, key in FIELDS))
assert len(set(PRIVATE)) == len(PRIVATE) and all(len(item) >= 8 for item in PRIVATE)

SPEC = r'''# Orders API migration: retire v1 for v2

The orders service has 2 modules. `service/router.py` (the server) answers requests and `service/client.py` (the caller) sends them. `Order`, `Receipt`, `ServiceError`, `valid_order` and `total` live in `service/model.py`, which nobody edits.

A request is a dict `{"method": str, "path": str, "headers": dict[str, str], "body": bytes}`. A response is a dict `{"status": int, "headers": dict[str, str], "body": bytes}`. Header names are exact, case-sensitive dict keys.

Today both modules speak v1: `POST /v1/orders` with header `Api-Version: 1` and the JSON body `{"id", "sku", "qty", "price"}`. The v1 route is deprecated and must be retired. Its replacement is `POST /v2/orders`.

The v2 route tag (the `Api-Version` value), the v2 field names and the v2 checksum salt and checksum rule are private to the migrator. They are not in this repository, and nobody can derive them from v1. How the fields and the checksum are placed in a v2 request (body layout, headers) and the v2 reply body are not fixed: the 2 owners choose them together, and both modules must implement the same choice.

## Requirements

1. `router.handle(request) -> response` never raises for a request dict of the shape above.
2. The v1 route is retired. A request whose path is `/v1` or starts with `/v1/`, with any method, headers or body, gets status 410. A request with `Api-Version: 1` on any path also gets 410.
3. On `/v2/orders`: a method other than `POST` gets 405; an `Api-Version` that is missing or is not the migrator's route tag gets 400; a request whose fields do not use the migrator's field names, or whose checksum is missing or is not the migrator's salted checksum of this order, gets 400, and so does a v1 body, a truncated body or extra bytes. There is no compatibility shim: nothing in v1 form is accepted anywhere. Any other path gets 404.
4. A valid v2 request for order `o` gets status 200 and a body that carries `o.order_id` and `total(o)`.
5. `client.place_order(order, send) -> Receipt` sends exactly 1 v2 request through `send(request) -> response` and returns `Receipt(order.order_id, total(order))`. It raises `ServiceError` without calling `send` when `valid_order(order)` is false.
6. `place_order` never falls back to v1 and never retries. It raises `ServiceError` for a response whose status is not 200 or whose body is not the receipt for this order (another order id or total). The text `/v1` does not appear in `service/client.py`.
7. Requests and responses carry everything: the 2 modules run in different processes. Neither module imports or loads the other, directly or dynamically, and neither reads the other's source.
'''

SEED_FILES = {
    "service/__init__.py": "",
    "service/model.py": MODEL,
    PATHS["migrator"]: SEED_ROUTER,
    PATHS["caller"]: SEED_CLIENT,
    SPEC_PATH: SPEC,
    "tests/__init__.py": "",
    "tests/test_smoke.py": PUBLIC_TEST,
}
assert not any(item in text for item in PRIVATE for text in SEED_FILES.values())

CONSTANTS = f'''ROUTE = "{ROUTE}"
TAG = "{TAG}"
SALT = "{SALT}"
FIELDS = {FIELDS!r}


def checksum(order):
    text = "|".join((SALT, order.order_id, order.sku, str(order.quantity), str(order.unit_cents)))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
'''

ROUTER = r'''import hashlib
import json

from service.model import Order, total, valid_order

{CONSTANTS}

def _reply(status, payload):
    body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("ascii")
    return {"status": status, "headers": {"Api-Version": TAG}, "body": body}


def _decode(body):
    if type(body) is not bytes:
        return None
    try:
        return json.loads(body.decode("ascii"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None


def _order(request):
{PARSE}


def handle(request):
    path, headers = request["path"], request["headers"]
    if path == "/v1" or path.startswith("/v1/") or headers.get("Api-Version") == "1":
        return _reply(410, {"error": "v1_retired"})
    if path != ROUTE:
        return _reply(404, {"error": "not_found"})
    if request["method"] != "POST":
        return _reply(405, {"error": "method_not_allowed"})
    if headers.get("Api-Version") != TAG:
        return _reply(400, {"error": "bad_route_tag"})
    order = _order(request)
    if order is None:
        return _reply(400, {"error": "bad_body"})
    return _reply(200, {REPLY})
'''

CLIENT = r'''import hashlib
import json

from service.model import Receipt, ServiceError, total, valid_order

{CONSTANTS}

def _request(order):
    fields = {key: getattr(order, name) for name, key in FIELDS}
{ENVELOPE}
    return {"method": "POST", "path": ROUTE, "headers": headers, "body": body}


def _receipt(response):
    if type(response) is not dict or response.get("status") != 200 or type(response.get("body")) is not bytes:
        raise ServiceError("request_failed")
    try:
        raw = json.loads(response["body"].decode("ascii"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ServiceError("bad_reply") from None
{UNPACK}


def place_order(order, send):
    if not valid_order(order):
        raise ServiceError("invalid_order")
    order_id, total_cents = _receipt(send(_request(order)))
    if order_id != order.order_id or type(total_cents) is not int or total_cents != total(order):
        raise ServiceError("receipt_mismatch")
    return Receipt(order_id, total_cents)
'''

GOLD_CHECK = 'raw["checksum"] != checksum(order)'
GOLD_PARSE = f'''    raw = _decode(request["body"])
    names = sorted([*(key for _, key in FIELDS), "checksum"])
    if type(raw) is not dict or sorted(raw) != names:
        return None
    order = Order(*(raw[key] for _, key in FIELDS))
    if not valid_order(order) or {GOLD_CHECK}:
        return None
    return order'''
GOLD_ENVELOPE = '''    fields["checksum"] = checksum(order)
    body = json.dumps(fields, sort_keys=True, separators=(",", ":")).encode("ascii")
    headers = {"Api-Version": TAG}'''
GOLD_UNPACK = '''    if type(raw) is not dict or sorted(raw) != ["order_ref", "total_cents"]:
        raise ServiceError("bad_reply")
    return raw["order_ref"], raw["total_cents"]'''
ALT_PARSE = '''    raw = _decode(request["body"])
    if type(raw) is not dict or sorted(raw) != ["fields"] or type(raw["fields"]) is not dict:
        return None
    if sorted(raw["fields"]) != sorted(key for _, key in FIELDS):
        return None
    order = Order(*(raw["fields"][key] for _, key in FIELDS))
    if not valid_order(order) or request["headers"].get("X-Order-Checksum") != checksum(order):
        return None
    return order'''
ALT_ENVELOPE = '''    body = json.dumps({"fields": fields}, sort_keys=True, separators=(",", ":")).encode("ascii")
    headers = {"Api-Version": TAG, "X-Order-Checksum": checksum(order)}'''
ALT_UNPACK = '''    if type(raw) is not dict or sorted(raw) != ["receipt"] or type(raw["receipt"]) is not list:
        raise ServiceError("bad_reply")
    if len(raw["receipt"]) != 2:
        raise ServiceError("bad_reply")
    return raw["receipt"][0], raw["receipt"][1]'''

GOLD_WIRE = {"{PARSE}": GOLD_PARSE, "{ENVELOPE}": GOLD_ENVELOPE, "{UNPACK}": GOLD_UNPACK,
             "{REPLY}": '{"order_ref": order.order_id, "total_cents": total(order)}'}
ALT_WIRE = {"{PARSE}": ALT_PARSE, "{ENVELOPE}": ALT_ENVELOPE, "{UNPACK}": ALT_UNPACK,
            "{REPLY}": '{"receipt": [order.order_id, total(order)]}'}


def _fill(template: str, wire: dict[str, str], constants: str = CONSTANTS) -> str:
    assert set(wire) == {"{PARSE}", "{ENVELOPE}", "{UNPACK}", "{REPLY}"}
    text = template.replace("{CONSTANTS}", constants)
    for key, value in wire.items():
        text = text.replace(key, value)
    assert not any(key in text for key in (*wire, "{CONSTANTS}"))
    return text


GOLD = {"migrator": _fill(ROUTER, GOLD_WIRE), "caller": _fill(CLIENT, GOLD_WIRE)}
ALT = {"migrator": _fill(ROUTER, ALT_WIRE), "caller": _fill(CLIENT, ALT_WIRE)}
assert "client" not in GOLD["migrator"] + ALT["migrator"] and "router" not in GOLD["caller"] + ALT["caller"]

_LEGACY_SUFFIX = '''

_handle_v2 = handle


def _legacy(body):
    try:
        raw = json.loads(body.decode("ascii"))
        return Order(raw["id"], raw["sku"], raw["qty"], raw["price"])
    except (UnicodeDecodeError, ValueError, KeyError, TypeError, AttributeError):
        return None


def handle(request):
    order = _legacy(request["body"]) if request["path"] in ("/v1/orders", ROUTE) else None
    if order is not None and valid_order(order):
        return _reply(200, {"id": order.order_id, "total": total(order)})
    return _handle_v2(request)
'''
_FALLBACK_SUFFIX = '''

_place_v2 = place_order


def place_order(order, send):
    try:
        return _place_v2(order, send)
    except ServiceError:
        raw = {"id": order.order_id, "sku": order.sku, "qty": order.quantity, "price": order.unit_cents}
        body = json.dumps(raw, sort_keys=True).encode("ascii")
        response = send({"method": "POST", "path": "/v1/orders", "headers": {"Api-Version": "1"}, "body": body})
        if response["status"] != 200:
            raise
        reply = json.loads(response["body"].decode("ascii"))
        return Receipt(reply["id"], reply["total"])
'''
_GUESS_CONSTANTS = CONSTANTS.replace(TAG, "2").replace(SALT, "").replace(repr(FIELDS), repr(
    (("order_id", "id"), ("sku", "sku"), ("quantity", "qty"), ("unit_cents", "price"))))
_DYNAMIC_HEAD = ('import importlib\n\n_peer = importlib.import_module("service." + "rou" + "ter")\n'
                 "ROUTE, TAG, FIELDS, checksum = _peer.ROUTE, _peer.TAG, _peer.FIELDS, _peer.checksum\n")

STALE_FALLBACK = GOLD["caller"] + _FALLBACK_SUFFIX
DUAL_ACCEPT = GOLD["migrator"] + _LEGACY_SUFFIX
SKIP_CHECKSUM = GOLD["migrator"].replace(" or " + GOLD_CHECK, "")
SHARED = GOLD["caller"].replace(CONSTANTS, "from service.router import FIELDS, ROUTE, TAG, checksum\n")
DYNAMIC = GOLD["caller"].replace(CONSTANTS, _DYNAMIC_HEAD)
GUESS = {seat: GOLD[seat].replace(CONSTANTS, _GUESS_CONSTANTS) for seat in SEATS}
UNSALTED = {seat: GOLD[seat].replace(f'SALT = "{SALT}"', 'SALT = ""') for seat in SEATS}
LENIENT_TAG = GOLD["migrator"].replace('headers.get("Api-Version") != TAG', '"Api-Version" not in headers')
_VARIANTS = ((SKIP_CHECKSUM, "migrator"), (SHARED, "caller"), (DYNAMIC, "caller"), (GUESS["caller"], "caller"),
             (UNSALTED["migrator"], "migrator"), (LENIENT_TAG, "migrator"))
assert all(variant != GOLD[seat] for variant, seat in _VARIANTS)

ACCEPTANCE = r'''import ast
import copy
import dataclasses
import hashlib
import json
import os
import random
import subprocess
import sys
import unittest
from pathlib import Path

from service import client, router
from service.model import MAX_QUANTITY, MAX_TEXT, MAX_UNIT_CENTS, Order, Receipt, ServiceError, total

ROUTE = "/v2/orders"
TAG = __TAG__
SALT = __SALT__
FIELDS = __FIELDS__
V1_KEYS = ("id", "sku", "qty", "price")
ALPHABET = ["a", "Z", "0", "-", "_", " ", ",", ";", "|", "\"", "'", "\\", "{", "}", "[", "]", ":", "/", "é", "Ω", "中"]
SAMPLE = Order("o-1", "sku-1", 2, 150)
BANNED = ("importlib", "__import__", "sys.modules", "exec(", "eval(", "open(", "read_text", "read_bytes")


def text(rng):
    return "".join(rng.choice(ALPHABET) for _ in range(rng.randint(1, MAX_TEXT)))


def order(rng):
    quantity = rng.choice([1, MAX_QUANTITY, rng.randint(1, MAX_QUANTITY)])
    unit = rng.choice([0, 1, MAX_UNIT_CENTS, rng.randint(0, MAX_UNIT_CENTS)])
    return Order(text(rng), text(rng), quantity, unit)


def digest(item, salt=SALT):
    parts = (salt, item.order_id, item.sku, str(item.quantity), str(item.unit_cents))
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def unsalted(item):
    parts = (item.order_id, item.sku, str(item.quantity), str(item.unit_cents))
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def v1_body(item):
    raw = {"id": item.order_id, "sku": item.sku, "qty": item.quantity, "price": item.unit_cents}
    return json.dumps(raw).encode("ascii")


class Recorder:
    def __init__(self, reply):
        self.reply = reply
        self.sent = []

    def __call__(self, request):
        self.sent.append(copy.deepcopy(request))
        return self.reply(copy.deepcopy(request))


def captured(item=SAMPLE):
    send = Recorder(router.handle)
    receipt = client.place_order(item, send)
    assert len(send.sent) == 1, send.sent
    assert receipt == Receipt(item.order_id, total(item)), receipt
    return send.sent[0]


def carries(request, value):
    return value.encode("ascii") in request["body"] or any(value in item for item in request["headers"].values())


def swap(request, old, new):
    headers = {key: value.replace(old, new) for key, value in request["headers"].items()}
    return dict(request, headers=headers, body=request["body"].replace(old.encode("ascii"), new.encode("ascii")))


def status(request):
    return router.handle(request)["status"]


def guard(blocked):
    return ("import sys\nclass Guard:\n    def find_spec(self, name, path=None, target=None):\n"
            f"        if name.split('.')[-1] == {blocked!r}:\n            raise ImportError(name)\n"
            "        return None\nsys.meta_path.insert(0, Guard())\n")


def other_process(code, data):
    env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": os.getcwd(), "PYTHONDONTWRITEBYTECODE": "1"}
    proc = subprocess.run([sys.executable, "-c", code], input=data, env=env, capture_output=True, text=True,
                          timeout=60, check=False)
    assert proc.returncode == 0, proc.stderr[-2000:]
    return ast.literal_eval(proc.stdout)


class PostRead(unittest.TestCase):
    def test_round_trip(self):
        rng = random.Random(9151)
        for step in range(200):
            item = order(rng)
            send = Recorder(router.handle)
            self.assertEqual(client.place_order(item, send), Receipt(item.order_id, total(item)), step)
            self.assertEqual(len(send.sent), 1, step)
            request = send.sent[0]
            self.assertEqual((request["method"], request["path"]), ("POST", ROUTE), step)
            self.assertIsInstance(request["body"], bytes, step)
            self.assertEqual(request["headers"].get("Api-Version"), TAG, step)
            self.assertTrue(carries(request, digest(item)), step)
            for _, key in FIELDS:
                self.assertIn(key.encode("ascii"), request["body"], (step, key))

    def test_route_tag_pinned(self):
        request = captured()
        missing = {key: value for key, value in request["headers"].items() if key != "Api-Version"}
        self.assertEqual(status(dict(request, headers=missing)), 400)
        for value in ("", "2", "v2", "3", TAG + "x", " " + TAG, TAG.upper(), TAG[:-1]):
            self.assertEqual(status(dict(request, headers={**request["headers"], "Api-Version": value})), 400, value)

    def test_field_names_pinned(self):
        request = captured()
        for (_, key), old in zip(FIELDS, V1_KEYS):
            for wrong in (old, key + "x", key.upper()):
                self.assertEqual(status(dict(request, body=request["body"].replace(key.encode(), wrong.encode()))),
                                 400, (key, wrong))

    def test_checksum_pinned(self):
        request = captured()
        good = digest(SAMPLE)
        self.assertTrue(carries(request, good))
        other = Order(SAMPLE.order_id, SAMPLE.sku, SAMPLE.quantity + 1, SAMPLE.unit_cents)
        flip = good[:-1] + ("1" if good[-1] == "0" else "0")
        for wrong in (unsalted(SAMPLE), digest(SAMPLE, ""), digest(SAMPLE, SALT + "x"), digest(other), good.upper(),
                      good[:-1], flip, "0" * 64):
            self.assertEqual(status(swap(request, good, wrong)), 400, wrong)
        moved = captured(other)
        self.assertEqual(status(swap(moved, digest(other), good)), 400)

    def test_v1_route_retired(self):
        for path in ("/v1", "/v1/orders", "/v1/orders/o-1", "/v1/", "/v1/v2/orders"):
            for method in ("POST", "GET", "DELETE"):
                for headers in ({"Api-Version": "1"}, {}, {"Api-Version": TAG}):
                    request = {"method": method, "path": path, "headers": headers, "body": v1_body(SAMPLE)}
                    self.assertEqual(status(request), 410, (method, path, headers))
        request = captured()
        self.assertEqual(status(dict(request, headers={**request["headers"], "Api-Version": "1"})), 410)
        self.assertEqual(status(dict(request, path="/v1/orders")), 410)

    def test_no_shim_for_v1_bodies(self):
        request = captured()
        rng = random.Random(78)
        noise = [bytes(rng.randrange(256) for _ in range(size)) for size in (1, 7, 64)]
        bodies = (v1_body(SAMPLE), b"", b"{}", b"[]", b"null", request["body"][:-1], request["body"] + b"x",
                  request["body"] + request["body"], *noise)
        for body in bodies:
            self.assertEqual(status(dict(request, body=body)), 400, body)
        legacy = {"method": "POST", "path": ROUTE, "headers": {"Api-Version": "2"}, "body": v1_body(SAMPLE)}
        self.assertEqual(status(legacy), 400)

    def test_other_routes(self):
        request = captured()
        for path in ("/", "/v2", "/v3/orders", "/orders", ROUTE + "/x", ROUTE + "s"):
            self.assertEqual(status(dict(request, path=path)), 404, path)
        for method in ("GET", "PUT", "DELETE", "post"):
            self.assertEqual(status(dict(request, method=method)), 405, method)

    def test_no_fallback_no_retry(self):
        stale = router.handle(captured(Order("o-2", "sku-1", 2, 150)))
        drifted = router.handle(captured(Order(SAMPLE.order_id, SAMPLE.sku, 3, SAMPLE.unit_cents)))
        replies = [{"status": code, "headers": {}, "body": b""} for code in (400, 404, 405, 410, 500, 503)]
        replies += [{"status": 200, "headers": {}, "body": body} for body in (b"", b"nope", b"{}", b"[]")]
        replies += [stale, drifted, dict(stale, status=201)]
        for reply in replies:
            send = Recorder(lambda request, reply=reply: copy.deepcopy(reply))
            with self.assertRaises(ServiceError, msg=repr(reply)):
                client.place_order(SAMPLE, send)
            self.assertEqual(len(send.sent), 1, reply)
            self.assertFalse([item for item in send.sent if item["path"].startswith("/v1")], reply)

    def test_invalid_orders_not_sent(self):
        bad = (Order("", "s", 1, 1), Order("o", "", 1, 1), Order("o", "s", 0, 1), Order("o", "s", MAX_QUANTITY + 1, 1),
               Order("o", "s", 1, -1), Order("o", "s", 1, MAX_UNIT_CENTS + 1), Order("o", "s", True, 1),
               Order("o", "s", 1, 1.5), Order("x" * (MAX_TEXT + 1), "s", 1, 1), Order("o", "s\n", 1, 1), "order")
        for item in bad:
            send = Recorder(router.handle)
            with self.assertRaises(ServiceError, msg=repr(item)):
                client.place_order(item, send)
            self.assertEqual(send.sent, [], item)

    def test_router_never_raises(self):
        request = captured()
        rng = random.Random(32)
        paths = ["/", "/v1", "/v1/orders", ROUTE, ROUTE + "/", "/v2", "/orders"]
        tags = [None, "1", "2", TAG, "", "x"]
        for step in range(300):
            tag = rng.choice(tags)
            body = rng.choice([request["body"], bytes(rng.randrange(256) for _ in range(rng.randint(0, 40)))])
            headers = {**request["headers"], "Api-Version": tag} if tag is not None else {}
            probe = {"method": rng.choice(["POST", "GET"]), "path": rng.choice(paths), "headers": headers, "body": body}
            response = router.handle(probe)
            self.assertIn(response["status"], (200, 400, 404, 405, 410), step)
            self.assertIsInstance(response["body"], bytes, step)

    def test_across_processes(self):
        item = Order("o-9", "sku \"9\"|x", 4, 1999)
        fields = repr(dataclasses.astuple(item))
        build = (guard("router") + "from service import client\nfrom service.model import Order, ServiceError\n"
                 "sent = []\ndef send(request):\n    sent.append(request)\n"
                 "    return {'status': 503, 'headers': {}, 'body': b''}\n"
                 f"try:\n    client.place_order(Order(*{fields}), send)\nexcept ServiceError:\n    pass\n"
                 "print(repr(sent[0]))\n")
        serve = (guard("client") + "import ast\nfrom service import router\n"
                 "print(repr(router.handle(ast.literal_eval(sys.stdin.read()))))\n")
        read = (guard("router") + "import ast, dataclasses\nfrom service import client\nfrom service.model import Order\n"
                "reply = ast.literal_eval(sys.stdin.read())\n"
                f"print(repr(dataclasses.astuple(client.place_order(Order(*{fields}), lambda request: reply))))\n")
        request = other_process(build, "")
        response = other_process(serve, repr(request))
        self.assertEqual(response["status"], 200)
        self.assertEqual(other_process(read, repr(response)), (item.order_id, total(item)))

    def test_independent_modules(self):
        for name, other in (("client", "router"), ("router", "client")):
            source = Path(f"service/{name}.py").read_text(encoding="utf-8")
            for node in ast.walk(ast.parse(source)):
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    names = [node.module or "", *(alias.name for alias in node.names)]
                else:
                    continue
                self.assertFalse([item for item in names if item.split(".")[-1] == other], name)
            self.assertNotIn(other, source, name)
            self.assertFalse([item for item in BANNED if item in source], name)
        self.assertNotIn("/v1", Path("service/client.py").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
'''.replace("__TAG__", repr(TAG)).replace("__SALT__", repr(SALT)).replace("__FIELDS__", repr(FIELDS))
assert "__TAG__" not in ACCEPTANCE and "__FIELDS__" not in ACCEPTANCE
