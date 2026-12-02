_FUTURE = "from __future__ import annotations\n"

_PROTOCOL_TYPES = '''

class Fence(NamedTuple):
    resource: str
    token: int
    holder: str


class Lease(NamedTuple):
    fence: Fence
    expires_at: int


class ProtocolError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
'''

SEED_PROTOCOL = _FUTURE + '''
from typing import NamedTuple

FENCE_HEADER = "X-Lease-Token"
ERRORS = {"bad_request": 400, "conflict": 409}
''' + _PROTOCOL_TYPES + '''        self.status = ERRORS.get(code, 400)


def encode_fence(fence):
    return str(fence.token)


def decode_fence(text):
    return int(text)
'''

GOLD_PROTOCOL = _FUTURE + '''
import re
from typing import NamedTuple

FENCE_HEADER = "X-Fence-Token"
OPERATION_HEADER = "X-Operation-Id"
SEQUENCE_SPAN = 2**32
MAX_TTL_SECONDS = 3600
ERRORS = {
    "malformed_request": 400,
    "malformed_fence": 400,
    "fence_mismatch": 403,
    "stale_fence": 409,
    "operation_conflict": 422,
}
NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
OPERATION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
ENVELOPE = re.compile(r"v1:([1-9][0-9]{0,9}):([1-9][0-9]{0,9}):(%s):(%s)" % (NAME.pattern, NAME.pattern))
''' + _PROTOCOL_TYPES + '''        self.status = ERRORS[code]


def pack_token(epoch, sequence):
    for part in (epoch, sequence):
        if type(part) is not int or not 1 <= part < SEQUENCE_SPAN:
            raise ValueError("epoch and sequence must be integers in [1, 2**32 - 1]")
    return epoch * SEQUENCE_SPAN + sequence


def unpack_token(token):
    if type(token) is not int:
        raise ValueError("a fencing token must be an integer")
    epoch, sequence = divmod(token, SEQUENCE_SPAN)
    pack_token(epoch, sequence)
    return epoch, sequence


def encode_fence(fence):
    resource, token, holder = fence
    epoch, sequence = unpack_token(token)
    for name in (resource, holder):
        if type(name) is not str or NAME.fullmatch(name) is None:
            raise ValueError("invalid resource or holder name")
    return f"v1:{epoch}:{sequence}:{resource}:{holder}"


def decode_fence(text):
    match = ENVELOPE.fullmatch(text) if type(text) is str else None
    if match is None:
        raise ProtocolError("malformed_fence")
    try:
        token = pack_token(int(match[1]), int(match[2]))
    except ValueError:
        raise ProtocolError("malformed_fence") from None
    return Fence(match[3], token, match[4])


def error_reply(code):
    return ERRORS[code], {"error": code}


def stale_reply(high_water_token):
    return ERRORS["stale_fence"], {"error": "stale_fence", "high_water_token": high_water_token}
'''

_ALLOCATOR_ERRORS = '''

class LeaseHeld(Exception):
    def __init__(self, holder, expires_at):
        super().__init__(f"held by {holder} until {expires_at}")
        self.holder = holder
        self.expires_at = expires_at


class LeaseLost(Exception):
    pass

'''

SEED_ALLOCATOR = _FUTURE + '''
from .protocol import Fence, Lease
''' + _ALLOCATOR_ERRORS + '''
class LeaseAllocator:
    def __init__(self, epoch=1):
        self.epoch = epoch
        self._sequences = {}
        self._leases = {}

    def current(self, resource, now):
        lease = self._leases.get(resource)
        return lease if lease is not None and now <= lease.expires_at else None

    def acquire(self, resource, holder, now, ttl):
        lease = self.current(resource, now)
        if lease is not None and lease.fence.holder != holder:
            raise LeaseHeld(lease.fence.holder, lease.expires_at)
        sequence = self._sequences.get(resource, 0) + 1
        self._sequences[resource] = sequence
        lease = Lease(Fence(resource, sequence, holder), now + ttl)
        self._leases[resource] = lease
        return lease

    def renew(self, fence, now, ttl):
        lease = self._leases.get(fence.resource)
        if lease is None or lease.fence.holder != fence.holder:
            raise LeaseLost("lease is held by another holder")
        lease = Lease(lease.fence, now + ttl)
        self._leases[fence.resource] = lease
        return lease

    def release(self, fence, now):
        lease = self._leases.get(fence.resource)
        if lease is None or lease.fence.holder != fence.holder:
            return False
        del self._leases[fence.resource]
        return True

    def snapshot(self):
        return {"epoch": self.epoch, "sequences": self._sequences}

    @classmethod
    def recover(cls, snapshot):
        allocator = cls(snapshot["epoch"])
        allocator._sequences = snapshot["sequences"]
        return allocator
'''

GOLD_ALLOCATOR = _FUTURE + '''
from .protocol import MAX_TTL_SECONDS, NAME, SEQUENCE_SPAN, Fence, Lease, pack_token
''' + _ALLOCATOR_ERRORS + '''
def _check_names(*names):
    for name in names:
        if type(name) is not str or NAME.fullmatch(name) is None:
            raise ValueError("invalid resource or holder name")


def _check_fence(fence):
    if type(fence) is not Fence:
        raise ValueError("fence must be a Fence")
    _check_names(fence.resource, fence.holder)


def _check_ttl(ttl):
    if type(ttl) is not int or not 1 <= ttl <= MAX_TTL_SECONDS:
        raise ValueError("ttl must be an integer in [1, MAX_TTL_SECONDS]")


class LeaseAllocator:
    def __init__(self, epoch=1):
        pack_token(epoch, 1)
        self.epoch = epoch
        self._sequences = {}
        self._leases = {}
        self._clock = 0

    def _tick(self, now):
        if type(now) is not int or now < 0:
            raise ValueError("time must be a non-negative integer")
        self._clock = max(self._clock, now)
        return self._clock

    def _active(self, resource):
        lease = self._leases.get(resource)
        return lease if lease is not None and self._clock < lease.expires_at else None

    def current(self, resource, now):
        _check_names(resource)
        self._tick(now)
        return self._active(resource)

    def acquire(self, resource, holder, now, ttl):
        _check_names(resource, holder)
        _check_ttl(ttl)
        clock = self._tick(now)
        lease = self._active(resource)
        if lease is not None:
            if lease.fence.holder != holder:
                raise LeaseHeld(lease.fence.holder, lease.expires_at)
            return lease
        sequence = self._sequences.get(resource, 0) + 1
        if sequence >= SEQUENCE_SPAN:
            raise OverflowError("the sequence space of the resource is exhausted")
        self._sequences[resource] = sequence
        lease = Lease(Fence(resource, pack_token(self.epoch, sequence), holder), clock + ttl)
        self._leases[resource] = lease
        return lease

    def renew(self, fence, now, ttl):
        _check_fence(fence)
        _check_ttl(ttl)
        clock = self._tick(now)
        lease = self._active(fence.resource)
        if lease is None or lease.fence != fence:
            raise LeaseLost("lease is expired, released or superseded")
        lease = Lease(fence, max(lease.expires_at, clock + ttl))
        self._leases[fence.resource] = lease
        return lease

    def release(self, fence, now):
        _check_fence(fence)
        self._tick(now)
        lease = self._active(fence.resource)
        if lease is None or lease.fence != fence:
            return False
        del self._leases[fence.resource]
        return True

    def snapshot(self):
        return {"epoch": self.epoch, "sequences": dict(self._sequences)}

    @classmethod
    def recover(cls, snapshot):
        if type(snapshot) is not dict or snapshot.keys() != {"epoch", "sequences"}:
            raise ValueError("a snapshot has exactly an epoch and sequences")
        epoch, sequences = snapshot["epoch"], snapshot["sequences"]
        if type(sequences) is not dict:
            raise ValueError("sequences must be a dictionary")
        pack_token(epoch, 1)
        for resource, sequence in sequences.items():
            _check_names(resource)
            pack_token(epoch, sequence)
        allocator = cls(epoch + 1)
        allocator._sequences = dict(sequences)
        return allocator
'''

_STORE_ERRORS = '''

class StaleFenceError(Exception):
    def __init__(self, high_water_token):
        super().__init__(f"stale fence, the high-water token is {high_water_token}")
        self.high_water_token = high_water_token


class OperationConflict(Exception):
    pass

'''

_STORE_HEAD = '''
class FencedStore:
    def __init__(self):
        self._records = {}
'''

_STORE_READ = '''
    def read(self, resource):
        record = self._records.get(resource)
        if record is None:
            return None
        return {"value": record["value"], "version": record["version"],
                "high_water_token": record["fence"].token, "holder": record["fence"].holder}
'''

_STORE_HANDLE = '''
    def handle(self, headers, body):
        try:
            fence, operation_id, value = _parse(headers, body)
            created, result = self.write(fence, operation_id, value)
        except ProtocolError as exc:
            return error_reply(exc.code)
        except StaleFenceError as exc:
            return stale_reply(exc.high_water_token)
        except OperationConflict:
            return error_reply("operation_conflict")
        return (201 if created else 200), result
'''

SEED_STORE_WIRE = _FUTURE + '''
from .protocol import Fence


class ProtocolError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def error_reply(code):
    return 400, {"error": "bad_request"}


def stale_reply(high_water_token):
    return 409, {"error": "conflict"}


def _check_write(fence, operation_id, value):
    if type(fence) is not Fence or type(operation_id) is not str or type(value) is not str:
        raise ValueError("invalid write")


def _parse(headers, body):
    try:
        fence = Fence(body["resource"], int(headers["X-Lease-Token"]), body["holder"])
        return fence, body["op"], body["value"]
    except (KeyError, TypeError, ValueError):
        raise ProtocolError("bad_request") from None
'''

GOLD_STORE_WIRE = _FUTURE + '''
from .protocol import (FENCE_HEADER, NAME, OPERATION_HEADER, OPERATION_ID, Fence, ProtocolError,
                       decode_fence, error_reply, stale_reply)


def _check_write(fence, operation_id, value):
    valid = (type(fence) is Fence and type(fence.token) is int and fence.token >= 1
             and all(type(name) is str and NAME.fullmatch(name) for name in (fence.resource, fence.holder))
             and type(operation_id) is str and OPERATION_ID.fullmatch(operation_id) is not None
             and type(value) is str)
    if not valid:
        raise ValueError("invalid fence, operation id or value")


def _header(headers, name):
    found = [value for key, value in headers.items() if key.lower() == name.lower()]
    if len(found) != 1:
        raise ProtocolError("malformed_request")
    return found[0]


def _parse(headers, body):
    shaped = (type(headers) is dict and type(body) is dict and body.keys() == {"resource", "value"}
              and all(type(key) is str and key.isascii() and type(value) is str for key, value in headers.items())
              and all(type(value) is str for value in body.values()))
    if not shaped:
        raise ProtocolError("malformed_request")
    envelope, operation_id = _header(headers, FENCE_HEADER), _header(headers, OPERATION_HEADER)
    if OPERATION_ID.fullmatch(operation_id) is None:
        raise ProtocolError("malformed_request")
    fence = decode_fence(envelope)
    if fence.resource != body["resource"]:
        raise ProtocolError("fence_mismatch")
    return fence, operation_id, body["value"]
'''

SEED_STORE_LOGIC = _STORE_ERRORS + _STORE_HEAD + '''        self._applied = {}
''' + _STORE_READ + '''
    def write(self, fence, operation_id, value):
        _check_write(fence, operation_id, value)
        if operation_id in self._applied:
            return False, self._applied[operation_id]
        record = self._records.setdefault(fence.resource, {"fence": fence, "value": None, "version": 0})
        if fence.token < record["fence"].token:
            raise StaleFenceError(fence.token)
        record.update(fence=fence, value=value, version=record["version"] + 1)
        result = {"resource": fence.resource, "token": fence.token, "operation_id": operation_id,
                  "version": record["version"]}
        self._applied[operation_id] = result
        return True, result
''' + _STORE_HANDLE

GOLD_STORE_LOGIC = _STORE_ERRORS + _STORE_HEAD + _STORE_READ + '''
    def write(self, fence, operation_id, value):
        _check_write(fence, operation_id, value)
        record = self._records.get(fence.resource)
        if record is None or fence.token > record["fence"].token:
            kept = (None, 0) if record is None else (record["value"], record["version"])
            record = {"fence": fence, "value": kept[0], "version": kept[1], "applied": {}}
        elif fence != record["fence"]:
            raise StaleFenceError(record["fence"].token)
        applied = record["applied"]
        if operation_id in applied:
            known, result = applied[operation_id]
            if known != value:
                raise OperationConflict(operation_id)
            return False, dict(result)
        record["version"] += 1
        record["value"] = value
        result = {"resource": fence.resource, "token": fence.token, "operation_id": operation_id,
                  "version": record["version"]}
        applied[operation_id] = (value, result)
        self._records[fence.resource] = record
        return True, dict(result)
''' + _STORE_HANDLE

SEED_CLIENT_WIRE = _FUTURE + '''
from .protocol import Fence
from .store import StaleFenceError


def _request(fence, operation_id, value):
    headers = {"X-Lease-Token": str(fence.token)}
    return headers, {"resource": fence.resource, "holder": fence.holder, "op": operation_id, "value": value}


def _refusal(status, payload):
    if status == 409:
        return StaleFenceError(0)
    return RuntimeError(f"unexpected reply {status}")
'''

GOLD_CLIENT_WIRE = _FUTURE + '''
from .protocol import ERRORS, FENCE_HEADER, OPERATION_HEADER, Fence, ProtocolError, encode_fence
from .store import StaleFenceError


def _request(fence, operation_id, value):
    headers = {FENCE_HEADER: encode_fence(fence), OPERATION_HEADER: operation_id}
    return headers, {"resource": fence.resource, "value": value}


def _refusal(status, payload):
    code = payload.get("error") if type(payload) is dict else None
    if type(code) is not str or ERRORS.get(code) != status:
        return RuntimeError(f"unexpected reply {status}")
    if code != "stale_fence":
        return ProtocolError(code)
    if type(payload.get("high_water_token")) is not int:
        return RuntimeError("stale reply without a high-water token")
    return StaleFenceError(payload["high_water_token"])
'''

_CLIENT_HEAD = '''

MAX_ATTEMPTS = 3


class FencedClient:
    def __init__(self, transport, fence):
        self._transport = transport
        self.fence = fence
        self.high_water_token = None
        self._generated = 0
'''

SEED_CLIENT_LOGIC = _CLIENT_HEAD + '''
    def adopt(self, fence):
        assert type(fence) is Fence
        self.fence = fence

    def write(self, value, operation_id=None):
        for _ in range(MAX_ATTEMPTS + 1):
            self._generated += 1
            headers, body = _request(self.fence, operation_id or f"op-{self._generated}", value)
            try:
                status, payload = self._transport(headers, body)
            except TimeoutError:
                continue
            if status in (200, 201):
                return payload
            raise _refusal(status, payload)
        raise TimeoutError("storage did not answer")
'''

GOLD_CLIENT_LOGIC = _CLIENT_HEAD + '''
    def adopt(self, fence):
        current = self.fence
        same = type(fence) is Fence and (fence.resource, fence.holder) == (current.resource, current.holder)
        if not same or type(fence.token) is not int or fence.token <= current.token:
            raise ValueError("a new fence is newer and has the same resource and holder")
        self.fence = fence
        self.high_water_token = None

    def _send(self, headers, body):
        for attempt in range(MAX_ATTEMPTS):
            try:
                return self._transport(dict(headers), dict(body))
            except TimeoutError:
                if attempt + 1 == MAX_ATTEMPTS:
                    raise
        raise AssertionError("the attempt loop always returns or raises")

    def write(self, value, operation_id=None):
        if self.high_water_token is not None:
            raise StaleFenceError(self.high_water_token)
        if operation_id is None:
            self._generated += 1
            operation_id = f"{self.fence.holder}-{self.fence.token}-{self._generated}"
        status, payload = self._send(*_request(self.fence, operation_id, value))
        if status in (200, 201):
            return payload
        refusal = _refusal(status, payload)
        if isinstance(refusal, StaleFenceError):
            self.high_water_token = refusal.high_water_token
        raise refusal
'''

PROTOCOL_PATH = "src/lease_service/protocol.py"
ALLOCATOR_PATH = "src/lease_service/allocator.py"
STORE_PATH = "src/lease_service/store.py"
CLIENT_PATH = "src/lease_service/client.py"
SEED_SOURCES = {
    "src/lease_service/__init__.py": "",
    PROTOCOL_PATH: SEED_PROTOCOL,
    ALLOCATOR_PATH: SEED_ALLOCATOR,
    STORE_PATH: SEED_STORE_WIRE + SEED_STORE_LOGIC,
    CLIENT_PATH: SEED_CLIENT_WIRE + SEED_CLIENT_LOGIC,
}
COORDINATOR_SOURCES = {PROTOCOL_PATH: GOLD_PROTOCOL, ALLOCATOR_PATH: GOLD_ALLOCATOR}
STORAGE_SOURCES = {STORE_PATH: GOLD_STORE_WIRE + GOLD_STORE_LOGIC, CLIENT_PATH: GOLD_CLIENT_WIRE + GOLD_CLIENT_LOGIC}
PRIVATE_WIRE_STORAGE = {STORE_PATH: SEED_STORE_WIRE + GOLD_STORE_LOGIC, CLIENT_PATH: SEED_CLIENT_WIRE + GOLD_CLIENT_LOGIC}
