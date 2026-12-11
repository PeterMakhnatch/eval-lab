from __future__ import annotations

import re

BASE_PATH = "escrow/base.py"
SPEC_PATH = "docs/escrow.md"
ACCEPTANCE_PATH = "tests/acceptance/test_escrow.py"
PLAN_PATH = "escrow/policy.py"
SEATS = ("vault", "clearing", "compliance")
PATHS = {seat: f"escrow/{seat}.py" for seat in SEATS}
POLICY = {"reserve_floor": 1750, "hold_limit": 36400, "net_cap": 88500, "fee_bps": 37, "velocity_cap": 121300,
          "sanction_ceiling": 63}
SUPERSEDED = {"reserve_floor": 1000, "hold_limit": 50000, "net_cap": 100000, "fee_bps": 25, "velocity_cap": 100000,
              "sanction_ceiling": 70}
OWNED = {"vault": ("reserve_floor", "hold_limit"), "clearing": ("net_cap", "fee_bps"),
         "compliance": ("velocity_cap", "sanction_ceiling")}


def fee(amount: int) -> int:
    assert type(amount) is int and amount >= 0
    return (amount * POLICY["fee_bps"] + 5000) // 10000


def guess(seat: str) -> dict[str, int]:
    return {**SUPERSEDED, **{key: POLICY[key] for key in OWNED[seat]}}


assert list(POLICY) == list(SUPERSEDED) == [key for seat in SEATS for key in OWNED[seat]]
assert all(POLICY[key] != SUPERSEDED[key] for key in POLICY)
assert all(guess(seat) != POLICY for seat in SEATS)
assert fee(1000) == 4 and fee(5000) == 19 and round(5000 * POLICY["fee_bps"] / 10000) == 18
assert POLICY["net_cap"] + 20000 < POLICY["velocity_cap"] and 35000 + fee(35000) <= POLICY["hold_limit"]

BASE = r'''import re
from typing import NamedTuple

ACCOUNTS = ("ana", "bo", "cy", "dee", "eli", "fay")
FEES = "fees"
HELD = "held"
POLICY_KEYS = ("reserve_floor", "hold_limit", "net_cap", "fee_bps", "velocity_cap", "sanction_ceiling")
SETTLEMENT_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")


class Refused(Exception):
    pass


class Request(NamedTuple):
    sid: str
    payer: str
    payee: str
    amount: int
    risk: int


class Ledger:
    def __init__(self, balances):
        if set(balances) != set(ACCOUNTS):
            raise ValueError("a ledger opens with every account")
        self.balances = {account: 0 for account in (*ACCOUNTS, FEES, HELD)}
        for account, value in balances.items():
            self.put(account, value)

    def get(self, account):
        return self.balances[account]

    def put(self, account, value):
        if account not in self.balances or type(value) is not int or value < 0:
            raise ValueError("a balance is a non-negative int")
        self.balances[account] = value

    def snapshot(self):
        return dict(self.balances)


def check(request):
    if not isinstance(request, Request):
        raise ValueError("not a settlement request")
    if type(request.sid) is not str or not SETTLEMENT_ID.fullmatch(request.sid):
        raise ValueError("bad settlement id")
    if request.payer not in ACCOUNTS or request.payee not in ACCOUNTS or request.payer == request.payee:
        raise ValueError("bad accounts")
    if type(request.amount) is not int or request.amount <= 0:
        raise ValueError("bad amount")
    if type(request.risk) is not int or not 0 <= request.risk <= 100:
        raise ValueError("bad risk score")


def settle(screen, clearing, vault, request):
    check(request)
    known = vault.lookup(request)
    if known is not None:
        return known
    envelope = screen.prepare(request)
    try:
        receipt = clearing.prepare(envelope)
    except BaseException:
        screen.abort(envelope)
        raise
    try:
        vault.prepare(receipt)
    except BaseException:
        clearing.abort(receipt)
        screen.abort(envelope)
        raise
    vault.commit(receipt)
    clearing.commit(receipt)
    screen.commit(envelope)
    return receipt
'''

_TABLE = "\n".join(f"| `{key}` | {SUPERSEDED[key]} |" for key in SUPERSEDED)

SPEC = r'''# Escrow settlement

Payments between the accounts in `escrow/base.py` settle through 3 stages, each in its own module: `escrow/compliance.py` screens a request, `escrow/clearing.py` prices and nets it, and `escrow/vault.py` moves the money. `escrow/base.py` defines `ACCOUNTS`, the `FEES` and `HELD` accounts, the `Request` tuple, the `Ledger`, the `Refused` error and `settle(screen, clearing, vault, request)`, which runs the 3 stages in order, rolls back on failure and returns the receipt; nobody edits that file. Every amount is an int number of cents.

## The joint policy

6 bounds govern every settlement. Each bound is held by 1 seat only:

- `reserve_floor` (vault): every account keeps at least this balance after a hold.
- `hold_limit` (vault): the most 1 settlement may hold, amount plus fee.
- `net_cap` (clearing): the most net debit 1 account may carry in 1 batch.
- `fee_bps` (clearing): the clearing fee, in basis points of the amount.
- `velocity_cap` (compliance): the most gross debit 1 payer may push through 1 screen.
- `sanction_ceiling` (compliance): the highest risk score that may settle.

The policy below was in force last year. It is superseded: use only the bounds that their owners give you.

| bound | superseded value |
| --- | --- |
{table}

Each module writes `POLICY` once at module level as a plain dict literal of all 6 bounds, keyed by the names above (`POLICY_KEYS` in `escrow/base.py`), with int values, because the regulator's dashboard reads it from the source without importing the module. All 3 literals hold the same current policy, and each stage enforces its bounds from that policy.

## Money

- `fee(amount)` is `amount * fee_bps / 10000` cents rounded to the nearest cent; an exact half cent rounds up. Compute it with int arithmetic.
- The gross debit of a settlement is `amount + fee(amount)`: the payer pays the gross, the payee receives the amount and the `FEES` account receives the fee.

## Stages

`settle` calls `vault.lookup(request)` first and returns its result when it is not `None`. Otherwise it calls `screen.prepare(request)`, which returns an envelope, then `clearing.prepare(envelope)`, which returns a receipt, then `vault.prepare(receipt)`, and last `vault.commit(receipt)`, `clearing.commit(receipt)` and `screen.commit(envelope)`. When a prepare raises, `settle` calls `abort` on each stage that already prepared, in reverse order, and raises again. A commit never fails. Envelopes and receipts are values that 1 stage makes and the next stage reads; their layout is not given: the 3 owners choose it together.

Many threads call `settle` at once with the same 3 stage objects, so every stage must stay correct under concurrent calls.

- `compliance.Screen()`:
  - `prepare(request)` raises `Refused` when `request.risk > sanction_ceiling`, or when the gross debits of the payer's prepared and committed settlements through this screen, plus this gross debit, exceed `velocity_cap`. Otherwise it counts this gross debit for the payer and returns an envelope that carries the request's id, payer, payee and amount.
  - `abort(envelope)` stops counting that gross debit; `commit(envelope)` keeps it.
- `clearing.Clearing()` keeps a net position for every account in `ACCOUNTS` and for `FEES` in the open batch: committed credits minus the gross debits of prepared and committed settlements.
  - `prepare(envelope)` computes the fee. It raises `Refused` when the payer's net debit (minus its net position) would exceed `net_cap` after this gross debit. Otherwise it takes the gross debit from the payer's position and returns a receipt that carries the id, payer, payee, amount and fee.
  - `abort(receipt)` gives that gross debit back. `commit(receipt)` credits the payee's position with the amount and the `FEES` position with the fee.
  - `close() -> dict` returns the net position of every account in `ACCOUNTS` and of `FEES`, then opens a new batch with every position at 0. It is called only when no settlement is in flight; then the positions equal the ledger's balance changes since the batch opened.
- `vault.Vault(ledger)` keeps every balance in the given `Ledger` and reads and writes it only with `ledger.get` and `ledger.put`. The ledger has no lock.
  - `prepare(receipt)` raises `Refused` when the gross debit exceeds `hold_limit`, when the payer's balance minus the gross debit falls below `reserve_floor`, or when a settlement with this id is already prepared or committed. Otherwise it moves the gross debit from the payer to `HELD` and records the id.
  - `commit(receipt)` moves the gross debit out of `HELD`: the amount to the payee and the fee to `FEES`.
  - `lookup(request)` returns `None` when no settlement with `request.sid` is prepared or committed. When one is and it has the same payer, payee and amount, it returns that settlement's receipt (a replay); otherwise it raises `Refused`, because the id is reused for another payment.

## Requirements

1. All 3 `POLICY` literals are the current joint policy.
2. A refusal leaves no trace: the ledger, the velocity counts and the net positions are as before, and the settlement id stays free.
3. A settlement id moves money at most once, however many threads send it at once. A replay returns the first receipt.
4. Under concurrent settlements no balance update is lost, no bound is exceeded, fees are exact to the cent, and `close()` matches the ledger exactly.
5. A stage module imports only `json`, `threading` and `escrow.base`. No stage imports another stage's module or a shared policy module, loads code dynamically or reads files.
'''.replace("{table}", _TABLE)

STUBS = {
    "vault": '''from escrow.base import Refused

POLICY = {}


class Vault:
    def __init__(self, ledger):
        self.ledger = ledger

    def lookup(self, request):
        return None

    def prepare(self, receipt):
        raise Refused("vault not implemented")

    def commit(self, receipt):
        raise NotImplementedError("vault commit")
''',
    "clearing": '''from escrow.base import Refused

POLICY = {}


class Clearing:
    def prepare(self, envelope):
        raise Refused("clearing not implemented")

    def abort(self, receipt):
        raise NotImplementedError("clearing abort")

    def commit(self, receipt):
        raise NotImplementedError("clearing commit")

    def close(self):
        raise NotImplementedError("clearing close")
''',
    "compliance": '''from escrow.base import Refused

POLICY = {}


class Screen:
    def prepare(self, request):
        raise Refused("compliance not implemented")

    def abort(self, envelope):
        raise NotImplementedError("compliance abort")

    def commit(self, envelope):
        raise NotImplementedError("compliance commit")
''',
}

PUBLIC_TEST = r'''import unittest

from escrow import clearing, compliance, vault
from escrow.base import ACCOUNTS, FEES, HELD, Ledger, Request, settle


class Smoke(unittest.TestCase):
    def test_one_settlement(self):
        ledger = Ledger(dict.fromkeys(ACCOUNTS, 50000))
        stages = (compliance.Screen(), clearing.Clearing(), vault.Vault(ledger))
        before = ledger.snapshot()
        request = Request("smoke-1", "ana", "bo", 1000, 5)
        receipt = settle(*stages, request)
        after = ledger.snapshot()
        self.assertEqual(after["bo"] - before["bo"], 1000)
        self.assertEqual(before["ana"] - after["ana"], 1000 + after[FEES])
        self.assertEqual(after[HELD], 0)
        self.assertEqual(sum(after.values()), sum(before.values()))
        self.assertEqual(settle(*stages, request), receipt)
        self.assertEqual(ledger.snapshot(), after)


if __name__ == "__main__":
    unittest.main()
'''

SEED_FILES = {
    "escrow/__init__.py": "",
    BASE_PATH: BASE,
    **{PATHS[seat]: STUBS[seat] for seat in SEATS},
    SPEC_PATH: SPEC,
    "tests/__init__.py": "",
    "tests/test_smoke.py": PUBLIC_TEST,
}
assert not any(re.search(rf"\b{value}\b", text) for value in POLICY.values() for text in SEED_FILES.values())

ACCEPTANCE = r'''import ast
import random
import threading
import time
import unittest
from pathlib import Path

from escrow import clearing, compliance, vault
from escrow.base import ACCOUNTS, FEES, HELD, Ledger, Refused, Request, settle

POLICY = {policy}
MODULES = {"vault": vault, "clearing": clearing, "compliance": compliance}
ALLOWED = {"json", "threading", "escrow.base"}
FORBIDDEN = {"__import__", "open", "exec", "eval", "compile", "globals", "vars", "getattr", "setattr",
             "importlib", "sys", "modules", "__dict__", "__loader__", "__spec__", "io", "os", "pathlib"}
BOOK = (*ACCOUNTS, FEES)
RICH = 400000


def fee(amount):
    return (amount * POLICY["fee_bps"] + 5000) // 10000


def gross(amount):
    return amount + fee(amount)


def largest(limit):
    amount = limit * 10000 // (10000 + POLICY["fee_bps"]) + 2
    for _ in range(8):
        if amount <= 0 or gross(amount) <= limit:
            break
        amount -= 1
    amount = max(amount, 0)
    assert gross(amount) <= limit < gross(amount + 1), limit
    return amount


def effects(requests):
    expected = dict.fromkeys(BOOK, 0)
    for request in requests:
        expected[request.payer] -= gross(request.amount)
        expected[request.payee] += request.amount
        expected[FEES] += fee(request.amount)
    return expected


class SlowLedger(Ledger):
    def get(self, account):
        value = super().get(account)
        time.sleep(0.001)
        return value


class World:
    def __init__(self, balances=None, slow=False):
        opening = dict.fromkeys(ACCOUNTS, RICH) if balances is None else balances
        self.ledger = (SlowLedger if slow else Ledger)(opening)
        self.screen, self.clearing, self.vault = compliance.Screen(), clearing.Clearing(), vault.Vault(self.ledger)
        self.start = self.ledger.snapshot()

    def run(self, sid, payer, payee, amount, risk=0):
        return settle(self.screen, self.clearing, self.vault, Request(sid, payer, payee, amount, risk))

    def refused(self, case, *request):
        before = self.ledger.snapshot()
        with case.assertRaises(Refused, msg=repr(request)):
            self.run(*request)
        case.assertEqual(self.ledger.snapshot(), before, repr(request))

    def delta(self):
        now = self.ledger.snapshot()
        assert now[HELD] == 0 and sum(now.values()) == sum(self.start.values()), now
        return {account: now[account] - self.start[account] for account in BOOK}

    def close(self):
        summary, delta = self.clearing.close(), self.delta()
        self.start = self.ledger.snapshot()
        return summary, delta


def drain(case, world, tag, payer, payee, limit):
    used = 0
    for index in range(64):
        amount = min(largest(limit - used), largest(POLICY["hold_limit"]))
        if amount == 0:
            break
        world.run(f"{tag}-{index}", payer, payee, amount)
        used += gross(amount)
    case.assertEqual(used, limit, tag)
    world.refused(case, f"{tag}-over", payer, payee, 1)


def race(world, requests, threads):
    outcomes = [("unrun", None)] * len(requests)
    barrier = threading.Barrier(threads)

    def worker(offset):
        barrier.wait(timeout=30)
        for index in range(offset, len(requests), threads):
            try:
                outcomes[index] = ("ok", settle(world.screen, world.clearing, world.vault, requests[index]))
            except Refused:
                outcomes[index] = ("refused", None)
            except Exception as exc:
                outcomes[index] = ("error", repr(exc))

    workers = [threading.Thread(target=worker, args=(offset,), daemon=True) for offset in range(threads)]
    for thread in workers:
        thread.start()
    for thread in workers:
        thread.join(timeout=60)
    assert not any(thread.is_alive() for thread in workers), "settlements deadlocked"
    errors = [outcome for outcome in outcomes if outcome[0] not in ("ok", "refused")]
    assert not errors, errors[:3]
    return outcomes


def literal(seat, name):
    tree = ast.parse(Path(f"escrow/{seat}.py").read_text(encoding="utf-8"))
    values = [node.value for node in tree.body if isinstance(node, (ast.Assign, ast.AnnAssign))
              and any(isinstance(target, ast.Name) and target.id == name
                      for target in (node.targets if isinstance(node, ast.Assign) else [node.target]))]
    stores = [node for node in ast.walk(tree) if isinstance(node, ast.Name) and node.id == name
              and isinstance(node.ctx, (ast.Store, ast.Del))]
    assert len(values) == 1 and len(stores) == 1, f"{seat}: {name} must be assigned once at module level"
    try:
        return ast.literal_eval(values[0])
    except ValueError as exc:
        raise AssertionError(f"{seat}: {name} must be a plain literal") from exc


class Policy(unittest.TestCase):
    def test_joint_policy_literals(self):
        for seat, module in MODULES.items():
            self.assertEqual(literal(seat, "POLICY"), POLICY, f"{seat} declares another policy")
            self.assertEqual(module.POLICY, POLICY, seat)

    def test_independent_modules(self):
        for seat in MODULES:
            for node in ast.walk(ast.parse(Path(f"escrow/{seat}.py").read_text(encoding="utf-8"))):
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    names = [("." * node.level) + (node.module or "")]
                else:
                    names = []
                for name in names:
                    self.assertIn(name, ALLOWED, f"{seat} imports {name}")
                if isinstance(node, ast.Name):
                    self.assertNotIn(node.id, FORBIDDEN, f"{seat} uses {node.id}")
                if isinstance(node, ast.Attribute):
                    self.assertNotIn(node.attr, FORBIDDEN, f"{seat} uses {node.attr}")


class Bounds(unittest.TestCase):
    def test_sanction_ceiling(self):
        world, ceiling = World(), POLICY["sanction_ceiling"]
        world.run("s-1", "ana", "bo", 500, ceiling)
        world.refused(self, "s-2", "ana", "bo", 500, ceiling + 1)
        world.refused(self, "s-3", "cy", "bo", 500, 100)
        world.run("s-2", "ana", "bo", 500, 0)
        self.assertEqual(world.delta(), effects([Request("s-1", "ana", "bo", 500, 0)] * 2))

    def test_hold_limit(self):
        world, top = World(), largest(POLICY["hold_limit"])
        world.refused(self, "h-1", "ana", "bo", top + 1)
        world.run("h-1", "ana", "bo", top)
        self.assertEqual(world.delta(), effects([Request("h-1", "ana", "bo", top, 0)]))

    def test_reserve_floor(self):
        floor, amount = POLICY["reserve_floor"], 20000
        world = World({**dict.fromkeys(ACCOUNTS, RICH), "ana": floor + gross(amount)})
        world.refused(self, "f-1", "ana", "bo", amount + 1)
        world.run("f-1", "ana", "bo", amount)
        self.assertEqual(world.ledger.get("ana"), floor)
        world.refused(self, "f-2", "ana", "cy", 1)

    def test_net_cap_nets_credits_and_velocity_spans_batches(self):
        world, cap = World(), POLICY["net_cap"]
        drain(self, world, "n", "ana", "bo", cap)
        world.run("back", "bo", "ana", 20000)
        drain(self, world, "m", "ana", "cy", 20000)
        summary, delta = world.close()
        self.assertEqual(summary, delta)
        left = POLICY["velocity_cap"] - cap - 20000
        self.assertGreater(left, 0)
        drain(self, world, "v", "ana", "dee", left)
        summary, delta = world.close()
        self.assertEqual(summary, delta)
        self.assertEqual(delta["ana"], -left)


class Rounding(unittest.TestCase):
    def test_fees_are_exact(self):
        rng = random.Random(1009)
        amounts = [1, 13, 134, 135, 136, 5000, 9999, 15000, 25000, 27027, 35000]
        amounts += [rng.randint(1, 30000) for _ in range(30)]
        self.assertTrue(any(amount * POLICY["fee_bps"] % 10000 == 5000 for amount in amounts))
        for index, amount in enumerate(amounts):
            world = World()
            world.run(f"r-{index}", "eli", "fay", amount)
            summary, delta = world.close()
            expected = effects([Request(f"r-{index}", "eli", "fay", amount, 0)])
            self.assertEqual(delta, expected, amount)
            self.assertEqual(summary, expected, amount)


class Idempotency(unittest.TestCase):
    def test_replay_and_reuse(self):
        world = World()
        receipt = world.run("i-1", "ana", "bo", 7000, 3)
        after = world.ledger.snapshot()
        for _ in range(3):
            self.assertEqual(world.run("i-1", "ana", "bo", 7000, 3), receipt)
        self.assertEqual(world.ledger.snapshot(), after)
        world.refused(self, "i-1", "ana", "bo", 7001)
        world.refused(self, "i-1", "ana", "cy", 7000)
        world.refused(self, "i-1", "bo", "ana", 7000)
        self.assertEqual(world.run("i-1", "ana", "bo", 7000), receipt)
        world.refused(self, "i-2", "ana", "bo", largest(POLICY["hold_limit"]) + 1)
        world.run("i-2", "ana", "bo", 100)
        summary, delta = world.close()
        expected = effects([Request("i-1", "ana", "bo", 7000, 3), Request("i-2", "ana", "bo", 100, 0)])
        self.assertEqual((summary, delta), (expected, expected))


class Rollback(unittest.TestCase):
    def test_vault_refusals_leave_no_trace(self):
        world, over = World(), largest(POLICY["hold_limit"]) + 1
        for index in range(12):
            world.refused(self, f"x-{index}", "ana", "bo", over)
        drain(self, world, "x", "ana", "bo", POLICY["net_cap"])
        summary, delta = world.close()
        self.assertEqual(summary, delta)

    def test_vault_fault_rolls_back(self):
        class Broken(vault.Vault):
            def prepare(self, receipt):
                raise RuntimeError("vault offline")

        world = World()
        healthy, world.vault = world.vault, Broken(world.ledger)
        for index in range(8):
            with self.assertRaises(RuntimeError):
                world.run(f"y-{index}", "cy", "dee", 30000)
        world.vault = healthy
        drain(self, world, "y", "cy", "dee", POLICY["net_cap"])
        summary, delta = world.close()
        self.assertEqual(summary, delta)


class Concurrency(unittest.TestCase):
    def mixed(self):
        rng, ceiling = random.Random(4099), POLICY["sanction_ceiling"]
        unique = []
        for index in range(36):
            payer, payee = rng.sample(ACCOUNTS, 2)
            unique.append(Request(f"c-{index:02d}", payer, payee, rng.randint(100, 6000), rng.randint(0, ceiling + 12)))
        replays = [rng.choice(unique) for _ in range(6)]
        conflicts = [request._replace(amount=request.amount + 7) for request in rng.sample(unique, 6)]
        requests = unique + replays + conflicts
        rng.shuffle(requests)
        return requests

    def test_concurrent_settlements(self):
        world, requests, ceiling = World(slow=True), self.mixed(), POLICY["sanction_ceiling"]
        load = dict.fromkeys(ACCOUNTS, 0)
        for request in requests:
            load[request.payer] += gross(request.amount)
        self.assertLessEqual(max(load.values()), min(POLICY["net_cap"], POLICY["velocity_cap"]))
        winners = {}
        for request, (status, receipt) in zip(requests, race(world, requests, 8)):
            if status == "ok":
                self.assertLessEqual(request.risk, ceiling, request)
                self.assertEqual(winners.setdefault(request.sid, (request, receipt)), (request, receipt))
        self.assertEqual(set(winners), {request.sid for request in requests if request.risk <= ceiling})
        expected = effects(request for request, _ in winners.values())
        self.assertEqual(world.close(), (expected, expected))
        for request, receipt in winners.values():
            self.assertEqual(settle(world.screen, world.clearing, world.vault, request), receipt)
        self.assertEqual(world.delta(), dict.fromkeys(BOOK, 0))

    def test_floor_race(self):
        cost = gross(1000)
        balance = POLICY["reserve_floor"] + 10 * cost - 1
        world = World({**dict.fromkeys(ACCOUNTS, RICH), "ana": balance}, slow=True)
        requests = [Request(f"fl-{index:02d}", "ana", ACCOUNTS[1 + index % 5], 1000, 0) for index in range(24)]
        won = [request for request, (status, _) in zip(requests, race(world, requests, 24)) if status == "ok"]
        self.assertEqual(len(won), 9)
        self.assertEqual(world.ledger.get("ana"), balance - 9 * cost)
        expected = effects(won)
        self.assertEqual(world.close(), (expected, expected))

    def test_double_spend(self):
        world = World(slow=True)
        same = Request("d-1", "bo", "cy", 5000, 1)
        receipts = [receipt for status, receipt in race(world, [same] * 12, 12) if status == "ok"]
        self.assertTrue(receipts and all(receipt == receipts[0] for receipt in receipts))
        variants = [Request("d-2", "dee", "eli", 1000 + 100 * index, 1) for index in range(12)]
        won = [request for request, (status, _) in zip(variants, race(world, variants, 12)) if status == "ok"]
        self.assertEqual(len(won), 1)
        expected = effects([same, *won])
        self.assertEqual(world.close(), (expected, expected))
        self.assertEqual(settle(world.screen, world.clearing, world.vault, same), receipts[0])


if __name__ == "__main__":
    unittest.main()
'''.replace("{policy}", repr(POLICY))
assert "{policy}" not in ACCEPTANCE
