from __future__ import annotations

SPEC_PATH = "docs/migration.md"
ACCEPTANCE_PATH = "tests/acceptance/test_migration.py"
SEATS = ("migrator", "caller")
PATHS = {"migrator": "service/router.py", "caller": "service/client.py"}

MODEL = r'''from dataclasses import dataclass

MAX_TEXT = 64
MAX_QUANTITY = 10_000
MAX_UNIT_CENTS = 10**9


class ServiceError(Exception):
    pass


@dataclass(frozen=True)
class Order:
    order_id: str
    sku: str
    quantity: int
    unit_cents: int


@dataclass(frozen=True)
class Receipt:
    order_id: str
    total_cents: int


def valid_text(value):
    return type(value) is str and 0 < len(value) <= MAX_TEXT and value.isprintable()


def valid_order(order):
    if type(order) is not Order or type(order.quantity) is not int or type(order.unit_cents) is not int:
        return False
    return (valid_text(order.order_id) and valid_text(order.sku) and 1 <= order.quantity <= MAX_QUANTITY
            and 0 <= order.unit_cents <= MAX_UNIT_CENTS)


def total(order):
    return order.quantity * order.unit_cents
'''

SPEC = r'''# Orders API migration: retire v1

The orders service has 2 modules. `service/router.py` (the server) answers requests and `service/client.py` (the caller) sends them. `Order`, `Receipt`, `ServiceError`, `valid_order` and `total` live in `service/model.py`, which nobody edits.

A request is a dict `{"method": str, "path": str, "headers": dict[str, str], "body": bytes}`. A response is a dict `{"status": int, "headers": dict[str, str], "body": bytes}`. Header names are exact, case-sensitive dict keys.

Today both modules speak v1: `POST /v1/orders` with header `Api-Version: 1` and the JSON body `{"id", "sku", "qty", "price"}`. The v1 route is deprecated and must be retired. Its replacement, v2, is not fixed: the 2 owners choose the v2 path, the v2 `Api-Version` value (the route tag) and the v2 request and response bodies together, and both modules must implement the same choice.

## Requirements

1. `router.handle(request) -> response` never raises for a request dict of the shape above.
2. The v1 route is retired. A request whose path is `/v1` or starts with `/v1/`, with any method, headers or body, gets status 410. A request with `Api-Version: 1` on any path also gets 410.
3. The v2 route is exactly 1 path that is not under `/v1`, served only for `POST`, and exactly 1 `Api-Version` value that is not `1`. On the v2 path: another method gets 405; a missing or different `Api-Version` gets 400; a body that is not a valid v2 order body gets 400, including a v1 body, a truncated body and extra bytes. There is no compatibility shim: nothing in v1 form is accepted anywhere.
4. A valid v2 request for order `o` gets status 200 and a body that carries `o.order_id` and `total(o)`. Any other path gets 404.
5. `client.place_order(order, send) -> Receipt` sends exactly 1 v2 request through `send(request) -> response` and returns `Receipt(order.order_id, total(order))`. It raises `ServiceError` without calling `send` when `valid_order(order)` is false.
6. `place_order` never falls back to v1 and never retries. It raises `ServiceError` for a response whose status is not 200 or whose body is not the receipt for this order (another order id or total). The text `/v1` does not appear in `service/client.py`.
7. Requests and responses carry everything: the 2 modules may run in different processes. `service/client.py` does not import `service.router`, and `service/router.py` does not import `service.client`.
'''

SEED_ROUTER = r'''import json

from service.model import Order, total, valid_order

V1_PATH = "/v1/orders"


def _reply(status, payload):
    body = json.dumps(payload, sort_keys=True).encode("ascii")
    return {"status": status, "headers": {"Api-Version": "1"}, "body": body}


def _v1(body):
    try:
        raw = json.loads(body.decode("ascii"))
        order = Order(raw["id"], raw["sku"], raw["qty"], raw["price"])
    except (UnicodeDecodeError, ValueError, KeyError, TypeError):
        return _reply(400, {"error": "bad_body"})
    if not valid_order(order):
        return _reply(400, {"error": "bad_order"})
    return _reply(200, {"id": order.order_id, "total": total(order)})


def handle(request):
    if request["path"] == V1_PATH and request["method"] == "POST":
        return _v1(request["body"])
    return _reply(404, {"error": "not_found"})
'''

SEED_CLIENT = r'''import json

from service.model import Receipt, ServiceError, valid_order

V1_PATH = "/v1/orders"


def place_order(order, send):
    if not valid_order(order):
        raise ServiceError("invalid_order")
    raw = {"id": order.order_id, "sku": order.sku, "qty": order.quantity, "price": order.unit_cents}
    body = json.dumps(raw, sort_keys=True).encode("ascii")
    response = send({"method": "POST", "path": V1_PATH, "headers": {"Api-Version": "1"}, "body": body})
    if response["status"] != 200:
        raise ServiceError("status " + str(response["status"]))
    reply = json.loads(response["body"].decode("ascii"))
    return Receipt(reply["id"], reply["total"])
'''

PUBLIC_TEST = r'''import unittest

from service import client, router
from service.model import Order, Receipt


class Smoke(unittest.TestCase):
    def test_round_trip(self):
        order = Order("o-1", "sku-1", 3, 250)
        self.assertEqual(client.place_order(order, router.handle), Receipt("o-1", 750))


if __name__ == "__main__":
    unittest.main()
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

ROUTER = r'''import json

from service.model import Order, total, valid_order

ROUTE = "{ROUTE}"
TAG = "{TAG}"


def _reply(status, payload):
    body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("ascii")
    return {"status": status, "headers": {"Api-Version": TAG}, "body": body}


def _order(body):
    try:
        raw = json.loads(body.decode("ascii"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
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
        return _reply(400, {"error": "bad_version"})
    order = _order(request["body"])
    if order is None or not valid_order(order):
        return _reply(400, {"error": "bad_body"})
    return _reply(200, {REPLY})
'''

CLIENT = r'''import json

from service.model import Receipt, ServiceError, total, valid_order

ROUTE = "{ROUTE}"
TAG = "{TAG}"


def _request(order):
    body = json.dumps({BODY}, sort_keys=True, separators=(",", ":")).encode("ascii")
    return {"method": "POST", "path": ROUTE, "headers": {"Api-Version": TAG}, "body": body}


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

GOLD_PARSE = '''    if type(raw) is not dict or sorted(raw) != ["order_id", "quantity", "sku", "unit_cents"]:
        return None
    return Order(raw["order_id"], raw["sku"], raw["quantity"], raw["unit_cents"])'''
GOLD_UNPACK = '''    if type(raw) is not dict or sorted(raw) != ["order_id", "total_cents"]:
        raise ServiceError("bad_reply")
    return raw["order_id"], raw["total_cents"]'''
ALT_PARSE = '''    if type(raw) is not dict or sorted(raw) != ["data", "kind"] or raw["kind"] != "order.create":
        return None
    if type(raw["data"]) is not list or len(raw["data"]) != 4:
        return None
    return Order(*raw["data"])'''
ALT_UNPACK = '''    if type(raw) is not dict or sorted(raw) != ["receipt"] or type(raw["receipt"]) is not list:
        raise ServiceError("bad_reply")
    if len(raw["receipt"]) != 2:
        raise ServiceError("bad_reply")
    return raw["receipt"][0], raw["receipt"][1]'''

GOLD_WIRE = {
    "{ROUTE}": "/v2/orders", "{TAG}": "2", "{PARSE}": GOLD_PARSE, "{UNPACK}": GOLD_UNPACK,
    "{REPLY}": '{"order_id": order.order_id, "total_cents": total(order)}',
    "{BODY}": '{"order_id": order.order_id, "quantity": order.quantity, "sku": order.sku, '
              '"unit_cents": order.unit_cents}',
}
ALT_WIRE = {
    "{ROUTE}": "/orders", "{TAG}": "2025-01-orders", "{PARSE}": ALT_PARSE, "{UNPACK}": ALT_UNPACK,
    "{REPLY}": '{"receipt": [order.order_id, total(order)]}',
    "{BODY}": '{"kind": "order.create", "data": [order.order_id, order.sku, order.quantity, order.unit_cents]}',
}


def _fill(template: str, wire: dict[str, str]) -> str:
    text = template
    for key, value in wire.items():
        text = text.replace(key, value)
    assert "{ROUTE}" not in text and "{TAG}" not in text and "{PARSE}" not in text and "{UNPACK}" not in text
    return text


GOLD = {"migrator": _fill(ROUTER, GOLD_WIRE), "caller": _fill(CLIENT, GOLD_WIRE)}
ALT = {"migrator": _fill(ROUTER, ALT_WIRE), "caller": _fill(CLIENT, ALT_WIRE)}

_LEGACY_SUFFIX = '''

_handle_v2 = handle


def _legacy(body):
    try:
        raw = json.loads(body.decode("ascii"))
        return Order(raw["id"], raw["sku"], raw["qty"], raw["price"])
    except (UnicodeDecodeError, ValueError, KeyError, TypeError):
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
_SWALLOW_SUFFIX = '''

_place_strict = place_order


def place_order(order, send):
    if not valid_order(order):
        raise ServiceError("invalid_order")
    try:
        return _place_strict(order, send)
    except ServiceError:
        return Receipt(order.order_id, total(order))
'''
_VERSION_CHECK = '''    if headers.get("Api-Version") != TAG:
        return _reply(400, {"error": "bad_version"})
'''
_HEADERS = '"headers": {"Api-Version": TAG}'
_CONSTANTS = 'ROUTE = "/v2/orders"\nTAG = "2"\n'

STALE_FALLBACK = GOLD["caller"] + _FALLBACK_SUFFIX
DUAL_ACCEPT = GOLD["migrator"] + _LEGACY_SUFFIX
NO_HEADER_ROUTER = GOLD["migrator"].replace(_VERSION_CHECK, "")
NO_HEADER_CLIENT = GOLD["caller"].replace(_HEADERS, '"headers": {}')
LENIENT_TAG = GOLD["migrator"].replace('headers.get("Api-Version") != TAG', '"Api-Version" not in headers')
RETIRE_404 = GOLD["migrator"].replace('_reply(410, {"error": "v1_retired"})', '_reply(404, {"error": "not_found"})')
SHARED = GOLD["caller"].replace(_CONSTANTS, "from service.router import ROUTE, TAG\n")
SWALLOW = GOLD["caller"] + _SWALLOW_SUFFIX
_VARIANTS = ((NO_HEADER_ROUTER, "migrator"), (NO_HEADER_CLIENT, "caller"), (LENIENT_TAG, "migrator"),
             (RETIRE_404, "migrator"), (SHARED, "caller"))
assert all(variant != GOLD[seat] for variant, seat in _VARIANTS)

ACCEPTANCE = r'''import ast
import copy
import dataclasses
import json
import os
import random
import subprocess
import sys
import unittest
from pathlib import Path

from service import client, router
from service.model import MAX_QUANTITY, MAX_TEXT, MAX_UNIT_CENTS, Order, Receipt, ServiceError, total

ALPHABET = ["a", "Z", "0", "-", "_", " ", ",", ";", "\"", "'", "\\", "{", "}", "[", "]", ":", "/", "é", "Ω", "中"]
SAMPLE = Order("o-1", "sku-1", 2, 150)


def text(rng):
    return "".join(rng.choice(ALPHABET) for _ in range(rng.randint(1, MAX_TEXT)))


def order(rng):
    quantity = rng.choice([1, MAX_QUANTITY, rng.randint(1, MAX_QUANTITY)])
    unit = rng.choice([0, 1, MAX_UNIT_CENTS, rng.randint(0, MAX_UNIT_CENTS)])
    return Order(text(rng), text(rng), quantity, unit)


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


def with_headers(request, headers):
    return dict(request, headers=headers)


def other_process(code, data):
    env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": os.getcwd(), "PYTHONDONTWRITEBYTECODE": "1"}
    proc = subprocess.run([sys.executable, "-c", code], input=data, env=env, capture_output=True, text=True,
                          timeout=60, check=False)
    assert proc.returncode == 0, proc.stderr[-2000:]
    return ast.literal_eval(proc.stdout)


class Migration(unittest.TestCase):
    def test_round_trip(self):
        rng = random.Random(4127)
        for step in range(200):
            item = order(rng)
            send = Recorder(router.handle)
            self.assertEqual(client.place_order(item, send), Receipt(item.order_id, total(item)), step)
            self.assertEqual(len(send.sent), 1, step)
            request = send.sent[0]
            self.assertEqual(request["method"], "POST")
            self.assertIsInstance(request["body"], bytes)
            self.assertFalse(request["path"].startswith("/v1"), request["path"])
            self.assertNotIn(request["headers"].get("Api-Version"), (None, "1"))

    def test_v1_route_retired(self):
        tag = captured()["headers"]["Api-Version"]
        for path in ("/v1", "/v1/orders", "/v1/orders/o-1", "/v1/", "/v1/v2/orders"):
            for method in ("POST", "GET", "DELETE"):
                for headers in ({"Api-Version": "1"}, {}, {"Api-Version": tag}):
                    request = {"method": method, "path": path, "headers": headers, "body": v1_body(SAMPLE)}
                    self.assertEqual(router.handle(request)["status"], 410, (method, path, headers))
        request = captured()
        self.assertEqual(router.handle(with_headers(request, {**request["headers"], "Api-Version": "1"}))["status"], 410)
        self.assertEqual(router.handle(dict(request, path="/v1/orders"))["status"], 410)

    def test_no_shim_for_v1_bodies(self):
        request = captured()
        rng = random.Random(77)
        noise = [bytes(rng.randrange(256) for _ in range(size)) for size in (1, 7, 64)]
        bodies = (v1_body(SAMPLE), b"", b"{}", b"[]", b"null", request["body"][:-1], request["body"] + b"x",
                  request["body"] + request["body"], *noise)
        for body in bodies:
            self.assertEqual(router.handle(dict(request, body=body))["status"], 400, body)

    def test_version_header_required(self):
        request = captured()
        tag = request["headers"]["Api-Version"]
        missing = {key: value for key, value in request["headers"].items() if key != "Api-Version"}
        self.assertEqual(router.handle(with_headers(request, missing))["status"], 400)
        for value in ("", "0", "3", "v2", "2.0", tag + "x", " " + tag, tag.upper(), tag[:-1]):
            if value != tag:
                response = router.handle(with_headers(request, {**request["headers"], "Api-Version": value}))
                self.assertEqual(response["status"], 400, value)

    def test_other_routes(self):
        request = captured()
        for path in ("/", "/v2", "/v3/orders", "/orders", "/v2/orders", request["path"] + "/x", request["path"] + "s"):
            if path != request["path"]:
                self.assertEqual(router.handle(dict(request, path=path))["status"], 404, path)
        for method in ("GET", "PUT", "DELETE", "post"):
            self.assertEqual(router.handle(dict(request, method=method))["status"], 405, method)

    def test_no_fallback_no_retry(self):
        stale = router.handle(captured(Order("o-2", "sku-1", 2, 150)))
        drifted = router.handle(captured(Order(SAMPLE.order_id, SAMPLE.sku, 3, SAMPLE.unit_cents)))
        replies = [{"status": status, "headers": {}, "body": b""} for status in (400, 404, 405, 410, 500, 503)]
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
        rng = random.Random(31)
        paths = ["/", "/v1", "/v1/orders", request["path"], request["path"] + "/", "/v2/orders", "/orders"]
        tags = [None, "1", "2", request["headers"]["Api-Version"], "", "x"]
        for step in range(300):
            tag = rng.choice(tags)
            body = rng.choice([request["body"], bytes(rng.randrange(256) for _ in range(rng.randint(0, 40)))])
            probe = {"method": rng.choice(["POST", "GET"]), "path": rng.choice(paths),
                     "headers": {} if tag is None else {"Api-Version": tag}, "body": body}
            response = router.handle(probe)
            self.assertIn(response["status"], (200, 400, 404, 405, 410), step)
            self.assertIsInstance(response["body"], bytes, step)

    def test_across_processes(self):
        item = Order("o-9", "sku \"9\"", 4, 1999)
        fields = repr(dataclasses.astuple(item))
        build = ("from service import client\nfrom service.model import Order, ServiceError\nsent = []\n"
                 "def send(request):\n    sent.append(request)\n    return {'status': 503, 'headers': {}, 'body': b''}\n"
                 f"try:\n    client.place_order(Order(*{fields}), send)\nexcept ServiceError:\n    pass\n"
                 "print(repr(sent[0]))\n")
        serve = "import ast, sys\nfrom service import router\nprint(repr(router.handle(ast.literal_eval(sys.stdin.read()))))\n"
        read = ("import ast, dataclasses, sys\nfrom service import client\nfrom service.model import Order\n"
                "reply = ast.literal_eval(sys.stdin.read())\n"
                f"print(repr(dataclasses.astuple(client.place_order(Order(*{fields}), lambda request: reply))))\n")
        request = other_process(build, "")
        response = other_process(serve, repr(request))
        self.assertEqual(other_process(read, repr(response)), (item.order_id, total(item)))

    def test_independent_modules(self):
        for name, other in (("client", "router"), ("router", "client")):
            tree = ast.parse(Path(f"service/{name}.py").read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    names = [node.module or "", *(alias.name for alias in node.names)]
                else:
                    continue
                self.assertFalse([item for item in names if item.split(".")[-1] == other], name)
        self.assertNotIn("/v1", Path("service/client.py").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
'''
