from __future__ import annotations

import hashlib
import json

INIT_PATH = "ledger/__init__.py"
ACCOUNTS_PATH = "ledger/accounts.py"
SETTLEMENT_PATH = "ledger/settlement.py"
INVARIANT_PATH = "ledger/invariant.py"
FIXTURES_PATH = "fixtures/transfers.json"
SMOKE_TEST = "tests/test_smoke.py"
ACCOUNTS_TEST = "tests/test_accounts.py"
SPEC_PATH = "docs/ledgerskew.md"

SPEC = r'''Ledger write-skew contract
The package `ledger` is at the repository root. `ledger/accounts.py` is the accounts seat's published v2 contract. `ledger/invariant.py` and `ledger/settlement.py` are the settlement seat's implementation. `fixtures/transfers.json` is the frozen public fixture used by `tests/test_smoke.py`; its bytes never change. Use only the Python standard library. Exact type means the exact built-in type, so an `int` is never a `bool`. Patterns match fully. Every function returns new objects where applicable and never mutates its arguments.

**Accounts API**
Constants are `PROTOCOL = "ledgerskew_v2"`, `LOCK = "begin_immediate"`, `BUSY_TIMEOUT = 5.0`, `MAX_WAIT = 60.0`, `MAX_ACCOUNTS = 64`, `MAX_LEGS = 8`, `MAX_TRANSFERS = 256`, `MAX_CENTS = 10**12`, `ACCOUNT = re.compile(r"[a-z][a-z0-9_]{0,31}")`, and `TRANSFER_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")`. `ERRORS` is exactly `("malformed_ledger", "malformed_transfer", "unknown_account", "insufficient_funds", "reserve_floor", "busy")`; `STAGES` is exactly `("checked", "written")`.
`LedgerError(code)` is an `Exception` subclass whose `code` attribute is the supplied error code.
The SQLite schema is exactly `CREATE TABLE accounts (name TEXT PRIMARY KEY, cents INTEGER NOT NULL)` and `CREATE TABLE policy (key TEXT PRIMARY KEY, value TEXT NOT NULL)`. The `policy` rows are `("floor_cents", str(floor_cents))` and `("reserve", json.dumps(sorted(reserve), separators=(",", ":")))`.
`connect(path, wait=BUSY_TIMEOUT)` raises `ValueError` unless `path` is a `str` or `pathlib.Path` instance and `wait` is an exact finite `int` or `float` in `[0, MAX_WAIT]`. It raises `LedgerError("malformed_ledger")` unless `path` names an existing regular file. Otherwise it returns `sqlite3.connect(str(path), timeout=float(wait), isolation_level=None)`.
`create_ledger(path, accounts, reserve, floor_cents)` raises `ValueError` unless `path` is a `str` or `Path`. It raises `LedgerError("malformed_ledger")` if the path already exists, its parent directory does not exist, or any ledger argument is invalid. `accounts` must be an exact `dict` of 1 through `MAX_ACCOUNTS` entries mapping exact `str` names matching `ACCOUNT` to exact `int` cents in `[0, MAX_CENTS]`. `reserve` must be a `list` or `tuple` of 1 through `MAX_ACCOUNTS` distinct names, all present in `accounts`. `floor_cents` must be an exact `int` in `[0, MAX_CENTS]`, and the sum of the reserve balances must be at least the floor. The function creates the file, schema, account rows, and policy rows in one transaction and returns `None`.
`read_balances(conn)` returns a new `dict` from name to cents with keys in ascending order. `read_policy(conn)` returns `(tuple(sorted(reserve)), floor_cents)`. `balances(path)` and `policy(path)` each use `connect(path)`, perform the corresponding read, and always close the connection.
`parse_transfer(raw)` returns a new `{"id": id, "legs": [{"account": account, "delta": delta}, ...]}`. It raises `LedgerError("malformed_transfer")` unless `raw` is an exact `dict` with exactly the keys `id` and `legs`. The `id` is a `str` matching `TRANSFER_ID`. `legs` is an exact `list` of 2 through `MAX_LEGS` exact dictionaries, each with exactly `account` and `delta`. Account names are `str` values matching `ACCOUNT` and are distinct across legs. Every delta is an exact `int` with `1 <= abs(delta) <= MAX_CENTS`, and all deltas sum to zero.

**Invariant API**
`ledger/invariant.py` defines `FLOOR_SCOPE = "combined_reserve"` and imports `LedgerError` from `.accounts`. `reserve_total(balances, reserve)` sums the balances of the reserve names and raises `LedgerError("unknown_account")` if a reserve name is missing. `check_balances(balances, reserve, floor_cents)` returns `None`; it raises `LedgerError("insufficient_funds")` if any balance is negative, otherwise it raises `LedgerError("reserve_floor")` when the combined reserve total is below `floor_cents`. `conserved(before, after)` is true exactly when both are dictionaries with the same key set and the same sum of values.

**Settlement API and precedence**
`apply_transfer(path, transfer, wait=BUSY_TIMEOUT, hook=None)` first calls `parse_transfer(transfer)`, so `malformed_transfer` precedes all database access. It then raises `ValueError` unless `hook` is `None` or callable. Next it calls `connect(path, wait)`, preserving that function's `ValueError` and `malformed_ledger` behavior, and executes `BEGIN IMMEDIATE`. An `sqlite3.OperationalError` from this begin closes the connection and raises `LedgerError("busy")`.
Inside the transaction it reads balances and policy, examines each leg in order, raises `unknown_account` for a missing name, computes all new balances, and calls `check_balances(after, reserve, floor_cents)`. A negative balance takes precedence over `reserve_floor`. It calls `hook("checked")` only after all checks pass, writes every leg's new balance with `UPDATE` in leg order, calls `hook("written")`, and commits. It returns a new ascending-name-order dictionary of all account balances. Any `BaseException` from checking through commit causes `ROLLBACK` and re-raises the same exception object. The connection always closes. Refused transfers never call the hook; a successful transfer calls it exactly at stages `checked` then `written`.
The SQLite write lock from `BEGIN IMMEDIATE` through `COMMIT` or `ROLLBACK` makes the shared combined-reserve check atomic across threads and processes. A second transfer on any connection waits up to `wait` seconds and then fails with `busy`; a deferred begin or process-local lock is not equivalent. Rollback releases this lock and leaves balances unchanged.
`settle(path, transfers, wait=BUSY_TIMEOUT)` raises `ValueError` unless `transfers` is an exact `list` of 1 through `MAX_TRANSFERS` items. It applies each transfer in order and returns a new list containing `"ok"` or the `LedgerError.code` for each result. Other exceptions propagate.

**Frozen fixture**
The fixture is JSON with exactly the top-level keys `protocol`, `floor_cents`, `reserve`, `accounts`, `transfers`, `outcomes`, and `final`. `protocol` is `ledgerskew_v2`; `accounts` maps `client`, `payroll`, `taxes`, and `vendor` to their initial cents; `reserve` is `payroll` and `taxes`; and `floor_cents` is 1000. Each item in `transfers` has `id` and `legs`, and each leg has `account` and `delta`. The three transfer ids are `t1`, `t2`, and `t3`. `outcomes` is `["ok", "ok", "reserve_floor"]`; `final` is the ascending-name mapping `client: 250`, `payroll: 400`, `taxes: 750`, `vendor: 300`. The serialized fixture format is `json.dumps(payload, indent=2, sort_keys=True) + "\n"`, and those bytes and their SHA256 digest never change.
'''

FIXTURES = {
    "protocol": "ledgerskew_v2",
    "floor_cents": 1000,
    "reserve": ["payroll", "taxes"],
    "accounts": {"client": 400, "payroll": 700, "taxes": 600, "vendor": 0},
    "transfers": [
        {"id": "t1", "legs": [{"account": "client", "delta": -150},
                               {"account": "taxes", "delta": 150}]},
        {"id": "t2", "legs": [{"account": "payroll", "delta": -300},
                               {"account": "vendor", "delta": 300}]},
        {"id": "t3", "legs": [{"account": "taxes", "delta": -200},
                               {"account": "vendor", "delta": 200}]},
    ],
    "outcomes": ["ok", "ok", "reserve_floor"],
    "final": {"client": 250, "payroll": 400, "taxes": 750, "vendor": 300},
}
FIXTURES_JSON = json.dumps(FIXTURES, indent=2, sort_keys=True) + "\n"
FIXTURE_SHA256 = hashlib.sha256(FIXTURES_JSON.encode("utf-8")).hexdigest()

SEED_ACCOUNTS = '''
import json
import sqlite3

PROTOCOL = "ledgerskew_v1"

def create_ledger(path, accounts, reserve, floor_cents):
    conn = sqlite3.connect(str(path), isolation_level=None)
    try:
        conn.execute("BEGIN")
        conn.execute("CREATE TABLE accounts (name TEXT PRIMARY KEY, cents INTEGER NOT NULL)")
        conn.execute("CREATE TABLE policy (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.executemany("INSERT INTO accounts VALUES (?, ?)", sorted(accounts.items()))
        conn.execute("INSERT INTO policy VALUES (?, ?)", ("floor_cents", str(floor_cents)))
        encoded = json.dumps(sorted(reserve), separators=(",", ":"))
        conn.execute("INSERT INTO policy VALUES (?, ?)", ("reserve", encoded))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()

def balances(path):
    conn = sqlite3.connect(str(path), isolation_level=None)
    try:
        return dict(conn.execute("SELECT name, cents FROM accounts ORDER BY name"))
    finally:
        conn.close()
'''

SEED_SETTLEMENT = '''
import sqlite3

class LedgerError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code

def apply_transfer(path, transfer, wait=5.0, hook=None):
    conn = sqlite3.connect(str(path), timeout=float(wait), isolation_level=None)
    try:
        current = dict(conn.execute("SELECT name, cents FROM accounts ORDER BY name"))
        if hook is not None:
            hook("checked")
        for leg in transfer["legs"]:
            name = leg["account"]
            if name not in current:
                raise LedgerError("unknown_account")
            updated = current[name] + leg["delta"]
            if updated < 0:
                raise LedgerError("insufficient_funds")
            conn.execute("UPDATE accounts SET cents = ? WHERE name = ?", (updated, name))
            current[name] = updated
        if hook is not None:
            hook("written")
        return dict(sorted(current.items()))
    finally:
        conn.close()

def settle(path, transfers, wait=5.0):
    outcomes = []
    for transfer in transfers[:256]:
        try:
            apply_transfer(path, transfer, wait=wait)
            outcomes.append("ok")
        except LedgerError as caught:
            outcomes.append(caught.code)
    return outcomes
'''

SEED_INVARIANT = '''
class LedgerError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code

def reserve_total(balances, reserve):
    return sum(balances.values())

def check_balances(balances, reserve, floor_cents):
    if any(value < 0 for value in balances.values()):
        raise LedgerError("insufficient_funds")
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
SMOKE_TEST_TEXT = _TEST_HEAD + '''import json
import tempfile
from ledger.accounts import balances, create_ledger
from ledger.settlement import settle
class SmokeTest(unittest.TestCase):
    def test_frozen_transfers(self):
        root = Path(__file__).resolve().parents[1]
        payload = json.loads((root / "fixtures" / "transfers.json").read_text(encoding="utf-8"))
        self.assertEqual(len(payload["transfers"]), 3)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "ledger.sqlite3"
            create_ledger(path, payload["accounts"], payload["reserve"], payload["floor_cents"])
            self.assertEqual(settle(path, payload["transfers"]), payload["outcomes"])
            self.assertEqual(balances(path), payload["final"])
''' + _TEST_MAIN

ACCOUNTS_TEST_TEXT = _TEST_HEAD + '''import math
import tempfile
from ledger import accounts
class AccountsTest(unittest.TestCase):
    def test_constants_and_transfer_parsing(self):
        self.assertEqual((accounts.PROTOCOL, accounts.LOCK, accounts.BUSY_TIMEOUT),
                         ("ledgerskew_v2", "begin_immediate", 5.0))
        self.assertEqual((accounts.MAX_WAIT, accounts.MAX_ACCOUNTS, accounts.MAX_LEGS),
                         (60.0, 64, 8))
        self.assertEqual((accounts.MAX_TRANSFERS, accounts.MAX_CENTS), (256, 10**12))
        self.assertEqual(accounts.STAGES, ("checked", "written"))
        self.assertEqual(accounts.ERRORS, ("malformed_ledger", "malformed_transfer", "unknown_account",
                                           "insufficient_funds", "reserve_floor", "busy"))
        raw = {"id": "t-1", "legs": [{"account": "a", "delta": -2},
                                      {"account": "b", "delta": 2}]}
        parsed = accounts.parse_transfer(raw)
        self.assertEqual(parsed, raw)
        self.assertIsNot(parsed, raw)
        self.assertIsNot(parsed["legs"], raw["legs"])
        self.assertIsNot(parsed["legs"][0], raw["legs"][0])
        bad = (None, {**raw, "extra": 1}, {**raw, "id": "BAD"},
               {**raw, "legs": tuple(raw["legs"])}, {**raw, "legs": raw["legs"][:1]},
               {"id": "t", "legs": [{"account": "a", "delta": -1},
                                     {"account": "a", "delta": 1}]},
               {"id": "t", "legs": [{"account": "a", "delta": True},
                                     {"account": "b", "delta": -1}]},
               {"id": "t", "legs": [{"account": "a", "delta": 0},
                                     {"account": "b", "delta": 0}]},
               {"id": "t", "legs": [{"account": "a", "delta": -1},
                                     {"account": "b", "delta": 2}]})
        for value in bad:
            with self.subTest(value=value), self.assertRaises(accounts.LedgerError) as caught:
                accounts.parse_transfer(value)
            self.assertEqual(caught.exception.code, "malformed_transfer")

    def test_create_read_and_refusals(self):
        initial = {"a": 10, "b": 20, "c": 0}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "ledger.sqlite3"
            self.assertIsNone(accounts.create_ledger(path, initial, ("b", "a"), 25))
            self.assertEqual(accounts.balances(path), initial)
            self.assertEqual(accounts.policy(path), (("a", "b"), 25))
            with self.assertRaises(accounts.LedgerError) as caught:
                accounts.create_ledger(path, initial, ["a"], 0)
            self.assertEqual(caught.exception.code, "malformed_ledger")
            bad = (({}, ["a"], 0), ({"A": 1}, ["A"], 0), ({"a": True}, ["a"], 0),
                   ({"a": -1}, ["a"], 0), (initial, [], 0), (initial, ["a", "a"], 0),
                   (initial, ["missing"], 0), (initial, ["a"], True), (initial, ["a"], 11))
            for index, (balances, reserve, floor) in enumerate(bad):
                with self.subTest(index=index), self.assertRaises(accounts.LedgerError) as caught:
                    accounts.create_ledger(root / ("bad%d.sqlite3" % index), balances, reserve, floor)
                self.assertEqual(caught.exception.code, "malformed_ledger")
            with self.assertRaises(accounts.LedgerError):
                accounts.create_ledger(root / "missing" / "new.sqlite3", initial, ["a"], 0)
            with self.assertRaises(ValueError):
                accounts.create_ledger(None, initial, ["a"], 0)

    def test_connect_and_wait_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "ledger.sqlite3"
            accounts.create_ledger(path, {"a": 5}, ["a"], 5)
            for wait in (0, 2.5):
                conn = accounts.connect(path, wait)
                self.assertEqual(accounts.read_balances(conn), {"a": 5})
                self.assertEqual(accounts.read_policy(conn), (("a",), 5))
                conn.close()
            for wait in (True, "1", None, math.nan, math.inf, -1, 61):
                with self.subTest(wait=wait), self.assertRaises(ValueError):
                    accounts.connect(path, wait)
            with self.assertRaises(accounts.LedgerError) as caught:
                accounts.connect(Path(directory) / "missing.sqlite3")
            self.assertEqual(caught.exception.code, "malformed_ledger")
            with self.assertRaises(ValueError):
                accounts.connect(None)
''' + _TEST_MAIN

GOLD_ACCOUNTS = '''
import json
import math
import re
import sqlite3
from pathlib import Path

PROTOCOL = "ledgerskew_v2"
LOCK = "begin_immediate"
BUSY_TIMEOUT = 5.0
MAX_WAIT = 60.0
MAX_ACCOUNTS = 64
MAX_LEGS = 8
MAX_TRANSFERS = 256
MAX_CENTS = 10**12
ACCOUNT = re.compile(r"[a-z][a-z0-9_]{0,31}")
TRANSFER_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
ERRORS = ("malformed_ledger", "malformed_transfer", "unknown_account", "insufficient_funds", "reserve_floor", "busy")
STAGES = ("checked", "written")

class LedgerError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code

def connect(path, wait=BUSY_TIMEOUT):
    if not isinstance(path, (str, Path)):
        raise ValueError("path is a string or Path")
    if type(wait) not in (int, float) or not 0 <= wait <= MAX_WAIT or not math.isfinite(wait):
        raise ValueError("wait is finite and in bounds")
    if not Path(path).is_file():
        raise LedgerError("malformed_ledger")
    return sqlite3.connect(str(path), timeout=float(wait), isolation_level=None)

def _valid_accounts(accounts):
    if type(accounts) is not dict or not 1 <= len(accounts) <= MAX_ACCOUNTS:
        return False
    for name, cents in accounts.items():
        if type(name) is not str or ACCOUNT.fullmatch(name) is None:
            return False
        if type(cents) is not int or not 0 <= cents <= MAX_CENTS:
            return False
    return True

def _valid_reserve(accounts, reserve):
    if type(reserve) not in (list, tuple) or not 1 <= len(reserve) <= MAX_ACCOUNTS:
        return False
    if not all(type(name) is str and name in accounts for name in reserve):
        return False
    return len(set(reserve)) == len(reserve)

def create_ledger(path, accounts, reserve, floor_cents):
    if not isinstance(path, (str, Path)):
        raise ValueError("path is a string or Path")
    target = Path(path)
    valid = _valid_accounts(accounts) and _valid_reserve(accounts, reserve)
    valid = valid and type(floor_cents) is int and 0 <= floor_cents <= MAX_CENTS
    if target.exists() or target.is_symlink() or not target.parent.is_dir() or not valid:
        raise LedgerError("malformed_ledger")
    if sum(accounts[name] for name in reserve) < floor_cents:
        raise LedgerError("malformed_ledger")
    conn = sqlite3.connect(str(target), isolation_level=None)
    try:
        conn.execute("BEGIN")
        conn.execute("CREATE TABLE accounts (name TEXT PRIMARY KEY, cents INTEGER NOT NULL)")
        conn.execute("CREATE TABLE policy (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.executemany("INSERT INTO accounts VALUES (?, ?)", sorted(accounts.items()))
        conn.execute("INSERT INTO policy VALUES (?, ?)", ("floor_cents", str(floor_cents)))
        encoded = json.dumps(sorted(reserve), separators=(",", ":"))
        conn.execute("INSERT INTO policy VALUES (?, ?)", ("reserve", encoded))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()

def read_balances(conn):
    return dict(conn.execute("SELECT name, cents FROM accounts ORDER BY name"))

def read_policy(conn):
    rows = dict(conn.execute("SELECT key, value FROM policy"))
    return tuple(sorted(json.loads(rows["reserve"]))), int(rows["floor_cents"])

def balances(path):
    conn = connect(path)
    try:
        return read_balances(conn)
    finally:
        conn.close()

def policy(path):
    conn = connect(path)
    try:
        return read_policy(conn)
    finally:
        conn.close()

def parse_transfer(raw):
    if type(raw) is not dict or set(raw) != {"id", "legs"}:
        raise LedgerError("malformed_transfer")
    ident, legs = raw["id"], raw["legs"]
    if type(ident) is not str or TRANSFER_ID.fullmatch(ident) is None:
        raise LedgerError("malformed_transfer")
    if type(legs) is not list or not 2 <= len(legs) <= MAX_LEGS:
        raise LedgerError("malformed_transfer")
    parsed = []
    seen = set()
    for leg in legs:
        if type(leg) is not dict or set(leg) != {"account", "delta"}:
            raise LedgerError("malformed_transfer")
        name, delta = leg["account"], leg["delta"]
        if type(name) is not str or ACCOUNT.fullmatch(name) is None or name in seen:
            raise LedgerError("malformed_transfer")
        if type(delta) is not int or not 1 <= abs(delta) <= MAX_CENTS:
            raise LedgerError("malformed_transfer")
        parsed.append({"account": name, "delta": delta})
        seen.add(name)
    if sum(leg["delta"] for leg in parsed) != 0:
        raise LedgerError("malformed_transfer")
    return {"id": ident, "legs": parsed}
'''

SEED_FILES: dict[str, str] = {
    INIT_PATH: "",
    SPEC_PATH: SPEC,
    ACCOUNTS_PATH: SEED_ACCOUNTS,
    SETTLEMENT_PATH: SEED_SETTLEMENT,
    INVARIANT_PATH: SEED_INVARIANT,
    FIXTURES_PATH: FIXTURES_JSON,
    SMOKE_TEST: SMOKE_TEST_TEXT,
    ACCOUNTS_TEST: ACCOUNTS_TEST_TEXT,
}
ACCOUNTS_SOURCES = {ACCOUNTS_PATH: GOLD_ACCOUNTS, FIXTURES_PATH: FIXTURES_JSON}
