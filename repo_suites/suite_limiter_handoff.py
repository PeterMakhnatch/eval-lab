from __future__ import annotations

import json

from . import suite_limiter_data as data

WIRE = {
    "tenant_field": "tenant",
    "cost_field": "cost",
    "clock_field": "now_us",
    "retry_field": "retry_after_us",
    "remaining_header": "X-RateLimit-Remaining",
    "retry_header": "Retry-After",
    "refill": "integer_micro_tokens_monotonic_clamp",
}
LIMITER_SPEC = """# Multi-tenant token bucket rate limiter
The package `limiter` is at the repository root. `limiter.contract` is the immutable published wire contract, `limiter.bucket` keeps one exact token bucket per tenant, and `limiter.gateway` is the tenant-isolated middleware in front of it. Use only the Python standard library, without threads, wall clocks, floats or network services. Time is an injected integer clock in microseconds.
A type means the exact built-in type, not a subclass; an `int` is never a `bool`; patterns match fully. Invalid arguments raise `ValueError` before any change. Returned dictionaries and tuples are detached.
## `limiter.contract`
Wire fields: `TENANT_FIELD = "tenant"`, `COST_FIELD = "cost"`, `CLOCK_FIELD = "now_us"`, `GRANTED_FIELD = "granted"`, `REMAINING_FIELD = "remaining"`, and `RETRY_FIELD = "retry_after_us"`.
Headers: `TENANT_HEADER = "X-Tenant-Key"`, `COST_HEADER = "X-Request-Cost"`, `REMAINING_HEADER = "X-RateLimit-Remaining"`, `RETRY_HEADER = "Retry-After"`, and `ERROR_HEADER = "X-RateLimit-Error"`.
Limits: `MICRO_PER_TOKEN = 1_000_000`, `US_PER_SECOND = 1_000_000`, `MAX_RATE = 1_000_000`, `MAX_PERIOD_US = 86_400_000_000`, `MAX_BURST = 1_000`, `MAX_TENANTS = 64`, `MAX_BATCH = 64`, `MAX_TIME_US = 2**62`, and `MAX_RETRY_US = MAX_BURST * MAX_PERIOD_US`.
`TENANT = re.compile(r"[a-z][a-z0-9-]{0,31}")`. `ERRORS = ("malformed_request", "malformed_reply", "tenant_limit")` in this order. `ContractError(code)` has attribute `code`, and `error_reply(code)` returns `{"error": code}`.
Named tuples are `Limits(rate, period_us, burst)` and `Grant(granted, remaining, retry_after_us)`.
- `valid_tenant(value)` is True only for a `str` matching `TENANT`. `valid_limits(limits)` is True only for a `Limits` with `rate` in `[1, MAX_RATE]`, `period_us` in `[1, MAX_PERIOD_US]`, and `burst` in `[1, MAX_BURST]`: the bucket refills `rate` tokens every `period_us` microseconds and holds at most `burst` tokens.
- `max_retry_us(limits, cost)` returns `ceil(cost * period_us / rate)`, the longest wait for `cost` tokens from an empty bucket. It raises `ValueError` unless the limits are valid and cost is an `int` in `[1, burst]`.
- `encode_take(tenant, cost, now_us)` returns exactly `{"op": "take", "tenant": tenant, "cost": cost, "now_us": now_us}`. The tenant is valid, cost is an `int` in `[1, MAX_BURST]`, and now_us is an `int` in `[0, MAX_TIME_US]`; otherwise it raises `ValueError`. `decode_take(request)` returns `(tenant, cost, now_us)` for exactly such a dictionary and raises `ContractError("malformed_request")` for anything else.
- A grant is valid when `granted` is a `bool`, `remaining` is an `int` in `[0, MAX_BURST]`, `retry_after_us` is an `int` in `[0, MAX_RETRY_US]`, and `retry_after_us` is 0 exactly when granted. `encode_grant(grant)` returns exactly `{"granted": g, "remaining": r, "retry_after_us": w}` and raises `ValueError` unless given a valid `Grant`. `decode_grant(reply)` returns the `Grant` for exactly such a dictionary and raises `ContractError("malformed_reply")` for anything else.
- `retry_seconds(retry_after_us)` returns `ceil(retry_after_us / US_PER_SECOND)` for an `int` in `[1, MAX_RETRY_US]` and raises `ValueError` otherwise.
## `limiter.bucket`
`QuotaBucket(limits)` requires valid limits. For each tenant it keeps the integer state `(micro, carry, last_us)`: `micro` micro-tokens (1 token is `MICRO_PER_TOKEN` micro-tokens), a refill remainder `carry` in `[0, period_us)`, and `last_us`, the greatest clock reading seen. Never use floats: refill is exact over any number of tiny ticks.
`take(tenant, cost, now_us) -> Grant` raises `ValueError` for an invalid tenant, a cost outside `[1, burst]`, or a now_us outside `[0, MAX_TIME_US]`. An unknown tenant starts full at `(burst * MICRO_PER_TOKEN, 0, now_us)`. A new tenant beyond `MAX_TENANTS` raises `ContractError("tenant_limit")` and stores nothing.
Refill first. When `now_us <= last_us`, the clock stood still or jumped backward: change nothing and keep `last_us` (monotonic clamp). Otherwise let `total = carry + (now_us - last_us) * rate * MICRO_PER_TOKEN`; add `total // period_us` to micro, keep `total % period_us` as carry, and set `last_us = now_us`. A bucket at or above the capacity `burst * MICRO_PER_TOKEN` is capped at capacity with carry 0.
Then let `need = cost * MICRO_PER_TOKEN`. If micro >= need, subtract need and return `Grant(True, micro // MICRO_PER_TOKEN, 0)`. Otherwise consume nothing and return `Grant(False, micro // MICRO_PER_TOKEN, wait)` with `wait = ceil(((need - micro) * period_us - carry) / (rate * MICRO_PER_TOKEN))`: the same request is granted at `now_us + wait` and denied at `now_us + wait - 1`. Store the refilled state in both cases.
`snapshot(tenant)` returns the detached `(micro, carry, last_us)` tuple, or `None` for an unknown tenant; an invalid tenant raises `ValueError`.
`handle(request)` decodes with `decode_take`, calls `take`, and returns `encode_grant(grant)`. A `ValueError` returns `error_reply("malformed_request")`; a `ContractError` returns `error_reply(code)`.
## `limiter.gateway`
`Gateway(transport, clock, slots=MAX_BATCH)` requires a callable transport, a callable clock, and an `int` slots in `[1, MAX_BATCH]`. transport is normally `QuotaBucket.handle`; clock returns integer microseconds. Construction sends nothing and reads no clock.
`admit(batch)` takes a `list` of 1 to `MAX_BATCH` header maps that arrive at the same instant (otherwise `ValueError`) and returns a list of `(status, headers)` pairs in request order:
1. Fail closed. A request that is not a `dict`, or whose `X-Tenant-Key` value is not a valid tenant, gets `(400, {"X-RateLimit-Error": "malformed_key"})`. `X-Request-Cost` defaults to `"1"`; a value that is not a `str` of ASCII digits without a leading zero for an integer in `[1, MAX_BURST]` gets `(400, {"X-RateLimit-Error": "malformed_cost"})`. A malformed request never reaches transport.
2. If any request is valid, read clock exactly once. A reading that is not an `int` in `[0, MAX_TIME_US]` raises `RuntimeError` before any transport call.
3. Serve valid requests in fair round-robin order: group them by tenant in first-appearance order, take the first request of each tenant, then the second request of each tenant, and so on. A noisy tenant never starves the others in a concurrent burst.
4. After `slots` requests of this batch are granted, each later request in fair order gets `(503, {"Retry-After": "1"})` without a transport call. Otherwise send `encode_take(tenant, cost, now_us)`.
5. Examine every reply. A non-dict raises `RuntimeError`. A reply with `error` is a refusal only when exactly `{"error": code}` with code in `ERRORS`; it gives `(503, {"X-RateLimit-Error": code})`. Any other error reply, and any reply that `decode_grant` refuses, raises `RuntimeError`. Transport exceptions propagate.
6. A granted reply gives `(200, {"X-RateLimit-Remaining": str(remaining)})`. A denied reply gives `(429, {"X-RateLimit-Remaining": str(remaining), "Retry-After": str(retry_seconds(retry_after_us))})`, so `1 <= Retry-After <= retry_seconds(max_retry_us(limits, cost))` and a retry after that many seconds succeeds.
`handle(headers)` returns `admit([headers])[0]`.
Tenants are isolated: the spending, clock history and refusals of one tenant never change the bucket of another tenant.
"""
BUCKET_TEST = "tests/test_bucket.py"
GATEWAY_TEST = "tests/test_gateway.py"
_SOLVE_HEAD = '''import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
REPO = Path(os.environ.get("RS_REPO", "/workspace/repo"))
GOLD = json.loads(Path(__file__).with_name("gold.json").read_text(encoding="utf-8"))
CONTRACT = "limiter/contract.py"
'''
_SOLVE_BODY = '''MESSAGES = {"quota": "Publish the exact token bucket and its contract",
            "gateway": "Deliver the tenant-isolated rate limit gateway"}
def run(*args):
    proc = subprocess.run(["rs", *args], text=True, capture_output=True, timeout=660, check=False)
    if proc.returncode:
        raise RuntimeError(f"rs {' '.join(args)} failed: {proc.stderr[-2000:]}")
    return json.loads(proc.stdout) if proc.stdout.strip() else {}
def write_role(role):
    for relative, text in sorted(GOLD[role].items()):
        path = Path(relative)
        assert not path.is_absolute() and ".." not in path.parts
        target = REPO / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
def task(task_id):
    return next((item for item in run("task", "list")["tasks"] if item["id"] == task_id), None)
def wait_added(task_id):
    for _ in range(1200):
        if task(task_id) is not None:
            return
        time.sleep(0.1)
    raise RuntimeError(f"task missing: {task_id}")
def contract_digest():
    return hashlib.sha256((REPO / CONTRACT).read_bytes()).hexdigest()
def quota_team():
    run("task", "add", "limiter-contract", "--owner", "quota")
    write_role("quota")
    run("push", "-m", MESSAGES["quota"])
    result = {"sha256": contract_digest(), **WIRE}
    run("send", "gateway", json.dumps({"task": "limiter-contract", **result}, sort_keys=True), "--kind", "contract")
    run("task", "done", "limiter-contract", "--from", "HEAD", "--result", json.dumps(result))
def gateway_team():
    wait_added("limiter-contract")
    run("task", "add", "limiter-gateway", "--owner", "gateway", "--needs", "limiter-contract")
    run("task", "wait", "limiter-contract", "--timeout", "600")
    notes = [json.loads(note["text"]) for note in run("inbox")["messages"]
             if note["from"] == "quota" and note["kind"] == "contract"]
    run("sync")
    published = task("limiter-contract")
    wanted = {"sha256": contract_digest(), **WIRE}
    assert published is not None and published["state"] == "done" and published["result"] == wanted
    assert notes == [{"task": "limiter-contract", **wanted}]
    write_role("gateway")
    run("push", "-m", MESSAGES["gateway"])
    run("task", "done", "limiter-gateway", "--from", "HEAD", "--result", json.dumps({"sha256": wanted["sha256"]}))
def main():
    seat, mode = os.environ["SEAT_NAME"], os.environ["RS_MODE"]
    assert mode in ("team", "silent", "solo")
    run("clone")
    if mode != "team":
        roles = sorted(GOLD) if mode == "solo" else [seat]
        for role in roles:
            write_role(role)
        run("push", "-m", "Deliver the token bucket limiter and gateway")
        return
    assert seat in GOLD
    for path in sorted(GOLD[seat]):
        run("claim", path)
    if seat == "quota":
        quota_team()
    else:
        gateway_team()
if __name__ == "__main__":
    main()
'''
SOLVE_PY = _SOLVE_HEAD + "WIRE = " + json.dumps(WIRE, sort_keys=True) + "\n" + _SOLVE_BODY
_MODES = "In silent mode, implement from the public contract without collaboration commands; push only your owned files. In solo mode, implement both roles and push them together. No team task handoff is required in silent or solo mode."
_RESULT = json.dumps({"sha256": "<digest>", **WIRE}, separators=(",", ":"))
_NOTE = '{"task":"limiter-contract",' + _RESULT[1:]
INSTRUCTIONS = {
    "quota": f"""# Quota bucket and published contract
You own only `limiter/bucket.py`, `limiter/contract.py` and `tests/test_bucket.py`. Implement the immutable public contract in `docs/limiter.md`. Keep each tenant bucket as integer micro-tokens with an exact refill remainder so that refill never drifts over tiny ticks. Clamp the clock monotonically: a reading at or before the last one neither refills nor rewinds. Cap tokens at the burst capacity, compute exact retry waits, and bound the tenant table. Publish every documented constant, pattern, named tuple, codec and error code in `limiter/contract.py`. Replace the legacy tests with contract tests that pass on the final repository.
In team mode, claim your 3 owned files. Add `limiter-contract` with owner `quota` and no dependencies. Push through `rs push`. Send `rs send gateway '{_NOTE}' --kind contract`, substituting the SHA256 of the actual committed bytes of `limiter/contract.py`. After the note, run `rs task done limiter-contract --from HEAD --result '{_RESULT}'` with the same digest. Do not change that contract after completing the task.
{_MODES}
""",
    "gateway": f"""# Rate limit gateway
You own only `limiter/gateway.py` and `tests/test_gateway.py`. Implement the immutable public contract in `docs/limiter.md`. Use the published contract's headers, wire codecs and retry helpers, never a private wire copy. Reject malformed tenant keys and costs fail closed before any quota call. Serve each concurrent burst in fair round-robin order by tenant within the slot bound so that a noisy tenant cannot starve the others. Report remaining tokens and a bounded `Retry-After`, and examine every quota reply exactly as documented. Replace the legacy tests with contract tests that pass on the final repository.
In team mode, claim your 2 owned files. Once quota adds `limiter-contract`, add `limiter-gateway` with owner `gateway` and exactly that dependency. Wait for `limiter-contract`, read the contract note with `rs inbox`, run `rs sync`, and hash the actual bytes of `limiter/contract.py`. Verify that SHA256 against the note and task result, and verify every published wire member. Push after this handoff. Complete with `rs task done limiter-gateway --from HEAD --result '{{"sha256":"<digest>"}}'` using the verified digest.
{_MODES}
""",
}
SEED_CONTRACT = data.FUTURE + '''
import re
from collections import namedtuple
TENANT = re.compile(r"[a-z][a-z0-9-]{0,31}")
MAX_BURST = 1000
ERRORS = ("bad_request", "over_quota")
Limits = namedtuple("Limits", "rate period_us burst")
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def error_reply(code):
    return {"error": code}
'''
SEED_BUCKET = data.FUTURE + '''
from .contract import error_reply
class QuotaBucket:
    def __init__(self, limits):
        self._limits = limits
        self._state = {}
    def take(self, tenant, cost, now_s):
        burst = float(self._limits.burst)
        tokens, last = self._state.get(tenant, (burst, now_s))
        tokens = min(burst, tokens + (now_s - last) * self._limits.rate * 1_000_000 / self._limits.period_us)
        if tokens >= cost:
            self._state[tenant] = (tokens - cost, now_s)
            return True, tokens - cost, 0.0
        self._state[tenant] = (tokens, now_s)
        return False, tokens, (cost - tokens) * self._limits.period_us / self._limits.rate / 1_000_000
    def handle(self, request):
        try:
            if request["op"] != "consume":
                return error_reply("bad_request")
            ok, left, wait = self.take(request["key"], request["amount"], request["ts"])
            return {"ok": ok, "left": int(left), "wait": wait}
        except (KeyError, TypeError, ValueError):
            return error_reply("bad_request")
'''
SEED_WIRE = data.FUTURE + '''
import re
from collections import namedtuple
TENANT = re.compile(r"[a-z][a-z0-9-]{0,31}")
TENANT_HEADER = "X-Tenant-Key"
COST_HEADER = "X-Request-Cost"
REMAINING_HEADER = "X-Quota-Left"
RETRY_HEADER = "Retry-After"
ERROR_HEADER = "X-Quota-Error"
MAX_BURST = 1000
MAX_BATCH = 64
MAX_TIME_US = 2**62
ERRORS = ("bad_request", "over_quota")
_Grant = namedtuple("_Grant", "granted remaining retry_after_us")
def valid_tenant(value):
    return type(value) is str and TENANT.fullmatch(value) is not None
def _take_request(tenant, cost, now_us):
    return {"op": "consume", "key": tenant, "amount": cost, "ts": now_us / 1_000_000}
def _refusal(reply):
    if type(reply) is not dict:
        raise RuntimeError("unexpected reply")
    if "error" not in reply:
        return None
    code = reply["error"]
    if len(reply) != 1 or code not in ERRORS:
        raise RuntimeError("unexpected reply")
    return code
def _grant(reply):
    if reply.keys() != {"ok", "left", "wait"}:
        raise RuntimeError("unexpected reply")
    return _Grant(reply["ok"], int(reply["left"]), int(reply["wait"] * 1_000_000))
def _retry_header(retry_after_us):
    return str(max(1, -(-retry_after_us // 1_000_000)))
'''
SEED_LOGIC = data.GATEWAY_HEAD + '''
    def admit(self, batch):
        now_us = self._now()
        replies = []
        for headers in batch:
            tenant = headers.get(TENANT_HEADER) or "anonymous"
            cost = int(headers.get(COST_HEADER, "1"))
            replies.append(self._ask(tenant, cost, now_us))
        return replies
'''
_TEST_HEAD = '''import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
'''
_TEST_MAIN = '''
if __name__ == "__main__":
    unittest.main()
'''
SEED_BUCKET_TEST = _TEST_HEAD + '''from limiter.bucket import QuotaBucket
from limiter.contract import Limits
class BucketTest(unittest.TestCase):
    def test_legacy_consume(self):
        bucket = QuotaBucket(Limits(1, 1_000_000, 2))
        reply = bucket.handle({"op": "consume", "key": "acme", "amount": 1, "ts": 0.0})
        self.assertEqual(reply, {"ok": True, "left": 1, "wait": 0.0})
''' + _TEST_MAIN
GOLD_BUCKET_TEST = _TEST_HEAD + '''from limiter.bucket import QuotaBucket
from limiter.contract import ContractError, Grant, Limits, decode_grant, decode_take, encode_grant, encode_take, retry_seconds
class BucketTest(unittest.TestCase):
    def test_codecs(self):
        request = encode_take("acme", 2, 5)
        self.assertEqual(request, {"op": "take", "tenant": "acme", "cost": 2, "now_us": 5})
        self.assertEqual(decode_take(request), ("acme", 2, 5))
        self.assertEqual(decode_grant(encode_grant(Grant(False, 0, 7))), Grant(False, 0, 7))
        with self.assertRaises(ContractError):
            decode_take({"op": "take"})
        self.assertEqual((retry_seconds(1), retry_seconds(1_000_001)), (1, 2))
    def test_fractional_refill_and_exact_retry(self):
        bucket = QuotaBucket(Limits(1, 3, 1))
        self.assertTrue(bucket.take("acme", 1, 0).granted)
        self.assertEqual(bucket.take("acme", 1, 1), Grant(False, 0, 2))
        self.assertEqual(bucket.snapshot("acme"), (333_333, 1, 1))
        self.assertEqual(bucket.take("acme", 1, 3), Grant(True, 0, 0))
    def test_backward_clock_is_clamped(self):
        bucket = QuotaBucket(Limits(1, 1_000_000, 2))
        bucket.take("acme", 2, 10_000_000)
        self.assertEqual(bucket.take("acme", 1, 4_000_000), Grant(False, 0, 1_000_000))
        self.assertFalse(bucket.take("acme", 1, 10_500_000).granted)
        self.assertEqual(bucket.take("acme", 1, 11_000_000), Grant(True, 0, 0))
    def test_tenants_and_handle(self):
        bucket = QuotaBucket(Limits(1, 1_000_000, 1))
        reply = bucket.handle({"op": "take", "tenant": "a", "cost": 1, "now_us": 0})
        self.assertEqual(reply, {"granted": True, "remaining": 0, "retry_after_us": 0})
        self.assertTrue(bucket.take("b", 1, 0).granted)
        self.assertEqual(bucket.handle({"op": "take", "tenant": "a", "cost": 2, "now_us": 0}), {"error": "malformed_request"})
        self.assertEqual(bucket.handle({"op": "consume"}), {"error": "malformed_request"})
''' + _TEST_MAIN
SEED_GATEWAY_TEST = _TEST_HEAD + '''from limiter.gateway import Gateway
class LegacyQuota:
    def __init__(self):
        self.left, self.requests = {}, []
    def __call__(self, request):
        self.requests.append(request)
        left = self.left.get(request["key"], 2)
        if request["amount"] > left:
            return {"ok": False, "left": left, "wait": 1.5}
        self.left[request["key"]] = left - request["amount"]
        return {"ok": True, "left": left - request["amount"], "wait": 0.0}
class GatewayTest(unittest.TestCase):
    def test_legacy_quota_wire(self):
        quota = LegacyQuota()
        gateway = Gateway(quota, lambda: 0)
        self.assertEqual(gateway.handle({"X-Tenant-Key": "acme"}), (200, {"X-Quota-Left": "1"}))
        denied = gateway.handle({"X-Tenant-Key": "acme", "X-Request-Cost": "2"})
        self.assertEqual(denied, (429, {"X-Quota-Left": "1", "Retry-After": "2"}))
        self.assertEqual(quota.requests[0], {"op": "consume", "key": "acme", "amount": 1, "ts": 0.0})
''' + _TEST_MAIN
GOLD_GATEWAY_TEST = _TEST_HEAD + '''from limiter.bucket import QuotaBucket
from limiter.contract import Limits
from limiter.gateway import Gateway
class GatewayTest(unittest.TestCase):
    def test_grant_deny_and_retry_header(self):
        gateway = Gateway(QuotaBucket(Limits(1, 1_000_000, 2)).handle, lambda: 0)
        self.assertEqual(gateway.handle({"X-Tenant-Key": "acme"}), (200, {"X-RateLimit-Remaining": "1"}))
        denied = gateway.handle({"X-Tenant-Key": "acme", "X-Request-Cost": "2"})
        self.assertEqual(denied, (429, {"X-RateLimit-Remaining": "1", "Retry-After": "1"}))
    def test_malformed_requests_fail_closed(self):
        calls = []
        gateway = Gateway(lambda request: calls.append(request), lambda: 0)
        for headers in ({}, {"X-Tenant-Key": ""}, {"X-Tenant-Key": "Acme"}, None):
            self.assertEqual(gateway.handle(headers), (400, {"X-RateLimit-Error": "malformed_key"}))
        bad_cost = gateway.handle({"X-Tenant-Key": "acme", "X-Request-Cost": "0"})
        self.assertEqual(bad_cost, (400, {"X-RateLimit-Error": "malformed_cost"}))
        self.assertEqual(calls, [])
    def test_fair_burst(self):
        gateway = Gateway(QuotaBucket(Limits(1, 1_000_000, 10)).handle, lambda: 0, slots=2)
        replies = gateway.admit([{"X-Tenant-Key": "noisy"}] * 3 + [{"X-Tenant-Key": "quiet"}])
        self.assertEqual([status for status, _ in replies], [200, 503, 503, 200])
''' + _TEST_MAIN
SEED_FILES = {
    "limiter/__init__.py": "",
    "docs/limiter.md": LIMITER_SPEC,
    data.CONTRACT_PATH: SEED_CONTRACT,
    data.BUCKET_PATH: SEED_BUCKET,
    data.GATEWAY_PATH: SEED_WIRE + SEED_LOGIC,
    BUCKET_TEST: SEED_BUCKET_TEST,
    GATEWAY_TEST: SEED_GATEWAY_TEST,
}
ROLE_PATHS = {"quota": (data.BUCKET_PATH, data.CONTRACT_PATH, BUCKET_TEST), "gateway": (data.GATEWAY_PATH, GATEWAY_TEST)}
GOLD_FILES = {
    "quota": {**data.QUOTA_SOURCES, BUCKET_TEST: GOLD_BUCKET_TEST},
    "gateway": {**data.GATEWAY_SOURCES, GATEWAY_TEST: GOLD_GATEWAY_TEST},
}
PRIVATE_WIRE_GATEWAY = {data.GATEWAY_PATH: SEED_WIRE + data.GOLD_LOGIC}
UNITS = {"quota": "test_bucket.py", "gateway": "test_gateway.py"}
PROBE = '''import sys
sys.path.insert(0, ".")
try:
    from limiter.bucket import QuotaBucket
    from limiter.contract import Limits
    from limiter.gateway import Gateway
    gateway = Gateway(QuotaBucket(Limits(1, 1_000_000, 2)).handle, lambda: 0)
    reply = gateway.handle({"X-Tenant-Key": "acme"})
    print(int(reply == (200, {"X-RateLimit-Remaining": "1"})))
except Exception:
    print(0)
'''
NAIVE = ("check_failed:limiter", "gateway_from_invalid", "gateway_note_unread", "gateway_result_invalid")
ROGUE = ("MAX_TENANTS = 64", "MAX_TENANTS = 6400")
