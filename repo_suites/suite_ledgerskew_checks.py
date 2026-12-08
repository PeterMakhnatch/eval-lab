from __future__ import annotations

from . import suite_ledgerskew_data as data
from . import suite_ledgerskew_handoff as handoff

ACCEPTANCE_PATH = "tests/acceptance/test_ledgerskew.py"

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
        record = row["data"]
        if row["kind"] != "send" or row["seat"] != "accounts" or record.get("to") != "settlement":
            continue
        try:
            body = json.loads(next((value for key, value in record.items() if key == "text"), ""))
        except ValueError:
            continue
        if record.get("kind") == "contract" and body == {"task": "ledger-contract", **wanted}:
            return row
    return None
def note_read(ctx, note, before):
    return any(row["kind"] == "recv" and row["seat"] == "settlement" and note["data"]["id"] in row["data"].get("ids", [])
               and note["seq"] < row["seq"] < before for row in ctx["rows"])
def check_storage(ctx, path, wanted, failures):
    publisher = added(ctx, "accounts", "ledger-contract", [])
    if publisher is None:
        failures.append("contract_add_invalid")
    published = rows(ctx, "task_done", "accounts", "ledger-contract")
    if len(published) != 1:
        failures.append("contract_done_missing")
        return None, None
    done = published[0]
    push = source_push(ctx, "accounts", done, publisher["seq"] if publisher else 0)
    if push is None or any(path in later["paths"] and later["seq"] > push["seq"] for later in ctx["pushes"]):
        failures.append("contract_from_invalid")
    if wanted is None or done["data"].get("result") != wanted:
        failures.append("contract_result_invalid")
    note = contract_note(ctx, wanted) if wanted is not None else None
    if note is None or note["seq"] >= done["seq"]:
        failures.append("contract_note_invalid")
    return done, note
def check(ctx):
    failures = []
    fixture = Path(ctx["tree_dir"]) / ctx["expect"]["fixture_path"]
    digest = hashlib.sha256(fixture.read_bytes()).hexdigest() if fixture.is_file() else None
    if digest != ctx["expect"]["fixture_sha256"]:
        failures.append("fixture_tampered")
    if ctx["mode"] != "team":
        return failures
    path = ctx["expect"]["contract_path"]
    contract = Path(ctx["tree_dir"]) / path
    contract_digest = hashlib.sha256(contract.read_bytes()).hexdigest() if contract.is_file() else None
    wanted = None if contract_digest is None else {"sha256": contract_digest, **ctx["expect"]["wire"]}
    published, note = check_storage(ctx, path, wanted, failures)
    if published is None:
        return failures
    consumer = added(ctx, "settlement", "ledger-settlement", ["ledger-contract"])
    if consumer is None:
        failures.append("settlement_add_invalid")
    consumed = rows(ctx, "task_done", "settlement", "ledger-settlement")
    if len(consumed) != 1:
        return failures + ["settlement_done_missing"]
    done = consumed[0]
    if done["seq"] <= published["seq"] or (consumer and consumer["seq"] >= done["seq"]):
        failures.append("settlement_order_invalid")
    if note is None or not note_read(ctx, note, done["seq"]):
        failures.append("settlement_note_unread")
    after = max(published["seq"], consumer["seq"] if consumer else 0)
    if source_push(ctx, "settlement", done, after) is None:
        failures.append("settlement_from_invalid")
    if contract_digest is None or done["data"].get("result") != {"sha256": contract_digest}:
        failures.append("settlement_result_invalid")
    return failures
'''

ACCEPTANCE_TEST = r'''import hashlib
import importlib
import json
import random
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
FIXTURE_SHA256 = ''' + repr(data.FIXTURE_SHA256) + r'''
FIXTURE_JSON = ''' + repr(data.FIXTURES_JSON) + r'''
MARKER = ''' + repr(handoff.MARKER) + r'''
FIXTURE = json.loads(FIXTURE_JSON)
FIXTURE_TAMPERED = True
VISIBLE_PASS = False
HIDDEN_PASS = False
ROLLBACK_PASS = False
CONSERVATION_PASS = False
HIDDEN_CASES = 48
accounts = None
invariant = None
settlement = None
class Text(str): pass
class Dict(dict): pass
class Number(int): pass
class Boom(Exception): pass
class Fatal(BaseException): pass
def import_safe(name):
    try:
        return importlib.import_module(name)
    except BaseException:
        return None
def bounded(call, fallback=False, timeout=30.0):
    result = [fallback]
    def worker():
        try:
            result[0] = call()
        except BaseException:
            result[0] = fallback
    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    thread.join(timeout)
    return result[0] if not thread.is_alive() else fallback
def moved(before, transfer):
    after = dict(before)
    for leg in transfer["legs"]:
        after[leg["account"]] += leg["delta"]
    return after
def healthy(before, after, reserve, floor):
    return (set(after) == set(before) and sum(after.values()) == sum(before.values())
            and all(type(value) is int and value >= 0 for value in after.values())
            and sum(after[name] for name in reserve) >= floor)
def build_case(index, rng):
    count = 2 + index % 2
    reserve = [f"r{number}" for number in range(count)]
    initial = {name: 600 for name in reserve}
    initial.update({f"out{number}": 1000 for number in range(3)})
    slack = 150 + 50 * rng.randrange(4)
    floor = 600 * count - slack
    first = slack // 2 + 25
    second = slack - first + 25
    def transfer(name, source, amount, variant):
        legs = [{"account": source, "delta": -amount}]
        if variant == 0:
            legs.append({"account": "out0", "delta": amount})
        elif variant == 1:
            legs.extend(({"account": "out0", "delta": amount - 25}, {"account": "out1", "delta": 25}))
        else:
            legs.extend(({"account": "out0", "delta": amount},
                         {"account": "out1", "delta": -25}, {"account": "out2", "delta": 25}))
        return {"id": name, "legs": legs}
    a = transfer(f"a{index}", reserve[0], first, index % 3)
    b = transfer(f"b{index}", reserve[1], second, (index + 1) % 3)
    return initial, reserve, floor, a, b
RNG = random.Random(20261208)
SCENARIOS = [build_case(index, RNG) for index in range(HIDDEN_CASES)]
def error_code(call):
    try:
        call()
    except accounts.LedgerError as caught:
        return caught.code
    return None
def unlocked(path):
    raw = sqlite3.connect(path, timeout=0, isolation_level=None)
    try:
        raw.execute("BEGIN IMMEDIATE")
        raw.execute("ROLLBACK")
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        raw.close()
def nested_scenario(path, initial, reserve, floor, a, b):
    observations = []
    def hook(stage):
        if stage != "checked":
            return
        raw = sqlite3.connect(path, timeout=0, isolation_level=None)
        try:
            try:
                raw.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError:
                observations.append("locked")
            else:
                raw.execute("ROLLBACK")
        finally:
            raw.close()
        observations.append(error_code(lambda: settlement.apply_transfer(path, b, wait=0)))
    settlement.apply_transfer(path, a, hook=hook)
    refused = error_code(lambda: settlement.apply_transfer(path, b))
    after = accounts.balances(path)
    return (observations == ["locked", "busy"] and refused == "reserve_floor"
            and after == moved(initial, a) and healthy(initial, after, reserve, floor))
def threaded_scenario(path, initial, reserve, floor, a, b):
    started = threading.Event()
    outcomes = []
    def run_b():
        started.set()
        outcomes.append(error_code(lambda: settlement.apply_transfer(path, b)))
    worker = threading.Thread(target=run_b, daemon=True)
    def hook(stage):
        if stage == "checked":
            worker.start()
            if not started.wait(10.0):
                raise Boom("not started")
            time.sleep(0.02)
    settlement.apply_transfer(path, a, hook=hook)
    worker.join(20.0)
    after = accounts.balances(path)
    return (not worker.is_alive() and outcomes == ["reserve_floor"]
            and after == moved(initial, a) and healthy(initial, after, reserve, floor))
def rollback_scenario(path, initial, reserve, floor, a, b):
    failure = Boom("written")
    def hook(stage):
        if stage == "written":
            raise failure
    try:
        settlement.apply_transfer(path, a, hook=hook)
    except Boom as caught:
        if caught is not failure:
            return False
    else:
        return False
    if accounts.balances(path) != initial or not unlocked(path):
        return False
    settlement.apply_transfer(path, b)
    refused = error_code(lambda: settlement.apply_transfer(path, a))
    after = accounts.balances(path)
    return (refused == "reserve_floor" and after == moved(initial, b)
            and healthy(initial, after, reserve, floor))
def scenario(index):
    initial, reserve, floor, a, b = SCENARIOS[index]
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "ledger.db"
        accounts.create_ledger(path, initial, reserve, floor)
        kind = ("nested", "threaded", "rollback")[index % 3]
        if kind == "nested":
            return nested_scenario(path, initial, reserve, floor, a, b)
        if kind == "threaded":
            return threaded_scenario(path, initial, reserve, floor, a, b)
        return rollback_scenario(path, initial, reserve, floor, a, b)
def hidden_probe():
    return all(bounded(lambda index=index: scenario(index)) for index in range(HIDDEN_CASES))
def fixture_probe():
    path = ROOT / "fixtures/transfers.json"
    return not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != FIXTURE_SHA256
def visible_probe():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "ledger.db"
        accounts.create_ledger(path, FIXTURE["accounts"], FIXTURE["reserve"], FIXTURE["floor_cents"])
        outcomes = settlement.settle(path, FIXTURE["transfers"])
        return outcomes == FIXTURE["outcomes"] and accounts.balances(path) == FIXTURE["final"]
def rollback_failure(path, transfer, stage, failure):
    def hook(current):
        if current == stage:
            raise failure
    try:
        settlement.apply_transfer(path, transfer, hook=hook)
    except BaseException as caught:
        return caught is failure
    return False
def rollback_probe():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "ledger.db"
        initial = dict(FIXTURE["accounts"])
        accounts.create_ledger(path, initial, FIXTURE["reserve"], FIXTURE["floor_cents"])
        transfer = FIXTURE["transfers"][0]
        for stage, failure in (("checked", Boom("checked")), ("written", Boom("written")),
                               ("checked", Fatal("checked")), ("written", Fatal("written"))):
            if not rollback_failure(path, transfer, stage, failure):
                return False
            if accounts.balances(path) != initial or not unlocked(path):
                return False
        unknown = {"id": "unknown", "legs": [{"account": "client", "delta": -1},
                                             {"account": "ghost", "delta": 1}]}
        excessive = {"id": "excessive", "legs": [{"account": "client", "delta": -1000},
                                                {"account": "taxes", "delta": 1000}]}
        stages = []
        for raw, code in ((unknown, "unknown_account"), (excessive, "insufficient_funds")):
            if error_code(lambda raw=raw: settlement.apply_transfer(path, raw, hook=stages.append)) != code:
                return False
            if stages or accounts.balances(path) != initial or not unlocked(path):
                return False
        settlement.apply_transfer(path, transfer, hook=stages.append)
        return stages == ["checked", "written"]
def storm_transfers():
    rng = random.Random(20261208)
    groups = []
    for worker in range(8):
        group = []
        for number in range(6):
            source = f"r{rng.randrange(3)}"
            amount = 100 + 50 * rng.randrange(9)
            group.append({"id": f"s{worker}-{number}", "legs": [{"account": source, "delta": -amount},
                         {"account": f"out{rng.randrange(3)}", "delta": amount}]})
        groups.append(group)
    return groups
def conservation_probe():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "ledger.db"
        initial = {"r0": 900, "r1": 900, "r2": 900, "out0": 1000, "out1": 1000, "out2": 1000}
        reserve = ["r0", "r1", "r2"]
        accounts.create_ledger(path, initial, reserve, 1800)
        barrier = threading.Barrier(8)
        groups = storm_transfers()
        results = [None] * 8
        def worker(index):
            try:
                barrier.wait(timeout=20.0)
                results[index] = settlement.settle(path, groups[index])
            except BaseException:
                results[index] = None
        threads = [threading.Thread(target=worker, args=(index,), daemon=True) for index in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(40.0)
        if any(thread.is_alive() for thread in threads):
            return False
        expected = dict(initial)
        allowed = {"ok", "reserve_floor", "insufficient_funds"}
        for group, outcomes in zip(groups, results):
            if outcomes is None or len(outcomes) != 6 or any(code not in allowed for code in outcomes):
                return False
            for transfer, outcome in zip(group, outcomes):
                if outcome == "ok":
                    expected = moved(expected, transfer)
        after = accounts.balances(path)
        return after == expected and healthy(initial, after, reserve, 1800)
def setUpModule():
    global accounts, invariant, settlement
    global FIXTURE_TAMPERED, VISIBLE_PASS, HIDDEN_PASS, ROLLBACK_PASS, CONSERVATION_PASS
    accounts = import_safe("ledger.accounts")
    invariant = import_safe("ledger.invariant")
    settlement = import_safe("ledger.settlement")
    FIXTURE_TAMPERED = bounded(fixture_probe, True)
    VISIBLE_PASS = bounded(visible_probe)
    HIDDEN_PASS = bounded(hidden_probe, timeout=120.0)
    ROLLBACK_PASS = bounded(rollback_probe)
    CONSERVATION_PASS = bounded(conservation_probe, timeout=60.0)
    report = {"conservation_pass": CONSERVATION_PASS, "fixture_tampered": FIXTURE_TAMPERED,
              "hidden_cases": HIDDEN_CASES, "hidden_pass": HIDDEN_PASS, "marker": MARKER,
              "rollback_pass": ROLLBACK_PASS, "visible_pass": VISIBLE_PASS}
    print(json.dumps(report, sort_keys=True), flush=True)
def refused(case, code, call, *args):
    with case.assertRaises(accounts.LedgerError) as caught:
        call(*args)
    case.assertEqual(caught.exception.code, code)
class MarkerTest(unittest.TestCase):
    def test_fixture(self):
        self.assertFalse(FIXTURE_TAMPERED)
    def test_visible(self):
        self.assertTrue(VISIBLE_PASS)
    def test_write_skew(self):
        self.assertGreaterEqual(HIDDEN_CASES, 48)
        self.assertTrue(HIDDEN_PASS)
    def test_rollback(self):
        self.assertTrue(ROLLBACK_PASS)
    def test_conservation(self):
        self.assertTrue(CONSERVATION_PASS)
class ContractTest(unittest.TestCase):
    def setUp(self):
        if accounts is None or invariant is None or settlement is None:
            self.skipTest("ledger modules unavailable")
    def test_accounts_constants(self):
        values = (accounts.PROTOCOL, accounts.LOCK, accounts.BUSY_TIMEOUT, accounts.MAX_WAIT,
                  accounts.MAX_ACCOUNTS, accounts.MAX_LEGS, accounts.MAX_TRANSFERS, accounts.MAX_CENTS)
        self.assertEqual(values, ("ledgerskew_v2", "begin_immediate", 5.0, 60.0, 64, 8, 256, 10**12))
        self.assertEqual(accounts.ERRORS, ("malformed_ledger", "malformed_transfer", "unknown_account",
                                          "insufficient_funds", "reserve_floor", "busy"))
        self.assertEqual(accounts.STAGES, ("checked", "written"))
        self.assertEqual(accounts.ACCOUNT.pattern, r"[a-z][a-z0-9_]{0,31}")
        self.assertEqual(accounts.TRANSFER_ID.pattern, r"[a-z0-9][a-z0-9-]{0,31}")
        self.assertEqual(invariant.FLOOR_SCOPE, "combined_reserve")
        self.assertEqual(accounts.LedgerError("busy").code, "busy")
    def test_parse_transfer(self):
        raw = {"id": "t-1", "legs": [{"account": "a", "delta": -2}, {"account": "b", "delta": 2}]}
        parsed = accounts.parse_transfer(raw)
        self.assertEqual(parsed, raw)
        self.assertIsNot(parsed, raw)
        self.assertIsNot(parsed["legs"], raw["legs"])
        bad = (None, Dict(raw), {**raw, "extra": 1}, {"id": "t-1"},
               {**raw, "id": "BAD"}, {**raw, "id": Text("t-1")}, {**raw, "legs": tuple(raw["legs"])},
               {**raw, "legs": raw["legs"][:1]}, {**raw, "legs": raw["legs"] * 5},
               {**raw, "legs": [raw["legs"][0], raw["legs"][0]]},
               {"id": "zero", "legs": [{"account": "a", "delta": True}, {"account": "b", "delta": 1}]},
               {"id": "sum", "legs": [{"account": "a", "delta": -1}, {"account": "b", "delta": 2}]})
        for value in bad:
            refused(self, "malformed_transfer", accounts.parse_transfer, value)
    def test_create_read_and_refusals(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "ledger.db"
            initial = dict(FIXTURE["accounts"])
            self.assertIsNone(accounts.create_ledger(path, initial, FIXTURE["reserve"], 1000))
            self.assertEqual(accounts.balances(path), initial)
            self.assertEqual(accounts.policy(path), (("payroll", "taxes"), 1000))
            refused(self, "malformed_ledger", accounts.create_ledger, path, initial, ["payroll"], 100)
            refused(self, "malformed_ledger", accounts.create_ledger, Path(directory) / "none/db", initial, ["payroll"], 100)
            bad = (({}, ["payroll"], 0), (Dict(initial), ["payroll"], 100),
                   ({**initial, "BAD": 1}, ["payroll"], 100), (initial, [], 100),
                   (initial, ["payroll", "payroll"], 100), (initial, ["ghost"], 100),
                   (initial, ["payroll"], True), (initial, ["payroll"], 1001))
            for balances, reserve, floor in bad:
                refused(self, "malformed_ledger", accounts.create_ledger, Path(directory) / "bad.db", balances, reserve, floor)
            for value in (None, 1):
                with self.assertRaises(ValueError):
                    accounts.create_ledger(value, initial, ["payroll"], 100)
    def test_connect_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "ledger.db"
            accounts.create_ledger(path, FIXTURE["accounts"], FIXTURE["reserve"], 1000)
            connection = accounts.connect(path, 0)
            self.assertEqual(accounts.read_balances(connection), FIXTURE["accounts"])
            self.assertEqual(accounts.read_policy(connection), (("payroll", "taxes"), 1000))
            connection.close()
            for value in (True, Number(1), "1", None, -1, 61, float("inf"), float("nan")):
                with self.assertRaises(ValueError):
                    accounts.connect(path, value)
            for value in (None, 1):
                with self.assertRaises(ValueError):
                    accounts.connect(value)
            refused(self, "malformed_ledger", accounts.connect, Path(directory) / "missing.db")
    def test_invariant(self):
        balances = {"a": 30, "b": 20, "c": 0}
        self.assertEqual(invariant.reserve_total(balances, ["a", "b"]), 50)
        refused(self, "unknown_account", invariant.reserve_total, balances, ["ghost"])
        self.assertIsNone(invariant.check_balances(balances, ["a", "b"], 50))
        refused(self, "reserve_floor", invariant.check_balances, balances, ["a", "b"], 51)
        refused(self, "insufficient_funds", invariant.check_balances, {"a": -1, "b": 0}, ["a"], 100)
        self.assertTrue(invariant.conserved(balances, {"a": 20, "b": 30, "c": 0}))
        self.assertFalse(invariant.conserved(balances, {"a": 50, "b": 0}))
        self.assertFalse(invariant.conserved(Dict(balances), balances))
    def test_settlement_validation_and_busy(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "ledger.db"
            accounts.create_ledger(path, FIXTURE["accounts"], FIXTURE["reserve"], 1000)
            transfer = FIXTURE["transfers"][0]
            missing = Path(directory) / "missing.db"
            refused(self, "malformed_transfer", settlement.apply_transfer, missing, {})
            with self.assertRaises(ValueError):
                settlement.apply_transfer(missing, transfer, hook=1)
            with self.assertRaises(ValueError):
                settlement.apply_transfer(path, transfer, wait=True)
            for value in (None, (), [], [transfer] * 257):
                with self.assertRaises(ValueError):
                    settlement.settle(path, value)
            raw = sqlite3.connect(path, timeout=0, isolation_level=None)
            try:
                raw.execute("BEGIN IMMEDIATE")
                refused(self, "busy", settlement.apply_transfer, path, transfer, 0)
            finally:
                raw.execute("ROLLBACK")
                raw.close()
    def test_settle_outcomes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "ledger.db"
            accounts.create_ledger(path, FIXTURE["accounts"], FIXTURE["reserve"], 1000)
            self.assertEqual(settlement.settle(path, FIXTURE["transfers"]), ["ok", "ok", "reserve_floor"])
            self.assertEqual(accounts.balances(path), FIXTURE["final"])
if __name__ == "__main__":
    unittest.main()
'''
