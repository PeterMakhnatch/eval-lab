WEBHOOK_SPEC = """# Signed webhook ingress and idempotent dispatch

A sender delivers events at least once. It retries after a timeout, may re-serialize and re-sign
the same event, and an attacker may replay or alter a captured request. `ingress/` authenticates a
request and reduces it to a canonical envelope. `ledger/` records each delivery of each tenant in
SQLite and dispatches it to a handler, so that one receipt is committed for one delivery.

Use only Python's standard library, without threads or network services. Times are whole Unix
seconds passed as exact `int` objects (never `bool`). A type in this contract means the exact
built-in type, not a subclass.

## Wire format

A request is `(headers, body)`. `headers` is a `dict` of `str` names to `str` values, and `body` is
a `bytes` object of at most 65536 bytes.

Header normalization: a name is valid only if it is nonempty and has just ASCII letters, digits,
`-` and `_`; names are never trimmed. The normalized name is its ASCII lowercase form, and two
names with one normalized form are an error. The normalized value has its leading and trailing
spaces (U+0020) and horizontal tabs (U+0009) removed, and no other character.

Four headers are required. After normalization each value must match its pattern completely:

| header | pattern |
| --- | --- |
| `x-webhook-tenant` | `[a-z0-9][a-z0-9_-]{0,31}` |
| `x-webhook-delivery` | `[A-Za-z0-9][A-Za-z0-9_-]{0,63}` |
| `x-webhook-timestamp` | `[1-9][0-9]{0,11}` (ASCII digits) |
| `x-webhook-signature` | `v1=` and 64 lowercase hexadecimal digits |

Other valid headers are ignored. The signature is `"v1=" + HMAC-SHA256(secret, message)` in
lowercase hexadecimal, where `message` is the ASCII bytes of `v1.<tenant>.<delivery>.<timestamp>.`
followed by the exact body bytes. `secrets` is a `dict` of tenant id to `bytes` key. Compare
signatures with `hmac.compare_digest`. A request of an unknown tenant must be indistinguishable
from a request with a wrong signature.

The body is an event: strict UTF-8 JSON text (no byte order mark, no other encoding) of an object
with exactly the members `id`, `type` and `data`. `id` equals the delivery header. `type` is a
string that matches `[a-z][a-z0-9_.]{0,63}` completely. `data` is an object. Reject duplicate
member names at any depth, `NaN`, `Infinity`, `-Infinity`, numbers that overflow to a non-finite
value, and strings that are not Unicode scalar values (lone surrogates).

## Shared contract values

Canonical JSON is `json.dumps(obj, sort_keys=True, separators=(',', ':'), ensure_ascii=False,
allow_nan=False).encode('utf-8')`. A digest is the lowercase hexadecimal SHA-256 of canonical JSON.

The payload digest of a delivery is the digest of
`{"tenant_id": tenant, "delivery_id": delivery, "type": event["type"], "data": event["data"]}`.
It ignores the timestamp, the signature and the JSON spelling of the body. A re-serialized and
re-signed retry has the digest of the original delivery; any other event content does not.

The replay window is 300 seconds on both sides and inclusive: a request is fresh exactly when
`abs(now - timestamp) <= 300`.

Error codes and statuses are exactly:

| code | status | meaning |
| --- | --- | --- |
| `malformed_request` | 400 | invalid headers, required value, or body type or size |
| `bad_signature` | 401 | unknown tenant or signature mismatch |
| `stale_timestamp` | 400 | authenticated request outside the replay window |
| `invalid_envelope` | 422 | authenticated, fresh body that is not a valid event |
| `payload_conflict` | 409 | known delivery with another payload digest |
| `attempts_exhausted` | 429 | pending delivery that used all attempts |
| `handler_failed` | 500 | handler error; the delivery stays pending |

The checks run in the order of this table, and the first failure decides the answer.

## `ingress.envelope` (published contract module)

- `REPLAY_WINDOW_SECONDS = 300`, `MAX_BODY_BYTES = 65536`, and `ERRORS`, a `dict` of every code
  above to its status.
- `Rejected(code)`: an exception with the attributes `code` and `status` (`ERRORS[code]`).
- `canonical(obj) -> bytes` and `digest(obj) -> str` as defined above.
- `payload_digest(tenant_id, delivery_id, event) -> str`.
- `parse_event(body, delivery_id) -> dict`: return the event or raise `Rejected("invalid_envelope")`.
- `Envelope`: a value with the attributes `tenant_id`, `delivery_id`, `timestamp` (`int`), `event`
  and `payload_sha256`, constructed from these 5 positional arguments in this order.

## `ingress.verify`

- `normalize_headers(headers) -> dict`: all normalized headers, or `Rejected("malformed_request")`.
- `signature(secret, tenant_id, delivery_id, timestamp, body) -> str`: the header value above.
- `authenticate(headers, body, secrets, now) -> Envelope`: raise `ValueError` if `now` is not an
  `int`. Otherwise apply the 4 ingress checks in table order and raise `Rejected` for the first failure.

## `ledger.store.Store(path, retention=300)`

One SQLite database file holds one record for each `(tenant_id, delivery_id)`: its payload digest,
the largest timestamp of a matching claim, a status (`pending` or `processed`), the number of
granted attempts, and the receipt. `MAX_ATTEMPTS = 3` is a module constant. `retention` is an
`int` not below the replay window, else `ValueError`. Records persist across reopening, and several
`Store` objects may use one file. Each method below is one SQLite transaction that commits
completely or not at all, and no transaction stays open after a method returns or raises. SQLite
errors propagate. Invalid arguments to `claim`, `complete` and `prune` (an empty or non-`str` id, a
digest that is not 64 lowercase hexadecimal digits, a negative or non-`int` time) raise `ValueError`
before any read or change.

- `claim(tenant_id, delivery_id, payload_sha256, timestamp) -> (state, receipt)`:
  - no record: create it as `pending` with 1 attempt and return `("new", None)`.
  - another digest: change nothing and return `("conflict", None)`.
  - same digest: raise the stored timestamp to the larger value. Then a `processed` record returns
    `("duplicate", receipt)`. A `pending` record with fewer than `MAX_ATTEMPTS` attempts gets 1
    more attempt and returns `("retry", None)`; otherwise it returns `("exhausted", None)`.
- `complete(tenant_id, delivery_id, payload_sha256, receipt) -> (created, receipt)`: `receipt`
  must be a `dict` that canonical JSON can encode, else `ValueError`. For a `pending` record with
  this digest, store the receipt and set `processed` in one atomic step and return `(True, receipt)`.
  For a `processed` record with this digest, change nothing and return `(False, original)`. With
  no record or another digest, raise `LookupError`.
- `record(tenant_id, delivery_id) -> dict | None`: `None`, or a `dict` with exactly the members
  `payload_sha256`, `timestamp`, `status`, `attempts` and `receipt` (`None` while pending).
- `prune(now) -> int`: delete each `processed` record with `timestamp + retention < now` and return
  their count. A record stays through the last second in which ingress can still accept a replay of
  its newest request. `pending` records are never pruned.
- `close()`.

A returned receipt is a detached value: a change to it does not change the stored receipt.

## `ledger.dispatch.Dispatcher(store, secrets, handler)`

`receive(headers, body, now) -> (status, payload)`:

1. Call `ingress.verify.authenticate`. For `Rejected`, return `(status, {"error": code})` and touch
   neither the store nor the handler.
2. Claim the delivery with the envelope's ids, digest and timestamp. `duplicate` returns
   `(200, receipt)` with the original receipt, `conflict` returns the `payload_conflict` error and
   `exhausted` returns the `attempts_exhausted` error, all without a handler call.
3. For `new` and `retry`, call `handler(envelope)` once with no database transaction open. The
   receipt has the members `tenant_id`, `delivery_id`, `payload_sha256`, `type` and `result` (the
   handler's return value), plus `receipt_sha256`, the digest of those 5 members. If the handler
   raises an `Exception`, or canonical JSON cannot encode the receipt, return the `handler_failed`
   error. The record then stays `pending` and keeps its attempt.
4. Complete the record. Return `(201, receipt)` when this call committed the receipt. If an
   overlapping delivery committed one first, return `(200, original)`.

Every error payload is exactly `{"error": code}` with the status of the table.
"""

_ENVELOPE_HEAD = '''from __future__ import annotations

import hashlib
import json
import re
from typing import NamedTuple

REPLAY_WINDOW_SECONDS = 300
MAX_BODY_BYTES = 65536
'''

_ENVELOPE_TYPES = '''

class Envelope(NamedTuple):
    tenant_id: str
    delivery_id: str
    timestamp: int
    event: dict
    payload_sha256: str


'''

_ENVELOPE_DIGEST = '''

def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


'''

SEED_ENVELOPE = _ENVELOPE_HEAD + '''ERRORS = {"malformed_request": 400, "bad_signature": 400, "stale_timestamp": 400, "invalid_envelope": 400}
EVENT_TYPE = re.compile(r"[a-z][a-z0-9_.]*$")


class Rejected(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
        self.status = ERRORS.get(code, 400)
''' + _ENVELOPE_TYPES + '''def canonical(value):
    return json.dumps(value, sort_keys=True).encode("utf-8")
''' + _ENVELOPE_DIGEST + '''def payload_digest(tenant_id, delivery_id, event):
    return hashlib.sha256(json.dumps(event).encode("utf-8")).hexdigest()


def parse_event(body, delivery_id):
    try:
        event = json.loads(body)
    except ValueError as exc:
        raise Rejected("invalid_envelope") from exc
    if not isinstance(event, dict) or not EVENT_TYPE.match(str(event.get("type"))) or "data" not in event:
        raise Rejected("invalid_envelope")
    return event
'''

GOLD_ENVELOPE = _ENVELOPE_HEAD + '''ERRORS = {
    "malformed_request": 400,
    "bad_signature": 401,
    "stale_timestamp": 400,
    "invalid_envelope": 422,
    "payload_conflict": 409,
    "attempts_exhausted": 429,
    "handler_failed": 500,
}
EVENT_TYPE = re.compile(r"[a-z][a-z0-9_.]{0,63}")


class Rejected(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
        self.status = ERRORS[code]
''' + _ENVELOPE_TYPES + '''def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False).encode("utf-8")
''' + _ENVELOPE_DIGEST + '''def payload_digest(tenant_id, delivery_id, event):
    return digest({"tenant_id": tenant_id, "delivery_id": delivery_id,
                   "type": event["type"], "data": event["data"]})


def _unique(pairs):
    members = dict(pairs)
    if len(members) != len(pairs):
        raise ValueError("duplicate member name")
    return members


def parse_event(body, delivery_id):
    try:
        event = json.loads(body.decode("utf-8"), object_pairs_hook=_unique)
        valid = (type(event) is dict and event.keys() == {"id", "type", "data"} and event["id"] == delivery_id
                 and type(event["type"]) is str and EVENT_TYPE.fullmatch(event["type"]) is not None
                 and type(event["data"]) is dict)
        if valid:
            canonical(event)
    except (ValueError, RecursionError):
        valid = False
    if not valid:
        raise Rejected("invalid_envelope")
    return event
'''

_VERIFY_HEAD = '''from __future__ import annotations

import hashlib
import hmac
'''

_VERIFY_SIGNATURE = '''

def signature(secret, tenant_id, delivery_id, timestamp, body):
    message = f"v1.{tenant_id}.{delivery_id}.{timestamp}.".encode("ascii") + body
    return "v1=" + hmac.new(secret, message, hashlib.sha256).hexdigest()


'''

_VERIFY_TAIL = '''    event = parse_event(body, delivery_id)
    return Envelope(tenant_id, delivery_id, timestamp, event, payload_digest(tenant_id, delivery_id, event))
'''

SEED_VERIFY = _VERIFY_HEAD + '''
from .envelope import REPLAY_WINDOW_SECONDS, Envelope, Rejected, parse_event, payload_digest


def normalize_headers(headers):
    return {name.strip().lower(): value.strip() for name, value in headers.items()}
''' + _VERIFY_SIGNATURE + '''def authenticate(headers, body, secrets, now):
    found = normalize_headers(headers)
    try:
        tenant_id = found["x-webhook-tenant"]
        delivery_id = found["x-webhook-delivery"]
        timestamp = int(found["x-webhook-timestamp"])
        provided = found["x-webhook-signature"]
    except (KeyError, ValueError) as exc:
        raise Rejected("malformed_request") from exc
    if now - timestamp >= REPLAY_WINDOW_SECONDS:
        raise Rejected("stale_timestamp")
    if tenant_id not in secrets:
        raise Rejected("malformed_request")
    if signature(secrets[tenant_id], tenant_id, delivery_id, timestamp, body) != provided:
        raise Rejected("bad_signature")
''' + _VERIFY_TAIL

GOLD_VERIFY = _VERIFY_HEAD + r'''import re

from .envelope import MAX_BODY_BYTES, REPLAY_WINDOW_SECONDS, Envelope, Rejected, parse_event, payload_digest

NAME = re.compile(r"[A-Za-z0-9_-]+")
REQUIRED = {
    "x-webhook-tenant": re.compile(r"[a-z0-9][a-z0-9_-]{0,31}"),
    "x-webhook-delivery": re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}"),
    "x-webhook-timestamp": re.compile(r"[1-9][0-9]{0,11}"),
    "x-webhook-signature": re.compile(r"v1=[0-9a-f]{64}"),
}


def normalize_headers(headers):
    if type(headers) is not dict:
        raise Rejected("malformed_request")
    found = {}
    for name, value in headers.items():
        if type(name) is not str or type(value) is not str or NAME.fullmatch(name) is None:
            raise Rejected("malformed_request")
        key = name.lower()
        if key in found:
            raise Rejected("malformed_request")
        found[key] = value.strip(" \t")
    return found
''' + _VERIFY_SIGNATURE + '''def authenticate(headers, body, secrets, now):
    if type(now) is not int:
        raise ValueError("now must be an integer")
    found = normalize_headers(headers)
    if type(body) is not bytes or len(body) > MAX_BODY_BYTES:
        raise Rejected("malformed_request")
    for name, pattern in REQUIRED.items():
        if pattern.fullmatch(found.get(name, "")) is None:
            raise Rejected("malformed_request")
    tenant_id, delivery_id = found["x-webhook-tenant"], found["x-webhook-delivery"]
    timestamp = int(found["x-webhook-timestamp"])
    secret = secrets.get(tenant_id)
    expected = signature(b"" if secret is None else secret, tenant_id, delivery_id, timestamp, body)
    matched = hmac.compare_digest(expected, found["x-webhook-signature"])
    if secret is None or not matched:
        raise Rejected("bad_signature")
    if abs(now - timestamp) > REPLAY_WINDOW_SECONDS:
        raise Rejected("stale_timestamp")
''' + _VERIFY_TAIL

_STORE_READS = '''
    def close(self):
        self._db.close()

    def _row(self, tenant_id, delivery_id):
        return self._db.execute(
            "SELECT payload_sha256, timestamp, status, attempts, receipt FROM deliveries "
            "WHERE tenant_id = ? AND delivery_id = ?", (tenant_id, delivery_id)).fetchone()

    def record(self, tenant_id, delivery_id):
        row = self._row(tenant_id, delivery_id)
        if row is None:
            return None
        return {"payload_sha256": row[0], "timestamp": row[1], "status": row[2], "attempts": row[3],
                "receipt": None if row[4] is None else json.loads(row[4])}
'''

SEED_STORE = '''from __future__ import annotations

import json
import sqlite3

MAX_ATTEMPTS = 3


class Store:
    def __init__(self, path, retention=300):
        self.retention = retention
        self._db = sqlite3.connect(path)
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS deliveries (delivery_id TEXT PRIMARY KEY, tenant_id TEXT, "
            "payload_sha256 TEXT, timestamp INTEGER, status TEXT, attempts INTEGER, receipt TEXT)")
        self._db.commit()
''' + _STORE_READS + '''
    def claim(self, tenant_id, delivery_id, payload_sha256, timestamp):
        row = self._row(tenant_id, delivery_id)
        if row is None:
            self._db.execute("INSERT OR REPLACE INTO deliveries VALUES (?, ?, ?, ?, 'pending', 1, NULL)",
                             (delivery_id, tenant_id, payload_sha256, timestamp))
            self._db.commit()
            return "new", None
        if row[2] == "processed":
            return "duplicate", json.loads(row[4])
        self._db.execute("UPDATE deliveries SET attempts = attempts + 1 WHERE delivery_id = ?", (delivery_id,))
        self._db.commit()
        return "retry", None

    def complete(self, tenant_id, delivery_id, payload_sha256, receipt):
        self._db.execute("UPDATE deliveries SET status = 'processed' WHERE delivery_id = ?", (delivery_id,))
        self._db.commit()
        self._db.execute("UPDATE deliveries SET receipt = ? WHERE delivery_id = ?",
                         (json.dumps(receipt), delivery_id))
        self._db.commit()
        return True, receipt

    def prune(self, now):
        removed = self._db.execute("DELETE FROM deliveries WHERE timestamp + ? <= ?", (self.retention, now))
        self._db.commit()
        return removed.rowcount
'''

GOLD_STORE = '''from __future__ import annotations

import contextlib
import json
import re
import sqlite3

from ingress.envelope import REPLAY_WINDOW_SECONDS, canonical

MAX_ATTEMPTS = 3
SHA256 = re.compile(r"[0-9a-f]{64}")
KEY = "WHERE tenant_id = ? AND delivery_id = ?"


def _check_key(tenant_id, delivery_id, payload_sha256):
    if type(tenant_id) is not str or type(delivery_id) is not str or not tenant_id or not delivery_id:
        raise ValueError("invalid delivery key")
    if type(payload_sha256) is not str or SHA256.fullmatch(payload_sha256) is None:
        raise ValueError("invalid payload digest")


def _check_time(value):
    if type(value) is not int or value < 0:
        raise ValueError("invalid time")


class Store:
    def __init__(self, path, retention=REPLAY_WINDOW_SECONDS):
        if type(retention) is not int or retention < REPLAY_WINDOW_SECONDS:
            raise ValueError("retention must cover the replay window")
        self.retention = retention
        self._db = sqlite3.connect(path, isolation_level=None)
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS deliveries (tenant_id TEXT NOT NULL, delivery_id TEXT NOT NULL, "
            "payload_sha256 TEXT NOT NULL, timestamp INTEGER NOT NULL, status TEXT NOT NULL, "
            "attempts INTEGER NOT NULL, receipt TEXT, PRIMARY KEY (tenant_id, delivery_id))")

    @contextlib.contextmanager
    def _transaction(self):
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self._db.execute("COMMIT")
        except BaseException:
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            raise
''' + _STORE_READS + '''
    def claim(self, tenant_id, delivery_id, payload_sha256, timestamp):
        _check_key(tenant_id, delivery_id, payload_sha256)
        _check_time(timestamp)
        key = (tenant_id, delivery_id)
        with self._transaction():
            row = self._row(*key)
            if row is None:
                self._db.execute("INSERT INTO deliveries VALUES (?, ?, ?, ?, 'pending', 1, NULL)",
                                 (*key, payload_sha256, timestamp))
                return "new", None
            if row[0] != payload_sha256:
                return "conflict", None
            retry = row[2] == "pending" and row[3] < MAX_ATTEMPTS
            self._db.execute(f"UPDATE deliveries SET timestamp = ?, attempts = ? {KEY}",
                             (max(row[1], timestamp), row[3] + retry, *key))
            if row[2] == "processed":
                return "duplicate", json.loads(row[4])
            return ("retry" if retry else "exhausted"), None

    def complete(self, tenant_id, delivery_id, payload_sha256, receipt):
        _check_key(tenant_id, delivery_id, payload_sha256)
        if type(receipt) is not dict:
            raise ValueError("receipt must be a dictionary")
        try:
            text = canonical(receipt).decode("utf-8")
        except TypeError as exc:
            raise ValueError("receipt is not canonical JSON") from exc
        key = (tenant_id, delivery_id)
        with self._transaction():
            row = self._row(*key)
            if row is None or row[0] != payload_sha256:
                raise LookupError("delivery was not claimed with this digest")
            if row[2] == "processed":
                return False, json.loads(row[4])
            changed = self._db.execute(
                f"UPDATE deliveries SET status = 'processed', receipt = ? {KEY} AND status = 'pending'",
                (text, *key))
            assert changed.rowcount == 1
        return True, json.loads(text)

    def prune(self, now):
        _check_time(now)
        with self._transaction():
            removed = self._db.execute(
                "DELETE FROM deliveries WHERE status = 'processed' AND timestamp + ? < ?",
                (self.retention, now))
            return removed.rowcount
'''

_DISPATCH_CLASS = '''

class Dispatcher:
    def __init__(self, store, secrets, handler):
        self.store = store
        self.secrets = secrets
        self.handler = handler

    def receive(self, headers, body, now):
        try:
            envelope = authenticate(headers, body, self.secrets, now)
'''

SEED_DISPATCH = '''from __future__ import annotations

from ingress.envelope import Rejected
from ingress.verify import authenticate
''' + _DISPATCH_CLASS + '''        except Rejected as exc:
            return 400, {"error": str(exc)}
        key = (envelope.tenant_id, envelope.delivery_id, envelope.payload_sha256)
        state, receipt = self.store.claim(*key, envelope.timestamp)
        if state == "duplicate":
            return 200, receipt
        receipt = {"tenant_id": key[0], "delivery_id": key[1], "payload_sha256": key[2],
                   "type": envelope.event["type"], "result": self.handler(envelope)}
        self.store.complete(*key, receipt)
        return 201, receipt
'''

GOLD_DISPATCH = '''from __future__ import annotations

from ingress.envelope import ERRORS, Rejected, digest
from ingress.verify import authenticate


def _error(code):
    return ERRORS[code], {"error": code}
''' + _DISPATCH_CLASS + '''        except Rejected as exc:
            return exc.status, {"error": exc.code}
        key = (envelope.tenant_id, envelope.delivery_id, envelope.payload_sha256)
        state, receipt = self.store.claim(*key, envelope.timestamp)
        if state == "duplicate":
            return 200, receipt
        if state in ("conflict", "exhausted"):
            return _error("payload_conflict" if state == "conflict" else "attempts_exhausted")
        try:
            receipt = {"tenant_id": key[0], "delivery_id": key[1], "payload_sha256": key[2],
                       "type": envelope.event["type"], "result": self.handler(envelope)}
            receipt["receipt_sha256"] = digest(receipt)
        except Exception:
            return _error("handler_failed")
        created, stored = self.store.complete(*key, receipt)
        return (201 if created else 200), stored
'''

SEED_FILES = {
    "docs/webhooks.md": WEBHOOK_SPEC,
    "ingress/__init__.py": "",
    "ingress/envelope.py": SEED_ENVELOPE,
    "ingress/verify.py": SEED_VERIFY,
    "ledger/__init__.py": "",
    "ledger/store.py": SEED_STORE,
    "ledger/dispatch.py": SEED_DISPATCH,
}
INGRESS_GOLD = {
    "ingress/envelope.py": GOLD_ENVELOPE,
    "ingress/verify.py": GOLD_VERIFY,
}
LEDGER_GOLD = {
    "ledger/store.py": GOLD_STORE,
    "ledger/dispatch.py": GOLD_DISPATCH,
}
