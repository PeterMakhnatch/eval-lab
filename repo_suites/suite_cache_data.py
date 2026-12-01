CACHE_SPEC = """# Primary store and read-through cache

This service keeps account labels in a SQLite primary and serves reads from a local LRU cache.
The primary may commit a write between a cache miss and the arrival of its snapshot. A delayed
fill may arrive after an invalidation, even after eviction of the corresponding cache entry.
The problems to fix are primary atomicity, durable versions, and cache coherence under these schedules.

## Inputs and wire protocol

The application uses finite, single-threaded scheduled operations (including a callback during a
snapshot read). It does not require threads, network services, or dependencies outside Python's
standard library. Keys are nonempty `str` objects of Unicode scalar values. Values are `str`
objects of Unicode scalar values (including the empty string) or `None` for deletion. Lone
surrogates are invalid. Batches are nonempty `dict` objects mapping keys to values. Epochs are
`int` objects from 0 through 2**63 - 1. Capacity is an `int` >= 1. Use these exact built-in
types, not subclasses or Booleans. Invalid arguments raise `ValueError` before changing state;
SQLite errors propagate. A snapshot of a never-committed key has epoch 0 and value `None`.
Committed events have strictly positive epochs.

Canonical JSON is `json.dumps(obj, sort_keys=True, separators=(',', ':'), ensure_ascii=False,
allow_nan=False).encode('utf-8')`. SHA-256 digests are lowercase hexadecimal strings.

An event is exactly `{"epoch": epoch, "changes": changes, "sha256": hash}`. Its hash is the
SHA-256 of canonical JSON for `{"epoch": epoch, "changes": changes}` (without the hash field).
There is one global sequence; the first committed epoch is 1, and every successful write consumes
exactly one contiguous epoch regardless of its number of keys. A failed write consumes no epoch.

## Primary API: `store.db.Store(path)`

`path` is a SQLite database path. A new database starts empty. Reopening an existing database
preserves its latest values, versions, global sequence, and complete event history.

- `write(changes) -> dict`: atomically commit the complete batch and append its event in the same
  SQLite transaction. Return that event. A deletion of any key, even a previously absent key,
  persists its new epoch and the tombstone. Writing an unchanged value also advances its epoch.
  If validation, a database write, or the commit fails, neither changes nor event become visible.
- `snapshot(key) -> (epoch, value)`: return the latest pair in one read, or `(0, None)` if the key
  has never been committed. A committed deletion returns its positive epoch and `None`.
- `events(after) -> list[dict]`: return all events strictly after the given epoch in ascending order.
  An offset at or past the last committed epoch returns an empty list. Returned events and batches
  are detached values; mutating them or the original input does not change persistent state.
- `checksum() -> str`: return the checksum defined below.
- `close()`: close the database connection.

## Cache API: `cache.client.Cache(store, cap)`

A fresh cache has no entries or observed versions and has consumed zero events. It must not
scan or read the primary at construction. The store may be a compatible object exposing
`events(after)` and `snapshot(key)`. It must not be needed for checksum calculation.

- `sync()`: consume the events returned by the primary after the last successfully applied event,
  in returned order. Treat each event separately as an atomic operation. If an event fails, keep
  the already-applied prefix but do not advance past the failed event.
- `apply(event)`: validate the complete event (exact fields, types, key/value restrictions, hash,
  and next contiguous global epoch). An invalid, corrupt, out-of-order, gap, or replay event raises
  `ValueError` and changes neither the replay position, fence metadata, LRU, nor counters.
  For each changed key, remember the event's version and value digest without rewinding any
  newer observed version. A newer event invalidates the resident value, if any. After all such
  invalidations, install tombstones at their latest observed versions as negative resident
  entries in sorted key order, touching each inserted entry as most recently used. An event
  older than a key's observed version has no effect on that key. An event
  at the same observed version must match the observed value digest; reject the whole batch if it
  conflicts. An already-resident matching non-null value at that version need not be invalidated.
  Applying a valid event advances the replay position, independently of per-key fences.
- `fill(key, epoch, value) -> bool`: accept a snapshot only when it is not older than the highest
  observed version for the key. Equal epochs must agree on the value. Reject older or equal but
  conflicting fills by returning `False` and incrementing `stale_rejects` once. Rejected fills
  must not change the LRU or metadata. Invalid arguments (including epoch 0 with a non-null
  value) raise `ValueError`, not `False`. Successful fills record the version and digest and
  insert or touch the entry as most recently used. A positive epoch is an observation of a
  committed snapshot, possibly ahead of the currently replayed stream. The version fence must
  survive eviction; later replay of intermediate events must never roll it back.
- `get(key) -> str | None`: synchronize before any lookup. A resident hit touches the entry.
  On a miss, request a snapshot, then synchronize again before accepting the fill. A stale read
  must never replace or be returned in place of a newer observed version. If necessary, retry the
  snapshot (up to 64 attempts); return a newer resident entry if available. If no consistent
  snapshot can be obtained within that bound, raise `RuntimeError`.
- `keys() -> tuple[str, ...]`: resident keys ordered from least to most recently used. Positive and
  negative entries occupy one slot each. Every insertion evicts the least recently used entry
  if necessary to keep the count at most `cap`. Empty strings are values, not cache misses.
- `stale_rejects`: count of rejected stale or conflicting fills, initially 0.
- `checksum() -> str`: checksum of the highest observed committed versions, even if their values
  are not resident. An observed positive snapshot may advance one key ahead of replay. After
  synchronizing to the primary, the cache and primary checksums must agree. Epoch 0 entries are
  not committed keys and do not contribute. The cache must not keep a second event journal or
  all evicted values; retain just the latest epoch and value digest for each observed key, plus
  at most `cap` resident values and the replay position.

## Checksum

For every committed key, including a tombstone, form `[key, epoch, sha256(canonical_json(value))]`.
Sort these rows by key and hash the canonical JSON array of rows. An empty state hashes `[]`.
Both primary and cache use this definition. A cache checksum must use only local replay and
snapshot-observation metadata, never reread the primary or derive the answer from resident keys.
"""

_CANONICAL = '''from __future__ import annotations

import hashlib
import json


MAX_EPOCH = 2**63 - 1


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False).encode("utf-8")


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


'''

_VALIDATION = '''def _check_text(value):
    if type(value) is not str:
        raise ValueError("expected string")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("expected Unicode scalar values") from exc


def check_key(key):
    _check_text(key)
    if not key:
        raise ValueError("empty key")


def check_value(value):
    if value is not None:
        _check_text(value)


def check_epoch(epoch, minimum=0):
    if type(epoch) is not int or not minimum <= epoch <= MAX_EPOCH:
        raise ValueError("invalid epoch")


def check_changes(changes):
    if type(changes) is not dict or not changes:
        raise ValueError("expected nonempty changes dictionary")
    for key, value in changes.items():
        check_key(key)
        check_value(value)


'''

SEED_EVENTS = _CANONICAL + '''def make_event(epoch, changes):
    payload = {"epoch": epoch, "changes": dict(changes)}
    return {**payload, "sha256": digest(payload)}
'''

GOLD_EVENTS = _CANONICAL + _VALIDATION + '''def make_event(epoch, changes):
    check_epoch(epoch, 1)
    check_changes(changes)
    payload = {"epoch": epoch, "changes": dict(changes)}
    return {**payload, "sha256": digest(payload)}
'''

_STORE_HEAD = '''from __future__ import annotations

import json
import sqlite3

from .events import canonical, digest, make_event'''

_STORE_CLASS = '''


class Store:
    def __init__(self, path):
        self._db = sqlite3.connect(path, isolation_level="IMMEDIATE")
        with self._db:
            self._db.execute("CREATE TABLE IF NOT EXISTS versions "
                             "(key TEXT PRIMARY KEY, epoch INTEGER NOT NULL, value TEXT)")
            self._db.execute("CREATE TABLE IF NOT EXISTS journal "
                             "(epoch INTEGER PRIMARY KEY, event TEXT NOT NULL)")

    def close(self):
        self._db.close()

'''

_STORE_TAIL = '''
    def checksum(self):
        rows = [[key, epoch, digest(value)] for key, epoch, value in self._db.execute(
            "SELECT key, epoch, value FROM versions ORDER BY key")]
        return digest(rows)
'''

SEED_STORE = _STORE_HEAD + _STORE_CLASS + '''
    def write(self, changes):
        epoch = self._db.execute("SELECT COALESCE(MAX(epoch), 0) + 1 FROM journal").fetchone()[0]
        event = make_event(epoch, changes)
        with self._db:
            for key, value in changes.items():
                if value is None:
                    self._db.execute("DELETE FROM versions WHERE key = ?", (key,))
                else:
                    self._db.execute("INSERT OR REPLACE INTO versions VALUES (?, ?, ?)",
                                     (key, epoch, value))
        with self._db:
            self._db.execute("INSERT INTO journal VALUES (?, ?)",
                             (epoch, canonical(event).decode("utf-8")))
        return event

    def snapshot(self, key):
        row = self._db.execute("SELECT epoch, value FROM versions WHERE key = ?", (key,)).fetchone()
        return tuple(row) if row else (0, None)

    def events(self, after):
        return [json.loads(raw) for (raw,) in self._db.execute(
            "SELECT event FROM journal WHERE epoch > ? ORDER BY epoch", (after,))]
''' + _STORE_TAIL

GOLD_STORE = _STORE_HEAD + ", check_epoch, check_key" + _STORE_CLASS + '''
    def write(self, changes):
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            last = self._db.execute("SELECT COALESCE(MAX(epoch), 0) FROM journal").fetchone()[0]
            epoch = last + 1
            event = make_event(epoch, changes)
            self._db.executemany(
                "INSERT INTO versions (key, epoch, value) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET epoch=excluded.epoch, value=excluded.value",
                ((key, epoch, value) for key, value in event["changes"].items()))
            self._db.execute("INSERT INTO journal (epoch, event) VALUES (?, ?)",
                             (epoch, canonical(event).decode("utf-8")))
        return event

    def snapshot(self, key):
        check_key(key)
        row = self._db.execute("SELECT epoch, value FROM versions WHERE key = ?", (key,)).fetchone()
        return tuple(row) if row else (0, None)

    def events(self, after):
        check_epoch(after)
        return [json.loads(raw) for (raw,) in self._db.execute(
            "SELECT event FROM journal WHERE epoch > ? ORDER BY epoch", (after,))]
''' + _STORE_TAIL

SEED_GUARD = _CANONICAL + '''def validate_event(event):
    payload = {"epoch": event["epoch"], "changes": event["changes"]}
    if digest(payload) != event["sha256"]:
        raise ValueError("event checksum mismatch")
    return payload["epoch"], payload["changes"]
'''

GOLD_GUARD = _CANONICAL + _VALIDATION + '''def validate_event(event):
    if type(event) is not dict or event.keys() != {"epoch", "changes", "sha256"}:
        raise ValueError("invalid event fields")
    epoch, changes, sha = event["epoch"], event["changes"], event["sha256"]
    check_epoch(epoch, 1)
    check_changes(changes)
    if type(sha) is not str or sha != digest({"epoch": epoch, "changes": changes}):
        raise ValueError("event checksum mismatch")
    return epoch, changes


def check_fill(key, epoch, value):
    check_key(key)
    check_epoch(epoch)
    check_value(value)
    if epoch == 0 and value is not None:
        raise ValueError("epoch zero must be absent")
'''

SEED_CACHE = '''from __future__ import annotations

from collections import OrderedDict

from .guard import digest, validate_event


class Cache:
    def __init__(self, store, cap):
        if cap < 1:
            raise ValueError("capacity must be positive")
        self.store = store
        self.cap = cap
        self._resident = OrderedDict()
        self._applied_epoch = 0
        self.stale_rejects = 0

    def keys(self):
        return tuple(self._resident)

    def sync(self):
        for event in self.store.events(self._applied_epoch):
            self.apply(event)

    def apply(self, event):
        epoch, changes = validate_event(event)
        for key in changes:
            self._resident.pop(key, None)
        self._applied_epoch = epoch

    def fill(self, key, epoch, value):
        self._resident[key] = (epoch, value)
        self._resident.move_to_end(key)
        if len(self._resident) > self.cap:
            self._resident.popitem(last=False)
        return True

    def get(self, key):
        self.sync()
        if key in self._resident:
            self._resident.move_to_end(key)
            return self._resident[key][1]
        epoch, value = self.store.snapshot(key)
        self.fill(key, epoch, value)
        return value

    def checksum(self):
        rows = [[key, epoch, digest(value)] for key, (epoch, value) in sorted(self._resident.items())
                if epoch > 0]
        return digest(rows)
'''

GOLD_CACHE = '''from __future__ import annotations

from collections import OrderedDict

from .guard import check_fill, check_key, digest, validate_event


class Cache:
    def __init__(self, store, cap):
        if type(cap) is not int or cap < 1:
            raise ValueError("capacity must be a positive integer")
        self.store = store
        self.cap = cap
        self._resident = OrderedDict()
        self._versions = {}
        self._applied_epoch = 0
        self.stale_rejects = 0

    def keys(self):
        return tuple(self._resident)

    def _remember(self, key, value):
        self._resident[key] = value
        self._resident.move_to_end(key)
        if len(self._resident) > self.cap:
            self._resident.popitem(last=False)
        assert len(self._resident) <= self.cap

    def sync(self):
        for event in self.store.events(self._applied_epoch):
            self.apply(event)

    def apply(self, event):
        epoch, changes = validate_event(event)
        if epoch != self._applied_epoch + 1:
            raise ValueError("noncontiguous event epoch")
        pending = []
        for key in sorted(changes):
            value = changes[key]
            value_sha = digest(value)
            known = self._versions.get(key)
            if known is not None:
                known_epoch, known_sha = known
                if epoch < known_epoch:
                    continue
                if epoch == known_epoch and value_sha != known_sha:
                    raise ValueError("conflicting value at observed epoch")
            advance = known is None or epoch > known[0]
            pending.append((key, value, value_sha, advance))
        for key, _, value_sha, advance in pending:
            if advance:
                self._versions[key] = (epoch, value_sha)
                self._resident.pop(key, None)
        for key, value, _, _ in pending:
            if value is None:
                self._remember(key, None)
        self._applied_epoch = epoch

    def fill(self, key, epoch, value):
        check_fill(key, epoch, value)
        value_sha = digest(value)
        known = self._versions.get(key)
        if known is not None and (epoch < known[0] or (epoch == known[0] and value_sha != known[1])):
            self.stale_rejects += 1
            return False
        if epoch > 0:
            self._versions[key] = (epoch, value_sha)
        self._remember(key, value)
        return True

    def get(self, key):
        check_key(key)
        self.sync()
        if key in self._resident:
            self._resident.move_to_end(key)
            return self._resident[key]
        for _ in range(64):
            epoch, value = self.store.snapshot(key)
            self.sync()
            if self.fill(key, epoch, value):
                return value
            if key in self._resident:
                self._resident.move_to_end(key)
                return self._resident[key]
        raise RuntimeError("could not obtain a current snapshot")

    def checksum(self):
        rows = [[key, epoch, value_sha] for key, (epoch, value_sha) in sorted(self._versions.items())]
        return digest(rows)
'''

SEED_FILES = {
    "docs/cache.md": CACHE_SPEC,
    "store/__init__.py": "",
    "store/db.py": SEED_STORE,
    "store/events.py": SEED_EVENTS,
    "cache/__init__.py": "",
    "cache/client.py": SEED_CACHE,
    "cache/guard.py": SEED_GUARD,
}
STORE_GOLD = {
    "store/db.py": GOLD_STORE,
    "store/events.py": GOLD_EVENTS,
}
CACHE_GOLD = {
    "cache/client.py": GOLD_CACHE,
    "cache/guard.py": GOLD_GUARD,
}
