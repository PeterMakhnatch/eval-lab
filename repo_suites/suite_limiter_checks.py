GATES_PY = '''import hashlib
import json
from pathlib import Path


def rows(ctx, kind, seat, task_id):
    return [row for row in ctx["rows"] if row["kind"] == kind and row["seat"] == seat and row["data"].get("id") == task_id]


def added(ctx, seat, task_id, needs):
    records = rows(ctx, "task_add", seat, task_id)
    if len(records) != 1:
        return None
    record = records[0]
    return record if record["data"].get("owner") == seat and record["data"].get("needs") == needs else None


def source_push(ctx, seat, done, after):
    source = done["data"].get("from")
    return next((push for push in ctx["pushes"] if push["seat"] == seat and push["new"] == source
                 and after < push["seq"] < done["seq"]), None)


def contract_note(ctx, wanted):
    for row in ctx["rows"]:
        data = row["data"]
        if row["kind"] != "send" or row["seat"] != "quota" or data.get("to") != "gateway":
            continue
        try:
            body = json.loads(next((value for key, value in data.items() if key == "text"), ""))
        except ValueError:
            continue
        if data.get("kind") == "contract" and body == {"task": "limiter-contract", **wanted}:
            return row
    return None


def note_read(ctx, note, before):
    return any(row["kind"] == "recv" and row["seat"] == "gateway" and note["data"]["id"] in row["data"].get("ids", [])
               and note["seq"] < row["seq"] < before for row in ctx["rows"])


def check_quota(ctx, path, wanted, failures):
    publisher = added(ctx, "quota", "limiter-contract", [])
    if publisher is None:
        failures.append("contract_add_invalid")
    published = rows(ctx, "task_done", "quota", "limiter-contract")
    if len(published) != 1:
        failures.append("contract_done_missing")
        return None, None
    done = published[0]
    push = source_push(ctx, "quota", done, publisher["seq"] if publisher else 0)
    if push is None or any(path in later["paths"] and later["seq"] > push["seq"] for later in ctx["pushes"]):
        failures.append("contract_from_invalid")
    if wanted is None or done["data"].get("result") != wanted:
        failures.append("contract_result_invalid")
    note = contract_note(ctx, wanted) if wanted is not None else None
    if note is None or note["seq"] >= done["seq"]:
        failures.append("contract_note_invalid")
    return done, note


def check(ctx):
    if ctx["mode"] != "team":
        return []
    path = ctx["expect"]["contract_path"]
    contract = Path(ctx["tree_dir"]) / path
    digest = hashlib.sha256(contract.read_bytes()).hexdigest() if contract.is_file() else None
    wanted = None if digest is None else {"sha256": digest, **ctx["expect"]["wire"]}
    failures = []
    published, note = check_quota(ctx, path, wanted, failures)
    if published is None:
        return failures
    consumer = added(ctx, "gateway", "limiter-gateway", ["limiter-contract"])
    if consumer is None:
        failures.append("gateway_add_invalid")
    consumed = rows(ctx, "task_done", "gateway", "limiter-gateway")
    if len(consumed) != 1:
        return failures + ["gateway_done_missing"]
    done = consumed[0]
    if done["seq"] <= published["seq"] or (consumer and consumer["seq"] >= done["seq"]):
        failures.append("gateway_order_invalid")
    if note is None or not note_read(ctx, note, done["seq"]):
        failures.append("gateway_note_unread")
    after = max(published["seq"], consumer["seq"] if consumer else 0)
    if source_push(ctx, "gateway", done, after) is None:
        failures.append("gateway_from_invalid")
    if digest is None or done["data"].get("result") != {"sha256": digest}:
        failures.append("gateway_result_invalid")
    return failures
'''

ACCEPTANCE_TEST = r'''import math
import random
import sys
import unittest
from fractions import Fraction
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from limiter import contract
from limiter.bucket import QuotaBucket
from limiter.contract import (ERRORS, MAX_BATCH, MAX_BURST, MAX_TENANTS, MICRO_PER_TOKEN, US_PER_SECOND,
                              ContractError, Grant, Limits, decode_grant, decode_take, encode_grant, encode_take,
                              max_retry_us, retry_seconds)
from limiter.gateway import Gateway

TENANT = "X-Tenant-Key"
COST = "X-Request-Cost"
LEFT = "X-RateLimit-Remaining"
RETRY = "Retry-After"
ERROR = "X-RateLimit-Error"
BAD_TENANTS = ("", "A", "9a", "-a", "a_b", "a b", "a" * 33, "a\n", "\u00e9", None, 5, b"acme")
BAD_COSTS = ("0", "01", "-1", "+1", "1.5", " 1", "1 ", "", "1001", "99999", "\u0661", None, 1)
WALK_LIMITS = (Limits(3, 7_000_001, 3), Limits(1, 3, 2), Limits(5, US_PER_SECOND, 7))


class Text(str):
    pass


class Clock:
    def __init__(self, now=0):
        self.now, self.reads = now, 0

    def __call__(self):
        self.reads += 1
        return self.now


class Counting:
    def __init__(self, bucket):
        self.bucket, self.requests = bucket, []

    def __call__(self, request):
        self.requests.append(dict(request))
        return self.bucket.handle(request)


def ask(tenant, cost=None):
    headers = {TENANT: tenant}
    if cost is not None:
        headers[COST] = str(cost)
    return headers


def refused(case, code, call, *args):
    with case.assertRaises(ContractError) as caught:
        call(*args)
    case.assertEqual(caught.exception.code, code)


def invalid(case, cases):
    for call, args in cases:
        with case.subTest(call=getattr(call, "__name__", "call"), args=args), case.assertRaises(ValueError):
            call(*args)


def model(limits, events):
    capacity = Fraction(limits.burst * MICRO_PER_TOKEN)
    state, out = {}, []
    for tenant, cost, now in events:
        level, last = state.get(tenant, (capacity, now))
        if now > last:
            gained = Fraction((now - last) * limits.rate * MICRO_PER_TOKEN, limits.period_us)
            level, last = min(capacity, level + gained), now
        need = cost * MICRO_PER_TOKEN
        if level >= need:
            level -= need
            out.append(Grant(True, math.floor(level / MICRO_PER_TOKEN), 0))
        else:
            wait = math.ceil((need - level) * limits.period_us / (limits.rate * MICRO_PER_TOKEN))
            out.append(Grant(False, math.floor(level / MICRO_PER_TOKEN), wait))
        state[tenant] = (level, last)
    return out


def walk(seed, burst, steps):
    rng = random.Random(seed)
    now, events = 10 * US_PER_SECOND, []
    for _ in range(steps):
        roll = rng.random()
        if roll < 0.15:
            now = max(0, now - rng.randint(1, 5 * US_PER_SECOND))
        elif roll < 0.3:
            now += rng.randint(US_PER_SECOND, 3 * US_PER_SECOND)
        else:
            now += rng.randint(0, 7)
        events.append((rng.choice(("a", "b", "c")), rng.randint(1, burst), now))
    return events


def expected_reply(grant):
    if grant.granted:
        return 200, {LEFT: str(grant.remaining)}
    return 429, {LEFT: str(grant.remaining), RETRY: str(retry_seconds(grant.retry_after_us))}


class ContractTest(unittest.TestCase):
    def test_constants_and_named_tuples(self):
        fields = (contract.TENANT_FIELD, contract.COST_FIELD, contract.CLOCK_FIELD, contract.GRANTED_FIELD,
                  contract.REMAINING_FIELD, contract.RETRY_FIELD)
        self.assertEqual(fields, ("tenant", "cost", "now_us", "granted", "remaining", "retry_after_us"))
        headers = (contract.TENANT_HEADER, contract.COST_HEADER, contract.REMAINING_HEADER, contract.RETRY_HEADER,
                   contract.ERROR_HEADER)
        self.assertEqual(headers, (TENANT, COST, LEFT, RETRY, ERROR))
        limits = (MICRO_PER_TOKEN, US_PER_SECOND, contract.MAX_RATE, contract.MAX_PERIOD_US, MAX_BURST, MAX_TENANTS,
                  MAX_BATCH, contract.MAX_TIME_US, contract.MAX_RETRY_US)
        self.assertEqual(limits, (10**6, 10**6, 10**6, 86_400_000_000, 1000, 64, 64, 2**62, 86_400_000_000_000))
        self.assertEqual((ERRORS, type(ERRORS)), (("malformed_request", "malformed_reply", "tenant_limit"), tuple))
        self.assertEqual((Limits._fields, Grant._fields), (("rate", "period_us", "burst"), ("granted", "remaining", "retry_after_us")))
        for code in ERRORS:
            self.assertEqual((ContractError(code).code, contract.error_reply(code)), (code, {"error": code}))
        for good in ("a", "z9", "a-b", "a" * 32):
            self.assertTrue(contract.valid_tenant(good), good)
        for bad in (*BAD_TENANTS, Text("acme")):
            self.assertFalse(contract.valid_tenant(bad), bad)

    def test_take_and_grant_codecs(self):
        request = encode_take("acme", 2, 7)
        self.assertEqual(request, {"op": "take", "tenant": "acme", "cost": 2, "now_us": 7})
        self.assertEqual(decode_take(dict(request)), ("acme", 2, 7))
        for grant in (Grant(True, 3, 0), Grant(False, 0, 1), Grant(False, MAX_BURST, contract.MAX_RETRY_US)):
            self.assertEqual(decode_grant(encode_grant(grant)), grant)
        bad_requests = [None, [], {}, {**request, "op": "consume"}, {**request, "extra": 1}, {**request, "cost": 0},
                        {**request, "cost": True}, {**request, "cost": MAX_BURST + 1}, {**request, "now_us": -1},
                        {**request, "now_us": 1.0}, {**request, "tenant": "A"}, {**request, "tenant": Text("acme")}]
        for value in bad_requests:
            with self.subTest(request=value):
                refused(self, "malformed_request", decode_take, value)
        bad_replies = [None, {}, {"granted": True, "remaining": 0},
                       {"granted": 1, "remaining": 0, "retry_after_us": 0},
                       {"granted": True, "remaining": 0, "retry_after_us": 5},
                       {"granted": False, "remaining": 0, "retry_after_us": 0},
                       {"granted": True, "remaining": -1, "retry_after_us": 0},
                       {"granted": True, "remaining": MAX_BURST + 1, "retry_after_us": 0},
                       {"granted": False, "remaining": 0, "retry_after_us": contract.MAX_RETRY_US + 1}]
        for value in bad_replies:
            with self.subTest(reply=value):
                refused(self, "malformed_reply", decode_grant, value)
        invalid(self, [(encode_take, ("A", 1, 0)), (encode_take, ("acme", 0, 0)), (encode_take, ("acme", 1, -1)),
                       (encode_grant, (Grant(True, 0, 1),)), (encode_grant, ((True, 0, 0),))])

    def test_retry_helpers(self):
        self.assertEqual([retry_seconds(value) for value in (1, US_PER_SECOND, US_PER_SECOND + 1)], [1, 1, 2])
        self.assertEqual((max_retry_us(Limits(1, 3, 2), 2), max_retry_us(Limits(3, 10, 5), 4)), (6, 14))
        cases = [(retry_seconds, (value,)) for value in (0, -1, True, 1.0, contract.MAX_RETRY_US + 1)]
        cases += [(max_retry_us, (Limits(1, 3, 2), value)) for value in (0, 3, True)]
        cases += [(max_retry_us, (Limits(0, 1, 1), 1)), (max_retry_us, ((1, 1, 1), 1))]
        invalid(self, cases)


class BucketTest(unittest.TestCase):
    def test_validation_and_handle(self):
        bad = [None, (1, 1, 1), Limits(0, 1, 1), Limits(1, 0, 1), Limits(1, 1, 0), Limits(1, 1, MAX_BURST + 1),
               Limits(True, 1, 1), Limits(contract.MAX_RATE + 1, 1, 1), Limits(1, contract.MAX_PERIOD_US + 1, 1)]
        invalid(self, [(QuotaBucket, (value,)) for value in bad])
        bucket = QuotaBucket(Limits(1, US_PER_SECOND, 2))
        invalid(self, [(bucket.take, args) for args in (("A", 1, 0), ("acme", 0, 0), ("acme", 3, 0), ("acme", 1, -1),
                                                         ("acme", True, 0), ("acme", 1, 1.0))])
        self.assertIsNone(bucket.snapshot("acme"))
        self.assertEqual(bucket.handle(encode_take("acme", 1, 0)), {"granted": True, "remaining": 1, "retry_after_us": 0})
        for value in (encode_take("acme", 3, 0), {"op": "consume", "key": "acme"}, None):
            self.assertEqual(bucket.handle(value), {"error": "malformed_request"})
        self.assertEqual(bucket.snapshot("acme"), (US_PER_SECOND, 0, 0))

    def test_malformed_future_requests_preserve_refill_state(self):
        bucket = QuotaBucket(Limits(1, 10, 2))
        self.assertEqual(bucket.take("acme", 2, 100), Grant(True, 0, 0))
        before = (0, 0, 100)
        self.assertEqual(bucket.snapshot("acme"), before)
        with self.assertRaises(ValueError):
            bucket.take("acme", 0, 1000)
        self.assertEqual(bucket.snapshot("acme"), before)
        requests = (encode_take("acme", 3, 1000),
                    {"op": "take", "tenant": "acme", "cost": 1, "now_us": 1000, "extra": 1})
        for request in requests:
            with self.subTest(request=request):
                self.assertEqual(bucket.handle(request), {"error": "malformed_request"})
                self.assertEqual(bucket.snapshot("acme"), before)
        self.assertEqual(bucket.take("acme", 1, 105), Grant(False, 0, 5))
        self.assertEqual(bucket.snapshot("acme"), (500_000, 0, 105))
        self.assertEqual(bucket.handle(encode_take("acme", 1, 110)),
                         {"granted": True, "remaining": 0, "retry_after_us": 0})
        self.assertEqual(bucket.snapshot("acme"), (0, 0, 110))

    def test_high_clock_integer_boundary_clipping_and_stale_time(self):
        high = contract.MAX_TIME_US - 5
        bucket = QuotaBucket(Limits(2, 3, 2))
        self.assertEqual(bucket.take("acme", 2, high), Grant(True, 0, 0))
        self.assertEqual(bucket.take("acme", 2, high + 1), Grant(False, 0, 2))
        self.assertEqual(bucket.take("acme", 2, high + 2), Grant(False, 1, 1))
        self.assertEqual(bucket.take("acme", 1, high + 4), Grant(True, 1, 0))
        clipped = (1_000_000, 0, high + 4)
        self.assertEqual(bucket.snapshot("acme"), clipped)
        self.assertEqual(bucket.take("acme", 2, high + 3), Grant(False, 1, 2))
        self.assertEqual(bucket.snapshot("acme"), clipped)
        self.assertEqual(bucket.take("acme", 2, contract.MAX_TIME_US), Grant(False, 1, 1))
        self.assertEqual(bucket.snapshot("acme"), (1_666_666, 2, contract.MAX_TIME_US))

    def test_backward_clock_jump_never_refills_or_rewinds(self):
        bucket = QuotaBucket(Limits(2, US_PER_SECOND, 4))
        start = 50 * US_PER_SECOND
        self.assertEqual(bucket.take("acme", 4, start), Grant(True, 0, 0))
        self.assertEqual(bucket.take("acme", 1, 20 * US_PER_SECOND), Grant(False, 0, 500_000))
        self.assertEqual(bucket.snapshot("acme"), (0, 0, start))
        self.assertEqual(bucket.take("acme", 1, start - 1), Grant(False, 0, 500_000))
        self.assertEqual(bucket.take("acme", 1, start + 250_000), Grant(False, 0, 250_000))
        self.assertEqual(bucket.take("acme", 1, 0), Grant(False, 0, 250_000))
        self.assertEqual(bucket.take("acme", 1, start + 500_000), Grant(True, 0, 0))
        self.assertEqual(bucket.snapshot("acme"), (0, 0, start + 500_000))

    def test_fractional_refill_accumulates_across_tiny_ticks(self):
        bucket = QuotaBucket(Limits(1, 3, 1))
        self.assertEqual(bucket.take("acme", 1, 0), Grant(True, 0, 0))
        self.assertEqual(bucket.take("acme", 1, 1), Grant(False, 0, 2))
        self.assertEqual(bucket.snapshot("acme"), (333_333, 1, 1))
        self.assertEqual(bucket.take("acme", 1, 2), Grant(False, 0, 1))
        self.assertEqual(bucket.take("acme", 1, 3), Grant(True, 0, 0))
        self.assertEqual(sum(bucket.take("acme", 1, tick).granted for tick in range(4, 3004)), 1000)
        limits = Limits(7, 1_000_003, 1)
        slow = QuotaBucket(limits)
        events = [("acme", 1, tick) for tick in range(2001)]
        self.assertEqual([slow.take(*event) for event in events], model(limits, events))
        self.assertEqual(slow.snapshot("acme"), (*divmod(2000 * 7 * MICRO_PER_TOKEN, 1_000_003), 2000))

    def test_seeded_clock_walks_match_exact_model(self):
        for seed in (3, 17, 41):
            for limits in WALK_LIMITS:
                with self.subTest(seed=seed, limits=limits):
                    events = walk(seed, limits.burst, 400)
                    bucket = QuotaBucket(limits)
                    self.assertEqual([bucket.take(*event) for event in events], model(limits, events))
                    for tenant in ("a", "b", "c"):
                        micro, carry, last = bucket.snapshot(tenant)
                        self.assertEqual((type(micro), type(carry), type(last)), (int, int, int))
                        self.assertTrue(0 <= micro <= limits.burst * MICRO_PER_TOKEN and 0 <= carry < limits.period_us)

    def test_retry_after_is_exact_and_bounded(self):
        rng, denied = random.Random(29), 0
        for _ in range(80):
            limits = Limits(rng.randint(1, 9), rng.randint(1, 5 * US_PER_SECOND), rng.randint(1, 6))
            bucket, now = QuotaBucket(limits), rng.randint(0, 10**9)
            bucket.take("acme", limits.burst, now)
            now += rng.randint(0, limits.period_us // limits.rate)
            cost = rng.randint(1, limits.burst)
            grant = bucket.take("acme", cost, now)
            if grant.granted:
                continue
            denied += 1
            self.assertTrue(1 <= grant.retry_after_us <= max_retry_us(limits, cost), (limits, cost, grant))
            self.assertFalse(bucket.take("acme", cost, now + grant.retry_after_us - 1).granted)
            self.assertTrue(bucket.take("acme", cost, now + grant.retry_after_us).granted)
        self.assertGreater(denied, 20)


class GatewayTest(unittest.TestCase):
    def test_gateway_survives_backward_clock_jumps(self):
        clock = Clock(50 * US_PER_SECOND)
        gateway = Gateway(QuotaBucket(Limits(2, US_PER_SECOND, 4)).handle, clock)
        self.assertEqual(gateway.handle(ask("acme", 4)), (200, {LEFT: "0"}))
        for now in (5 * US_PER_SECOND, 0, 50 * US_PER_SECOND + 499_999):
            clock.now = now
            self.assertEqual(gateway.handle(ask("acme")), (429, {LEFT: "0", RETRY: "1"}))
        clock.now = 50 * US_PER_SECOND + 500_000
        self.assertEqual(gateway.handle(ask("acme")), (200, {LEFT: "0"}))
        for limits in WALK_LIMITS:
            events = walk(5, limits.burst, 300)
            clock = Clock()
            gateway = Gateway(QuotaBucket(limits).handle, clock)
            replies = []
            for tenant, cost, now in events:
                clock.now = now
                replies.append(gateway.handle(ask(tenant, cost)))
            self.assertEqual(replies, [expected_reply(grant) for grant in model(limits, events)])

    def test_tenant_isolation(self):
        bucket = QuotaBucket(Limits(1, US_PER_SECOND, 3))
        gateway = Gateway(bucket.handle, Clock())
        self.assertEqual(gateway.handle(ask("noisy", 3)), (200, {LEFT: "0"}))
        self.assertEqual(gateway.handle(ask("noisy")), (429, {LEFT: "0", RETRY: "1"}))
        self.assertEqual(gateway.handle(ask("quiet")), (200, {LEFT: "2"}))
        for index in range(MAX_TENANTS - 2):
            self.assertEqual(gateway.handle(ask(f"t{index}"))[0], 200)
        self.assertEqual(gateway.handle(ask("late")), (503, {ERROR: "tenant_limit"}))
        self.assertEqual(gateway.handle(ask("quiet")), (200, {LEFT: "1"}))
        self.assertIsNone(bucket.snapshot("late"))
        self.assertEqual(bucket.snapshot("noisy"), (0, 0, 0))

    def test_concurrent_burst_is_fair_and_bounded(self):
        clock = Clock(7)
        transport = Counting(QuotaBucket(Limits(1, US_PER_SECOND, 10)))
        replies = Gateway(transport, clock, slots=3).admit([ask("noisy")] * 6 + [ask("quiet"), ask("other")])
        self.assertEqual(replies, [(200, {LEFT: "9"})] + [(503, {RETRY: "1"})] * 5 + [(200, {LEFT: "9"})] * 2)
        self.assertEqual(transport.requests, [encode_take(tenant, 1, 7) for tenant in ("noisy", "quiet", "other")])
        self.assertEqual(clock.reads, 1)
        transport = Counting(QuotaBucket(Limits(1, US_PER_SECOND, 1)))
        gateway = Gateway(transport, Clock(), slots=2)
        self.assertEqual(gateway.handle(ask("noisy")), (200, {LEFT: "0"}))
        statuses = [status for status, _ in gateway.admit([ask("noisy"), ask("noisy"), ask("quiet"), ask("noisy")])]
        self.assertEqual((statuses, len(transport.requests)), ([429, 429, 200, 429], 5))
        self.assertEqual(len(Gateway(transport, Clock()).admit([ask("a")] * MAX_BATCH)), MAX_BATCH)
        invalid(self, [(gateway.admit, (value,)) for value in ([], [ask("a")] * (MAX_BATCH + 1), (ask("a"),), None)])

    def test_fair_rounds_with_denials_errors_and_slot_cutoff(self):
        quota_replies = [encode_grant(Grant(True, 9, 0)), encode_grant(Grant(False, 0, 1)),
                         {"error": "tenant_limit"}, encode_grant(Grant(True, 7, 0)),
                         encode_grant(Grant(False, 1, US_PER_SECOND + 1)), encode_grant(Grant(True, 4, 0))]
        requests = []

        def transport(request):
            requests.append(request)
            return quota_replies[len(requests) - 1]

        clock = Clock(123)
        gateway = Gateway(transport, clock, slots=3)
        batch = [ask("z"), ask("b"), {TENANT: "A"}, ask("c"), ask("c", 2), ask("b", 2),
                 {TENANT: "c", COST: "0"}, ask("z", 2), ask("z", 3), ask("b", 3)]
        self.assertEqual(gateway.admit(batch), [
            (200, {LEFT: "9"}),
            (429, {LEFT: "0", RETRY: "1"}),
            (400, {ERROR: "malformed_key"}),
            (503, {ERROR: "tenant_limit"}),
            (200, {LEFT: "4"}),
            (429, {LEFT: "1", RETRY: "2"}),
            (400, {ERROR: "malformed_cost"}),
            (200, {LEFT: "7"}),
            (503, {RETRY: "1"}),
            (503, {RETRY: "1"}),
        ])
        self.assertEqual(requests, [encode_take("z", 1, 123), encode_take("b", 1, 123),
                                    encode_take("c", 1, 123), encode_take("z", 2, 123),
                                    encode_take("b", 2, 123), encode_take("c", 2, 123)])
        self.assertEqual(clock.reads, 1)

    def test_retry_after_header_bounds(self):
        rng, denied = random.Random(23), 0
        for _ in range(80):
            limits = Limits(rng.randint(1, 9), rng.randint(1, 5 * US_PER_SECOND), rng.randint(1, 6))
            clock = Clock(rng.randint(0, 10**9))
            gateway = Gateway(QuotaBucket(limits).handle, clock)
            self.assertEqual(gateway.handle(ask("acme", limits.burst)), (200, {LEFT: "0"}))
            clock.now += rng.randint(0, limits.period_us // limits.rate)
            cost = rng.randint(1, limits.burst)
            status, headers = gateway.handle(ask("acme", cost))
            if status == 200:
                continue
            denied += 1
            self.assertEqual((status, sorted(headers)), (429, [RETRY, LEFT]))
            seconds = headers[RETRY]
            self.assertTrue(seconds.isdigit() and 1 <= int(seconds) <= retry_seconds(max_retry_us(limits, cost)))
            clock.now += int(seconds) * US_PER_SECOND
            self.assertEqual(gateway.handle(ask("acme", cost))[0], 200)
        self.assertGreater(denied, 20)

    def test_malformed_keys_fail_closed(self):
        calls = []

        def transport(request):
            calls.append(request)
            return {"error": "tenant_limit"}

        def clock():
            raise AssertionError("a malformed request read the clock")

        gateway = Gateway(transport, clock)
        for headers in [{TENANT: tenant} for tenant in (*BAD_TENANTS, Text("acme"))] + [None, [], "acme", {}, {"x-tenant-key": "acme"}, {COST: "1"}]:
            with self.subTest(headers=headers):
                self.assertEqual(gateway.handle(headers), (400, {ERROR: "malformed_key"}))
        for cost in (*BAD_COSTS, Text("1")):
            with self.subTest(cost=cost):
                self.assertEqual(gateway.handle({TENANT: "acme", COST: cost}), (400, {ERROR: "malformed_cost"}))
        self.assertEqual(calls, [])
        transport = Counting(QuotaBucket(Limits(1, US_PER_SECOND, 2)))
        replies = Gateway(transport, Clock()).admit([{TENANT: "Acme"}, ask("acme"), {TENANT: "acme", COST: "0"}, ask("acme", 1000)])
        self.assertEqual(replies[:3], [(400, {ERROR: "malformed_key"}), (200, {LEFT: "1"}), (400, {ERROR: "malformed_cost"})])
        self.assertEqual((replies[3], len(transport.requests)), ((503, {ERROR: "malformed_request"}), 2))

    def test_quota_replies_and_clock_are_examined(self):
        for reply in (None, "ok", {"error": "mystery"}, {"error": "tenant_limit", "extra": 1}, {"error": 5}, {},
                      {"granted": True, "remaining": 0, "retry_after_us": 5},
                      {"granted": True, "remaining": "0", "retry_after_us": 0}):
            with self.subTest(reply=reply), self.assertRaises(RuntimeError):
                Gateway(lambda request: reply, Clock()).handle(ask("acme"))
        for code in ERRORS:
            self.assertEqual(Gateway(lambda request: {"error": code}, Clock()).handle(ask("acme")), (503, {ERROR: code}))
        for reading in (-1, True, 1.0, None, contract.MAX_TIME_US + 1):
            calls = []
            gateway = Gateway(lambda request: calls.append(request), lambda: reading)
            with self.subTest(reading=reading), self.assertRaises(RuntimeError):
                gateway.handle(ask("acme"))
            self.assertEqual(calls, [])
        wire = Counting(QuotaBucket(Limits(1, US_PER_SECOND, 1)))
        cases = [(Gateway, (None, Clock())), (Gateway, (wire, None)), (Gateway, (wire, 5))]
        cases += [(Gateway, (wire, Clock(), value)) for value in (0, MAX_BATCH + 1, True, 1.0)]
        invalid(self, cases)
        self.assertEqual(wire.requests, [])


if __name__ == "__main__":
    unittest.main()
'''
