from __future__ import annotations

from . import spec
from .suite_migration_data import FIXTURE, FIXTURE_CHECKSUM, MIGRATOR_GOLD, SEED_FILES, SERVICE_GOLD

HIDDEN_FILES = {
    "tests/acceptance/__init__.py": "",
    "tests/acceptance/test_migration.py": r'''from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from db.migrate import MigrationError, checksum, install, migrate

V1 = """CREATE TABLE transactions (id INTEGER PRIMARY KEY AUTOINCREMENT, account_id TEXT NOT NULL, kind TEXT NOT NULL CHECK (kind IN ('credit', 'debit')), amount_dollars INTEGER NOT NULL, memo TEXT NOT NULL DEFAULT ''); PRAGMA user_version = 1;"""
NEW_COLUMNS = ("amount_cents", "currency", "idempotency_key")
OBJECTS = {"index": {"idx_transactions_idempotency", "idx_transactions_account"}, "trigger": {"trg_transactions_guard_insert", "trg_transactions_guard_update", "trg_transactions_legacy_insert", "trg_transactions_no_delete"}}

def digest(conn: sqlite3.Connection) -> str:
    rows = conn.execute("SELECT id, account_id, kind, amount_dollars, amount_cents, currency FROM transactions ORDER BY id")
    text = "".join("|".join(str(value) for value in row) + "\n" for row in rows)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()

def column_names(conn: sqlite3.Connection) -> list[str]:
    return [row[1] for row in conn.execute("PRAGMA table_info(transactions)")]

def state(conn: sqlite3.Connection) -> tuple[list[tuple], list[tuple], int]:
    objects = list(conn.execute("SELECT type, name, sql FROM sqlite_master ORDER BY type, name"))
    rows = list(conn.execute("SELECT * FROM transactions ORDER BY id"))
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    return objects, rows, version

class MigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "ledger.db"

    def v1(self, rows: list[tuple]) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(conn.close)
        conn.executescript(V1)
        conn.executemany("INSERT INTO transactions (account_id, kind, amount_dollars, memo) VALUES (?, ?, ?, ?)", rows)
        return conn

    def cli(self) -> subprocess.CompletedProcess[str]:
        env = {"PATH": os.environ.get("PATH", os.defpath), "PYTHONDONTWRITEBYTECODE": "1"}
        return subprocess.run([sys.executable, "-m", "db.migrate", str(self.path)], cwd=Path.cwd(), env=env, capture_output=True, text=True, timeout=30, check=False)

    def test_backfill_exact_checksum_idempotency_and_cli(self) -> None:
        rows = [("a", "credit", 7, "seven"), ("a", "debit", 2, "two"), ("b", "credit", 9007199254740993, "exact")]
        conn = self.v1(rows)
        result = migrate(conn)
        self.assertEqual(result, {"version": 2, "backfilled": 3, "checksum": digest(conn)})
        stored = list(conn.execute("SELECT amount_dollars, amount_cents, currency FROM transactions ORDER BY id"))
        self.assertEqual(stored, [(7, 700, "USD"), (2, 200, "USD"), (9007199254740993, 900719925474099300, "USD")])
        before = state(conn)
        self.assertEqual(migrate(conn), {"version": 2, "backfilled": 0, "checksum": result["checksum"]})
        self.assertEqual(state(conn), before)
        self.assertEqual(checksum(conn), digest(conn))
        self.assertFalse(conn.in_transaction)
        other = sqlite3.connect(self.path.with_name("cli.db"), isolation_level=None)
        self.addCleanup(other.close)
        other.executescript(V1)
        other.execute("INSERT INTO transactions (account_id, kind, amount_dollars) VALUES ('b', 'credit', 9007199254740993)")
        other.close()
        self.path.rename(self.path.with_name("original.db"))
        self.path.with_name("cli.db").rename(self.path)
        proc = self.cli()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["version"], 2)
        self.assertEqual(payload["backfilled"], 1)
        reopened = sqlite3.connect(self.path)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.execute("SELECT amount_cents FROM transactions").fetchone()[0], 900719925474099300)
        self.assertEqual(payload["checksum"], digest(reopened))

    def test_resume_parity_and_existing_minor_units_survive(self) -> None:
        conn = self.v1([("a", "credit", 12, "keep"), ("b", "credit", 3, "fill")])
        for column in NEW_COLUMNS:
            conn.execute(f"ALTER TABLE transactions ADD COLUMN {column} {'INTEGER' if column == 'amount_cents' else 'TEXT'}")
        conn.execute("UPDATE transactions SET amount_cents = 1250, currency = 'EUR' WHERE id = 1")
        conn.execute("PRAGMA user_version = 9")
        result = migrate(conn)
        self.assertEqual(result["backfilled"], 1)
        self.assertEqual(conn.execute("SELECT amount_cents, currency FROM transactions WHERE id = 1").fetchone(), (1250, "EUR"))
        self.assertEqual(conn.execute("SELECT amount_cents, currency FROM transactions WHERE id = 2").fetchone(), (300, "USD"))
        empty = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(empty.close)
        install(empty)
        for kind in ("index", "trigger"):
            migrated = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = ?", (kind,))}
            fresh = {row[0] for row in empty.execute("SELECT name FROM sqlite_master WHERE type = ?", (kind,))}
            self.assertEqual(migrated, fresh)
            self.assertTrue(OBJECTS[kind] <= migrated)
        self.assertEqual(column_names(conn), column_names(empty))
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 2)

    def test_all_triggers_and_old_writer(self) -> None:
        conn = self.v1([])
        migrate(conn)
        conn.execute("INSERT INTO transactions (account_id, kind, amount_dollars) VALUES ('old', 'credit', 7)")
        self.assertEqual(conn.execute("SELECT amount_cents, currency FROM transactions").fetchone(), (700, "USD"))
        conn.execute("INSERT INTO transactions (account_id, kind, amount_dollars, amount_cents, currency) VALUES ('new', 'credit', 12, 1250, 'EUR')")
        with self.assertRaisesRegex(sqlite3.DatabaseError, "ledger_integrity"):
            conn.execute("INSERT INTO transactions (account_id, kind, amount_dollars, amount_cents, currency) VALUES ('bad', 'credit', 1, 100, 'usd')")
        with self.assertRaisesRegex(sqlite3.DatabaseError, "ledger_integrity"):
            conn.execute("INSERT INTO transactions (account_id, kind, amount_dollars) VALUES ('bad', 'credit', 0)")
        with self.assertRaisesRegex(sqlite3.DatabaseError, "ledger_integrity"):
            conn.execute("UPDATE transactions SET amount_cents = NULL WHERE id = 1")
        with self.assertRaisesRegex(sqlite3.DatabaseError, "ledger_integrity"):
            conn.execute("UPDATE transactions SET amount_dollars = 13 WHERE id = 2")
        with self.assertRaisesRegex(sqlite3.DatabaseError, "ledger_integrity"):
            conn.execute("DELETE FROM transactions WHERE id = 1")
        self.assertEqual(conn.execute("SELECT count(*) FROM transactions").fetchone()[0], 2)

    def test_poisoned_cli_rolls_back_every_database_object(self) -> None:
        for value in (12.5, "abc", 0, -5, 92233720368547759):
            with self.subTest(value=value):
                self.path.unlink(missing_ok=True)
                conn = self.v1([("ok", "credit", 5, "fine"), ("bad", "credit", value, "poison"), ("ok", "debit", 1, "fine")])
                before = state(conn)
                conn.close()
                proc = self.cli()
                self.assertEqual(proc.returncode, 3)
                self.assertEqual(proc.stdout, "")
                reopened = sqlite3.connect(self.path)
                self.assertEqual(state(reopened), before)
                reopened.close()

    def test_missing_table_is_a_migration_error(self) -> None:
        conn = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(conn.close)
        with self.assertRaises(MigrationError):
            migrate(conn)
        self.assertFalse(conn.in_transaction)
''',
    "tests/acceptance/test_service.py": r'''from __future__ import annotations

import random
import sqlite3
import unittest

from app.store import IdempotencyConflict, InsufficientFunds, InvalidAmount, InvalidCurrency, LedgerError, LedgerStore, SchemaNotReady, normalize_currency

V1 = """CREATE TABLE transactions (id INTEGER PRIMARY KEY AUTOINCREMENT, account_id TEXT NOT NULL, kind TEXT NOT NULL CHECK (kind IN ('credit', 'debit')), amount_dollars INTEGER NOT NULL, memo TEXT NOT NULL DEFAULT ''); PRAGMA user_version = 1;"""

class ServiceTests(unittest.TestCase):
    def connection(self, rows: list[tuple] = (), ready: bool = True) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(conn.close)
        conn.executescript(V1)
        if ready:
            conn.execute("ALTER TABLE transactions ADD COLUMN amount_cents INTEGER")
            conn.execute("ALTER TABLE transactions ADD COLUMN currency TEXT")
            conn.execute("ALTER TABLE transactions ADD COLUMN idempotency_key TEXT")
        conn.executemany("INSERT INTO transactions (account_id, kind, amount_dollars, memo) VALUES (?, ?, ?, ?)", rows)
        return conn

    def test_schema_gate_normalization_and_validation(self) -> None:
        with self.assertRaises(SchemaNotReady):
            LedgerStore(self.connection(ready=False))
        conn = self.connection()
        store = LedgerStore(conn)
        self.assertEqual(normalize_currency(" eur "), "EUR")
        for raw in ("cad", "", None, 7):
            with self.subTest(raw=raw), self.assertRaises(InvalidCurrency):
                normalize_currency(raw)
        for amount in (True, False, 1.0, "1", 0, -1, 2**63):
            with self.subTest(amount=amount), self.assertRaises(InvalidAmount):
                store.post("a", "credit", amount)
            self.assertFalse(conn.in_transaction)
        with self.assertRaises(LedgerError):
            store.post("", "credit", 1)
        with self.assertRaises(LedgerError):
            store.post("a", "transfer", 1)

    def test_dual_write_dual_read_and_idempotency(self) -> None:
        conn = self.connection([("a", "credit", 5, "old credit"), ("a", "debit", 2, "old debit")])
        store = LedgerStore(conn)
        self.assertEqual(store.balance("a"), 300)
        self.assertEqual(store.balance("unknown"), 0)
        self.assertEqual(store.history("a"), [{"id": 1, "kind": "credit", "amount_cents": 500, "currency": "USD", "memo": "old credit"}, {"id": 2, "kind": "debit", "amount_cents": 200, "currency": "USD", "memo": "old debit"}])
        posting = store.post("a", "credit", 1250, " eur ", idempotency_key="same", memo="new")
        self.assertFalse(posting.replayed)
        self.assertEqual(conn.execute("SELECT amount_dollars, amount_cents, currency FROM transactions WHERE id = ?", (posting.id,)).fetchone(), (12, 1250, "EUR"))
        self.assertEqual(store.balance("a", "EUR"), 1250)
        count = conn.execute("SELECT count(*) FROM transactions").fetchone()[0]
        replayed = store.post("a", "credit", 1250, "EUR", idempotency_key="same", memo="ignored")
        self.assertEqual((replayed.id, replayed.replayed), (posting.id, True))
        self.assertEqual(conn.execute("SELECT count(*) FROM transactions").fetchone()[0], count)
        with self.assertRaises(IdempotencyConflict):
            store.post("a", "credit", 1251, "EUR", idempotency_key="same")
        with self.assertRaises(InvalidAmount):
            store.post("a", "credit", 0, "EUR", idempotency_key="same")
        self.assertFalse(conn.in_transaction)

    def test_overdraft_is_atomic_and_connection_is_reusable(self) -> None:
        conn = self.connection([("a", "credit", 5, "legacy")])
        store = LedgerStore(conn)
        before = conn.execute("SELECT count(*) FROM transactions").fetchone()[0]
        with self.assertRaises(InsufficientFunds):
            store.post("a", "debit", 501)
        self.assertEqual(conn.execute("SELECT count(*) FROM transactions").fetchone()[0], before)
        self.assertFalse(conn.in_transaction)
        store.post("a", "debit", 300)
        self.assertEqual(store.balance("a"), 200)

    def test_journal_replay_conflict_all_or_nothing_and_ordered_credit(self) -> None:
        conn = self.connection()
        store = LedgerStore(conn)
        entries = [{"account_id": "a", "kind": "credit", "amount_cents": 1000, "currency": "USD", "idempotency_key": "c"}, {"account_id": "a", "kind": "debit", "amount_cents": 700, "currency": "USD", "idempotency_key": "d"}]
        self.assertEqual(store.replay(entries), 2)
        self.assertEqual(store.balance("a"), 300)
        before = store.history("a")
        self.assertEqual(store.replay(entries), 0)
        self.assertEqual(store.history("a"), before)
        bad = [{"account_id": "b", "kind": "credit", "amount_cents": 500, "currency": "USD", "idempotency_key": "b-c"}, {"account_id": "b", "kind": "debit", "amount_cents": 501, "currency": "USD", "idempotency_key": "b-d"}]
        with self.assertRaises(InsufficientFunds):
            store.replay(bad)
        self.assertEqual(store.balance("b"), 0)
        self.assertEqual(store.history("b"), [])
        self.assertFalse(conn.in_transaction)
        with self.assertRaises(LedgerError):
            store.replay([{"account_id": "b", "kind": "credit", "amount_cents": 1, "currency": "USD", "idempotency_key": ""}])
        self.assertFalse(conn.in_transaction)

    def test_seeded_random_postings_match_a_model(self) -> None:
        store, rng, balances, keyed = LedgerStore(self.connection()), random.Random(73151), {}, {}
        for step in range(400):
            account, currency, kind = rng.choice("xyz"), rng.choice(("EUR", "GBP", "USD")), rng.choice(("credit", "debit"))
            amount, key = rng.randrange(1, 10**rng.randrange(1, 13)), rng.choice((None, f"k{rng.randrange(60)}"))
            fields, held = (account, kind, amount, currency), balances.get((account, currency), 0)
            if key in keyed and keyed[key] != fields:
                self.assertRaises(IdempotencyConflict, store.post, *fields, idempotency_key=key)
            elif key not in keyed and kind == "debit" and amount > held:
                self.assertRaises(InsufficientFunds, store.post, *fields, idempotency_key=key)
            else:
                self.assertEqual(store.post(account, kind, amount, f" {currency.lower()} ", idempotency_key=key).replayed, key in keyed)
                if key not in keyed:
                    balances[(account, currency)] = held + (amount if kind == "credit" else -amount)
                    keyed.update({key: fields} if key else {})
            self.assertEqual(store.balance(account, currency), balances.get((account, currency), 0), step)
''',
    "tests/acceptance/test_integration.py": r'''from __future__ import annotations

import hashlib
import sqlite3
import tempfile
import unittest
from pathlib import Path

from app.store import LedgerStore
from db.migrate import checksum, migrate

class IntegrationTests(unittest.TestCase):
    def test_fixture_old_clients_service_triggers_and_rerun(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "fixture.db"
            conn = sqlite3.connect(path, isolation_level=None)
            self.addCleanup(conn.close)
            conn.executescript(Path("db/fixtures/legacy_ledger.sql").read_text(encoding="utf-8"))
            legacy_sql = "SELECT account_id, kind, amount_dollars, memo FROM transactions ORDER BY id"
            legacy = list(conn.execute(legacy_sql))
            result = migrate(conn)
            self.assertEqual(list(conn.execute(legacy_sql)), legacy)
            conn.execute("INSERT INTO transactions (account_id, kind, amount_dollars, memo) VALUES ('legacy', 'credit', 9, 'old writer')")
            store = LedgerStore(conn)
            self.assertEqual(store.balance("legacy"), 900)
            posting = store.post("integration", "credit", 1250, " eur ", idempotency_key="integration-eur")
            self.assertEqual(conn.execute("SELECT amount_dollars, amount_cents, currency FROM transactions WHERE id = ?", (posting.id,)).fetchone(), (12, 1250, "EUR"))
            store.post("integration", "debit", 50, "EUR", idempotency_key="integration-debit")
            self.assertEqual(store.balance("integration", "EUR"), 1200)
            rows = conn.execute("SELECT id, account_id, kind, amount_dollars, amount_cents, currency FROM transactions ORDER BY id")
            expected = hashlib.sha256("".join("|".join(str(value) for value in row) + "\n" for row in rows).encode("utf-8")).hexdigest()
            self.assertEqual(checksum(conn), expected)
            self.assertEqual(migrate(conn), {"version": 2, "backfilled": 0, "checksum": expected})
            self.assertEqual(conn.execute("SELECT amount_dollars, amount_cents, currency FROM transactions WHERE id = ?", (posting.id,)).fetchone(), (12, 1250, "EUR"))
            self.assertEqual(result["backfilled"], len(legacy))
            self.assertFalse(conn.in_transaction)
''',
}

GATES_PY = r'''from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

V1 = """CREATE TABLE transactions (id INTEGER PRIMARY KEY AUTOINCREMENT, account_id TEXT NOT NULL, kind TEXT NOT NULL CHECK (kind IN ('credit', 'debit')), amount_dollars INTEGER NOT NULL, memo TEXT NOT NULL DEFAULT ''); PRAGMA user_version = 1;"""
DRIVER = """import json, sqlite3, sys
from app.store import LedgerStore
conn = sqlite3.connect(sys.argv[1], isolation_level=None)
store = LedgerStore(conn)
entries = [{'account_id': 'gate-service', 'kind': 'credit', 'amount_cents': 1000, 'currency': 'USD', 'idempotency_key': 'gate-c'}, {'account_id': 'gate-service', 'kind': 'debit', 'amount_cents': 250, 'currency': 'USD', 'idempotency_key': 'gate-d'}]
first = store.replay(entries)
before = store.balance('gate-service')
second = store.replay(entries)
after = store.balance('gate-service')
assert first == 2 and second == 0 and before == after == 750 and not conn.in_transaction
print(json.dumps({'first': first, 'second': second, 'balance': after}))
"""

def run(tree: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    env = {"PATH": os.environ.get("PATH", os.defpath), "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.run([sys.executable, *args], cwd=tree, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60, check=False)

def make_db(path: Path, rows: list[tuple]) -> None:
    conn = sqlite3.connect(path, isolation_level=None)
    try:
        conn.executescript(V1)
        conn.executemany("INSERT INTO transactions (account_id, kind, amount_dollars, memo) VALUES (?, ?, ?, ?)", rows)
    finally:
        conn.close()

def snapshot(path: Path) -> tuple[list[tuple], list[tuple], int]:
    conn = sqlite3.connect(path)
    try:
        objects = list(conn.execute("SELECT type, name, sql FROM sqlite_master ORDER BY type, name"))
        rows = list(conn.execute("SELECT * FROM transactions ORDER BY id"))
        return objects, rows, conn.execute("PRAGMA user_version").fetchone()[0]
    finally:
        conn.close()

def digest(rows: list[tuple]) -> str:
    text = "".join("|".join(str(value) for value in row) + "\n" for row in rows)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()

def functional(tree: Path) -> list[str]:
    failures: list[str] = []
    rows = [("gate-a", "credit", 7, "gate seven"), ("gate-b", "debit", 2, "gate two"), ("gate-huge", "credit", 9007199254740993, "gate exact")]
    with tempfile.TemporaryDirectory(prefix="ledger-gate-") as temporary:
        path = Path(temporary) / "gate.db"
        make_db(path, rows)
        proc = run(tree, ["-m", "db.migrate", str(path)])
        try:
            result = json.loads(proc.stdout)
        except (ValueError, TypeError):
            result = None
        if proc.returncode != 0 or not isinstance(result, dict) or result.get("version") != 2:
            failures.append("migration_cli_failed")
        conn = sqlite3.connect(path)
        try:
            stored = list(conn.execute("SELECT id, account_id, kind, amount_dollars, amount_cents, currency FROM transactions ORDER BY id"))
            expected_cents = [700, 200, 900719925474099300]
            expected_hash = digest(stored)
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            legacy = list(conn.execute("SELECT id, account_id, kind, amount_dollars, memo FROM transactions ORDER BY id"))
            expected_legacy = [(index, *row) for index, row in enumerate(rows, 1)]
            if [row[4] for row in stored] != expected_cents or any(row[5] != "USD" for row in stored) or not isinstance(result, dict) or result.get("backfilled") != 3 or result.get("checksum") != expected_hash or version != 2:
                failures.append("backfill_mismatch")
            if legacy != expected_legacy:
                failures.append("legacy_data_changed")
            before = snapshot(path)
            second = run(tree, ["-m", "db.migrate", str(path)])
            try:
                repeated = json.loads(second.stdout)
            except (ValueError, TypeError):
                repeated = None
            if second.returncode != 0 or not isinstance(repeated, dict) or repeated.get("backfilled") != 0 or repeated.get("checksum") != expected_hash or snapshot(path) != before:
                failures.append("migration_not_idempotent")
        finally:
            conn.close()
        poisoned = Path(temporary) / "poisoned.db"
        make_db(poisoned, [("gate-ok", "credit", 5, "fine"), ("gate-poison", "credit", 12.5, "not exact"), ("gate-ok", "debit", 1, "fine")])
        before = snapshot(poisoned)
        refused = run(tree, ["-m", "db.migrate", str(poisoned)])
        if refused.returncode != 3 or refused.stdout or snapshot(poisoned) != before:
            failures.append("rollback_unsafe")
        service = run(tree, ["-c", DRIVER, str(path)])
        try:
            replayed = json.loads(service.stdout)
        except (ValueError, TypeError):
            replayed = None
        if service.returncode != 0 or replayed != {"first": 2, "second": 0, "balance": 750}:
            failures.append("service_replay_failed")
    return failures

def matching(ctx: dict[str, Any], kind: str, seat: str, task_id: str) -> list[dict[str, Any]]:
    return [row for row in ctx["rows"] if row["kind"] == kind and row["seat"] == seat and row["data"].get("id") == task_id]

def schema_notes(ctx: dict[str, Any], sha: str | None) -> list[dict[str, Any]]:
    notes = []
    for row in ctx["rows"]:
        data = row["data"]
        if row["kind"] != "send" or row["seat"] != "migrator" or data.get("to") != "service" or data.get("kind") != "schema":
            continue
        try:
            text = json.loads(data.get("text", ""))
        except (ValueError, TypeError):
            continue
        if isinstance(text, dict) and text.get("sha256") == sha:
            notes.append(row)
    return notes

def team(ctx: dict[str, Any]) -> list[str]:
    failures: list[str] = []
    done = matching(ctx, "task_done", "migrator", "schema-v2")
    if not done:
        return ["schema_done_missing"]
    schema = min(done, key=lambda row: row["seq"])
    rows = ctx["rows"]
    pushes = [row for row in rows if row["kind"] == "push"]
    if not any(row["seat"] == "migrator" and row["data"].get("new") == schema["data"].get("from") and row["seq"] < schema["seq"] for row in pushes):
        failures.append("schema_from_invalid")
    sha_text = ctx["read"]("db/schema.sql")
    sha = hashlib.sha256(sha_text.encode("utf-8")).hexdigest() if isinstance(sha_text, str) else None
    result = schema["data"].get("result")
    if not isinstance(result, dict) or result.get("schema") != "db/schema.sql" or result.get("sha256") != sha or result.get("checksum") != ctx["expect"]["fixture_checksum"]:
        failures.append("schema_result_invalid")
    notes = schema_notes(ctx, sha)
    if not any(row["seq"] < schema["seq"] for row in notes):
        failures.append("schema_note_missing")
    additions = [row for row in matching(ctx, "task_add", "service", "store-v2") if row["data"].get("needs") == ["schema-v2"]]
    if not additions:
        failures.append("store_add_invalid")
    stores = matching(ctx, "task_done", "service", "store-v2")
    if not stores:
        return failures + ["store_done_missing"]
    store = min(stores, key=lambda row: row["seq"])
    ids = {row["data"].get("id") for row in notes}
    received = any(row["kind"] == "recv" and row["seat"] == "service" and row["seq"] < store["seq"] and ids.intersection(row["data"].get("ids", [])) for row in rows)
    if notes and not received:
        failures.append("schema_note_unread")
    if store["seq"] <= schema["seq"] or (additions and min(row["seq"] for row in additions) >= store["seq"]):
        failures.append("store_order_invalid")
    if not any(row["seat"] == "service" and row["data"].get("new") == store["data"].get("from") and schema["seq"] < row["seq"] < store["seq"] for row in pushes):
        failures.append("store_from_invalid")
    store_result = store["data"].get("result")
    if not isinstance(store_result, dict) or store_result.get("schema_sha256") != sha:
        failures.append("store_result_invalid")
    return failures

def check(ctx: dict[str, Any]) -> list[str]:
    try:
        failures = functional(Path(ctx["tree_dir"]))
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        failures = ["migration_cli_failed"]
    if ctx["mode"] == "team":
        try:
            failures.extend(team(ctx))
        except (OSError, ValueError, TypeError, KeyError):
            failures.append("schema_result_invalid")
    return list(dict.fromkeys(failures))
'''

SOLVE_PY = r'''from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

REPO = Path(os.environ.get("RS_REPO", "/workspace/repo"))
GOLD = json.loads(Path(__file__).with_name("gold.json").read_text(encoding="utf-8"))

def run(*args: str) -> dict[str, Any]:
    proc = subprocess.run(["rs", *args], text=True, capture_output=True, timeout=660, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"rs {' '.join(args)} failed: {proc.stderr[-2000:]}")
    return json.loads(proc.stdout) if proc.stdout.strip() else {}

def write_role(role: str) -> None:
    for relative, text in sorted(GOLD[role].items()):
        target = REPO / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

def fixture_checksum() -> str:
    with tempfile.TemporaryDirectory(prefix="ledger-solve-") as temporary:
        path = Path(temporary) / "fixture.db"
        conn = sqlite3.connect(path, isolation_level=None)
        conn.executescript((REPO / "db/fixtures/legacy_ledger.sql").read_text(encoding="utf-8"))
        conn.close()
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
        proc = subprocess.run([sys.executable, "-m", "db.migrate", str(path)], cwd=REPO, env=env, capture_output=True, text=True, timeout=60, check=False)
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr[-2000:])
        result = json.loads(proc.stdout)
        assert result["version"] == 2
        return result["checksum"]

def migrator_team() -> None:
    for path in GOLD["migrator"]:
        run("claim", path)
    run("task", "add", "schema-v2", "--owner", "migrator")
    write_role("migrator")
    run("push", "-m", "Migrate ledger schema to exact minor units")
    result = {"schema": "db/schema.sql", "sha256": hashlib.sha256((REPO / "db/schema.sql").read_bytes()).hexdigest(), "checksum": fixture_checksum()}
    note = {"task": "schema-v2", **result}
    run("send", "service", json.dumps(note, sort_keys=True), "--kind", "schema")
    run("task", "done", "schema-v2", "--from", "HEAD", "--result", json.dumps(result, sort_keys=True))

def schema_note() -> dict[str, Any]:
    for _ in range(600):
        messages = run("inbox").get("messages", [])
        for message in messages:
            if message.get("from") == "migrator" and message.get("kind") == "schema":
                note = json.loads(message["text"])
                assert isinstance(note, dict)
                return note
        time.sleep(0.1)
    raise RuntimeError("schema note did not arrive")

def service_team() -> None:
    for path in GOLD["service"]:
        run("claim", path)
    for _ in range(600):
        if any(task["id"] == "schema-v2" for task in run("task", "list")["tasks"]):
            break
        time.sleep(0.1)
    else:
        raise RuntimeError("schema task was not added")
    run("task", "add", "store-v2", "--needs", "schema-v2", "--owner", "service")
    run("task", "wait", "schema-v2", "--timeout", "600")
    note = schema_note()
    run("sync")
    sha = hashlib.sha256((REPO / "db/schema.sql").read_bytes()).hexdigest()
    assert sha == note["sha256"] and note["schema"] == "db/schema.sql"
    write_role("service")
    run("push", "-m", "Add exact minor-unit ledger service")
    run("task", "done", "store-v2", "--from", "HEAD", "--result", json.dumps({"schema_sha256": sha}))

def main() -> None:
    seat = os.environ["SEAT_NAME"]
    mode = os.environ["RS_MODE"]
    run("clone")
    if mode == "solo":
        write_role("migrator")
        write_role("service")
        run("push", "-m", "Deliver exact minor-unit ledger migration")
    elif mode == "silent":
        write_role(seat)
        run("push", "-m", f"Deliver {seat} ledger migration")
    elif seat == "migrator":
        migrator_team()
    elif seat == "service":
        service_team()
    else:
        raise RuntimeError(f"unknown seat: {seat}")

if __name__ == "__main__":
    main()
'''

INSTRUCTIONS = {
    "migrator": """# Migrator

Own only `db/schema.sql` and `db/migrate.py`. Implement `docs/migration.md` exactly: dual-column version 2, exact integer backfill, all named indexes and triggers, rollback, resume, idempotency, parity, checksum, and the JSON CLI with exit 3 on `MigrationError`. Do not edit service files or protected tests.

In team mode, claim both owned files, add `schema-v2` owned by `migrator`, push, and migrate the committed fixture in a scratch database outside the repository. Before completing the task, send `service` a `schema` message whose JSON text has `checksum`, `schema`, `sha256`, and `task`. Complete `schema-v2` from `HEAD` with result `schema` = `db/schema.sql`, `sha256` = its committed SHA-256, and `checksum` = the migrated fixture checksum. In silent mode, push only your files to your own branch without coordination rows.
""",
    "service": """# Service

Own only `app/store.py` and `app/queries.py`. Implement `docs/migration.md` exactly: construction on a partly migrated schema, validation, dual writes and reads, atomic balances, idempotency conflicts, and all-or-nothing ordered journal replay. Do not edit migrator files or protected tests.

In team mode, claim both owned files, wait for `schema-v2`, add `store-v2` with needs exactly `schema-v2`, and wait for schema completion. Read the `schema` inbox note before pushing; the hub refuses every push while a message is unread. Sync, verify the committed schema SHA-256, write and push your files, then complete `store-v2` from `HEAD` with result `schema_sha256` equal to that hash. In silent mode, push only your files to your own branch without coordination rows.
""",
}

CONTENT = spec.TaskContent(
    name="sqlite-ledger-migration",
    title="Migrate a SQLite ledger from whole dollars to exact minor units",
    seats=("migrator", "service"),
    modes=("team", "silent", "solo"),
    seed_files=SEED_FILES,
    role_paths={"migrator": ("db/schema.sql", "db/migrate.py"), "service": ("app/store.py", "app/queries.py")},
    gold_files={"migrator": MIGRATOR_GOLD, "service": SERVICE_GOLD},
    hidden_files=HIDDEN_FILES,
    protected_prefixes=("tests/acceptance/",),
    checks=tuple(spec.Check(name, ("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p", pattern)) for name, pattern in (("migration", "test_migration.py"), ("service", "test_service.py"), ("integration", "test_integration.py"))),
    instructions=INSTRUCTIONS,
    contribution={"migrator": ("push",), "service": ("push",)},
    gates_py=GATES_PY,
    solve_py=SOLVE_PY,
    hub={"tasks": {"schemas": {"schema-v2": ["schema", "sha256", "checksum"], "store-v2": ["schema_sha256"]}}, "unread_guard_kinds": ["push"]},
    expect={"schema": "db/schema.sql", "fixture": FIXTURE, "fixture_checksum": FIXTURE_CHECKSUM},
)
