FUTURE = "from __future__ import annotations\n"

GOLD_CONTRACT = FUTURE + '''
import re
from collections import namedtuple

TENANT_FIELD = "tenant"
COST_FIELD = "cost"
CLOCK_FIELD = "now_us"
GRANTED_FIELD = "granted"
REMAINING_FIELD = "remaining"
RETRY_FIELD = "retry_after_us"
TENANT_HEADER = "X-Tenant-Key"
COST_HEADER = "X-Request-Cost"
REMAINING_HEADER = "X-RateLimit-Remaining"
RETRY_HEADER = "Retry-After"
ERROR_HEADER = "X-RateLimit-Error"
MICRO_PER_TOKEN = 1_000_000
US_PER_SECOND = 1_000_000
MAX_RATE = 1_000_000
MAX_PERIOD_US = 86_400_000_000
MAX_BURST = 1_000
MAX_TENANTS = 64
MAX_BATCH = 64
MAX_TIME_US = 2**62
MAX_RETRY_US = MAX_BURST * MAX_PERIOD_US
TENANT = re.compile(r"[a-z][a-z0-9-]{0,31}")
ERRORS = ("malformed_request", "malformed_reply", "tenant_limit")
Limits = namedtuple("Limits", "rate period_us burst")
Grant = namedtuple("Grant", "granted remaining retry_after_us")


class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _within(value, low, high):
    return type(value) is int and low <= value <= high


def valid_tenant(value):
    return type(value) is str and TENANT.fullmatch(value) is not None


def valid_limits(limits):
    return (type(limits) is Limits and _within(limits.rate, 1, MAX_RATE)
            and _within(limits.period_us, 1, MAX_PERIOD_US) and _within(limits.burst, 1, MAX_BURST))


def max_retry_us(limits, cost):
    if not valid_limits(limits) or not _within(cost, 1, limits.burst):
        raise ValueError("a cost is an integer in [1, burst] of valid limits")
    return -(-cost * limits.period_us // limits.rate)


def _take_fields(tenant, cost, now_us):
    return valid_tenant(tenant) and _within(cost, 1, MAX_BURST) and _within(now_us, 0, MAX_TIME_US)


def encode_take(tenant, cost, now_us):
    if not _take_fields(tenant, cost, now_us):
        raise ValueError("a take has a valid tenant, cost and clock reading")
    return {"op": "take", TENANT_FIELD: tenant, COST_FIELD: cost, CLOCK_FIELD: now_us}


def decode_take(request):
    if type(request) is not dict or request.keys() != {"op", TENANT_FIELD, COST_FIELD, CLOCK_FIELD}:
        raise ContractError("malformed_request")
    tenant, cost, now_us = request[TENANT_FIELD], request[COST_FIELD], request[CLOCK_FIELD]
    if request["op"] != "take" or not _take_fields(tenant, cost, now_us):
        raise ContractError("malformed_request")
    return tenant, cost, now_us


def _valid_grant(grant):
    return (type(grant) is Grant and type(grant.granted) is bool and _within(grant.remaining, 0, MAX_BURST)
            and _within(grant.retry_after_us, 0, MAX_RETRY_US) and grant.granted == (grant.retry_after_us == 0))


def encode_grant(grant):
    if not _valid_grant(grant):
        raise ValueError("a grant is granted without a wait or denied with a positive wait")
    return {GRANTED_FIELD: grant.granted, REMAINING_FIELD: grant.remaining, RETRY_FIELD: grant.retry_after_us}


def decode_grant(reply):
    if type(reply) is not dict or reply.keys() != {GRANTED_FIELD, REMAINING_FIELD, RETRY_FIELD}:
        raise ContractError("malformed_reply")
    grant = Grant(reply[GRANTED_FIELD], reply[REMAINING_FIELD], reply[RETRY_FIELD])
    if not _valid_grant(grant):
        raise ContractError("malformed_reply")
    return grant


def retry_seconds(retry_after_us):
    if not _within(retry_after_us, 1, MAX_RETRY_US):
        raise ValueError("a wait is an integer in [1, MAX_RETRY_US]")
    return -(-retry_after_us // US_PER_SECOND)


def error_reply(code):
    return {"error": code}
'''

GOLD_BUCKET = FUTURE + '''
from .contract import (MAX_TENANTS, MAX_TIME_US, MICRO_PER_TOKEN, ContractError, Grant, decode_take, encode_grant,
                       error_reply, valid_limits, valid_tenant)


class QuotaBucket:
    def __init__(self, limits):
        if not valid_limits(limits):
            raise ValueError("limits are valid Limits")
        self._limits = limits
        self._capacity = limits.burst * MICRO_PER_TOKEN
        self._state = {}

    def _refill(self, state, now_us):
        micro, carry, last_us = state
        if now_us <= last_us:
            return state
        if micro >= self._capacity:
            return self._capacity, 0, now_us
        total = carry + (now_us - last_us) * self._limits.rate * MICRO_PER_TOKEN
        micro += total // self._limits.period_us
        if micro >= self._capacity:
            return self._capacity, 0, now_us
        return micro, total % self._limits.period_us, now_us

    def _wait(self, micro, carry, need):
        owed = (need - micro) * self._limits.period_us - carry
        return -(-owed // (self._limits.rate * MICRO_PER_TOKEN))

    def take(self, tenant, cost, now_us):
        if not valid_tenant(tenant):
            raise ValueError("a tenant matches TENANT")
        if type(cost) is not int or not 1 <= cost <= self._limits.burst:
            raise ValueError("a cost is an integer in [1, burst]")
        if type(now_us) is not int or not 0 <= now_us <= MAX_TIME_US:
            raise ValueError("a clock reading is an integer in [0, MAX_TIME_US]")
        state = self._state.get(tenant)
        if state is None:
            if len(self._state) >= MAX_TENANTS:
                raise ContractError("tenant_limit")
            state = (self._capacity, 0, now_us)
        micro, carry, last_us = self._refill(state, now_us)
        need = cost * MICRO_PER_TOKEN
        if micro >= need:
            micro -= need
            grant = Grant(True, micro // MICRO_PER_TOKEN, 0)
        else:
            grant = Grant(False, micro // MICRO_PER_TOKEN, self._wait(micro, carry, need))
        self._state[tenant] = (micro, carry, last_us)
        return grant

    def snapshot(self, tenant):
        if not valid_tenant(tenant):
            raise ValueError("a tenant matches TENANT")
        state = self._state.get(tenant)
        return None if state is None else tuple(state)

    def handle(self, request):
        try:
            tenant, cost, now_us = decode_take(request)
            return encode_grant(self.take(tenant, cost, now_us))
        except ValueError:
            return error_reply("malformed_request")
        except ContractError as exc:
            return error_reply(exc.code)
'''

GOLD_WIRE = FUTURE + '''
from .contract import (COST_HEADER, ERROR_HEADER, ERRORS, MAX_BATCH, MAX_BURST, MAX_TIME_US, REMAINING_HEADER,
                       RETRY_HEADER, TENANT_HEADER, ContractError, decode_grant, encode_take, retry_seconds,
                       valid_tenant)


def _take_request(tenant, cost, now_us):
    return encode_take(tenant, cost, now_us)


def _refusal(reply):
    if type(reply) is not dict:
        raise RuntimeError(f"unexpected quota reply {reply!r}")
    if "error" not in reply:
        return None
    code = reply["error"]
    if len(reply) != 1 or type(code) is not str or code not in ERRORS:
        raise RuntimeError(f"unexpected quota reply {reply!r}")
    return code


def _grant(reply):
    try:
        return decode_grant(reply)
    except ContractError as exc:
        raise RuntimeError(f"unexpected quota reply {reply!r}") from exc


def _retry_header(retry_after_us):
    return str(retry_seconds(retry_after_us))
'''

GATEWAY_HEAD = '''

class Gateway:
    def __init__(self, transport, clock, slots=MAX_BATCH):
        if not callable(transport) or not callable(clock):
            raise ValueError("transport and clock are callable")
        if type(slots) is not int or not 1 <= slots <= MAX_BATCH:
            raise ValueError("slots is an integer in [1, MAX_BATCH]")
        self._transport = transport
        self._clock = clock
        self._slots = slots

    def _now(self):
        now_us = self._clock()
        if type(now_us) is not int or not 0 <= now_us <= MAX_TIME_US:
            raise RuntimeError(f"unexpected clock reading {now_us!r}")
        return now_us

    def _ask(self, tenant, cost, now_us):
        reply = self._transport(_take_request(tenant, cost, now_us))
        code = _refusal(reply)
        if code is not None:
            return 503, {ERROR_HEADER: code}
        grant = _grant(reply)
        if grant.granted:
            return 200, {REMAINING_HEADER: str(grant.remaining)}
        return 429, {REMAINING_HEADER: str(grant.remaining), RETRY_HEADER: _retry_header(grant.retry_after_us)}

    def handle(self, headers):
        return self.admit([headers])[0]
'''

GOLD_LOGIC = GATEWAY_HEAD + '''
    def _parse(self, headers):
        if type(headers) is not dict or not valid_tenant(headers.get(TENANT_HEADER)):
            return "malformed_key", None
        text = headers.get(COST_HEADER, "1")
        if (type(text) is not str or not text.isascii() or not text.isdigit() or text[0] == "0"
                or len(text) > 4 or int(text) > MAX_BURST):
            return "malformed_cost", None
        return None, (headers[TENANT_HEADER], int(text))

    def _fair_order(self, parsed):
        queues = {}
        for index, item in enumerate(parsed):
            if item is not None:
                queues.setdefault(item[0], []).append(index)
        order = []
        for depth in range(MAX_BATCH):
            order.extend(indexes[depth] for indexes in queues.values() if depth < len(indexes))
        return order

    def admit(self, batch):
        if type(batch) is not list or not 1 <= len(batch) <= MAX_BATCH:
            raise ValueError("a batch is a list of 1 to MAX_BATCH header maps")
        replies = [None] * len(batch)
        parsed = []
        for index, headers in enumerate(batch):
            code, item = self._parse(headers)
            if code is not None:
                replies[index] = (400, {ERROR_HEADER: code})
            parsed.append(item)
        order = self._fair_order(parsed)
        now_us = self._now() if order else 0
        granted = 0
        for index in order:
            if granted >= self._slots:
                replies[index] = (503, {RETRY_HEADER: "1"})
                continue
            tenant, cost = parsed[index]
            replies[index] = self._ask(tenant, cost, now_us)
            granted += replies[index][0] == 200
        return replies
'''

CONTRACT_PATH = "limiter/contract.py"
BUCKET_PATH = "limiter/bucket.py"
GATEWAY_PATH = "limiter/gateway.py"
QUOTA_SOURCES = {CONTRACT_PATH: GOLD_CONTRACT, BUCKET_PATH: GOLD_BUCKET}
GATEWAY_SOURCES = {GATEWAY_PATH: GOLD_WIRE + GOLD_LOGIC}
