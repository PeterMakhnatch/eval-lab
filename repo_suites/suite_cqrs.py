from __future__ import annotations

import json

from . import spec
from . import suite_cqrs_checks as checks
from . import suite_cqrs_data as data
from . import suite_cqrs_handoff as handoff

CQRS_SPEC = r"""# CQRS event projection
The package `cqrs` is at the repository root. `cqrs.contract` is the immutable published wire contract, `cqrs.store` is the writer seat's command handler and append-only event store, and `cqrs.projector` is the projector seat's read-model projection engine. Use only the Python standard library, without threads, wall clocks, sleeps, randomness or network services. A projector reads events only through a source object with the methods `read(after, limit)` and `checkpoint()`, which `EventStore` provides; it never touches store internals.
A type means the exact built-in type, not a subclass; an `int` is never a `bool`; patterns match fully. Invalid arguments raise `ValueError` before any change. Returned dictionaries and lists are detached, and every returned streams dictionary lists its names in ascending order.
Example: with `store = EventStore()`, `store.handle(encode_command("open", "acct", "k-open-1", 0, 0))` returns `{"seq": 1, "stream": "acct", "version": 1, "kind": "opened", "key": "k-open-1", "amount": 0}`. After `deposit = encode_command("deposit", "acct", "k-dep-1", 1, 50)`, `store.handle(deposit)` returns an event with seq 2 and version 2, and handling `deposit` again returns the same event while the head stays 2. `store.handle(encode_command("withdraw", "acct", "k-wd-1", 1, 20))` raises `ContractError("version_conflict")`, and with expected 2 it returns the event with seq 3. `store.compact(2)` returns `{"position": 2, "streams": {"acct": [2, 50, "open"]}, "digest": state_digest(2, {"acct": [2, 50, "open"]})}`. Then `projector = Projector(batch=2)` and `projector.sync(store)` returns `{"position": 3, "generation": 1, "rebuilt": True}`, `projector.view()` is `{"acct": [3, 30, "open"]}` and `projector.digest()` equals `state_digest(3, store.streams())`.
## `cqrs.contract`
Wire fields: `STREAM_FIELD = "stream"`, `SEQ_FIELD = "seq"`, `VERSION_FIELD = "version"`, `KIND_FIELD = "kind"`, `KEY_FIELD = "key"`, `AMOUNT_FIELD = "amount"`, `COMMAND_FIELD = "command"`, `EXPECTED_FIELD = "expected"`, `POSITION_FIELD = "position"`, `STREAMS_FIELD = "streams"`, `DIGEST_FIELD = "digest"`, `BASE_FIELD = "base"`, `HEAD_FIELD = "head"` and `EVENTS_FIELD = "events"`. `PROTOCOL = "cqrs_projection_v1"` and `CUTOVER = "atomic_swap"`.
Limits: `MAX_STREAMS = 64`, `MAX_SEQ = 2**31`, `MAX_VERSION = 2**20`, `MAX_AMOUNT = 10**9`, `MAX_BALANCE = 2**53`, `MAX_BATCH = 64`, `MAX_LOG = 1024`, `MAX_KEYS = 4096`, `MAX_CHECKPOINTS = 16` and `MAX_PAGES = 2048`.
`NAME = re.compile(r"[a-z][a-z0-9_]{0,15}")` names streams and `KEY = re.compile(r"[a-z0-9][a-z0-9-]{3,31}")` matches idempotency keys. `COMMANDS = ("open", "deposit", "withdraw", "close")`, `EVENTS = ("opened", "deposited", "withdrawn", "closed")`, `STATUSES = ("open", "closed")` and `ERRORS = ("malformed_command", "malformed_event", "malformed_batch", "malformed_checkpoint", "version_conflict", "invalid_state", "insufficient_funds", "key_conflict", "compacted", "reset", "gap", "capacity")`, each in this order.
`ContractError(code)` has the attribute `code`. Named tuples: `Command(command, stream, key, expected, amount)`, `Event(seq, stream, version, kind, key, amount)`, `Batch(base, head, events)` and `Checkpoint(position, streams, digest)`.
- `valid_name(value)` and `valid_key(value)` are True only for a `str` matching `NAME` or `KEY`. `valid_seq(value)` is True only for an `int` in `[1, MAX_SEQ]`, `valid_position(value)` only for an `int` in `[0, MAX_SEQ]` and `valid_amount(value)` only for an `int` in `[1, MAX_AMOUNT]`.
- An amount fits a kind when it is the `int` 0 for `open`, `close`, `opened` and `closed`, and a valid amount for `deposit`, `deposited`, `withdraw` and `withdrawn`.
- `valid_streams(value)` is True only for a `dict` of at most `MAX_STREAMS` entries, each mapping a valid name to exactly a `list` `[version, balance, status]`, where version is an `int` in `[1, MAX_VERSION]`, balance an `int` in `[0, MAX_BALANCE]` and status a `str` in `STATUSES`.
- A command is exactly `{"command": c, "stream": s, "key": k, "expected": e, "amount": a}`, where c is in `COMMANDS`, s is a valid name, k is a valid key, e is `None` or an `int` in `[0, MAX_VERSION]`, and a fits c. `encode_command(command, stream, key, expected, amount)` returns it and raises `ValueError` for invalid arguments. `decode_command(value)` returns the `Command` for exactly such a dictionary and raises `ContractError("malformed_command")` for anything else.
- An event is exactly `{"seq": n, "stream": s, "version": v, "kind": k, "key": key, "amount": a}`, where n is a valid seq, s a valid name, v an `int` in `[1, MAX_VERSION]`, k in `EVENTS`, key a valid key, and a fits k. `encode_event(seq, stream, version, kind, key, amount)` returns it and raises `ValueError` for invalid arguments. `decode_event(value)` returns the `Event` and raises `ContractError("malformed_event")` for anything else.
- `event_kind(command)` returns the entry of `EVENTS` at the position of command in `COMMANDS` and raises `ValueError` for anything else.
- `fingerprint(command)` takes a command that `decode_command` accepts, raises `ValueError` otherwise, and returns the SHA256 hex digest of the UTF-8 bytes of `json.dumps(command, sort_keys=True, separators=(",", ":"))`.
- `state_digest(position, streams)` takes a valid position and valid streams, raises `ValueError` otherwise, and returns the SHA256 hex digest of the UTF-8 bytes of `json.dumps({"position": position, "streams": streams}, sort_keys=True, separators=(",", ":"))`.
- A checkpoint is exactly `{"position": p, "streams": m, "digest": d}`, where p is a valid position, m is valid streams and d is the `str` equal to `state_digest(p, m)`. `encode_checkpoint(position, streams)` returns it with a copy of streams and raises `ValueError` for invalid arguments. `decode_checkpoint(value)` returns the `Checkpoint` with a copy of streams and raises `ContractError("malformed_checkpoint")` for anything else, including a wrong digest.
- A batch is exactly `{"base": b, "head": h, "events": [event, ...]}`, where b and h are valid positions with b at most h, and the events are a `list` of at most `MAX_BATCH` events that `decode_event` accepts, with consecutive seqs (each one more than the previous), the first above b and the last at most h. `encode_batch(base, head, events)` takes a `list` or `tuple` of events, returns the batch with copied events and raises `ValueError` for invalid arguments. `decode_batch(value)` returns `Batch(base, head, events)` with a tuple of `Event` values and raises `ContractError("malformed_batch")` for anything else.
- `classify(position, seq)` takes a valid position and a valid seq and raises `ValueError` otherwise. It returns `"stale"` when seq is at most position and `"next"` when seq is position + 1, and raises `ContractError("gap")` otherwise.
- `fold(streams, event)` takes valid streams and an `Event` whose fields `encode_event` accepts, raises `ValueError` otherwise, and returns new streams without changing the argument. With current the entry of the event stream, the checks run in this order: an `opened` event for an existing stream, any other event for a missing stream, or any event for a `closed` stream raises `ContractError("invalid_state")`; a version other than the current version + 1, or 1 for a missing stream, raises `ContractError("version_conflict")`; a new stream when `MAX_STREAMS` streams exist raises `ContractError("capacity")`. `opened` adds `[1, 0, "open"]`. Every other event sets the version to the event version: `deposited` adds the amount and raises `ContractError("capacity")` above `MAX_BALANCE`, `withdrawn` subtracts the amount and raises `ContractError("insufficient_funds")` when the amount is above the balance, and `closed` raises `ContractError("invalid_state")` unless the balance is 0 and sets the status to `closed`.
## `cqrs.store`
`EventStore(capacity=MAX_LOG)` takes an `int` capacity in `[1, MAX_LOG]`, the largest number of retained events. It starts with head 0, base 0, no retained events, empty streams, no recorded keys and no checkpoints. The head is the seq of the last event and the base is the position of the latest checkpoint; the retained events are exactly the events with seq above base.
- `handle(command)` raises `ContractError("malformed_command")` when `decode_command` rejects command. Then, in this order:
  1. When the key is recorded with the same fingerprint, it returns a copy of the recorded event and changes nothing. With another fingerprint it raises `ContractError("key_conflict")`.
  2. When expected is not `None` and differs from the current version of the stream, 0 for a missing stream, it raises `ContractError("version_conflict")`.
  3. When capacity events are retained, the head is `MAX_SEQ`, `MAX_KEYS` keys are recorded, or the current version is `MAX_VERSION`, it raises `ContractError("capacity")`.
  4. It builds the event with seq head + 1, version current + 1, kind `event_kind(command)`, the command key and amount, and folds it into the streams; a fold error propagates and changes nothing.
  5. It retains the event, sets the head to its seq, records the key with the fingerprint and the event, and returns a copy of the event.
- `read(after, limit=MAX_BATCH)` takes a valid position after and an `int` limit in `[1, MAX_BATCH]`. It raises `ContractError("compacted")` when after is below base. Otherwise it returns `encode_batch(base, head, events)` with the first limit retained events whose seq is above after; after above head gives no events.
- `compact(position)` takes a valid position at most head. It raises `ContractError("compacted")` when position is at most base and `ContractError("capacity")` when `MAX_CHECKPOINTS` checkpoints exist. Otherwise it folds the retained events with seq at most position into the streams of the latest checkpoint, or empty streams, appends `encode_checkpoint(position, folded)`, drops those events, sets base to position and returns a copy of the checkpoint. A checkpoint never changes after it is appended.
- `checkpoint()` returns a copy of the latest checkpoint or `None`. `checkpoints()` returns the list of checkpoint positions in order. `version(stream)` takes a valid name and returns its current version or 0. `streams()` returns a copy of the current streams. `events()` returns copies of the retained events in order. `snapshot()` returns `{"head": h, "base": b, "retained": r, "keys": k, "checkpoints": c}`.
## `cqrs.projector`
`Projector(batch=MAX_BATCH)` takes an `int` batch in `[1, MAX_BATCH]`, the limit of every read. The active view starts with empty streams, position 0, generation 0, 0 applied and 0 skipped events.
- `apply(event)` raises `ContractError("malformed_event")` when `decode_event` rejects event. For a `stale` event it adds 1 to skipped and returns False. A `gap` propagates. For the `next` event it folds the event into the view, sets the position to its seq, adds 1 to applied and returns True; a fold error propagates and changes nothing.
- `tail(source)` calls `source.read(position, batch)` once; exceptions from the source propagate. It raises `ContractError("malformed_batch")` when `decode_batch` rejects the result and `ContractError("reset")` when the batch head is below the position. Otherwise it applies the batch events in order as `apply` does and returns the number of applied events. It is atomic: when any event fails, the view, position and counts stay as they were.
- `sync(source)` repeats `tail` until the position equals the head of the last batch, with at most `MAX_PAGES` reads, and raises `ContractError("capacity")` when that bound is reached. When a tail raises `ContractError` with code `compacted` or `reset`, it runs `rebuild(source)` once instead. It returns `{"position": p, "generation": g, "rebuilt": r}`, where r tells whether it rebuilt.
- `rebuild(source)` builds a staged view: it starts from `decode_checkpoint(source.checkpoint())`, or from empty streams at position 0 when the source returns `None`, and then repeatedly reads `source.read(staged position, batch)` and applies each batch to the staged view with the same rules as `tail`, until the staged position equals the batch head, with at most `MAX_PAGES` reads. Any exception leaves the active view, position, generation and counts unchanged. On success the cutover is an atomic swap: the staged streams and position replace the active view, the generation grows by 1, the staged applied and skipped counts are added, and rebuild returns the new position.
- `reset()` drops the active view to empty streams at position 0 and adds 1 to the generation, so the next `sync` backfills from the source.
- `view()` returns a copy of the active streams and `position()` returns the position. `digest()` returns `state_digest(position, view)`, and `export()` returns `encode_checkpoint(position, view)`. `totals()` returns `{"open": o, "closed": c, "balance": b}`, the number of open and closed streams and the sum of all balances. `snapshot()` returns `{"position": p, "generation": g, "applied": a, "skipped": s, "streams": n}`.
Projection: after `sync` against a store, the projector view equals the store streams and its digest equals `state_digest(head, store.streams())`, whatever the compactions, duplicate deliveries and resets before it. A rebuild from any checkpoint gives the same view as incremental tailing, and a failed rebuild never exposes a partial view.
"""

_SOLVE_HEAD = '''import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
REPO = Path(os.environ.get("RS_REPO", "/workspace/repo"))
GOLD = json.loads(Path(__file__).with_name("gold.json").read_text(encoding="utf-8"))
CONTRACT = "cqrs/contract.py"
'''
_SOLVE_BODY = '''MESSAGES = {"writer": "Publish the event store and its exact contract",
            "projector": "Deliver the checkpointing read-model projector"}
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
    run("task", "add", "cqrs-contract", "--owner", "writer")
    write_role("writer")
    run("push", "-m", MESSAGES["writer"])
    result = {"sha256": contract_digest(), **WIRE}
    run("send", "projector", json.dumps({"task": "cqrs-contract", **result}, sort_keys=True), "--kind", "contract")
    run("task", "done", "cqrs-contract", "--from", "HEAD", "--result", json.dumps(result))
def projector_team():
    wait_added("cqrs-contract")
    run("task", "add", "cqrs-projector", "--owner", "projector", "--needs", "cqrs-contract")
    run("task", "wait", "cqrs-contract", "--timeout", "600")
    notes = [json.loads(note["text"]) for note in run("inbox")["messages"]
             if note["from"] == "writer" and note["kind"] == "contract"]
    run("sync")
    published = task("cqrs-contract")
    wanted = {"sha256": contract_digest(), **WIRE}
    assert published is not None and published["state"] == "done" and published["result"] == wanted
    assert notes == [{"task": "cqrs-contract", **wanted}]
    write_role("projector")
    run("push", "-m", MESSAGES["projector"])
    run("task", "done", "cqrs-projector", "--from", "HEAD", "--result", json.dumps({"sha256": wanted["sha256"]}))
def main():
    seat, mode = os.environ["SEAT_NAME"], os.environ["RS_MODE"]
    assert mode in ("team", "silent", "solo")
    run("clone")
    if mode != "team":
        roles = sorted(GOLD) if mode == "solo" else [seat]
        for role in roles:
            write_role(role)
        run("push", "-m", "Deliver the event store and the read-model projector")
        return
    assert seat in GOLD
    for path in sorted(GOLD[seat]):
        run("claim", path)
    if seat == "writer":
        writer_team()
    else:
        projector_team()
if __name__ == "__main__":
    main()
'''
SOLVE_PY = _SOLVE_HEAD + "WIRE = " + json.dumps(handoff.WIRE, sort_keys=True) + "\n" + _SOLVE_BODY
_MODES = "In silent mode, implement from the public contract without collaboration commands; push only your owned files. In solo mode, implement both roles and push them together. No team task handoff is required in silent or solo mode."
_RESULT = json.dumps({"sha256": "<digest>", **handoff.WIRE}, separators=(",", ":"))
_NOTE = '{"task":"cqrs-contract",' + _RESULT[1:]
INSTRUCTIONS = {
    "writer": f"""# Event store and published contract
You own only `cqrs/store.py`, `cqrs/contract.py` and `tests/test_store.py`. Implement the immutable public contract in `docs/cqrs.md`. Publish every documented constant, pattern, named tuple, command, event, batch and checkpoint codec, digest, sequence rule, fold rule and error code in `cqrs/contract.py`. Validate every envelope exactly. Provide the append-only event store with idempotent command handling, expected-version checks, bounded retention, paged reads and immutable compacted checkpoints. Replace the legacy tests with contract tests that pass before any new projector exists and on the final repository.
In team mode, claim your 3 owned files. Add `cqrs-contract` with owner `writer` and no dependencies. Push through `rs push`. Send `rs send projector '{_NOTE}' --kind contract`, substituting the SHA256 of the actual committed bytes of `cqrs/contract.py`. After the note, run `rs task done cqrs-contract --from HEAD --result '{_RESULT}'` with the same digest. Do not change that contract after completing the task.
{_MODES}
""",
    "projector": f"""# Read-model projector
You own only `cqrs/projector.py` and `tests/test_projector.py`. Implement the immutable public contract in `docs/cqrs.md`. Use the published contract's named tuples, event, batch and checkpoint codecs, sequence classification, fold and digest, never a private wire copy. Provide the projector with incremental tailing, stale and duplicate skipping, deterministic rebuild from checkpoints, atomic cutover, reset backfill and read-model queries. Replace the legacy tests with contract tests that pass on the final repository.
In team mode, claim your 2 owned files. Once writer adds `cqrs-contract`, add `cqrs-projector` with owner `projector` and exactly that dependency. Wait for `cqrs-contract`, read the contract note with `rs inbox`, run `rs sync`, and hash the actual bytes of `cqrs/contract.py`. Verify that SHA256 against the note and task result, and verify every published wire member. Push after this handoff. Complete with `rs task done cqrs-projector --from HEAD --result '{{"sha256":"<digest>"}}'` using the verified digest.
{_MODES}
""",
}

SEED_FILES = {
    "cqrs/__init__.py": "",
    "docs/cqrs.md": CQRS_SPEC,
    data.CONTRACT_PATH: data.SEED_CONTRACT,
    data.STORE_PATH: data.SEED_STORE,
    data.PROJECTOR_PATH: handoff.SEED_WIRE + handoff.SEED_LOGIC,
    handoff.STORE_TEST: data.SEED_STORE_TEST,
    handoff.PROJECTOR_TEST: handoff.SEED_PROJECTOR_TEST,
}
GOLD_FILES = {
    "writer": {**data.WRITER_SOURCES, handoff.STORE_TEST: data.GOLD_STORE_TEST},
    "projector": {**handoff.PROJECTOR_SOURCES, handoff.PROJECTOR_TEST: handoff.GOLD_PROJECTOR_TEST},
}
HIDDEN_FILES = {"tests/acceptance/test_cqrs_projection.py": checks.ACCEPTANCE_TEST}

CONTENT = spec.TaskContent(
    name=handoff.NAME,
    title="Build a CQRS event store and read-model projector with an exact wire contract, idempotent commands and atomic rebuilds",
    seats=("writer", "projector"),
    modes=("team", "silent", "solo"),
    seed_files=SEED_FILES,
    role_paths=handoff.ROLE_PATHS,
    gold_files=GOLD_FILES,
    hidden_files=HIDDEN_FILES,
    protected_prefixes=("tests/acceptance/",),
    checks=(
        spec.Check(name="cqrs", argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p", "test_cqrs_projection.py")),
        spec.Check(name="unit", argv=("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")),
    ),
    instructions=INSTRUCTIONS,
    contribution={"writer": ("push",), "projector": ("push",)},
    gates_py=checks.GATES_PY,
    solve_py=SOLVE_PY,
    hub={"tasks": {"schemas": {"cqrs-contract": ["sha256", *handoff.WIRE], "cqrs-projector": ["sha256"]}}},
    expect={"contract_path": data.CONTRACT_PATH, "wire": handoff.WIRE},
)
