from __future__ import annotations

import hashlib
import json

STORE = r'''from __future__ import annotations

from typing import Any

class CatalogStore:
    def __init__(self, items: list[dict[str, Any]] | None = None) -> None:
        if items is None:
            items = []
            categories = ("books", "audio", "home", "tools")
            for index in range(1, 65):
                category = categories[(index - 1) % len(categories)]
                items.append({
                    "id": f"item-{index:03d}",
                    "name": f"{category.title()} product {index:02d}",
                    "category": category,
                    "price_cents": 500 + index * 137,
                    "in_stock": index % 5 != 0,
                })
        ordered = sorted((dict(item) for item in items), key=lambda item: item["id"])
        assert ordered and len({item["id"] for item in ordered}) == len(ordered)
        self._items = tuple(ordered)

    @property
    def total(self) -> int:
        return len(self._items)

    def all(self) -> list[dict[str, Any]]:
        return [dict(item) for item in self._items]

    def page(self, offset: int, limit: int) -> list[dict[str, Any]]:
        assert offset >= 0 and limit > 0
        return [dict(item) for item in self._items[offset:offset + limit]]

    def get(self, item_id: str) -> dict[str, Any] | None:
        for item in self._items:
            if item["id"] == item_id:
                return dict(item)
        return None
'''

SEED_APP = r'''from __future__ import annotations

import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from .store import CatalogStore

Response = tuple[int, dict[str, Any]]

def error(code: str, message: str, status: int = 400) -> Response:
    return status, {"error": code, "message": message}

def number(raw: str, code: str, minimum: int, maximum: int | None) -> int | Response:
    if re.fullmatch(r"[0-9]+", raw) is None:
        return error(code, "expected a decimal integer")
    value = int(raw)
    if value < minimum or (maximum is not None and value > maximum):
        return error(code, "integer is outside the allowed range")
    return value

class CatalogApplication:
    def __init__(self, store: CatalogStore | None = None) -> None:
        self.store = store or CatalogStore()

    def handle(self, method: str, target: str) -> Response:
        split = urlsplit(target)
        path = split.path
        pairs = parse_qsl(split.query, keep_blank_values=True)
        if method != "GET":
            return error("method_not_allowed", "only GET is supported", 405)
        if path == "/health":
            return 200, {"status": "ok", "items": self.store.total}
        if path == "/v1/items":
            return self._v1(pairs)
        if path.startswith("/v1/items/"):
            return self._lookup(path.removeprefix("/v1/items/"))
        return error("not_found", "unknown endpoint", 404)

    def _v1(self, pairs: list[tuple[str, str]]) -> Response:
        values: dict[str, str] = {}
        for key, value in pairs:
            if key not in ("offset", "limit") or key in values:
                return error("invalid_query", "v1 accepts one offset and one limit")
            values[key] = value
        offset = number(values.get("offset", "0"), "invalid_offset", 0, None)
        if isinstance(offset, tuple):
            return offset
        limit = number(values.get("limit", "20"), "invalid_limit", 1, 100)
        if isinstance(limit, tuple):
            return limit
        items = self.store.page(offset, limit)
        next_offset = offset + len(items) if offset + len(items) < self.store.total else None
        return 200, {
            "items": items,
            "offset": offset,
            "limit": limit,
            "next_offset": next_offset,
            "total": self.store.total,
        }

    def _lookup(self, item_id: str) -> Response:
        item = self.store.get(item_id)
        if item is None:
            return error("not_found", "item does not exist", 404)
        return 200, item

class CatalogHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        status, payload = self.server.application.handle("GET", self.path)
        body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        pass

def create_server(host: str = "127.0.0.1", port: int = 0) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), CatalogHandler)
    server.application = CatalogApplication()
    return server
'''

PAGINATION = r'''from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re

_KEY = b"repo-api-migration-catalog-cursor-v2"

def _segment(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

def encode_cursor(offset: int, version: int = 2) -> str:
    assert type(offset) is int and offset >= 0 and type(version) is int
    payload = json.dumps(
        {"offset": offset, "v": version}, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return f"{_segment(payload)}.{_segment(hmac.new(_KEY, payload, hashlib.sha256).digest())}"

def _decode_segment(segment: str) -> bytes:
    if not segment or re.fullmatch(r"[A-Za-z0-9_-]+", segment) is None:
        raise ValueError("invalid base64url")
    raw = base64.b64decode(segment + "=" * (-len(segment) % 4), altchars=b"-_", validate=True)
    if _segment(raw) != segment:
        raise ValueError("non-canonical base64url")
    return raw

def decode_cursor(token: str, item_count: int) -> int:
    assert type(item_count) is int and item_count >= 0
    try:
        if len(token) > 512 or token.count(".") != 1:
            raise ValueError("invalid cursor shape")
        encoded_payload, encoded_signature = token.split(".")
        payload = _decode_segment(encoded_payload)
        signature = _decode_segment(encoded_signature)
        expected = hmac.new(_KEY, payload, hashlib.sha256).digest()
        if not hmac.compare_digest(signature, expected):
            raise ValueError("signature mismatch")
        value = json.loads(payload.decode("utf-8"))
        canonical = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
        if canonical != payload or set(value) != {"offset", "v"}:
            raise ValueError("invalid cursor schema")
        if type(value["v"]) is not int or value["v"] != 2:
            raise ValueError("wrong cursor version")
        offset = value["offset"]
        if type(offset) is not int or not 0 <= offset <= item_count:
            raise ValueError("invalid cursor offset")
        return offset
    except (ValueError, UnicodeError, json.JSONDecodeError, TypeError) as exc:
        raise ValueError("invalid_cursor") from exc
'''

V2_METHOD = r'''    def _v2(self, pairs: list[tuple[str, str]]) -> Response:
        values: dict[str, str] = {}
        for key, value in pairs:
            if key == "offset":
                return error("invalid_cursor", "v1 offsets are not v2 cursors")
            if key not in ("limit", "cursor"):
                return error("unknown_parameter", f"unknown query parameter: {key}")
            if key in values:
                return error("invalid_limit" if key == "limit" else "invalid_cursor", "duplicate parameter")
            values[key] = value
        raw_limit = values.get("limit", "20")
        if re.fullmatch(r"[1-9][0-9]*", raw_limit) is None:
            return error("invalid_limit", "limit must be a canonical decimal integer")
        limit = number(raw_limit, "invalid_limit", 1, 50)
        if isinstance(limit, tuple):
            return limit
        cursor = values.get("cursor")
        if cursor is None:
            offset = 0
        else:
            try:
                offset = decode_cursor(cursor, self.store.total)
            except ValueError:
                return error("invalid_cursor", "cursor is malformed, modified, or expired")
        items = self.store.page(offset, limit)
        following = offset + len(items)
        next_cursor = encode_cursor(following) if following < self.store.total else None
        return 200, {"items": items, "next_cursor": next_cursor, "total": self.store.total}

'''

GOLD_APP = SEED_APP.replace(
    "from .store import CatalogStore",
    "from .pagination import decode_cursor, encode_cursor\nfrom .store import CatalogStore",
).replace(
    '        if path == "/v1/items":\n            return self._v1(pairs)\n',
    '        if path == "/v1/items":\n            return self._v1(pairs)\n'
    '        if path == "/v2/items":\n            return self._v2(pairs)\n',
).replace("    def _lookup", V2_METHOD + "    def _lookup")

SEED_ERRORS = r'''from __future__ import annotations

class CatalogError(Exception):
    pass

class TransportError(CatalogError):
    pass

class InvalidResponse(CatalogError):
    pass

class ApiError(CatalogError):
    def __init__(self, status: int, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.status = status
        self.code = code
'''

GOLD_ERRORS = SEED_ERRORS + r'''
class InvalidCursorError(ApiError):
    pass

class InvalidLimitError(ApiError):
    pass
'''

SEED_CLIENT = r'''from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from typing import Any, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import urlopen

from .errors import ApiError, InvalidResponse, TransportError

class Transport(Protocol):
    def request(self, method: str, path: str, params: Mapping[str, str]) -> tuple[int, Any]: ...

class UrllibTransport:
    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")

    def request(self, method: str, path: str, params: Mapping[str, str]) -> tuple[int, Any]:
        url = f"{self.base_url}{path}"
        if params:
            url = f"{url}?{urlencode(sorted(params.items()))}"
        try:
            with urlopen(url, timeout=10.0) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))
        except (URLError, ValueError) as exc:
            raise TransportError(str(exc)) from exc

class CatalogClient:
    def __init__(self, transport: Transport) -> None:
        self.transport = transport

    def _request(self, path: str, params: Mapping[str, str]) -> dict[str, Any]:
        status, payload = self.transport.request("GET", path, params)
        if status >= 400:
            if not isinstance(payload, dict):
                raise InvalidResponse("error response is not an object")
            raise ApiError(status, str(payload.get("error", "unknown")), str(payload.get("message", "")))
        if not isinstance(payload, dict):
            raise InvalidResponse("response is not an object")
        return payload

    def list_items(self, offset: int = 0, limit: int = 20) -> dict[str, Any]:
        assert type(offset) is int and offset >= 0 and type(limit) is int and 1 <= limit <= 100
        return self._request("/v1/items", {"offset": str(offset), "limit": str(limit)})

    def iter_items(self, limit: int = 20) -> Iterator[dict[str, Any]]:
        offset = 0
        for _ in range(10_000):
            page = self.list_items(offset, limit)
            items = page.get("items")
            if not isinstance(items, list):
                raise InvalidResponse("items must be a list")
            for item in items:
                yield item
            following = page.get("next_offset")
            if following is None:
                return
            if type(following) is not int or following <= offset:
                raise InvalidResponse("next_offset did not advance")
            offset = following
        raise InvalidResponse("pagination exceeded 10000 pages")

    def get_item(self, item_id: str) -> dict[str, Any]:
        assert item_id and "/" not in item_id
        return self._request(f"/v1/items/{item_id}", {})
'''

GOLD_CLIENT = r'''from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import urlopen

from .errors import (
    ApiError,
    InvalidCursorError,
    InvalidLimitError,
    InvalidResponse,
    TransportError,
)

class Transport(Protocol):
    def request(self, method: str, path: str, params: Mapping[str, str]) -> tuple[int, Any]: ...

class UrllibTransport:
    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")

    def request(self, method: str, path: str, params: Mapping[str, str]) -> tuple[int, Any]:
        url = f"{self.base_url}{path}"
        if params:
            url = f"{url}?{urlencode(sorted(params.items()))}"
        try:
            with urlopen(url, timeout=10.0) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))
        except (URLError, ValueError) as exc:
            raise TransportError(str(exc)) from exc

def load_contract(path: str | Path | None = None) -> dict[str, Any]:
    contract_path = Path(path) if path is not None else Path(__file__).resolve().parent.parent / "contracts/items.page.v2.json"
    value = json.loads(contract_path.read_text(encoding="utf-8"))
    assert value["method"] == "GET" and value["name"] == "items.page.v2"
    assert 1 <= value["default_limit"] <= value["max_limit"]
    return value

class CatalogClient:
    def __init__(self, transport: Transport, contract_path: str | Path | None = None) -> None:
        self.transport = transport
        self.contract = load_contract(contract_path)

    def _request(self, path: str, params: Mapping[str, str]) -> dict[str, Any]:
        status, payload = self.transport.request("GET", path, params)
        if status >= 400:
            if not isinstance(payload, dict):
                raise InvalidResponse("error response is not an object")
            code = str(payload.get("error", "unknown"))
            message = str(payload.get("message", ""))
            error_type = {
                self.contract["errors"]["invalid_cursor"]: InvalidCursorError,
                self.contract["errors"]["invalid_limit"]: InvalidLimitError,
            }.get(code, ApiError)
            raise error_type(status, code, message)
        if not isinstance(payload, dict):
            raise InvalidResponse("response is not an object")
        return payload

    def list_items(self, offset: int = 0, limit: int = 20) -> dict[str, Any]:
        assert type(offset) is int and offset >= 0 and type(limit) is int and 1 <= limit <= 100
        return self._request("/v1/items", {"offset": str(offset), "limit": str(limit)})

    def list_page(self, limit: int | None = None, cursor: str | None = None) -> dict[str, Any]:
        selected = self.contract["default_limit"] if limit is None else limit
        if type(selected) is not int or not 1 <= selected <= self.contract["max_limit"]:
            raise InvalidLimitError(400, self.contract["errors"]["invalid_limit"], "invalid page limit")
        parameters = self.contract["parameters"]
        params = {parameters["limit"]: str(selected)}
        if cursor is not None:
            if not isinstance(cursor, str) or not cursor:
                raise InvalidCursorError(400, self.contract["errors"]["invalid_cursor"], "empty cursor")
            params[parameters["cursor"]] = cursor
        page = self._request(self.contract["path"], params)
        fields = self.contract["response"]
        if not isinstance(page.get(fields["items"]), list):
            raise InvalidResponse("items must be a list")
        following = page.get(fields["next_cursor"])
        if following is not None and (not isinstance(following, str) or not following):
            raise InvalidResponse("next_cursor must be a string or null")
        return page

    def iter_items(self, limit: int | None = None) -> Iterator[dict[str, Any]]:
        cursor = None
        seen: set[str] = set()
        fields = self.contract["response"]
        for _ in range(10_000):
            page = self.list_page(limit, cursor)
            for item in page[fields["items"]]:
                yield item
            cursor = page[fields["next_cursor"]]
            if cursor is None:
                return
            if cursor in seen:
                raise InvalidResponse("cursor repeated")
            seen.add(cursor)
        raise InvalidResponse("pagination exceeded 10000 pages")

    def get_item(self, item_id: str) -> dict[str, Any]:
        assert item_id and "/" not in item_id
        return self._request(f"/v1/items/{item_id}", {})
'''

CONTRACT_V1 = r'''{
  "name": "items.page.v1",
  "method": "GET",
  "path": "/v1/items",
  "parameters": {"offset": "offset", "limit": "limit"},
  "default_limit": 20,
  "max_limit": 100,
  "response": {"items": "items", "next_offset": "next_offset", "total": "total"},
  "errors": {"invalid_offset": "invalid_offset", "invalid_limit": "invalid_limit"}
}
'''

CONTRACT_V2 = r'''{
  "name": "items.page.v2",
  "method": "GET",
  "path": "/v2/items",
  "parameters": {"limit": "limit", "cursor": "cursor"},
  "default_limit": 20,
  "max_limit": 50,
  "response": {"items": "items", "next_cursor": "next_cursor", "total": "total"},
  "errors": {
    "invalid_cursor": "invalid_cursor",
    "invalid_limit": "invalid_limit",
    "unknown_parameter": "unknown_parameter"
  },
  "cursor": {
    "format": "base64url-json.base64url-hmac-sha256",
    "version": 2,
    "description": "Opaque tamper-evident cursor; clients must not parse or construct it."
  }
}
'''

CONTRACT_PIN = json.dumps({
    "contract": "items.page.v2",
    "sha256": hashlib.sha256(CONTRACT_V2.encode("utf-8")).hexdigest(),
}, indent=2) + "\n"

SEED_FILES = {
    "README.md": """# Catalog service\n\nThis repository contains a stdlib JSON catalog API and its Python SDK. The store has 64 deterministic items.\nRun `python -m unittest discover -s tests/server` and `python -m unittest discover -s tests/sdk`.\nStart the API with `python -m server`; it listens on `PORT` or 8080.\n""",
    "docs/pagination.md": """# Offset to cursor migration\n\nOffset pages drift when catalog entries change and force clients to understand storage positions. v2 replaces offsets with opaque, authenticated cursors. v1 remains supported without behavioral changes.\n\n`GET /v2/items` accepts only `limit` and `cursor`. The default limit is 20, the maximum is 50, and limits must be canonical decimal integers from 1 through the maximum. Bad limits return HTTP 400 `invalid_limit`. Unknown parameters return HTTP 400 `unknown_parameter`, except v1-style `offset`, which returns `invalid_cursor`.\n\nCursors use a strict versioned JSON schema and an HMAC-SHA256 signature in unpadded base64url. Malformed, truncated, modified, wrong-version, non-canonical, or v1-style cursor values return HTTP 400 `invalid_cursor`. Pages have stable ascending item-id order. Every response contains `items`, `total`, and `next_cursor`; `next_cursor` is null exactly when no following page exists.\n\nThe backend publishes `contracts/items.page.v2.json` as the machine-readable source of endpoint and parameter names, limits, response fields, and errors. The SDK loads that file at runtime and pins its SHA-256.\n""",
    "contracts/items.page.v1.json": CONTRACT_V1,
    "server/__init__.py": "from .app import CatalogApplication, create_server\nfrom .store import CatalogStore\n",
    "server/__main__.py": """import os\n\nfrom .app import create_server\n\nserver = create_server(\"0.0.0.0\", int(os.environ.get(\"PORT\", \"8080\")))\ntry:\n    server.serve_forever()\nfinally:\n    server.server_close()\n""",
    "server/app.py": SEED_APP,
    "server/store.py": STORE,
    "sdk/__init__.py": "from .client import CatalogClient, Transport, UrllibTransport\nfrom .errors import ApiError, CatalogError, InvalidResponse, TransportError\n",
    "sdk/client.py": SEED_CLIENT,
    "sdk/errors.py": SEED_ERRORS,
    "tests/__init__.py": "",
    "tests/server/__init__.py": "",
    "tests/server/test_app.py": r'''from __future__ import annotations

import unittest

from server.app import CatalogApplication

class V1ServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.app = CatalogApplication()

    def test_health_and_seed_size(self) -> None:
        status, body = self.app.handle("GET", "/health")
        self.assertEqual((status, body["status"]), (200, "ok"))
        self.assertGreaterEqual(body["items"], 57)

    def test_offset_pages_and_lookup(self) -> None:
        status, first = self.app.handle("GET", "/v1/items?offset=0&limit=7")
        self.assertEqual(status, 200)
        self.assertEqual(len(first["items"]), 7)
        status, second = self.app.handle("GET", f"/v1/items?offset={first['next_offset']}&limit=7")
        self.assertEqual(status, 200)
        self.assertNotEqual(first["items"][0]["id"], second["items"][0]["id"])
        status, item = self.app.handle("GET", "/v1/items/item-003")
        self.assertEqual((status, item["id"]), (200, "item-003"))

    def test_v1_validation_and_last_page(self) -> None:
        self.assertEqual(self.app.handle("GET", "/v1/items?limit=0")[1]["error"], "invalid_limit")
        self.assertEqual(self.app.handle("GET", "/v1/items?offset=x")[1]["error"], "invalid_offset")
        status, page = self.app.handle("GET", "/v1/items?offset=60&limit=10")
        self.assertEqual(status, 200)
        self.assertIsNone(page["next_offset"])
        self.assertEqual(len(page["items"]), 4)
''',
    "tests/sdk/__init__.py": "",
    "tests/sdk/test_client.py": r'''from __future__ import annotations

import unittest
from collections.abc import Mapping
from typing import Any

from sdk.client import CatalogClient

class FakeV1Transport:
    def request(self, method: str, path: str, params: Mapping[str, str]) -> tuple[int, Any]:
        if path.startswith("/v1/items/"):
            item_id = path.rsplit("/", 1)[-1]
            return 200, {"id": item_id, "name": "One item"}
        offset = int(params.get("offset", "0"))
        limit = int(params.get("limit", "20"))
        items = [{"id": f"item-{index:03d}"} for index in range(offset, min(offset + limit, 23))]
        following = offset + len(items) if offset + len(items) < 23 else None
        return 200, {"items": items, "next_offset": following, "total": 23}

class SdkTests(unittest.TestCase):
    def test_list_and_lookup(self) -> None:
        client = CatalogClient(FakeV1Transport())
        self.assertEqual(len(client.list_items(2, 5)["items"]), 5)
        self.assertEqual(client.get_item("item-003")["id"], "item-003")

    def test_iter_items_follows_offsets(self) -> None:
        client = CatalogClient(FakeV1Transport())
        items = list(client.iter_items(limit=7))
        self.assertEqual(len(items), 23)
        self.assertEqual([item["id"] for item in items], [f"item-{index:03d}" for index in range(23)])
''',
}

BACKEND_GOLD = {
    "server/app.py": GOLD_APP,
    "server/pagination.py": PAGINATION,
    "contracts/items.page.v2.json": CONTRACT_V2,
}

CLIENT_GOLD = {
    "sdk/client.py": GOLD_CLIENT,
    "sdk/errors.py": GOLD_ERRORS,
    "sdk/__init__.py": "from .client import CatalogClient, Transport, UrllibTransport, load_contract\nfrom .errors import ApiError, CatalogError, InvalidCursorError, InvalidLimitError, InvalidResponse, TransportError\n",
    "sdk/contract_pin.json": CONTRACT_PIN,
    "tests/sdk/test_client.py": r'''from __future__ import annotations

import unittest
from collections.abc import Mapping
from typing import Any

from sdk.client import CatalogClient

class FakeV2Transport:
    def request(self, method: str, path: str, params: Mapping[str, str]) -> tuple[int, Any]:
        if path.startswith("/v1/items/"):
            return 200, {"id": path.rsplit("/", 1)[-1]}
        self.check(path, params)
        offset = int(params.get("cursor", "0"))
        limit = int(params.get("limit", "20"))
        items = [{"id": f"item-{index:03d}"} for index in range(offset, min(offset + limit, 23))]
        following = str(offset + len(items)) if offset + len(items) < 23 else None
        return 200, {"items": items, "next_cursor": following, "total": 23}

    def check(self, path: str, params: Mapping[str, str]) -> None:
        if path != "/v2/items" or set(params) - {"limit", "cursor"}:
            raise AssertionError("SDK did not use the committed v2 contract")

class SdkTests(unittest.TestCase):
    def test_list_page_and_lookup(self) -> None:
        client = CatalogClient(FakeV2Transport())
        self.assertEqual(len(client.list_page(limit=5)["items"]), 5)
        self.assertEqual(client.get_item("item-003")["id"], "item-003")

    def test_iter_items_follows_cursors(self) -> None:
        client = CatalogClient(FakeV2Transport())
        items = list(client.iter_items(limit=7))
        self.assertEqual(len(items), 23)
        self.assertEqual([item["id"] for item in items], [f"item-{index:03d}" for index in range(23)])
''',
}
