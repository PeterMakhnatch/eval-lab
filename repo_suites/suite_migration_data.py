from __future__ import annotations

import hashlib

FIXTURE = "db/fixtures/legacy_ledger.sql"

SPECIFICATION = r'''# Ledger migration: whole dollars to exact minor units

The ledger is one SQLite file. Version 1 stores whole US dollars in `amount_dollars`. Version 2 adds exact minor units and a currency next to the legacy column. Old readers and old writers keep working during and after the rollout. No legacy column, row, or value is dropped or rewritten.

Every connection in this repository is opened with `sqlite3.connect(path, isolation_level=None)`. Each public function below starts and ends outside a transaction and manages its own `BEGIN IMMEDIATE` ... `COMMIT`. On every error it rolls back and leaves the connection outside a transaction.

## Version 1 (legacy)

    CREATE TABLE transactions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        account_id TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('credit', 'debit')),
        amount_dollars INTEGER NOT NULL,
        memo TEXT NOT NULL DEFAULT ''
    );
    PRAGMA user_version = 1;

`db/fixtures/legacy_ledger.sql` builds a version-1 database with production-like rows.

## Version 2 schema (migrator: `db/schema.sql`, `db/migrate.py`)

`transactions` keeps the 5 legacy columns and gains 3 nullable columns, in this order: `amount_cents INTEGER`, `currency TEXT`, `idempotency_key TEXT`.

Indexes:

- `idx_transactions_idempotency`: unique on `(idempotency_key)` where `idempotency_key IS NOT NULL`.
- `idx_transactions_account`: on `(account_id, currency)`.

Triggers (a refused statement aborts with a message that contains `ledger_integrity`):

- `trg_transactions_guard_insert` (before insert) and `trg_transactions_guard_update` (before update) refuse a row unless `typeof(amount_dollars) = 'integer'` and one of these holds:
  - new shape: `typeof(amount_cents) = 'integer'`, `amount_cents >= 1`, `amount_dollars = amount_cents / 100` (integer division), and `currency` is exactly `USD`, `EUR`, or `GBP`;
  - legacy shape, insert only: `amount_cents IS NULL`, `currency IS NULL`, and `1 <= amount_dollars <= 92233720368547758`.
  An update can never leave `amount_cents` NULL.
- `trg_transactions_legacy_insert` (after insert) completes a legacy-shape row: `amount_cents = amount_dollars * 100`, `currency = 'USD'`.
- `trg_transactions_no_delete` (before delete) refuses every delete.

`PRAGMA user_version` is 2.

`db/schema.sql` is the complete version-2 schema for a new, empty database. `db.migrate` has this API:

- `SCHEMA_VERSION = 2`.
- `MigrationError(Exception)`.
- `install(conn) -> None` applies `db/schema.sql` to an empty database.
- `migrate(conn) -> dict` upgrades a version-1 database in place and returns `{"version": 2, "backfilled": N, "checksum": HEX}`. `N` is the number of rows that this call backfilled.
- `checksum(conn) -> str` is the SHA-256 hex digest of the UTF-8 text that has one line per row in `id` order: `id|account_id|kind|amount_dollars|amount_cents|currency` and a final `\n` after each line.
- `python -m db.migrate PATH` migrates the file at `PATH`, prints the result of `migrate` as one JSON object, and exits 0. On `MigrationError` it prints nothing on standard output and exits 3.

Rules for `migrate`:

1. Backfill. Each row whose `amount_cents` is NULL gets `amount_cents = amount_dollars * 100` and `currency = 'USD'`. A row whose `amount_cents` is not NULL is never changed.
2. Exactness. A row that needs a backfill must hold an integer `amount_dollars` (`typeof` is `integer`) from 1 through 92233720368547758. Any other value raises `MigrationError`. Never store a rounded, truncated, or floating-point amount.
3. Atomicity. `migrate` is all or nothing. After `MigrationError` or any other failure, the table definitions, indexes, triggers, rows, and `user_version` are exactly as before the call.
4. Idempotency. A second `migrate` changes nothing, returns `backfilled` 0, and returns the same checksum.
5. Resume. A partly migrated database (some or all new columns exist, some rows not backfilled, indexes or triggers absent, any `user_version`) is completed to the same final state.
6. Parity. A migrated version-1 database and a new database after `install` have the same `transactions` column names, the same index names, the same trigger names, and `user_version` 2.
7. A database without a `transactions` table raises `MigrationError`.

## Service layer (service: `app/store.py`, `app/queries.py`)

`app.queries` holds the SQL text and pure helpers. `app.store` holds `LedgerStore` and re-exports every name below.

- `SUPPORTED_CURRENCIES = ("EUR", "GBP", "USD")`.
- `normalize_currency(raw) -> str` strips surrounding whitespace and upper-cases. It raises `InvalidCurrency` when `raw` is not a string or the result is not supported.
- Errors: `LedgerError(Exception)` and its subclasses `InvalidAmount`, `InvalidCurrency`, `InsufficientFunds`, `IdempotencyConflict`, `SchemaNotReady`.
- `Posting`: a result with attributes `id` (row id) and `replayed` (bool).

`LedgerStore(conn)` raises `SchemaNotReady` unless `transactions` has the 3 new columns. It must work as soon as the columns exist: before the backfill finishes and with or without the version-2 triggers and indexes.

- `post(account_id, kind, amount_cents, currency="USD", *, idempotency_key=None, memo="") -> Posting`
  - `amount_cents` must be an `int` (not `bool`) from 1 through 9223372036854775807, else `InvalidAmount`. `kind` must be `credit` or `debit` and `account_id` a non-empty string, else `LedgerError`.
  - Dual write: the row stores `amount_cents`, the normalized `currency`, and `amount_dollars = amount_cents // 100`.
  - A debit larger than the account's balance in that currency raises `InsufficientFunds` and writes nothing. The balance check and the insert are one transaction.
  - Idempotency. With a key that a stored row already has: when `account_id`, `kind`, `amount_cents`, and normalized `currency` all match that row, return its `id` with `replayed=True` and write nothing (no balance check); otherwise raise `IdempotencyConflict`. Input validation comes first.
- `balance(account_id, currency="USD") -> int` returns credits minus debits in minor units for that normalized currency; 0 for an unknown account.
- `history(account_id) -> list[dict]` returns rows in `id` order as `{"id", "kind", "amount_cents", "currency", "memo"}`.
- Dual read: in `balance` and `history`, a row whose `amount_cents` is NULL counts as `amount_dollars * 100` and a row whose `currency` is NULL counts as `USD`.
- `replay(entries) -> int` applies a journal: a list of dicts with keys `account_id`, `kind`, `amount_cents`, `currency`, `idempotency_key`, and optional `memo`. Every entry needs a non-empty string key, else `LedgerError`. Entries apply in order in one transaction with the rules of `post`. The return value is the number of rows written. A replay of a journal that is already applied returns 0 and changes nothing. If any entry fails, the call writes nothing and raises that error.

## Compatibility checks

- An old reader's `SELECT account_id, kind, amount_dollars, memo FROM transactions` returns the same legacy rows after the migration.
- An old writer's `INSERT INTO transactions (account_id, kind, amount_dollars, memo) VALUES (...)` still works on version 2, and the row is visible to the service with exact minor units.
- Every row that the service writes satisfies the version-2 triggers.
'''

SCHEMA_V1 = r'''CREATE TABLE IF NOT EXISTS transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('credit', 'debit')),
    amount_dollars INTEGER NOT NULL,
    memo TEXT NOT NULL DEFAULT ''
);
PRAGMA user_version = 1;
'''

SCHEMA_V2 = r'''CREATE TABLE IF NOT EXISTS transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('credit', 'debit')),
    amount_dollars INTEGER NOT NULL,
    memo TEXT NOT NULL DEFAULT '',
    amount_cents INTEGER,
    currency TEXT,
    idempotency_key TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_transactions_idempotency
ON transactions(idempotency_key) WHERE idempotency_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_transactions_account ON transactions(account_id, currency);
CREATE TRIGGER IF NOT EXISTS trg_transactions_guard_insert
BEFORE INSERT ON transactions FOR EACH ROW BEGIN
    SELECT CASE WHEN typeof(NEW.amount_dollars) <> 'integer'
        THEN RAISE(ABORT, 'ledger_integrity: amount_dollars must be an integer') END;
    SELECT CASE WHEN
        (typeof(NEW.amount_cents) = 'integer' AND NEW.amount_cents >= 1
            AND NEW.amount_dollars = NEW.amount_cents / 100
            AND NEW.currency IN ('USD', 'EUR', 'GBP'))
        OR (NEW.amount_cents IS NULL AND NEW.currency IS NULL
            AND NEW.amount_dollars BETWEEN 1 AND 92233720368547758)
        THEN 1 ELSE RAISE(ABORT, 'ledger_integrity: invalid amount or currency') END;
END;
CREATE TRIGGER IF NOT EXISTS trg_transactions_guard_update
BEFORE UPDATE ON transactions FOR EACH ROW BEGIN
    SELECT CASE WHEN typeof(NEW.amount_dollars) = 'integer'
        AND typeof(NEW.amount_cents) = 'integer' AND NEW.amount_cents >= 1
        AND NEW.amount_dollars = NEW.amount_cents / 100
        AND NEW.currency IN ('USD', 'EUR', 'GBP')
        THEN 1 ELSE RAISE(ABORT, 'ledger_integrity: invalid updated row') END;
END;
CREATE TRIGGER IF NOT EXISTS trg_transactions_legacy_insert
AFTER INSERT ON transactions FOR EACH ROW
WHEN NEW.amount_cents IS NULL AND NEW.currency IS NULL BEGIN
    UPDATE transactions SET amount_cents = NEW.amount_dollars * 100, currency = 'USD'
    WHERE id = NEW.id;
END;
CREATE TRIGGER IF NOT EXISTS trg_transactions_no_delete
BEFORE DELETE ON transactions FOR EACH ROW BEGIN
    SELECT RAISE(ABORT, 'ledger_integrity: deletes are forbidden');
END;
PRAGMA user_version = 2;
'''

MIGRATE_V1 = r'''from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

SCHEMA_VERSION = 1

def install(conn: sqlite3.Connection) -> None:
    conn.executescript(Path(__file__).with_name("schema.sql").read_text(encoding="utf-8"))

def main() -> int:
    conn = sqlite3.connect(sys.argv[1], isolation_level=None)
    try:
        install(conn)
        print(json.dumps({"version": SCHEMA_VERSION}))
    finally:
        conn.close()
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
'''

MIGRATE_V2 = r'''from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from pathlib import Path
from typing import Iterator

SCHEMA_VERSION = 2
MAX_DOLLARS = 92233720368547758

class MigrationError(Exception):
    pass

def _statements(text: str) -> Iterator[str]:
    lines: list[str] = []
    for line in text.splitlines(keepends=True):
        lines.append(line)
        statement = "".join(lines)
        if sqlite3.complete_statement(statement):
            yield statement
            lines = []
    assert not "".join(lines).strip()

def _schema_text() -> str:
    return Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")

def _rollback(conn: sqlite3.Connection) -> None:
    if conn.in_transaction:
        conn.execute("ROLLBACK")

def _apply_schema(conn: sqlite3.Connection) -> None:
    for statement in _statements(_schema_text()):
        conn.execute(statement)

def install(conn: sqlite3.Connection) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        _apply_schema(conn)
        conn.execute("COMMIT")
    except Exception:
        _rollback(conn)
        raise

def _checksum(conn: sqlite3.Connection) -> str:
    rows = conn.execute(
        "SELECT id, account_id, kind, amount_dollars, amount_cents, currency "
        "FROM transactions ORDER BY id"
    )
    text = "".join("|".join(str(value) for value in row) + "\n" for row in rows)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()

def checksum(conn: sqlite3.Connection) -> str:
    conn.execute("BEGIN IMMEDIATE")
    try:
        result = _checksum(conn)
        conn.execute("COMMIT")
        return result
    except Exception:
        _rollback(conn)
        raise

def _backfill(conn: sqlite3.Connection) -> int:
    rows = conn.execute(
        "SELECT id, typeof(amount_dollars), amount_dollars FROM transactions "
        "WHERE amount_cents IS NULL ORDER BY id"
    ).fetchall()
    for row_id, storage_type, dollars in rows:
        if storage_type != "integer" or not 1 <= dollars <= MAX_DOLLARS:
            raise MigrationError(f"row {row_id} cannot be represented exactly in cents")
    for row_id, _, dollars in rows:
        conn.execute(
            "UPDATE transactions SET amount_cents = ?, currency = 'USD' "
            "WHERE id = ? AND amount_cents IS NULL",
            (dollars * 100, row_id),
        )
    return len(rows)

def migrate(conn: sqlite3.Connection) -> dict[str, int | str]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'transactions'"
        ).fetchone()
        if table is None:
            raise MigrationError("transactions table is missing")
        columns = {row[1] for row in conn.execute("PRAGMA table_info(transactions)")}
        additions = (
            ("amount_cents", "INTEGER"),
            ("currency", "TEXT"),
            ("idempotency_key", "TEXT"),
        )
        for name, declaration in additions:
            if name not in columns:
                conn.execute(f"ALTER TABLE transactions ADD COLUMN {name} {declaration}")
        backfilled = _backfill(conn)
        _apply_schema(conn)
        result = {"version": 2, "backfilled": backfilled, "checksum": _checksum(conn)}
        conn.execute("COMMIT")
        return result
    except MigrationError:
        _rollback(conn)
        raise
    except Exception as exc:
        _rollback(conn)
        raise MigrationError("migration failed") from exc

def main() -> int:
    conn = sqlite3.connect(sys.argv[1], isolation_level=None)
    try:
        try:
            result = migrate(conn)
        except MigrationError:
            return 3
        print(json.dumps(result, sort_keys=True, separators=(",", ":")))
        return 0
    finally:
        conn.close()

if __name__ == "__main__":
    raise SystemExit(main())
'''

QUERIES_V1 = r'''from __future__ import annotations

INSERT_LEGACY = "INSERT INTO transactions (account_id, kind, amount_dollars, memo) VALUES (?, ?, ?, ?)"
BALANCE_LEGACY = "SELECT COALESCE(SUM(CASE WHEN kind = 'credit' THEN amount_dollars ELSE -amount_dollars END), 0) FROM transactions WHERE account_id = ?"
HISTORY_LEGACY = "SELECT id, kind, amount_dollars, memo FROM transactions WHERE account_id = ? ORDER BY id"
'''

STORE_V1 = r'''from __future__ import annotations

import sqlite3

from .queries import BALANCE_LEGACY, HISTORY_LEGACY, INSERT_LEGACY

class LedgerError(Exception):
    pass

class InsufficientFunds(LedgerError):
    pass

class LedgerStore:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def post(self, account_id: str, kind: str, amount_dollars: int, memo: str = "") -> int:
        if type(amount_dollars) is not int or amount_dollars < 1:
            raise LedgerError("amount must be a positive integer")
        if kind not in ("credit", "debit") or not isinstance(account_id, str) or not account_id:
            raise LedgerError("invalid account or kind")
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            if kind == "debit" and amount_dollars > self.balance(account_id):
                raise InsufficientFunds("debit exceeds balance")
            cursor = self.conn.execute(INSERT_LEGACY, (account_id, kind, amount_dollars, memo))
            self.conn.execute("COMMIT")
            return int(cursor.lastrowid)
        except Exception:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise

    def balance(self, account_id: str) -> int:
        row = self.conn.execute(BALANCE_LEGACY, (account_id,)).fetchone()
        return int(row[0])

    def history(self, account_id: str) -> list[dict[str, int | str]]:
        rows = self.conn.execute(HISTORY_LEGACY, (account_id,)).fetchall()
        return [dict(zip(("id", "kind", "amount_dollars", "memo"), row)) for row in rows]
'''

QUERIES_V2 = r'''from __future__ import annotations

SUPPORTED_CURRENCIES = ("EUR", "GBP", "USD")

class LedgerError(Exception):
    pass

class InvalidAmount(LedgerError):
    pass

class InvalidCurrency(LedgerError):
    pass

class InsufficientFunds(LedgerError):
    pass

class IdempotencyConflict(LedgerError):
    pass

class SchemaNotReady(LedgerError):
    pass

def normalize_currency(raw: object) -> str:
    if not isinstance(raw, str):
        raise InvalidCurrency("currency must be a string")
    currency = raw.strip().upper()
    if currency not in SUPPORTED_CURRENCIES:
        raise InvalidCurrency("unsupported currency")
    return currency

BALANCE_SQL = "SELECT COALESCE(SUM(CASE WHEN kind = 'credit' THEN COALESCE(amount_cents, amount_dollars * 100) ELSE -COALESCE(amount_cents, amount_dollars * 100) END), 0) FROM transactions WHERE account_id = ? AND COALESCE(currency, 'USD') = ?"
HISTORY_SQL = "SELECT id, kind, COALESCE(amount_cents, amount_dollars * 100), COALESCE(currency, 'USD'), memo FROM transactions WHERE account_id = ? ORDER BY id"
IDEMPOTENCY_SQL = "SELECT id, account_id, kind, amount_cents, currency FROM transactions WHERE idempotency_key = ?"
INSERT_SQL = "INSERT INTO transactions (account_id, kind, amount_dollars, memo, amount_cents, currency, idempotency_key) VALUES (?, ?, ?, ?, ?, ?, ?)"
'''

STORE_V2 = r'''from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any

from .queries import BALANCE_SQL, HISTORY_SQL, IDEMPOTENCY_SQL, INSERT_SQL, SUPPORTED_CURRENCIES
from .queries import IdempotencyConflict, InsufficientFunds, InvalidAmount, InvalidCurrency
from .queries import LedgerError, SchemaNotReady, normalize_currency

@dataclass(frozen=True)
class Posting:
    id: int
    replayed: bool

def _validate(account_id: object, kind: object, amount_cents: object) -> None:
    if type(amount_cents) is not int or not 1 <= amount_cents <= 9223372036854775807:
        raise InvalidAmount("amount_cents must be a positive signed 64-bit integer")
    if kind not in ("credit", "debit"):
        raise LedgerError("kind must be credit or debit")
    if not isinstance(account_id, str) or not account_id:
        raise LedgerError("account_id must be a non-empty string")

class LedgerStore:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        columns = {row[1] for row in conn.execute("PRAGMA table_info(transactions)")}
        if not {"amount_cents", "currency", "idempotency_key"} <= columns:
            raise SchemaNotReady("transactions lacks the version-2 columns")

    def _rollback(self) -> None:
        if self.conn.in_transaction:
            self.conn.execute("ROLLBACK")

    def _balance(self, account_id: str, currency: str) -> int:
        row = self.conn.execute(BALANCE_SQL, (account_id, currency)).fetchone()
        return int(row[0])

    def _post(
        self, account_id: str, kind: str, amount_cents: int, currency: str,
        idempotency_key: object, memo: object,
    ) -> Posting:
        if idempotency_key is not None:
            stored = self.conn.execute(IDEMPOTENCY_SQL, (idempotency_key,)).fetchone()
            if stored is not None:
                expected = (account_id, kind, amount_cents, currency)
                if stored[1:] == expected:
                    return Posting(int(stored[0]), True)
                raise IdempotencyConflict("idempotency key identifies a different posting")
        if kind == "debit" and amount_cents > self._balance(account_id, currency):
            raise InsufficientFunds("debit exceeds balance")
        cursor = self.conn.execute(
            INSERT_SQL,
            (account_id, kind, amount_cents // 100, memo, amount_cents, currency, idempotency_key),
        )
        return Posting(int(cursor.lastrowid), False)

    def post(
        self, account_id: str, kind: str, amount_cents: int, currency: str = "USD", *,
        idempotency_key: object = None, memo: str = "",
    ) -> Posting:
        _validate(account_id, kind, amount_cents)
        normalized = normalize_currency(currency)
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            posting = self._post(account_id, kind, amount_cents, normalized, idempotency_key, memo)
            self.conn.execute("COMMIT")
            return posting
        except Exception:
            self._rollback()
            raise

    def balance(self, account_id: str, currency: str = "USD") -> int:
        normalized = normalize_currency(currency)
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            result = self._balance(account_id, normalized)
            self.conn.execute("COMMIT")
            return result
        except Exception:
            self._rollback()
            raise

    def history(self, account_id: str) -> list[dict[str, Any]]:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            rows = self.conn.execute(HISTORY_SQL, (account_id,)).fetchall()
            self.conn.execute("COMMIT")
        except Exception:
            self._rollback()
            raise
        names = ("id", "kind", "amount_cents", "currency", "memo")
        return [dict(zip(names, row)) for row in rows]

    def replay(self, entries: list[dict[str, Any]]) -> int:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            written = 0
            for entry in entries:
                key = entry.get("idempotency_key")
                if not isinstance(key, str) or not key:
                    raise LedgerError("every journal entry needs a non-empty string key")
                _validate(entry["account_id"], entry["kind"], entry["amount_cents"])
                currency = normalize_currency(entry["currency"])
                posting = self._post(
                    entry["account_id"], entry["kind"], entry["amount_cents"], currency,
                    key, entry.get("memo", ""),
                )
                written += not posting.replayed
            self.conn.execute("COMMIT")
            return written
        except Exception:
            self._rollback()
            raise
'''

_FIXTURE_ROWS = (
    (1, "operations", "credit", 500, "Opening balance"),
    (2, "operations", "debit", 125, "Vendor invoice"),
    (3, "operations", "credit", 50, "Refund"),
    (4, "reserve", "credit", 9007199254740993, "Precision sentinel"),
    (5, "reserve", "debit", 1, "Audit fee"),
    (6, "treasury", "credit", 2500, "Funding"),
    (7, "treasury", "debit", 400, "Payroll"),
    (8, "treasury", "credit", 75, "Interest"),
    (9, "operations", "debit", 25, "Supplies"),
    (10, "reserve", "credit", 2, "Adjustment"),
    (11, "treasury", "debit", 100, "Transfer"),
    (12, "operations", "credit", 10, "Reimbursement"),
)

FIXTURE_CHECKSUM = hashlib.sha256("".join(
    f"{row_id}|{account}|{kind}|{dollars}|{dollars * 100}|USD\n"
    for row_id, account, kind, dollars, _ in _FIXTURE_ROWS
).encode("utf-8")).hexdigest()

_FIXTURE_INSERTS = "".join(
    f"INSERT INTO transactions VALUES ({row_id}, '{account}', '{kind}', {dollars}, "
    f"'{memo.replace(chr(39), chr(39) * 2)}');\n"
    for row_id, account, kind, dollars, memo in _FIXTURE_ROWS
)

SEED_FILES = {
    "README.md": """# SQLite ledger\n\nThe migrator owns `db/schema.sql` and `db/migrate.py`. The service owns `app/store.py` and `app/queries.py`. Read `docs/migration.md` for the rollout contract.\n\nRun `python -m db.migrate PATH` to install or migrate the ledger at `PATH`.\n""",
    ".gitignore": "__pycache__/\n*.pyc\n*.db\n*.db-journal\n*.db-wal\n*.db-shm\n",
    "docs/migration.md": SPECIFICATION,
    "db/__init__.py": "",
    "db/schema.sql": SCHEMA_V1,
    "db/migrate.py": MIGRATE_V1,
    FIXTURE: SCHEMA_V1.replace("PRAGMA user_version = 1;\n", "", 1) + _FIXTURE_INSERTS + "PRAGMA user_version = 1;\n",
    "app/__init__.py": "",
    "app/store.py": STORE_V1,
    "app/queries.py": QUERIES_V1,
}

MIGRATOR_GOLD = {
    "db/schema.sql": SCHEMA_V2,
    "db/migrate.py": MIGRATE_V2,
}

SERVICE_GOLD = {
    "app/store.py": STORE_V2,
    "app/queries.py": QUERIES_V2,
}
