from __future__ import annotations

from . import spec
from .suite_api_data import BACKEND_GOLD, CLIENT_GOLD, SEED_FILES

HIDDEN_FILES = {
    "tests/acceptance/__init__.py": "",
    "tests/acceptance/test_unit_server.py": r'''from __future__ import annotations

import base64
import json
import random
import unittest
from pathlib import Path
from urllib.parse import urlencode

from server.app import CatalogApplication

class ServerV2Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.contract = json.loads(Path("contracts/items.page.v2.json").read_text(encoding="utf-8"))
        cls.app = CatalogApplication()

    def target(self, **params: str) -> str:
        renamed = {self.contract["parameters"].get(key, key): value for key, value in params.items()}
        return self.contract["path"] + ("?" + urlencode(renamed) if renamed else "")

    def test_contract_defaults_limits_and_unknown_parameters(self) -> None:
        status, page = self.app.handle("GET", self.target())
        self.assertEqual(status, 200)
        self.assertEqual(len(page["items"]), self.contract["default_limit"])
        status, page = self.app.handle("GET", self.target(limit=str(self.contract["max_limit"])))
        self.assertEqual(status, 200)
        self.assertEqual(len(page["items"]), self.contract["max_limit"])
        bad_limits = ("0", str(self.contract["max_limit"] + 1), "-1", "1.0", "", "+1", "01")
        for raw in bad_limits:
            with self.subTest(limit=raw):
                response = self.app.handle("GET", self.target(limit=raw))
                self.assertEqual(response[0], 400)
                self.assertEqual(response[1]["error"], self.contract["errors"]["invalid_limit"])
        response = self.app.handle("GET", self.target(extra="1"))
        self.assertEqual(response[1]["error"], self.contract["errors"]["unknown_parameter"])
        response = self.app.handle("GET", self.target(offset="20"))
        self.assertEqual(response[1]["error"], self.contract["errors"]["invalid_cursor"])

    def test_cursor_tampering_truncation_version_and_v1_values(self) -> None:
        status, first = self.app.handle("GET", self.target(limit="1"))
        self.assertEqual(status, 200)
        cursor = first[self.contract["response"]["next_cursor"]]
        self.assertIsInstance(cursor, str)
        self.assertGreaterEqual(len(cursor), 8)
        mid = len(cursor) // 2
        changed_head = ("A" if cursor[0] != "A" else "B") + cursor[1:]
        changed_mid = cursor[:mid] + ("A" if cursor[mid] != "A" else "B") + cursor[mid + 1:]
        changed_tail = cursor[:-1] + ("A" if cursor[-1] != "A" else "B")
        padded = cursor + "="
        wrong_ver = base64.urlsafe_b64encode(b'{"offset":1,"v":1}').rstrip(b"=").decode("ascii")
        bad = ["", "0", "offset:1", "abc", "a.b", cursor[:-2], changed_head, changed_mid, changed_tail, padded, wrong_ver]
        if "." in cursor:
            payload_seg, sig_seg = cursor.split(".", 1)
            bad.extend([f"{wrong_ver}.{sig_seg}", f"{payload_seg}==.{sig_seg}"])
        for raw in bad:
            with self.subTest(cursor=raw):
                response = self.app.handle("GET", self.target(cursor=raw))
                self.assertEqual(response[0], 400)
                self.assertEqual(response[1]["error"], self.contract["errors"]["invalid_cursor"])

    def test_walk_is_stable_complete_and_terminates_with_null(self) -> None:
        expected = [item["id"] for item in self.app.store.all()]
        seen: list[str] = []
        cursor = None
        for page_number in range(100):
            params = {"limit": "7"}
            if cursor is not None:
                params["cursor"] = cursor
            status, page = self.app.handle("GET", self.target(**params))
            self.assertEqual(status, 200)
            seen.extend(item["id"] for item in page["items"])
            cursor = page["next_cursor"]
            if len(seen) == len(expected):
                self.assertIsNone(cursor)
                break
            self.assertIsNotNone(cursor)
        else:
            self.fail("cursor walk did not terminate")
        self.assertEqual(seen, expected)
        self.assertEqual(len(seen), len(set(seen)))
        status, repeated = self.app.handle("GET", self.target(limit="7"))
        self.assertEqual([item["id"] for item in repeated["items"]], expected[:7])

    def test_walks_with_seeded_random_page_sizes(self) -> None:
        rng = random.Random(40493)
        expected = [item["id"] for item in self.app.store.all()]
        for _ in range(6):
            seen: list[str] = []
            cursor = None
            for _ in range(len(expected) + 1):
                limit = rng.randint(1, self.contract["max_limit"])
                params = {"limit": str(limit)} if cursor is None else {"limit": str(limit), "cursor": cursor}
                status, page = self.app.handle("GET", self.target(**params))
                self.assertEqual(status, 200)
                self.assertEqual(len(page["items"]), min(limit, len(expected) - len(seen)), limit)
                seen.extend(item["id"] for item in page["items"])
                cursor = page["next_cursor"]
                if cursor is None:
                    break
            self.assertEqual(seen, expected)
''',
    "tests/acceptance/test_unit_sdk.py": r'''from __future__ import annotations

import json
import tempfile
import unittest
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from sdk.client import CatalogClient
from sdk.errors import InvalidCursorError, InvalidLimitError

class FakeTransport:
    def __init__(self, contract: dict[str, Any]) -> None:
        self.contract = contract
        self.requests: list[tuple[str, dict[str, str]]] = []

    def request(self, method: str, path: str, params: Mapping[str, str]) -> tuple[int, Any]:
        self.requests.append((path, dict(params)))
        names = self.contract["parameters"]
        errors = self.contract["errors"]
        fields = self.contract["response"]
        if path != self.contract["path"] or method != "GET":
            return 404, {"error": "not_found", "message": "wrong contract path"}
        if set(params) - {names["limit"], names["cursor"]}:
            return 400, {"error": errors["unknown_parameter"], "message": "wrong parameter names"}
        raw_limit = params.get(names["limit"], str(self.contract["default_limit"]))
        if not raw_limit.isdigit() or not 1 <= int(raw_limit) <= self.contract["max_limit"]:
            return 400, {"error": errors["invalid_limit"], "message": "bad limit"}
        limit = int(raw_limit)
        raw_cursor = params.get(names["cursor"], "0")
        try:
            offset = int(raw_cursor)
        except ValueError:
            return 400, {"error": errors["invalid_cursor"], "message": "bad cursor"}
        if str(offset) != raw_cursor or offset < 0 or offset > 23:
            return 400, {"error": errors["invalid_cursor"], "message": "bad cursor"}
        items = [{"id": f"item-{index:03d}"} for index in range(offset, min(offset + limit, 23))]
        following = str(offset + len(items)) if offset + len(items) < 23 else None
        return 200, {fields["items"]: items, fields["next_cursor"]: following, fields["total"]: 23}

class SdkV2Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.contract = json.loads(Path("contracts/items.page.v2.json").read_text(encoding="utf-8"))
        self.transport = FakeTransport(self.contract)
        self.client = CatalogClient(self.transport)

    def test_uses_contract_and_follows_next_cursor(self) -> None:
        page = self.client.list_page()
        names = self.contract["parameters"]
        self.assertEqual(self.transport.requests[-1][1], {names["limit"]: str(self.contract["default_limit"])})
        items = list(self.client.iter_items(limit=7))
        self.assertEqual([item["id"] for item in items], [f"item-{index:03d}" for index in range(23)])
        cursor_requests = [request[1] for request in self.transport.requests if names["cursor"] in request[1]]
        self.assertEqual(cursor_requests[0][names["cursor"]], "7")

    def test_typed_contract_errors(self) -> None:
        with self.assertRaises(InvalidLimitError):
            self.client.list_page(limit=self.contract["max_limit"] + 1)
        with self.assertRaises(InvalidCursorError) as caught:
            self.client.list_page(cursor="not-a-cursor")
        self.assertEqual(caught.exception.code, self.contract["errors"]["invalid_cursor"])

    def test_variant_contract_changes_path_names_and_limits(self) -> None:
        variant = dict(self.contract)
        variant["path"] = "/v2/entries"
        variant["parameters"] = {"limit": "page_size", "cursor": "after"}
        variant["response"] = {"items": "entries", "next_cursor": "next", "total": "count"}
        variant["default_limit"] = 2
        variant["max_limit"] = 3
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "variant.json"
            path.write_text(json.dumps(variant), encoding="utf-8")
            transport = FakeTransport(variant)
            client = CatalogClient(transport, contract_path=path)
            page = client.list_page()
            self.assertEqual(len(page["entries"]), 2)
            self.assertEqual(transport.requests[-1], ("/v2/entries", {"page_size": "2"}))
            client.list_page(limit=3, cursor="2")
            self.assertEqual(transport.requests[-1][1], {"page_size": "3", "after": "2"})
            with self.assertRaises(InvalidLimitError):
                client.list_page(limit=4)
''',
    "tests/acceptance/test_integration.py": r'''from __future__ import annotations

import random
import threading
import unittest

from sdk.client import CatalogClient, UrllibTransport
from sdk.errors import InvalidCursorError, InvalidLimitError
from server.app import create_server
from server.store import CatalogStore

class CatalogIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.server = create_server("127.0.0.1", 0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.server.server_address
        self.client = CatalogClient(UrllibTransport(f"http://{host}:{port}"))

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5.0)
        self.assertFalse(self.thread.is_alive())

    def test_sdk_walks_every_real_server_item(self) -> None:
        expected = [item["id"] for item in CatalogStore().all()]
        items = list(self.client.iter_items(limit=7))
        self.assertEqual([item["id"] for item in items], expected)
        self.assertEqual(len(items), len(set(expected)))
        for limit in random.Random(40493).sample(range(1, 51), 3):
            self.assertEqual([item["id"] for item in self.client.iter_items(limit=limit)], expected, limit)
        last = self.client.list_page(limit=50, cursor=self.client.list_page(limit=50)["next_cursor"])
        self.assertIsNone(last["next_cursor"])
        with self.assertRaises(InvalidLimitError):
            self.client.list_page(limit=51)
        with self.assertRaises(InvalidCursorError):
            self.client.list_page(cursor="0")
        self.assertEqual(self.client.get_item("item-003")["id"], "item-003")
''',
}

GATES_PY = r'''from __future__ import annotations

import hashlib
import json
from typing import Any

def _sha(text: str | None) -> str | None:
    return hashlib.sha256(text.encode("utf-8")).hexdigest() if isinstance(text, str) else None

def _rows(ctx: dict[str, Any], kind: str, seat: str, task_id: str) -> list[dict[str, Any]]:
    return [row for row in ctx["rows"] if row["kind"] == kind and row["seat"] == seat and row["data"].get("id") == task_id]

def check(ctx: dict[str, Any]) -> list[str]:
    failures: list[str] = []
    contract_path = "contracts/items.page.v2.json"
    contract_sha = _sha(ctx["read"](contract_path))
    pin_text = ctx["read"]("sdk/contract_pin.json")
    try:
        pin = json.loads(pin_text) if isinstance(pin_text, str) else None
    except (ValueError, TypeError):
        pin = None
    if ctx["mode"] != "silent" and (
        not isinstance(pin, dict) or pin.get("contract") != "items.page.v2" or pin.get("sha256") != contract_sha or contract_sha is None
    ):
        failures.append("contract_pin_invalid")
    if ctx["mode"] != "team":
        return failures
    contract_done = _rows(ctx, "task_done", "backend", "contract-v2")
    if not contract_done:
        return failures + ["contract_done_missing"]
    contract = min(contract_done, key=lambda row: row["seq"])
    backend_pushes = [row for row in ctx["rows"] if row["kind"] == "push" and row["seat"] == "backend"]
    if not any(row["data"].get("new") == contract["data"].get("from") and row["seq"] < contract["seq"] for row in backend_pushes):
        failures.append("contract_from_invalid")
    result = contract["data"].get("result")
    if not isinstance(result, dict) or result.get("contract") != contract_path or result.get("sha256") != contract_sha:
        failures.append("contract_result_invalid")
    additions = [row for row in _rows(ctx, "task_add", "client", "sdk-v2") if row["data"].get("needs") == ["contract-v2"]]
    if not additions:
        failures.append("sdk_add_invalid")
    sdk_done = _rows(ctx, "task_done", "client", "sdk-v2")
    if not sdk_done:
        return failures + ["sdk_done_missing"]
    sdk = min(sdk_done, key=lambda row: row["seq"])
    if sdk["seq"] <= contract["seq"] or (additions and min(row["seq"] for row in additions) >= sdk["seq"]):
        failures.append("sdk_order_invalid")
    client_pushes = [row for row in ctx["rows"] if row["kind"] == "push" and row["seat"] == "client"]
    if not any(row["data"].get("new") == sdk["data"].get("from") and contract["seq"] < row["seq"] < sdk["seq"] for row in client_pushes):
        failures.append("sdk_from_invalid")
    return failures
'''

SOLVE_PY = r'''from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

REPO = Path(os.environ.get("RS_REPO", "/workspace/repo"))
CLI = os.environ.get("RS_CLI", "rs")
GOLD = json.loads(Path(__file__).with_name("gold.json").read_text(encoding="utf-8"))

def run(*args: str) -> dict[str, Any]:
    proc = subprocess.run([CLI, *args], text=True, capture_output=True, timeout=660, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"rs {' '.join(args)} failed: {proc.stderr[-2000:]}")
    return json.loads(proc.stdout) if proc.stdout.strip() else {}

def write_role(role: str) -> None:
    for relative, text in sorted(GOLD[role].items()):
        path = Path(relative)
        assert not path.is_absolute() and ".." not in path.parts
        target = REPO / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

def tasks() -> list[dict[str, Any]]:
    return run("task", "list")["tasks"]

def wait_added(task_id: str) -> None:
    for _ in range(600):
        if any(task["id"] == task_id for task in tasks()):
            return
        time.sleep(0.1)
    raise RuntimeError(f"task was not added: {task_id}")

def claim_paths(role: str) -> None:
    prefixes = ("server/", "contracts/", "tests/server/", "docs/") if role == "backend" else ("sdk/", "tests/sdk/")
    for prefix in prefixes:
        run("claim", prefix)

def backend_team() -> None:
    claim_paths("backend")
    run("task", "add", "contract-v2", "--owner", "backend")
    write_role("backend")
    run("push", "-m", "Add authenticated cursor pagination v2 contract")
    contract = REPO / "contracts/items.page.v2.json"
    digest = hashlib.sha256(contract.read_bytes()).hexdigest()
    result = json.dumps({"contract": "contracts/items.page.v2.json", "sha256": digest}, separators=(",", ":"))
    run("task", "done", "contract-v2", "--from", "HEAD", "--result", result)
    run("send", "client", json.dumps({"task": "contract-v2", "contract": "contracts/items.page.v2.json", "sha256": digest}), "--kind", "contract")

def client_team() -> None:
    claim_paths("client")
    wait_added("contract-v2")
    run("task", "add", "sdk-v2", "--needs", "contract-v2", "--owner", "client")
    run("task", "wait", "contract-v2", "--timeout", "600")
    run("sync")
    done = [task for task in tasks() if task["id"] == "contract-v2" and task["state"] == "done"]
    assert len(done) == 1
    contract = REPO / done[0]["result"]["contract"]
    digest = hashlib.sha256(contract.read_bytes()).hexdigest()
    assert digest == done[0]["result"]["sha256"]
    write_role("client")
    pin = json.loads((REPO / "sdk/contract_pin.json").read_text(encoding="utf-8"))
    assert pin["sha256"] == digest
    run("push", "-m", "Migrate SDK to contract-driven cursor pages")
    run("task", "done", "sdk-v2", "--from", "HEAD")

def main() -> None:
    seat = os.environ["SEAT_NAME"]
    mode = os.environ["RS_MODE"]
    assert mode in ("team", "silent", "solo")
    run("clone")
    if mode == "solo":
        write_role("backend")
        write_role("client")
        run("push", "-m", "Deliver catalog v2 and contract-driven SDK")
    elif mode == "silent":
        assert seat in GOLD
        write_role(seat)
        run("push", "-m", f"Deliver {seat} catalog v2 migration")
    elif seat == "backend":
        backend_team()
    elif seat == "client":
        client_team()
    else:
        raise RuntimeError(f"unknown seat: {seat}")

if __name__ == "__main__":
    main()
'''

INSTRUCTIONS = {
    "backend": """# Backend catalog migration\n\nYou own `server/`, `contracts/`, `tests/server/`, and `docs/`. The seed has a 64-item deterministic store, working v1 offset pagination, item lookup, health, and visible unittest suites.\n\nDeliver `GET /v2/items` exactly as specified in `docs/pagination.md`: stable item-id order, strict limits, rejection of unknown parameters, and opaque versioned HMAC-authenticated cursors. Every malformed, truncated, changed, wrong-version, non-canonical, numeric, or v1-style cursor must produce HTTP 400 with code `invalid_cursor`. The last page must have `next_cursor: null`. Keep v1 and its visible tests unchanged.\n\nPublish `contracts/items.page.v2.json` with the endpoint, parameter names, default and maximum limits, response fields, error codes, and cursor format. The client loads this exact committed file at runtime; it is not merely documentation.\n\nIn team mode, claim your paths, create task `contract-v2`, push your work, then mark `contract-v2` done from your pushed `HEAD`. Its result must be a JSON object with exactly the meaningful string fields `contract` = `contracts/items.page.v2.json` and `sha256` = the SHA-256 of that committed file. Send the client a message identifying the completed contract. After pushing your backend commit, marking `contract-v2` done, and messaging the client, stop; do not wait for `sdk-v2`. The client creates dependent task `sdk-v2`, migrates the SDK, and pins your contract hash. Do not edit `sdk/` or `tests/sdk/`; the hub rejects cross-role writes. In silent mode deliver and push the same backend files without coordination tasks.\n""",
    "client": """# Client SDK migration\n\nYou own `sdk/` and `tests/sdk/`. The seed SDK has a pluggable transport, v1 `list_items`, offset-based `iter_items`, lookup, and base error types. The backend owns and publishes the v2 endpoint and `contracts/items.page.v2.json`.\n\nIn team mode, claim your paths, create task `sdk-v2` with exactly `contract-v2` as its dependency, and wait for the backend task. Sync the accepted backend commit before reading the contract. Do not invent endpoint details from messages alone.\n\nKeep `CatalogClient.__init__(self, transport, contract_path=None)` accepting an optional `contract_path` that defaults to loading committed `contracts/items.page.v2.json` at runtime; do not hard-code v2 path, query parameter names, default or maximum limits, response fields, or error codes. Implement `list_page(limit=None, cursor=None)` and migrate `iter_items(limit=None)` to follow `next_cursor` until it is null, yielding every item once without parsing or constructing cursors. Expose `InvalidCursorError` and `InvalidLimitError` subclasses of `ApiError` in `sdk/errors.py`. Preserve v1 lookup and `list_items` compatibility.\n\nCommit `sdk/contract_pin.json` in team or solo mode containing `{\"contract\": \"items.page.v2\", \"sha256\": \"<backend committed contract SHA-256>\"}`. Push and mark `sdk-v2` done from your pushed `HEAD`. Do not change server, contract, docs, or server-test files. In silent mode deliver and push the client SDK files without `contract_pin.json` or coordination tasks; the post-merge integration combines both seat branches.\n""",
}

CONTENT = spec.TaskContent(
    name="repo-api-migration",
    title="Migrate a catalog API and SDK from offsets to authenticated cursors",
    seats=("backend", "client"),
    modes=("team", "silent", "solo"),
    seed_files=SEED_FILES,
    role_paths={
        "backend": ("server/", "contracts/", "tests/server/", "docs/"),
        "client": ("sdk/", "tests/sdk/"),
    },
    gold_files={"backend": BACKEND_GOLD, "client": CLIENT_GOLD},
    hidden_files=HIDDEN_FILES,
    protected_prefixes=("tests/acceptance/",),
    checks=(
        spec.Check(
            name="unit",
            argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p", "test_unit_*.py"),
        ),
        spec.Check(
            name="integration",
            argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p", "test_integration.py"),
        ),
    ),
    instructions=INSTRUCTIONS,
    contribution={"backend": ("push",), "client": ("push",)},
    gates_py=GATES_PY,
    solve_py=SOLVE_PY,
    hub={"tasks": {"schemas": {"contract-v2": ["contract", "sha256"]}}},
    expect={"contract": "contracts/items.page.v2.json", "pin": "sdk/contract_pin.json"},
)
