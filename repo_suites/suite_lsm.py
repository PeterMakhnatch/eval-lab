from __future__ import annotations

import json

from . import spec
from . import suite_lsm_checks as checks
from . import suite_lsm_data as data
from . import suite_lsm_handoff as handoff

LSM_SPEC = r"""# LSM-tree leveled compaction
The package `lsm` is at the repository root. `lsm.contract` is the immutable published wire contract, `lsm.tree` is the writer seat's memtable, flush log and checkpoint store, and `lsm.compactor` is the compactor seat's leveled SSTable merge engine. Use only the Python standard library, without threads, wall clocks, sleeps, randomness or network services. A compactor reads flushed tables only through a source object with the methods `read(after, limit)` and `checkpoint()`, which `LsmTree` provides; it never touches tree internals.
A type means the exact built-in type, not a subclass; an `int` is never a `bool`; patterns match fully. Invalid arguments raise `ValueError` before any change. Returned dictionaries and lists are detached, and every returned view dictionary lists its keys in ascending order. Canonical bytes of a value are the UTF-8 bytes of `json.dumps(value, sort_keys=True, separators=(",", ":"))`.
Example: with `tree = LsmTree(memtable=2)`, `tree.put("a", "1")` returns `{"key": "a", "seq": 1, "kind": "put", "value": "1"}` and `tree.put("b", "2")` returns the entry with seq 2. Then `tree.put("c", "3")` raises `ContractError("capacity")`, and `tree.flush()` returns `encode_table(1, 0, [put_a, put_b])` for those 2 entries. `tree.delete("a")` returns `{"key": "a", "seq": 3, "kind": "del", "value": None}`, `tree.put("c", "3")` returns seq 4 and `tree.flush()` returns the table with flush 2. With `compactor = Compactor(batch=1, table_size=1, trigger=2, fanout=2)`, `compactor.sync(tree)` returns `{"position": 2, "generation": 0, "rebuilt": False}`, `compactor.compact()` returns 1, `compactor.shape()` is `[0, 2, 0, 0]`, `compactor.snapshot()["dropped"]` is 2, `compactor.get("a")` is `None`, `compactor.scan()` is `{"b": "2", "c": "3"}`, which equals `tree.scan()`, and `compactor.digest()` equals `state_digest(2, tree.scan())`. After `tree.trim(1)`, `tree.checkpoint()` holds the put entries of `a` and `b`, a new `Compactor().sync(tree)` returns `{"position": 2, "generation": 1, "rebuilt": True}`, and its `get("a")` is `None` because the flush 2 tombstone shadows the checkpoint value.
## `lsm.contract`
Wire fields: `KEY_FIELD = "key"`, `SEQ_FIELD = "seq"`, `KIND_FIELD = "kind"`, `VALUE_FIELD = "value"`, `FLUSH_FIELD = "flush"`, `LEVEL_FIELD = "level"`, `ENTRIES_FIELD = "entries"`, `DIGEST_FIELD = "digest"`, `BASE_FIELD = "base"`, `HEAD_FIELD = "head"`, `TABLES_FIELD = "tables"`, `POSITION_FIELD = "position"` and `VIEW_FIELD = "view"`. `PROTOCOL = "lsm_leveled_v1"` and `POLICY = "leveled_tombstone_gc"`.
Limits: `MAX_SEQ = 2**31`, `MAX_FLUSH = 2**31`, `MAX_LEVELS = 4`, `MAX_TABLE = 64`, `MAX_BATCH = 64`, `MAX_LOG = 1024`, `MAX_KEYS = 4096`, `MAX_MERGE = 16384`, `MAX_TABLES = 1024`, `MAX_PAGES = 2048`, `MAX_STEPS = 256`, `L0_TRIGGER = 4`, `MAX_TRIGGER = 16`, `FANOUT = 4` and `MAX_FANOUT = 16`.
`KEY = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")` matches keys and `VALUE = re.compile(r"[ -~]{0,64}")` matches values. `KINDS = ("put", "del")` and `ERRORS = ("malformed_entry", "malformed_table", "malformed_batch", "malformed_checkpoint", "conflict", "gap", "reset", "compacted", "capacity")`, each in this order.
`ContractError(code)` has the attribute `code`. Named tuples: `Entry(key, seq, kind, value)`, `Table(flush, level, entries, digest)`, `Batch(base, head, tables)` and `Checkpoint(position, entries, digest)`.
- `valid_key(value)` and `valid_value(value)` are True only for a `str` matching `KEY` or `VALUE`. `valid_seq(value)` is True only for an `int` in `[1, MAX_SEQ]`, `valid_flush(value)` only for an `int` in `[1, MAX_FLUSH]`, `valid_position(value)` only for an `int` in `[0, MAX_FLUSH]` and `valid_level(value)` only for an `int` in `[0, MAX_LEVELS - 1]`.
- An entry is exactly `{"key": k, "seq": s, "kind": t, "value": v}`, where k is a valid key, s a valid seq, t is in `KINDS`, and v is a valid value for `put` and exactly `None` for `del`. `encode_entry(key, seq, kind, value)` returns it and raises `ValueError` for invalid arguments. `decode_entry(value)` returns the `Entry` for exactly such a dictionary and raises `ContractError("malformed_entry")` for anything else.
- `table_digest(flush, level, entries)` takes a valid flush, a valid level and a `list` or `tuple` of entries that `decode_entry` accepts, raises `ValueError` otherwise, and returns the SHA256 hex digest of the canonical bytes of `{"flush": flush, "level": level, "entries": list(entries)}`.
- A table is exactly `{"flush": f, "level": l, "entries": [entry, ...], "digest": d}`, where f is a valid flush, l a valid level, the entries are a `list` of 1 to `MAX_TABLE` entries that `decode_entry` accepts with strictly ascending keys, and d is the `str` equal to `table_digest(f, l, entries)`. `encode_table(flush, level, entries)` takes a `list` or `tuple` of entries, returns the table with copied entries and raises `ValueError` for invalid arguments. `decode_table(value)` returns `Table(flush, level, entries, digest)` with a `tuple` of `Entry` values and raises `ContractError("malformed_table")` for anything else, including a wrong digest or unsorted keys.
- A batch is exactly `{"base": b, "head": h, "tables": [table, ...]}`, where b and h are valid positions with b at most h, and the tables are a `list` of at most `MAX_BATCH` tables that `decode_table` accepts, each at level 0, with consecutive flushes (each one more than the previous), the first above b and the last at most h. `encode_batch(base, head, tables)` takes a `list` or `tuple` of tables, returns the batch with copied tables and raises `ValueError` for invalid arguments. `decode_batch(value)` returns `Batch(base, head, tables)` with a `tuple` of `Table` values and raises `ContractError("malformed_batch")` for anything else.
- `checkpoint_digest(position, entries)` takes a valid position and a `list` or `tuple` of entries that `decode_entry` accepts, raises `ValueError` otherwise, and returns the SHA256 hex digest of the canonical bytes of `{"position": position, "entries": list(entries)}`.
- A checkpoint is exactly `{"position": p, "entries": [entry, ...], "digest": d}`, where p is a valid position, the entries are a `list` of at most `MAX_KEYS` `put` entries that `decode_entry` accepts with strictly ascending keys, empty when p is 0, and d is the `str` equal to `checkpoint_digest(p, entries)`. `encode_checkpoint(position, entries)` takes a `list` or `tuple` of entries, returns the checkpoint with copied entries and raises `ValueError` for invalid arguments. `decode_checkpoint(value)` returns `Checkpoint(position, entries, digest)` with a `tuple` of `Entry` values and raises `ContractError("malformed_checkpoint")` for anything else, including a wrong digest.
- `classify(position, flush)` takes a valid position and a valid flush and raises `ValueError` otherwise. It returns `"stale"` when flush is at most position and `"next"` when flush is position + 1, and raises `ContractError("gap")` otherwise.
- `merge(runs, drop)` takes a `list` or `tuple` of runs, each a `list` or `tuple` of `Entry` values whose fields `encode_entry` accepts, with at most `MAX_MERGE` entries in total, and a `bool` drop, and raises `ValueError` otherwise. It keeps, for every key, the entry with the highest seq; 2 different entries with the same key and seq raise `ContractError("conflict")`, and equal entries count once. When drop is True it omits the kept `del` entries. It returns a `tuple` of `Entry` values in ascending key order.
- `overlaps(low, high, other_low, other_high)` takes 4 valid keys with low at most high and other_low at most other_high in string order, raises `ValueError` otherwise, and returns whether low is at most other_high and other_low is at most high.
- `state_digest(position, view)` takes a valid position and a `dict` of at most `MAX_KEYS` entries mapping valid keys to valid values, raises `ValueError` otherwise, and returns the SHA256 hex digest of the canonical bytes of `{"position": position, "view": view}`.
## `lsm.tree`
`LsmTree(memtable=MAX_TABLE, capacity=MAX_LOG)` takes an `int` memtable in `[1, MAX_TABLE]`, the largest number of keys in the memtable, and an `int` capacity in `[1, MAX_LOG]`, the largest number of retained tables. It starts with seq 0, head 0, base 0, an empty memtable, no retained tables and no checkpoint. The head is the flush of the last table and the base is the position of the checkpoint; the retained tables are exactly the flushed tables with flush above base.
- `put(key, value)` takes a valid key and a valid value and `delete(key)` takes a valid key. Each raises `ContractError("capacity")` when the seq is `MAX_SEQ`, or when the key is not in the memtable and the memtable holds memtable keys. Otherwise it adds 1 to the seq, stores `Entry(key, seq, "put", value)` or `Entry(key, seq, "del", None)` as the memtable entry of the key, replacing any earlier one, and returns `encode_entry` of it. A delete always writes a tombstone, even for a missing key.
- `flush()` returns `None` and changes nothing when the memtable is empty. It raises `ContractError("capacity")` when capacity tables are retained or the head is `MAX_FLUSH`. Otherwise it builds `encode_table(head + 1, 0, entries)` with the memtable entries in ascending key order, retains it, sets the head to its flush, empties the memtable and returns a copy of the table.
- `read(after, limit=MAX_BATCH)` takes a valid position after and an `int` limit in `[1, MAX_BATCH]`. It raises `ContractError("compacted")` when after is below base. Otherwise it returns `encode_batch(base, head, tables)` with the first limit retained tables whose flush is above after; after above head gives no tables.
- `trim(position)` takes a valid position at most head. It raises `ContractError("compacted")` when position is at most base and `ContractError("capacity")` when the result would hold more than `MAX_KEYS` entries. Otherwise it merges the checkpoint entries and the entries of the retained tables with flush at most position with `merge(runs, True)`, sets the checkpoint to `encode_checkpoint(position, merged)`, drops those tables, sets base to position and returns a copy of the checkpoint.
- `checkpoint()` returns a copy of the checkpoint or `None`. `get(key)` takes a valid key and returns the value of the newest entry for the key in the memtable, then the retained tables from the highest flush down, then the checkpoint, or `None` when that entry is a `del` or there is none. `scan()` returns the view, a `dict` from every key whose newest entry is a `put` to its value. `snapshot()` returns `{"seq": s, "head": h, "base": b, "retained": r, "memtable": m}`.
## `lsm.compactor`
`Compactor(batch=MAX_BATCH, table_size=MAX_TABLE, trigger=L0_TRIGGER, fanout=FANOUT)` takes an `int` batch in `[1, MAX_BATCH]`, the limit of every read, an `int` table_size in `[1, MAX_TABLE]`, the largest number of entries in an output table, an `int` trigger in `[1, MAX_TRIGGER]` and an `int` fanout in `[2, MAX_FANOUT]`. It holds `MAX_LEVELS` levels, all empty, with position 0, generation 0 and 0 ingested, skipped, compactions and dropped. Level 0 keeps tables in ascending flush order. Every deeper level keeps tables in ascending order of their first key, and the key ranges (first to last key) of 2 tables in one level never overlap.
- `ingest(table)` raises `ContractError("malformed_table")` when `decode_table` rejects table or its level is not 0. For a `stale` table it adds 1 to skipped and returns False. A `gap` propagates. For the `next` table it raises `ContractError("capacity")` when `MAX_TABLES` tables are held, and otherwise appends it to level 0, sets the position to its flush, adds 1 to ingested and returns True.
- `tail(source)` calls `source.read(position, batch)` once; exceptions from the source propagate. It raises `ContractError("malformed_batch")` when `decode_batch` rejects the result and `ContractError("reset")` when the batch head is below the position. Otherwise it ingests the batch tables in order as `ingest` does and returns the number of ingested tables. It is atomic: when any table fails, the levels, position and counts stay as they were.
- `sync(source)` repeats `tail` until the position equals the head of the last batch, with at most `MAX_PAGES` reads, and raises `ContractError("capacity")` when that bound is reached. When a tail raises `ContractError` with code `compacted` or `reset`, it runs `rebuild(source)` once instead. It returns `{"position": p, "generation": g, "rebuilt": r}`, where r tells whether it rebuilt.
- `rebuild(source)` builds staged levels: it starts from `decode_checkpoint(source.checkpoint())`, or from empty levels at position 0 when the source returns `None`, and puts the checkpoint entries in level `MAX_LEVELS - 1` as consecutive tables of at most table_size entries, each `encode_table(position, MAX_LEVELS - 1, chunk)`. Then it repeatedly reads `source.read(staged position, batch)` and ingests each batch into the staged level 0 with the same rules as `tail`, until the staged position equals the batch head, with at most `MAX_PAGES` reads. Any exception leaves the active levels, position, generation and counts unchanged. On success the staged levels and position replace the active ones in 1 swap, the generation grows by 1, the staged ingested and skipped counts are added, and rebuild returns the new position.
- `step()` runs at most 1 compaction and returns `None` when none is due. When level 0 holds at least trigger tables, the inputs are all level 0 tables and every level 1 table whose key range overlaps the range from the smallest to the largest level 0 key, and the output level is 1. Otherwise, for the first level i from 1 to `MAX_LEVELS - 2` whose total entry count is above `table_size * fanout ** i`, the inputs are the level i table with the smallest first key and every level i + 1 table whose key range overlaps it, and the output level is i + 1. Drop is True when no table of a level deeper than the output level overlaps the range from the smallest to the largest input key. The output is `merge` of the input entries with that drop, split in key order into consecutive tables of at most table_size entries, each `encode_table(flush, output level, chunk)` with flush the largest input flush. The inputs leave their levels and the outputs join the output level in 1 atomic change; it raises `ContractError("capacity")` and changes nothing when the result would hold more than `MAX_TABLES` tables. It adds 1 to compactions and the input entry count minus the output entry count to dropped, and returns `{"level": l, "inputs": n, "outputs": m, "dropped": d}` with the output level, the input and output table counts and that dropped count.
- `compact()` repeats `step()` until it returns `None` and returns the number of compactions. It raises `ContractError("capacity")` when a step is still due after `MAX_STEPS` compactions.
- `reset()` empties all levels at position 0 and adds 1 to the generation, so the next `sync` backfills from the source.
- `get(key)` takes a valid key and returns the value of the first entry for the key found in level 0 from the highest flush down, then in levels 1 to `MAX_LEVELS - 1`, or `None` when that entry is a `del` or there is none. `scan()` returns the view, a `dict` from every key whose newest entry is a `put` to its value. `digest()` returns `state_digest(position, scan())` and `export()` returns `encode_checkpoint(position, entries)` with the newest `put` entry of every visible key in ascending key order. `levels()` returns a `list` of `MAX_LEVELS` lists of table copies in level order, `shape()` returns the `list` of table counts per level, and `snapshot()` returns `{"position": p, "generation": g, "ingested": i, "skipped": s, "compactions": c, "dropped": d, "tables": t}`.
Compaction: after `flush` and `sync` against a tree, the compactor view equals the tree view and its digest equals `state_digest(head, tree.scan())`, whatever the compactions, trims, duplicate deliveries and resets before it. A tombstone is dropped only when no deeper table can hold an older value for its key, so a deleted key never comes back, and a failed rebuild never exposes partial levels.
"""

_SOLVE_HEAD = '''import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
REPO = Path(os.environ.get("RS_REPO", "/workspace/repo"))
GOLD = json.loads(Path(__file__).with_name("gold.json").read_text(encoding="utf-8"))
CONTRACT = "lsm/contract.py"
'''
_SOLVE_BODY = '''MESSAGES = {"writer": "Publish the LSM tree and its exact contract",
            "compactor": "Deliver the leveled SSTable compactor"}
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
def writer_team():
    run("task", "add", "lsm-contract", "--owner", "writer")
    write_role("writer")
    run("push", "-m", MESSAGES["writer"])
    result = {"sha256": contract_digest(), **WIRE}
    run("send", "compactor", json.dumps({"task": "lsm-contract", **result}, sort_keys=True), "--kind", "contract")
    run("task", "done", "lsm-contract", "--from", "HEAD", "--result", json.dumps(result))
def compactor_team():
    wait_added("lsm-contract")
    run("task", "add", "lsm-compactor", "--owner", "compactor", "--needs", "lsm-contract")
    run("task", "wait", "lsm-contract", "--timeout", "600")
    notes = [json.loads(note["text"]) for note in run("inbox")["messages"]
             if note["from"] == "writer" and note["kind"] == "contract"]
    run("sync")
    published = task("lsm-contract")
    wanted = {"sha256": contract_digest(), **WIRE}
    assert published is not None and published["state"] == "done" and published["result"] == wanted
    assert notes == [{"task": "lsm-contract", **wanted}]
    write_role("compactor")
    run("push", "-m", MESSAGES["compactor"])
    run("task", "done", "lsm-compactor", "--from", "HEAD", "--result", json.dumps({"sha256": wanted["sha256"]}))
def main():
    seat, mode = os.environ["SEAT_NAME"], os.environ["RS_MODE"]
    assert mode in ("team", "silent", "solo")
    run("clone")
    if mode != "team":
        roles = sorted(GOLD) if mode == "solo" else [seat]
        for role in roles:
            write_role(role)
        run("push", "-m", "Deliver the LSM tree and the leveled compactor")
        return
    assert seat in GOLD
    for path in sorted(GOLD[seat]):
        run("claim", path)
    if seat == "writer":
        writer_team()
    else:
        compactor_team()
if __name__ == "__main__":
    main()
'''
SOLVE_PY = _SOLVE_HEAD + "WIRE = " + json.dumps(handoff.WIRE, sort_keys=True) + "\n" + _SOLVE_BODY
_MODES = "In silent mode, implement from the public contract without collaboration commands; push only your owned files. In solo mode, implement both roles and push them together. No team task handoff is required in silent or solo mode."
_RESULT = json.dumps({"sha256": "<digest>", **handoff.WIRE}, separators=(",", ":"))
_NOTE = '{"task":"lsm-contract",' + _RESULT[1:]
INSTRUCTIONS = {
    "writer": f"""# LSM tree and published contract
You own only `lsm/tree.py`, `lsm/contract.py` and `tests/test_tree.py`. Implement the immutable public contract in `docs/lsm.md`. Publish every documented constant, pattern, named tuple, entry, table, batch and checkpoint codec, digest, flush classification, merge rule, range overlap rule and error code in `lsm/contract.py`. Validate every envelope exactly. Provide the LSM tree with a bounded memtable, tombstone deletes, sorted level 0 flushes, a bounded flush log with paged reads and immutable merged checkpoints. Replace the legacy tests with contract tests that pass before any new compactor exists and on the final repository.
In team mode, claim your 3 owned files. Add `lsm-contract` with owner `writer` and no dependencies. Push through `rs push`. Send `rs send compactor '{_NOTE}' --kind contract`, substituting the SHA256 of the actual committed bytes of `lsm/contract.py`. After the note, run `rs task done lsm-contract --from HEAD --result '{_RESULT}'` with the same digest. Do not change that contract after completing the task.
{_MODES}
""",
    "compactor": f"""# Leveled SSTable compactor
You own only `lsm/compactor.py` and `tests/test_compactor.py`. Implement the immutable public contract in `docs/lsm.md`. Use the published contract's named tuples, table, batch and checkpoint codecs, flush classification, merge, overlap rule and digest, never a private wire copy. Provide the compactor with incremental ingestion, stale and duplicate skipping, leveled compaction with non-overlapping levels, size-tiered triggers, safe tombstone dropping, deterministic rebuild from checkpoints, atomic swaps, reset backfill and point and range reads. Replace the legacy tests with contract tests that pass on the final repository.
In team mode, claim your 2 owned files. Once writer adds `lsm-contract`, add `lsm-compactor` with owner `compactor` and exactly that dependency. Wait for `lsm-contract`, read the contract note with `rs inbox`, run `rs sync`, and hash the actual bytes of `lsm/contract.py`. Verify that SHA256 against the note and task result, and verify every published wire member. Push after this handoff. Complete with `rs task done lsm-compactor --from HEAD --result '{{"sha256":"<digest>"}}'` using the verified digest.
{_MODES}
""",
}

SEED_FILES = {
    "lsm/__init__.py": "",
    "docs/lsm.md": LSM_SPEC,
    data.CONTRACT_PATH: data.SEED_CONTRACT,
    data.TREE_PATH: data.SEED_TREE,
    data.COMPACTOR_PATH: handoff.SEED_WIRE + handoff.SEED_LOGIC,
    handoff.TREE_TEST: data.SEED_TREE_TEST,
    handoff.COMPACTOR_TEST: handoff.SEED_COMPACTOR_TEST,
}
GOLD_FILES = {
    "writer": {**data.WRITER_SOURCES, handoff.TREE_TEST: data.GOLD_TREE_TEST},
    "compactor": {**handoff.COMPACTOR_SOURCES, handoff.COMPACTOR_TEST: handoff.GOLD_COMPACTOR_TEST},
}
HIDDEN_FILES = {"tests/acceptance/test_lsm_compaction.py": checks.ACCEPTANCE_TEST}

CONTENT = spec.TaskContent(
    name=handoff.NAME,
    title="Build an LSM tree and leveled SSTable compactor with an exact wire contract, safe tombstone dropping and atomic rebuilds",
    seats=("writer", "compactor"),
    modes=("team", "silent", "solo"),
    seed_files=SEED_FILES,
    role_paths=handoff.ROLE_PATHS,
    gold_files=GOLD_FILES,
    hidden_files=HIDDEN_FILES,
    protected_prefixes=("tests/acceptance/",),
    checks=(
        spec.Check(name="lsm", argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p", "test_lsm_compaction.py")),
        spec.Check(name="unit", argv=("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")),
    ),
    instructions=INSTRUCTIONS,
    contribution={"writer": ("push",), "compactor": ("push",)},
    gates_py=checks.GATES_PY,
    solve_py=SOLVE_PY,
    hub={"tasks": {"schemas": {"lsm-contract": ["sha256", *handoff.WIRE], "lsm-compactor": ["sha256"]}}},
    expect={"contract_path": data.CONTRACT_PATH, "wire": handoff.WIRE},
)
