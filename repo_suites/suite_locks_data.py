FUTURE = "from __future__ import annotations\n"

GOLD_CONTRACT = FUTURE + '''
import re
from collections import namedtuple

OP_FIELD = "op"
RESOURCE_FIELD = "resource"
OWNER_FIELD = "owner"
MODE_FIELD = "mode"
TTL_FIELD = "ttl"
FENCE_FIELD = "fence"
STATUS_FIELD = "status"
EXPIRES_FIELD = "expires"
DEPTH_FIELD = "depth"
ERROR_FIELD = "error"
OWNERS_FIELD = "owners"
DEADLOCK_POLICY = "requester_aborts"
MAX_RESOURCES = 256
MAX_OWNERS = 64
MAX_TTL = 1_000
MAX_DEPTH = 16
MAX_FENCE = 2**53
MAX_CLOCK = 2**48
MAX_RETRIES = 8
MAX_STEPS = 16
NAME = re.compile(r"[a-z][a-z0-9_-]{0,31}")
MODES = ("exclusive", "shared")
OPS = ("acquire", "renew", "release", "cancel")
STATUSES = ("granted", "waiting", "released", "cancelled")
ERRORS = ("malformed_request", "malformed_reply", "capacity", "mode_conflict", "not_holder", "not_waiting",
          "stale_fence", "deadlock", "timeout")
PAUSES = ("waiting", "deadlock", "lost")
Request = namedtuple("Request", "op resource owner mode fence ttl")
Reply = namedtuple("Reply", "status fence expires depth")
Lease = namedtuple("Lease", "resource owner mode fence expires")
_REQUEST_FIELDS = {
    "acquire": (RESOURCE_FIELD, OWNER_FIELD, MODE_FIELD, TTL_FIELD),
    "renew": (RESOURCE_FIELD, OWNER_FIELD, FENCE_FIELD, TTL_FIELD),
    "release": (RESOURCE_FIELD, OWNER_FIELD, FENCE_FIELD),
    "cancel": (RESOURCE_FIELD, OWNER_FIELD),
}
_REPLY_FIELDS = {
    "granted": (FENCE_FIELD, EXPIRES_FIELD),
    "waiting": (),
    "released": (DEPTH_FIELD,),
    "cancelled": (),
}


class ContractError(Exception):
    def __init__(self, code, owners=()):
        super().__init__(code)
        self.code = code
        self.owners = tuple(sorted(owners))


def error_reply(code, owners=()):
    return {ERROR_FIELD: code, OWNERS_FIELD: sorted(owners)}


def valid_name(value):
    return type(value) is str and NAME.fullmatch(value) is not None


def valid_fence(value):
    return type(value) is int and 1 <= value <= MAX_FENCE


def newer_fence(last, fence):
    return valid_fence(fence) and (last is None or (type(last) is int and last < fence))


def _valid_member(field, value):
    if field in (RESOURCE_FIELD, OWNER_FIELD):
        return valid_name(value)
    if field == MODE_FIELD:
        return type(value) is str and value in MODES
    if field == TTL_FIELD:
        return type(value) is int and 1 <= value <= MAX_TTL
    if field == FENCE_FIELD:
        return valid_fence(value)
    if field == EXPIRES_FIELD:
        return type(value) is int and 1 <= value <= MAX_CLOCK
    return field == DEPTH_FIELD and type(value) is int and 0 <= value <= MAX_DEPTH - 1


def _encode(op, **members):
    fields = _REQUEST_FIELDS[op]
    assert set(members) == set(fields)
    if not all(_valid_member(field, members[field]) for field in fields):
        raise ValueError(f"invalid {op} request arguments")
    return {OP_FIELD: op, **{field: members[field] for field in fields}}


def encode_acquire(resource, owner, mode, ttl):
    return _encode("acquire", resource=resource, owner=owner, mode=mode, ttl=ttl)


def encode_renew(resource, owner, fence, ttl):
    return _encode("renew", resource=resource, owner=owner, fence=fence, ttl=ttl)


def encode_release(resource, owner, fence):
    return _encode("release", resource=resource, owner=owner, fence=fence)


def encode_cancel(resource, owner):
    return _encode("cancel", resource=resource, owner=owner)


def decode_request(request):
    if type(request) is not dict or type(request.get(OP_FIELD)) is not str or request[OP_FIELD] not in OPS:
        raise ContractError("malformed_request")
    fields = _REQUEST_FIELDS[request[OP_FIELD]]
    if request.keys() != {OP_FIELD, *fields} or not all(_valid_member(f, request[f]) for f in fields):
        raise ContractError("malformed_request")
    return Request(request[OP_FIELD], request[RESOURCE_FIELD], request[OWNER_FIELD], request.get(MODE_FIELD),
                   request.get(FENCE_FIELD), request.get(TTL_FIELD))


def _reply(status, **members):
    fields = _REPLY_FIELDS[status]
    assert set(members) == set(fields)
    if not all(_valid_member(field, members[field]) for field in fields):
        raise ValueError(f"invalid {status} reply arguments")
    return {STATUS_FIELD: status, **{field: members[field] for field in fields}}


def encode_granted(fence, expires):
    return _reply("granted", fence=fence, expires=expires)


def encode_waiting():
    return _reply("waiting")


def encode_released(depth):
    return _reply("released", depth=depth)


def encode_cancelled():
    return _reply("cancelled")


def decode_reply(reply):
    if type(reply) is not dict or type(reply.get(STATUS_FIELD)) is not str or reply[STATUS_FIELD] not in STATUSES:
        raise ContractError("malformed_reply")
    fields = _REPLY_FIELDS[reply[STATUS_FIELD]]
    if reply.keys() != {STATUS_FIELD, *fields} or not all(_valid_member(f, reply[f]) for f in fields):
        raise ContractError("malformed_reply")
    return Reply(reply[STATUS_FIELD], reply.get(FENCE_FIELD), reply.get(EXPIRES_FIELD), reply.get(DEPTH_FIELD))


def decode_error(reply):
    if type(reply) is not dict or reply.keys() != {ERROR_FIELD, OWNERS_FIELD}:
        raise ContractError("malformed_reply")
    code, names = reply[ERROR_FIELD], reply[OWNERS_FIELD]
    if type(code) is not str or code not in ERRORS or type(names) is not list or len(names) > MAX_OWNERS:
        raise ContractError("malformed_reply")
    if not all(valid_name(name) for name in names) or len(set(names)) != len(names) or names != sorted(names):
        raise ContractError("malformed_reply")
    return code, tuple(names)
'''

GOLD_ENGINE = FUTURE + '''
from .contract import (MAX_CLOCK, MAX_DEPTH, MAX_FENCE, MAX_OWNERS, MAX_RESOURCES, MAX_TTL, ContractError,
                       decode_request, encode_cancelled, encode_granted, encode_released, encode_waiting,
                       error_reply)

_MAX_VISITS = MAX_RESOURCES * MAX_OWNERS


class _Record:
    def __init__(self, mode, depth, fence, expires):
        self.mode = mode
        self.depth = depth
        self.fence = fence
        self.expires = expires


def _compatible(holders, mode):
    if not holders:
        return True
    return mode == "shared" and all(record.mode == "shared" for record in holders.values())


def _reach(edges, start):
    seen = {start}
    frontier = [start]
    for _ in range(_MAX_VISITS + 1):
        if not frontier:
            return seen
        node = frontier.pop()
        for target in sorted(edges.get(node, ())):
            if target not in seen:
                seen.add(target)
                frontier.append(target)
    raise RuntimeError("wait-for search bound exceeded")


class LockTable:
    def __init__(self):
        self._now = 0
        self._next_fence = 1
        self._locks = {}

    @property
    def now(self):
        return self._now

    def handle(self, request):
        try:
            return self._dispatch(decode_request(request))
        except ContractError as exc:
            return error_reply(exc.code, exc.owners)

    def _dispatch(self, request):
        if request.op == "acquire":
            return self._acquire(request)
        if request.op == "renew":
            return self._renew(request)
        if request.op == "release":
            return self._release(request)
        return self._cancel(request)

    def _fence(self):
        if self._next_fence > MAX_FENCE:
            raise ContractError("capacity")
        fence = self._next_fence
        self._next_fence += 1
        return fence

    def _acquire(self, request):
        entry = self._locks.get(request.resource)
        record = entry["holders"].get(request.owner) if entry else None
        if record is not None:
            if record.mode != request.mode:
                raise ContractError("mode_conflict")
            if record.depth >= MAX_DEPTH:
                raise ContractError("capacity")
            record.depth += 1
            record.expires = self._now + request.ttl
            return encode_granted(record.fence, record.expires)
        if entry and any(owner == request.owner for owner, _, _ in entry["waiters"]):
            return encode_waiting()
        if entry is None and len(self._locks) >= MAX_RESOURCES:
            raise ContractError("capacity")
        if entry and len(entry["holders"]) + len(entry["waiters"]) >= MAX_OWNERS:
            raise ContractError("capacity")
        if entry is None or (not entry["waiters"] and _compatible(entry["holders"], request.mode)):
            entry = self._locks.setdefault(request.resource, {"holders": {}, "waiters": []})
            record = _Record(request.mode, 1, self._fence(), self._now + request.ttl)
            entry["holders"][request.owner] = record
            return encode_granted(record.fence, record.expires)
        cycle = self._cycle(request.owner, set(entry["holders"]))
        if cycle:
            raise ContractError("deadlock", cycle)
        entry["waiters"].append((request.owner, request.mode, request.ttl))
        return encode_waiting()

    def _cycle(self, requester, blockers):
        edges = {}
        for entry in self._locks.values():
            for owner, _, _ in entry["waiters"]:
                edges.setdefault(owner, set()).update(set(entry["holders"]) - {owner})
        edges.setdefault(requester, set()).update(blockers - {requester})
        forward = _reach(edges, requester)
        if not any(requester in edges.get(node, ()) for node in forward):
            return ()
        backward_edges = {}
        for source, targets in edges.items():
            for target in targets:
                backward_edges.setdefault(target, set()).add(source)
        return tuple(sorted(forward & _reach(backward_edges, requester)))

    def _held(self, request):
        entry = self._locks.get(request.resource)
        record = entry["holders"].get(request.owner) if entry else None
        if record is None:
            raise ContractError("not_holder")
        if record.fence != request.fence:
            raise ContractError("stale_fence")
        return entry, record

    def _renew(self, request):
        _, record = self._held(request)
        record.expires = self._now + request.ttl
        return encode_granted(record.fence, record.expires)

    def _release(self, request):
        entry, record = self._held(request)
        if record.depth > 1:
            record.depth -= 1
            return encode_released(record.depth)
        del entry["holders"][request.owner]
        self._promote(request.resource)
        return encode_released(0)

    def _cancel(self, request):
        entry = self._locks.get(request.resource)
        waiters = entry["waiters"] if entry else []
        index = next((i for i, waiter in enumerate(waiters) if waiter[0] == request.owner), None)
        if index is None:
            raise ContractError("not_waiting")
        del waiters[index]
        self._promote(request.resource)
        return encode_cancelled()

    def _promote(self, resource):
        entry = self._locks[resource]
        holders, waiters = entry["holders"], entry["waiters"]
        for _ in range(MAX_OWNERS + 1):
            if not waiters or not _compatible(holders, waiters[0][1]):
                break
            owner, mode, ttl = waiters.pop(0)
            holders[owner] = _Record(mode, 0, self._fence(), self._now + ttl)
        if not holders and not waiters:
            del self._locks[resource]

    def advance(self, ticks):
        if type(ticks) is not int or not 1 <= ticks <= MAX_TTL or self._now + ticks > MAX_CLOCK - MAX_TTL:
            raise ValueError("ticks is an integer in [1, MAX_TTL] within the clock bound")
        for _ in range(ticks):
            self._now += 1
            for resource in sorted(self._locks):
                holders = self._locks[resource]["holders"]
                expired = sorted(owner for owner, record in holders.items() if record.expires <= self._now)
                for owner in expired:
                    del holders[owner]
                if expired:
                    self._promote(resource)

    def snapshot(self):
        return {resource: {"holders": {owner: [r.mode, r.depth, r.fence, r.expires]
                                       for owner, r in sorted(entry["holders"].items())},
                           "waiters": [list(waiter) for waiter in entry["waiters"]]}
                for resource, entry in sorted(self._locks.items())}
'''

GOLD_WIRE = FUTURE + '''
from collections import namedtuple

from .contract import (MAX_RETRIES, MAX_STEPS, MAX_TTL, MODES, ContractError, Lease, decode_error, decode_reply,
                       encode_acquire, encode_cancel, encode_release, encode_renew, newer_fence, valid_fence,
                       valid_name)


def _acquire_request(resource, owner, mode, ttl):
    return encode_acquire(resource, owner, mode, ttl)


def _renew_request(resource, owner, fence, ttl):
    return encode_renew(resource, owner, fence, ttl)


def _release_request(resource, owner, fence):
    return encode_release(resource, owner, fence)


def _cancel_request(resource, owner):
    return encode_cancel(resource, owner)


def _decode(reply):
    if type(reply) is not dict:
        raise RuntimeError(f"unexpected coordinator reply {reply!r}")
    if "error" in reply:
        try:
            code, owners = decode_error(reply)
        except ContractError as exc:
            raise RuntimeError(f"unexpected coordinator reply {reply!r}") from exc
        raise ContractError(code, owners)
    try:
        return decode_reply(reply)
    except ContractError as exc:
        raise RuntimeError(f"unexpected coordinator reply {reply!r}") from exc
'''

CLIENT_HEAD = '''
Outcome = namedtuple("Outcome", "value fences attempts")
LOST = ("not_holder", "stale_fence")


class LockClient:
    def __init__(self, transport, owner, pause, ttl=10, max_retries=3):
        if not callable(transport) or not callable(pause):
            raise ValueError("transport and pause are callable")
        if not valid_name(owner):
            raise ValueError("owner is a valid name")
        if type(ttl) is not int or not 1 <= ttl <= MAX_TTL:
            raise ValueError("ttl is an integer in [1, MAX_TTL]")
        if type(max_retries) is not int or not 0 <= max_retries <= MAX_RETRIES:
            raise ValueError("max_retries is an integer in [0, MAX_RETRIES]")
        self._transport = transport
        self._owner = owner
        self._pause = pause
        self._ttl = ttl
        self._max_retries = max_retries
        self._held = {}
        self._seen = {}

    def _send(self, request, resource):
        try:
            return _decode(self._transport(request))
        except ContractError as exc:
            if exc.code in LOST:
                self._held.pop(resource, None)
            raise
'''

GOLD_LOGIC = CLIENT_HEAD + '''
    def _granted(self, resource, mode, reply):
        if reply.status != "granted":
            raise RuntimeError(f"unexpected acquire status {reply.status!r}")
        held = self._held.get(resource)
        if held is not None and reply.fence != held:
            raise RuntimeError("reentrant grant changed the fence")
        if held is None and not newer_fence(self._seen.get(resource), reply.fence):
            raise RuntimeError("granted fence is not newer than a fence already seen")
        self._held[resource] = reply.fence
        self._seen[resource] = max(self._seen.get(resource, 0), reply.fence)
        return Lease(resource, self._owner, mode, reply.fence, reply.expires)

    def acquire(self, resource, mode):
        if not valid_name(resource) or type(mode) is not str or mode not in MODES:
            raise ValueError("resource is a valid name and mode is in MODES")
        request = _acquire_request(resource, self._owner, mode, self._ttl)
        for attempt in range(1, self._max_retries + 2):
            reply = self._send(request, resource)
            if reply.status != "waiting":
                return self._granted(resource, mode, reply)
            if attempt <= self._max_retries:
                self._pause("waiting", attempt)
        if self._send(_cancel_request(resource, self._owner), resource).status != "cancelled":
            raise RuntimeError("cancel was not confirmed")
        raise ContractError("timeout")

    def _check_lease(self, lease):
        if type(lease) is not Lease or lease.owner != self._owner or not valid_name(lease.resource):
            raise ValueError("lease is a Lease of this owner")
        if type(lease.mode) is not str or lease.mode not in MODES or not valid_fence(lease.fence):
            raise ValueError("lease has a valid mode and fence")

    def renew(self, lease):
        self._check_lease(lease)
        reply = self._send(_renew_request(lease.resource, self._owner, lease.fence, self._ttl), lease.resource)
        if reply.status != "granted" or reply.fence != lease.fence:
            raise RuntimeError("renewal did not keep the fence")
        return lease._replace(expires=reply.expires)

    def release(self, lease):
        self._check_lease(lease)
        reply = self._send(_release_request(lease.resource, self._owner, lease.fence), lease.resource)
        if reply.status != "released":
            raise RuntimeError(f"unexpected release status {reply.status!r}")
        if reply.depth == 0:
            self._held.pop(lease.resource, None)
        return reply.depth

    def _rollback(self, leases):
        for lease in reversed(leases):
            try:
                self.release(lease)
            except ContractError as exc:
                if exc.code not in LOST:
                    raise

    def _acquire_all(self, steps):
        leases = []
        try:
            for resource, mode in steps:
                leases.append(self.acquire(resource, mode))
        except ContractError:
            self._rollback(leases)
            raise
        return leases

    def _renew_all(self, leases):
        renewed = []
        for index, lease in enumerate(leases):
            try:
                renewed.append(self.renew(lease))
            except ContractError as exc:
                if exc.code not in LOST:
                    raise
                self._rollback(renewed + leases[index + 1:])
                return None
        return renewed

    def _check_steps(self, steps, work):
        if type(steps) not in (list, tuple) or not 1 <= len(steps) <= MAX_STEPS or not callable(work):
            raise ValueError("steps are 1 to MAX_STEPS pairs and work is callable")
        if not all(type(step) is tuple and len(step) == 2 and valid_name(step[0])
                   and type(step[1]) is str and step[1] in MODES for step in steps):
            raise ValueError("every step is a (resource, mode) tuple")
        if len({step[0] for step in steps}) != len(steps):
            raise ValueError("step resources are distinct")

    def run(self, steps, work):
        self._check_steps(steps, work)
        for attempt in range(1, self._max_retries + 2):
            try:
                leases = self._acquire_all(steps)
            except ContractError as exc:
                if exc.code != "deadlock" or attempt > self._max_retries:
                    raise
                self._pause("deadlock", attempt)
                continue
            try:
                value = work(tuple(leases))
            except Exception:
                self._rollback(leases)
                raise
            renewed = self._renew_all(leases)
            if renewed is None:
                if attempt > self._max_retries:
                    raise ContractError("stale_fence")
                self._pause("lost", attempt)
                continue
            self._rollback(renewed)
            return Outcome(value, tuple(lease.fence for lease in renewed), attempt)
        raise RuntimeError("retry bound exceeded")
'''

CONTRACT_PATH = "dlm/contract.py"
ENGINE_PATH = "dlm/engine.py"
CLIENT_PATH = "dlm/client.py"
COORDINATOR_SOURCES = {CONTRACT_PATH: GOLD_CONTRACT, ENGINE_PATH: GOLD_ENGINE}
WORKER_SOURCES = {CLIENT_PATH: GOLD_WIRE + GOLD_LOGIC}
