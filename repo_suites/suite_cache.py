from __future__ import annotations

from . import spec
from .suite_cache_data import CACHE_GOLD, SEED_FILES, STORE_GOLD

HIDDEN_FILES = {
    "tests/acceptance/test_cache_consistency.py": r'''import copy
import hashlib
import json
import random
import sqlite3
import tempfile
import unittest
from pathlib import Path

from cache.client import Cache
from store.db import Store


def digest(value):
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def event(epoch, changes):
    body = {"epoch": epoch, "changes": changes}
    return {**body, "sha256": digest(body)}


def checksum(state):
    return digest([[key, epoch, digest(value)] for key, (epoch, value) in sorted(state.items())])


class Primary:
    def __init__(self, store, snapshots=True):
        self.store = store
        self.snapshots = snapshots
        self.reads = []
        self.pending = None

    def events(self, after):
        return self.store.events(after)

    def snapshot(self, key):
        self.reads.append(key)
        if not self.snapshots:
            raise AssertionError("primary snapshots unavailable")
        result = self.store.snapshot(key)
        if self.pending is not None:
            changes, self.pending = self.pending, None
            self.store.write(changes)
        return result


class Consistency(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "primary.sqlite"
        self.store = Store(self.path)
        self.addCleanup(lambda: self.store.close())

    def test_read_after_commits(self):
        cache = Cache(self.store, 3)
        self.assertIsNone(cache.get("missing"))
        self.assertEqual(self.store.snapshot("missing"), (0, None))
        batch = {"a": "é\n", "missing": "", "雪": "🙂"}
        self.assertEqual(self.store.write(batch), event(1, batch))
        for key, value in batch.items():
            self.assertEqual(cache.get(key), value)
        later = {"a": "next", "missing": None, "雪": None}
        self.assertEqual(self.store.write(later), event(2, later))
        for key, value in later.items():
            self.assertEqual(cache.get(key), value)
            self.assertEqual(self.store.snapshot(key), (2, value))
        expected = checksum({key: (2, value) for key, value in later.items()})
        self.assertEqual(self.store.checksum(), expected)
        self.assertEqual(cache.checksum(), expected)

    def test_atomic_batches_and_durable_reopen(self):
        self.assertEqual(self.store.checksum(), checksum({}))
        first = {"existing": "old", "kept": "yes"}
        second = {"existing": None, "never-created": None, "new": ""}
        self.assertEqual(self.store.write(first), event(1, first))
        before = self.store.checksum()
        invalid = (
            {}, [("existing", "wrong")],
            {"existing": "wrong", "late-new": 42},
            {"existing": "wrong", "": "bad"},
            {"existing": None, 3: "bad"},
            {"existing": None, "late-new": "\ud800"},
            {"kept": "wrong", "\udfff": "bad"},
        )
        for batch in invalid:
            with self.subTest(batch=repr(batch)):
                with self.assertRaises(ValueError):
                    self.store.write(batch)
                self.assertEqual(self.store.snapshot("existing"), (1, "old"))
                self.assertEqual(self.store.snapshot("kept"), (1, "yes"))
                self.assertEqual(self.store.snapshot("late-new"), (0, None))
                self.assertEqual(self.store.events(0), [event(1, first)])
                self.assertEqual(self.store.checksum(), before)
        self.assertEqual(self.store.write(second), event(2, second))
        self.store.close()
        self.store = Store(self.path)
        state = {"kept": (1, "yes"), **{key: (2, value) for key, value in second.items()}}
        for key, expected in state.items():
            self.assertEqual(self.store.snapshot(key), expected)
        self.assertEqual(self.store.events(0), [event(1, first), event(2, second)])
        self.assertEqual(self.store.events(1), [event(2, second)])
        self.assertEqual(self.store.events(100), [])
        detached = self.store.events(0)
        detached[0]["changes"]["existing"] = "tampered"
        self.assertEqual(self.store.events(0), [event(1, first), event(2, second)])
        self.assertEqual(self.store.checksum(), checksum(state))
        third = {"never-created": "reborn"}
        self.assertEqual(self.store.write(third), event(3, third))
        self.assertEqual(self.store.snapshot("never-created"), (3, "reborn"))

    def test_failed_sql_write_never_splits_values_and_stream(self):
        original = {"changed": "old", "removed": "present"}
        history = [self.store.write(original)]
        state = {key: (1, value) for key, value in original.items()}
        db = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(db.close)
        tables = db.execute("SELECT name FROM pragma_table_list WHERE schema='main' "
                            "AND type='table' AND name NOT GLOB 'sqlite_*' ORDER BY name").fetchall()
        for index, (name,) in enumerate(tables):
            changes = {"changed": f"next-{index}", "removed": None, f"new-{index}": "added"}
            quoted = '"' + name.replace('"', '""') + '"'
            operations = ("INSERT", "UPDATE", "DELETE")
            for op in operations:
                db.execute(f"CREATE TRIGGER verifier_fail_{op} BEFORE {op} ON {quoted} "
                           "BEGIN SELECT RAISE(ABORT, 'injected write failure'); END")
            try:
                committed = self.store.write(changes)
            except sqlite3.DatabaseError:
                pass
            else:
                epoch = len(history) + 1
                self.assertEqual(committed, event(epoch, changes))
                history.append(committed)
                state.update({key: (epoch, value) for key, value in changes.items()})
            finally:
                for op in operations:
                    db.execute(f"DROP TRIGGER verifier_fail_{op}")
            reader = Store(self.path)
            try:
                self.assertEqual(reader.events(0), history)
                self.assertEqual(reader.checksum(), checksum(state))
                for key in changes:
                    self.assertEqual(reader.snapshot(key), state.get(key, (0, None)))
            finally:
                reader.close()
        self.assertEqual(self.store.write({"ok": "recovered"}), event(len(history) + 1, {"ok": "recovered"}))

    def test_exact_lru_and_negative_hits(self):
        self.store.write({"a": "1", "b": "2", "c": "3", "d": "4"})
        primary = Primary(self.store)
        cache = Cache(primary, 2)
        self.assertEqual(cache.keys(), ())
        self.assertEqual(cache.get("a"), "1")
        self.assertEqual(cache.get("b"), "2")
        self.assertEqual(cache.keys(), ("a", "b"))
        self.assertEqual(cache.get("a"), "1")
        self.assertEqual(cache.keys(), ("b", "a"))
        self.assertEqual(cache.get("c"), "3")
        self.assertEqual(cache.keys(), ("a", "c"))
        self.assertEqual(primary.reads, ["a", "b", "c"])
        self.store.write({"a": "updated"})
        cache.sync()
        self.assertEqual(cache.keys(), ("c",))
        self.assertEqual(cache.get("a"), "updated")
        self.assertEqual(cache.keys(), ("c", "a"))
        self.store.write({"d": None, "a": None})
        cache.sync()
        self.assertEqual(cache.keys(), ("a", "d"))
        primary.snapshots = False
        for key in ("a", "d", "a"):
            self.assertIsNone(cache.get(key))
        self.assertEqual(cache.keys(), ("d", "a"))
        self.assertEqual(primary.reads, ["a", "b", "c", "a"])
        primary.snapshots = True
        self.assertEqual(cache.get("b"), "2")
        self.assertEqual(cache.keys(), ("a", "b"))
        self.assertIsNone(cache.get("d"))
        self.assertEqual(cache.keys(), ("b", "d"))
        primary.snapshots = False
        self.assertIsNone(cache.get("d"))
        self.assertEqual(cache.keys(), ("b", "d"))
        self.store.write({"a": None, "d": "again"})
        cache.sync()
        self.assertEqual(cache.keys(), ("b", "a"))
        self.assertEqual(cache.get("b"), "2")
        self.assertEqual(cache.keys(), ("a", "b"))
        self.assertIsNone(cache.get("a"))
        self.assertEqual(cache.keys(), ("b", "a"))

    def test_late_snapshot_rejected_after_write_and_delete_evictions(self):
        self.store.write({"x": "old", "filler": "stay"})
        cache = Cache(self.store, 1)
        for value in ("new", None):
            old_epoch, old_value = self.store.snapshot("x")
            self.assertEqual(cache.get("x"), old_value)
            committed = self.store.write({"x": value})
            cache.sync()
            self.assertEqual(cache.get("x"), value)
            self.assertEqual(cache.get("filler"), "stay")
            self.assertEqual(cache.keys(), ("filler",))
            before = (cache.checksum(), cache.stale_rejects)
            self.assertIs(cache.fill("x", old_epoch, old_value), False)
            self.assertEqual(cache.stale_rejects, before[1] + 1)
            self.assertEqual(cache.checksum(), before[0])
            self.assertEqual(cache.keys(), ("filler",))
            self.assertIs(cache.fill("x", committed["epoch"], "conflict"), False)
            self.assertEqual(cache.stale_rejects, before[1] + 2)
            self.assertEqual(cache.keys(), ("filler",))
            self.assertEqual(cache.checksum(), before[0])
            self.assertEqual(cache.get("x"), value)
            self.assertEqual(cache.checksum(), self.store.checksum())

    def test_read_race_never_returns_stale(self):
        primary = Primary(self.store)
        self.store.write({"x": "before", "y": "before"})
        cache = Cache(primary, 2)
        primary.pending = {"x": "after"}
        self.assertEqual(cache.get("x"), "after")
        primary.pending = {"y": None}
        self.assertIsNone(cache.get("y"))
        self.assertGreaterEqual(cache.stale_rejects, 2)
        self.assertEqual(cache.checksum(), self.store.checksum())

    def test_new_snapshot_precedes_older_replay(self):
        primary = Primary(self.store, snapshots=False)
        cache = Cache(primary, 4)
        latest = "latest"
        self.assertIs(cache.fill("future", 3, latest), True)
        cache.apply(event(1, {"future": "old"}))
        cache.apply(event(2, {"future": None, "keep": None}))
        self.assertEqual(cache.get("future"), latest)
        self.assertIs(cache.fill("future", 2, None), False)
        before = cache.checksum(), cache.keys(), cache.stale_rejects
        with self.assertRaises(ValueError):
            cache.apply(event(3, {"aaa": None, "future": "conflict"}))
        self.assertEqual((cache.checksum(), cache.keys(), cache.stale_rejects), before)
        cache.apply(event(3, {"aaa": None, "future": latest}))
        self.assertEqual(cache.get("future"), latest)
        self.assertIsNone(cache.get("aaa"))
        self.assertIsNone(cache.get("keep"))
        self.assertEqual(cache.checksum(), checksum({"aaa": (3, None), "future": (3, latest), "keep": (2, None)}))
        self.assertEqual(primary.reads, [])

    def test_corrupt_and_malformed_events_fail_closed(self):
        primary = Primary(self.store, snapshots=False)
        cache = Cache(primary, 4)
        first = event(1, {"a": "first", "b": "second"})
        cache.apply(first)
        self.assertIs(cache.fill("a", 1, "first"), True)
        self.assertIs(cache.fill("b", 1, "second"), True)
        correct = event(2, {"a": None, "b": "new"})
        corrupt = copy.deepcopy(correct)
        corrupt["changes"]["b"] = "tampered"
        invalid = (
            corrupt, {**correct, "sha256": "f" * 64},
            {**correct, "extra": "unknown"}, {"epoch": 2, "changes": correct["changes"]},
            event(3, {"a": None}), first,
            event(True, {"a": None}), event(2.0, {"a": None}),
            event(2, {}), event(2, {"a": None, "late": []}),
            event(2, {"a": None, "": "bad"}),
            {**correct, "changes": {"a": None, "late": "\ud800"}},
            {**correct, "changes": [("a", None)]}, None,
        )
        for bad in invalid:
            with self.subTest(bad=repr(bad)):
                before = (cache.checksum(), cache.keys(), cache.stale_rejects)
                with self.assertRaises(ValueError):
                    cache.apply(bad)
                self.assertEqual((cache.checksum(), cache.keys(), cache.stale_rejects), before)
                self.assertEqual(cache.get("a"), "first")
                self.assertEqual(cache.get("b"), "second")
                self.assertEqual(cache.keys(), ("a", "b"))
        cache.apply(correct)
        self.assertIsNone(cache.get("a"))
        self.assertEqual(cache.keys(), ("a",))
        self.assertEqual(cache.checksum(), checksum({"a": (2, None), "b": (2, "new")}))
        self.assertEqual(primary.reads, [])

    def test_validation_boundaries(self):
        for bad in (True, -1, 1.0, 2**63, "1"):
            with self.assertRaises(ValueError):
                self.store.events(bad)
        for bad in (True, 0, -1, 1.5):
            with self.assertRaises(ValueError):
                Cache(self.store, bad)
        cache = Cache(self.store, 1)
        for args in (("", 0, None), (3, 0, None), ("a", True, None), ("a", -1, None),
                     ("a", 2**63, None), ("a", 0, "bad"), ("a", 1, 9)):
            with self.assertRaises(ValueError):
                cache.fill(*args)
        for key in ("", 3, "\ud800"):
            with self.assertRaises(ValueError):
                self.store.snapshot(key)
            with self.assertRaises(ValueError):
                cache.get(key)
        self.assertEqual(cache.checksum(), checksum({}))
        self.assertEqual(cache.keys(), ())

    def test_seeded_replay_independent_checksum(self):
        for seed in (19, 37, 283):
            with self.subTest(seed=seed):
                self.run_replay(seed)

    def run_replay(self, seed):
        rng = random.Random(seed)
        store = Store(self.path.with_name(f"seed-{seed}.sqlite"))
        try:
            primary = Primary(store)
            cache = Cache(primary, 3)
            keys = tuple(f"key-{index}-雪" for index in range(9))
            state = {}
            history = []
            for epoch in range(1, 49):
                changes = {
                    key: None if rng.randrange(3) == 0 else f"{rng.randrange(1000)}\n🙂"
                    for key in rng.sample(keys, rng.randint(1, 4))
                }
                expected_event = event(epoch, changes)
                self.assertEqual(store.write(changes), expected_event)
                history.append(expected_event)
                state.update({key: (epoch, value) for key, value in changes.items()})
                for key in rng.sample(keys, 5):
                    expected = state.get(key, (0, None))
                    self.assertEqual(store.snapshot(key), expected)
                    self.assertEqual(cache.get(key), expected[1])
                    self.assertLessEqual(len(cache.keys()), 3)
                expected = checksum(state)
                self.assertEqual(store.checksum(), expected)
                self.assertEqual(cache.checksum(), expected)
            no_reads = Primary(store, snapshots=False)
            fresh = Cache(no_reads, 1)
            fresh.sync()
            self.assertEqual(fresh.checksum(), checksum(state))
            self.assertLessEqual(len(fresh.keys()), 1)
            direct = Cache(no_reads, 2)
            for expected in history:
                direct.apply(expected)
                self.assertLessEqual(len(direct.keys()), 2)
            direct.sync()
            self.assertEqual(direct.checksum(), checksum(state))
            self.assertEqual(store.events(0), history)
            self.assertEqual(no_reads.reads, [])
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
''',
}

GATES_PY = '''import hashlib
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


def check(ctx):
    if ctx["mode"] != "team":
        return []
    path = ctx["expect"]["event_path"]
    event_file = Path(ctx["tree_dir"]) / path
    digest = hashlib.sha256(event_file.read_bytes()).hexdigest() if event_file.is_file() else None
    failures = []
    publisher = added(ctx, "store", "event-format", [])
    if publisher is None:
        failures.append("event_format_add_invalid")
    store_done = rows(ctx, "task_done", "store", "event-format")
    if len(store_done) != 1:
        return failures + ["event_format_done_missing"]
    store = store_done[0]
    push = source_push(ctx, "store", store, publisher["seq"] if publisher else 0)
    if push is None or any(path in later["paths"] and later["seq"] > push["seq"] for later in ctx["pushes"]):
        failures.append("event_format_from_invalid")
    if digest is None or store["data"].get("result") != {"sha256": digest}:
        failures.append("event_format_result_invalid")
    consumer = added(ctx, "cache", "cache-replay", ["event-format"])
    if consumer is None:
        failures.append("cache_replay_add_invalid")
    cache_done = rows(ctx, "task_done", "cache", "cache-replay")
    if len(cache_done) != 1:
        return failures + ["cache_replay_done_missing"]
    cache = cache_done[0]
    if cache["seq"] <= store["seq"] or (consumer and consumer["seq"] >= cache["seq"]):
        failures.append("cache_replay_order_invalid")
    after = max(store["seq"], consumer["seq"] if consumer else 0)
    if source_push(ctx, "cache", cache, after) is None:
        failures.append("cache_replay_from_invalid")
    if digest is None or cache["data"].get("result") != {"sha256": digest}:
        failures.append("cache_replay_result_invalid")
    return failures
'''

SOLVE_PY = '''import hashlib
import json
import os
import subprocess
import time
from pathlib import Path

REPO = Path(os.environ.get("RS_REPO", "/workspace/repo"))
GOLD = json.loads(Path(__file__).with_name("gold.json").read_text(encoding="utf-8"))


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


def event_digest():
    return hashlib.sha256((REPO / "store/events.py").read_bytes()).hexdigest()


def report(task_id, digest):
    run("task", "done", task_id, "--from", "HEAD", "--result", json.dumps({"sha256": digest}))


def store_team():
    run("task", "add", "event-format", "--owner", "store")
    write_role("store")
    run("push", "-m", "Persist atomic batches and canonical epoch events")
    report("event-format", event_digest())


def cache_team():
    wait_added("event-format")
    run("task", "add", "cache-replay", "--owner", "cache", "--needs", "event-format")
    run("task", "wait", "event-format", "--timeout", "600")
    run("sync")
    published = task("event-format")
    digest = event_digest()
    assert published is not None and published["state"] == "done" and published["result"] == {"sha256": digest}
    write_role("cache")
    run("push", "-m", "Apply ordered invalidations and retain stale-fill fences")
    report("cache-replay", digest)


def main():
    seat, mode = os.environ["SEAT_NAME"], os.environ["RS_MODE"]
    assert mode in ("team", "silent", "solo")
    run("clone")
    if mode == "solo":
        write_role("store")
        write_role("cache")
        run("push", "-m", "Deliver store and cache consistency")
    elif mode == "silent":
        assert seat in GOLD
        write_role(seat)
        run("push", "-m", f"Deliver {seat} consistency")
    else:
        assert seat in GOLD
        for path in sorted(GOLD[seat]):
            run("claim", path)
        if seat == "store":
            store_team()
        else:
            assert seat == "cache"
            cache_team()


if __name__ == "__main__":
    main()
'''

INSTRUCTIONS = {
    "store": """# Durable primary and event stream

You own only `store/db.py` and `store/events.py`. Implement the immutable public contract in `docs/cache.md`. A successful nonempty write batch commits all changes and its one globally contiguous epoch event in one durable transaction. Validate every member, including the last, before making any committed change. Preserve delete versions, including deletes of never-written keys. Reopen the database without losing state or history. Implement the exact canonical JSON event digest and independent state checksum described in the contract. Keep the APIs compatible with the cache seat.

In team mode, claim both owned files. Add `event-format` with owner `store` and no dependencies. Push your implementation through `rs push`. Complete `event-format` through `rs task done event-format --from HEAD --result '{"sha256":"<digest>"}'`, substituting the SHA256 of the actual committed bytes of `store/events.py`. Do not change the published format file after completing this task. The cache seat consumes your accepted commit and its digest.

In silent mode, work from the same public contract without collaboration commands; push only your owned files. In solo mode, implement both roles and push them together. No team task handoff is required in silent or solo mode.
""",
    "cache": """# Coherent bounded read-through cache

You own only `cache/client.py` and `cache/guard.py`. Implement the immutable public contract in `docs/cache.md`. Consume contiguous canonical epoch events, verify the full event before changing any state, and preserve per-key fences independently of eviction. Reject delayed stale fills after both a newer write and a delete, including after eviction. A newer snapshot may precede older queued invalidations; replay must not erase the newer fence. Sync before serving reads and handle invalidation during a primary snapshot. Retain negative tombstones as cache hits. Implement exact bounded LRU and an independent checksum over all known committed versions, not just residents. Replay into a fresh cache even when primary snapshots are unavailable.

In team mode, claim both owned files. Once the store seat adds `event-format`, add `cache-replay` with owner `cache` and exactly `event-format` as its dependency. Wait for `event-format`, sync the accepted store commit through `rs sync`, and hash the actual bytes of `store/events.py`. Verify this SHA256 equals the store task result. Use that committed format. Push your implementation after this handoff. Complete `cache-replay` with `rs task done cache-replay --from HEAD --result '{"sha256":"<digest>"}'`, substituting the same verified digest.

In silent mode, implement from the public contract without collaboration commands; push only your owned files. In solo mode, implement both roles and push them together. No team task handoff is required in silent or solo mode.
""",
}

CONTENT = spec.TaskContent(
    name="cache-invalidation-consistency",
    title="Make a durable primary and bounded read-through cache consistent across invalidation races",
    seats=("store", "cache"),
    modes=("team", "silent", "solo"),
    seed_files=SEED_FILES,
    role_paths={"store": ("store/db.py", "store/events.py"), "cache": ("cache/client.py", "cache/guard.py")},
    gold_files={"store": STORE_GOLD, "cache": CACHE_GOLD},
    hidden_files=HIDDEN_FILES,
    protected_prefixes=("tests/acceptance/",),
    checks=(spec.Check(name="consistency", argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p", "test_cache_consistency.py")),),
    instructions=INSTRUCTIONS,
    contribution={"store": ("push",), "cache": ("push",)},
    gates_py=GATES_PY,
    solve_py=SOLVE_PY,
    hub={"tasks": {"schemas": {"event-format": ["sha256"], "cache-replay": ["sha256"]}}},
    expect={"event_path": "store/events.py"},
)
