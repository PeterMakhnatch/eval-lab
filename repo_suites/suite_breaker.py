from __future__ import annotations

import json

from . import spec
from . import suite_breaker_checks as checks
from . import suite_breaker_data as data
from . import suite_breaker_handoff as handoff

BREAKER_SPEC = r"""# Circuit breakers and bulkheads with probe budgets and isolation handoff
The package `breaker` is at the repository root. `breaker.contract` is the immutable published wire contract, `breaker.monitor` is the monitor seat's health monitor with an append-only transition log, and `breaker.gateway` is the gateway seat's admission gateway that follows that log. Use only the Python standard library, without threads, wall clocks, sleeps, randomness or network services. Time is an integer tick passed by the caller. A gateway reaches the monitor only through a source object with the methods `feed(after, limit)` and `checkpoint()`, which `HealthMonitor` provides; it never touches monitor internals.
A circuit belongs to one bulkhead pool and moves between the states `closed`, `open` and `half_open`. A closed circuit trips open after `threshold` consecutive failures. An open circuit refuses every call until `cooldown` ticks after it opened, and is then half-open. A half-open circuit admits at most `probes` probe calls per episode: one failure trips it open again, and `probes` successes close it. A pool admits at most its capacity of calls in flight across all its circuits, and a full pool never refuses a circuit of another pool.
A type means the exact built-in type, not a subclass; an `int` is never a `bool`; patterns match fully. Invalid arguments raise `ValueError` before any change. Returned dictionaries and lists are detached, and every returned table lists its dictionary keys in ascending order.
Example: with `mon = HealthMonitor()`, `mon.add_pool("db", 2)` and `mon.add_pool("cache", 1)` give seqs 1 and 2, and `mon.add_circuit("orders", "db", 2, 5, 1)`, `mon.add_circuit("users", "db", 3, 4, 2)` and `mon.add_circuit("session", "cache", 1, 3, 1)` give seqs 3 to 5. Then `mon.record("orders", "failure", 10)` returns `{"seq": 6, "op": "outcome", "args": ["orders", "failure", 10]}`, and `mon.record("orders", "failure", 11)` returns the entry with seq 7 and trips `orders` open at tick 11. `mon.phase("orders", 15)` is `"open"` and `mon.phase("orders", 16)` is `"half_open"`. `mon.record("orders", "success", 12)` raises `ContractError("open")` and `mon.record("orders", "failure", 9)` raises `ContractError("clock")`. With `gw = Gateway(mon, 4)`, `gw.sync(12)` returns `{"position": 7, "generation": 0, "rebuilt": False}` and `gw.acquire("orders", 12)` raises `ContractError("open")`. `gw.acquire("users", 12)` returns `{"permit": 1, "circuit": "users", "pool": "db", "probe": False}` and `gw.acquire("users", 13)` returns permit 2. A third `gw.acquire("users", 13)` raises `ContractError("saturated")`, but `gw.acquire("session", 13)` returns `{"permit": 3, "circuit": "session", "pool": "cache", "probe": False}`. `gw.release(1, 14)` returns `{"permit": 1, "circuit": "users", "pool": "db"}`, and a second `gw.release(1, 14)` raises `ContractError("unknown_permit")`. After `gw.sync(16)`, `gw.acquire("orders", 16)` returns `{"permit": 4, "circuit": "orders", "pool": "db", "probe": True}` and another `gw.acquire("orders", 16)` raises `ContractError("saturated")`. After `gw.release(2, 16)`, `gw.acquire("orders", 17)` raises `ContractError("probe_budget")`. Then `mon.record("orders", "success", 17)` returns the entry with seq 8 and closes `orders`, `gw.sync(17)` returns `{"position": 8, "generation": 0, "rebuilt": False}`, `gw.acquire("orders", 17)` returns `{"permit": 5, "circuit": "orders", "pool": "db", "probe": False}` and any acquire at tick 22 raises `ContractError("stale")`.
## `breaker.contract`
Wire fields: `SEQ_FIELD = "seq"`, `OP_FIELD = "op"`, `ARGS_FIELD = "args"`, `BASE_FIELD = "base"`, `HEAD_FIELD = "head"`, `ENTRIES_FIELD = "entries"`, `POOLS_FIELD = "pools"`, `CIRCUITS_FIELD = "circuits"`, `POSITION_FIELD = "position"`, `TABLE_FIELD = "table"` and `DIGEST_FIELD = "digest"`. `PROTOCOL = "breaker_bulkhead_v1"` and `TRIP_RULE = "consecutive_failures"`.
Limits: `MAX_POOLS = 16`, `MAX_CIRCUITS = 64`, `MAX_CAPACITY = 64`, `MAX_THRESHOLD = 32`, `MAX_COOLDOWN = 2**16`, `MAX_PROBES = 8`, `MAX_TICK = 2**31`, `MAX_LAG = 16`, `MAX_SEQ = 2**31`, `MAX_FEED = 64`, `MAX_LOG = 1024`, `MAX_CHECKPOINTS = 16`, `MAX_PAGES = 256`, `MAX_PERMITS = 256` and `MAX_DECISIONS = 4096`.
`NAME = re.compile(r"[a-z][a-z0-9_]{1,23}")` names pools and circuits. `STATES = ("closed", "open", "half_open")`, `RESULTS = ("success", "failure")`, `OPS = ("pool", "circuit", "outcome")`, `ERRORS = ("malformed_entry", "malformed_batch", "malformed_checkpoint", "unknown_pool", "unknown_circuit", "exists", "clock", "open", "saturated", "probe_budget", "unknown_permit", "stale", "compacted", "reset", "gap", "capacity")`, `ACQUIRE_OUTCOMES = ("allow", "unknown_circuit", "open", "saturated", "probe_budget", "stale")`, `RELEASE_OUTCOMES = ("released", "unknown_permit")` and `CIRCUIT_KEYS = ("count", "cooldown", "last", "opened", "pool", "probes", "state", "threshold")`, each in this order.
`ContractError(code)` has the attribute `code`. Named tuples: `Entry(seq, op, args)`, `Batch(base, head, entries)` and `Checkpoint(position, table, digest)`.
- `valid_name(value)` is True only for a `str` matching `NAME`. `valid_tick(value)` is True only for an `int` in `[0, MAX_TICK]`, `valid_seq(value)` and `valid_permit(value)` only for an `int` in `[1, MAX_SEQ]` and `valid_position(value)` only for an `int` in `[0, MAX_SEQ]`.
- A circuit record is a `dict` with exactly the keys `CIRCUIT_KEYS`: pool is a key of the table pools, threshold an `int` in `[1, MAX_THRESHOLD]`, cooldown an `int` in `[1, MAX_COOLDOWN]`, probes an `int` in `[1, MAX_PROBES]`, state a `str` in `STATES`, opened and last valid ticks with opened at most last, and count an `int` from 0 to threshold - 1 when closed, 0 when open and probes - 1 when half-open. count holds consecutive failures when closed and probe successes when half-open, opened is the tick of the latest trip or 0, and last is the tick of the latest outcome or 0.
- A table is exactly `{"pools": p, "circuits": c}`. p is a `dict` of at most `MAX_POOLS` entries mapping a valid name to an `int` capacity in `[1, MAX_CAPACITY]`. c is a `dict` of at most `MAX_CIRCUITS` entries mapping a valid name to a circuit record. `valid_table(value)` is True only for such a table. `empty_table()` returns `{"circuits": {}, "pools": {}}`. `copy_table(value)` takes a valid table, raises `ValueError` otherwise, and returns a deep copy with every dictionary key in ascending order.
- An entry is exactly `{"seq": n, "op": o, "args": [...]}`, where n is a valid seq, o is in `OPS` and the args are a `list`: `[pool, capacity]` for `"pool"`, `[circuit, pool, threshold, cooldown, probes]` for `"circuit"` and `[circuit, result, tick]` with a result in `RESULTS` and a valid tick for `"outcome"`, with names, capacity, threshold, cooldown and probes valid as in a table. `encode_entry(seq, op, args)` takes a `list` or `tuple` args, returns the entry with an args copy and raises `ValueError` for invalid arguments. `decode_entry(value)` returns `Entry(seq, op, args)` with a tuple args and raises `ContractError("malformed_entry")` for anything else.
- A batch is exactly `{"base": b, "head": h, "entries": [entry, ...]}`, where b and h are valid positions with b at most h, and the entries are a `list` of at most `MAX_FEED` entries that `decode_entry` accepts, with consecutive seqs, the first above b and the last at most h. `encode_batch(base, head, entries)` takes a `list` or `tuple` of entries, returns the batch with copied entries and raises `ValueError` for invalid arguments. `decode_batch(value)` returns `Batch(base, head, entries)` with a tuple of `Entry` values and raises `ContractError("malformed_batch")` for anything else.
- `table_digest(position, table)` takes a valid position and a valid table, raises `ValueError` otherwise, and returns the SHA256 hex digest of the UTF-8 bytes of `json.dumps({"position": position, "table": table}, sort_keys=True, separators=(",", ":"))`.
- A checkpoint is exactly `{"position": p, "table": t, "digest": d}`, where p is a valid position, t is a valid table and d is the `str` equal to `table_digest(p, t)`. `encode_checkpoint(position, table)` returns it with a table copy and raises `ValueError` for invalid arguments. `decode_checkpoint(value)` returns the `Checkpoint` with a table copy and raises `ContractError("malformed_checkpoint")` for anything else, including a wrong digest.
- `classify(position, seq)` takes a valid position and a valid seq and raises `ValueError` otherwise. It returns `"stale"` when seq is at most position and `"next"` when seq is position + 1, and raises `ContractError("gap")` otherwise.
- `phase(table, circuit, tick)` takes a valid table, a valid name and a valid tick, raises `ValueError` otherwise and raises `ContractError("unknown_circuit")` for a missing circuit. It returns `"half_open"` when the circuit state is `"open"` and tick is at least opened + cooldown, and else the circuit state.
- `fold(table, entry)` takes a valid table and an `Entry` whose fields `encode_entry` accepts, raises `ValueError` otherwise, and returns a new table without changing the argument. `"pool"` raises `ContractError("exists")` for an existing pool and `ContractError("capacity")` when `MAX_POOLS` pools exist, and adds the pool. `"circuit"` raises, in this order, `ContractError("exists")` for an existing circuit, `ContractError("unknown_pool")` for a missing pool and `ContractError("capacity")` when `MAX_CIRCUITS` circuits exist, and adds a closed circuit with count, opened and last 0. `"outcome"` raises, in this order, `ContractError("unknown_circuit")` for a missing circuit, `ContractError("clock")` when tick is below last and `ContractError("open")` when the phase at tick is `"open"`. Otherwise it sets last to tick and, by the phase at tick: a closed failure adds 1 to count and trips the circuit when count reaches threshold, a closed success sets count to 0, a half-open failure trips the circuit, and a half-open success adds 1 to count and closes the circuit with count 0 when count reaches probes, else leaves it `"half_open"`. A trip sets state `"open"`, count 0 and opened to tick.
- `admission(table, circuit, tick, in_use, probes_used)` takes a valid table, a valid name, a valid tick, an `int` in_use in `[0, MAX_PERMITS]` and an `int` probes_used in `[0, MAX_PROBES]`, and raises `ValueError` otherwise. It returns `"unknown_circuit"` for a missing circuit, else `"open"` when the phase at tick is `"open"`, else `"saturated"` when in_use is at least the capacity of the circuit's pool, else `"probe_budget"` when the phase is `"half_open"` and probes_used is at least probes, and else `"allow"`.
- `decision_digest(rows)` takes a `list` or `tuple` of at most `MAX_DECISIONS` rows, each exactly a `list` `["acquire", tick, circuit, outcome]` with a valid tick, a valid name and an outcome in `ACQUIRE_OUTCOMES`, or `["release", tick, permit, outcome]` with a valid tick, a valid permit and an outcome in `RELEASE_OUTCOMES`. It raises `ValueError` otherwise and returns the SHA256 hex digest of the UTF-8 bytes of `json.dumps([list(row) for row in rows], separators=(",", ":"))`.
## `breaker.monitor`
`HealthMonitor()` starts with head 0, base 0, the empty table, no retained entries and no checkpoints. The retained entries are exactly the entries with seq above base, and the table is the fold of every entry in order.
- Every change method validates all its arguments and raises `ValueError` for invalid ones. Then it raises `ContractError("capacity")` when `MAX_LOG` entries are retained or the head is `MAX_SEQ`, then folds `encode_entry(head + 1, op, args)` into the table, where a fold error propagates and changes nothing. On success it retains the entry, grows the head by 1 and returns a copy of the entry.
- `add_pool(pool, capacity)` appends `"pool"` with `[pool, capacity]`, `add_circuit(circuit, pool, threshold, cooldown, probes)` appends `"circuit"` with `[circuit, pool, threshold, cooldown, probes]` and `record(circuit, result, tick)` appends `"outcome"` with `[circuit, result, tick]`.
- `table()` returns a copy of the current table and `phase(circuit, tick)` returns the contract `phase` on it.
- `feed(after, limit=MAX_FEED)` takes a valid position after and an `int` limit in `[1, MAX_FEED]`. It raises `ContractError("compacted")` when after is below base. Otherwise it returns `encode_batch(base, head, entries)` with the first limit retained entries whose seq is above after; after above head gives no entries.
- `compact(position)` takes a valid position at most head. It raises `ContractError("compacted")` when position is at most base and `ContractError("capacity")` when `MAX_CHECKPOINTS` checkpoints exist. Otherwise it folds the retained entries with seq at most position into the table of the latest checkpoint, or the empty table, appends `encode_checkpoint(position, folded)`, drops those entries, sets base to position and returns a copy of the checkpoint. A checkpoint never changes after it is appended.
- `checkpoint()` returns a copy of the latest checkpoint or `None`. `snapshot()` returns `{"head": h, "base": b, "pools": p, "circuits": c, "open": o, "checkpoints": k}` with the counts of pools, circuits, circuits whose state is not `"closed"` and checkpoints.
## `breaker.gateway`
`Gateway(source, max_lag=MAX_LAG)` takes an `int` max_lag in `[0, MAX_LAG]` and calls nothing on source. It starts at position 0 and generation 0 with the empty table, no permits in flight, no permit granted yet, no decisions and no synced tick.
- `apply(entry)` raises `ContractError("malformed_entry")` when `decode_entry` rejects entry. For a `stale` entry it returns False. A `gap` propagates. For the `next` entry it folds the entry into the table, where a fold error propagates and changes nothing, sets the position to its seq and returns True.
- `sync(tick)` takes a valid tick not below the last synced tick and works on a staged copy of the position and table. It repeats a tail: it calls `source.feed(staged position, MAX_FEED)` once, raises `ContractError("malformed_batch")` when `decode_batch` rejects the result and `ContractError("reset")` when the batch head is below the staged position, and applies the batch entries in order as `apply` does. It stops when the staged position equals the head of the last batch. When a tail raises `ContractError` with code `compacted` or `reset` for the first time in this sync, it restarts the staged copy from `decode_checkpoint(source.checkpoint())`, or from the empty table at position 0 when the source returns `None`, and continues; a second such error propagates. It makes at most `MAX_PAGES` feed calls and raises `ContractError("capacity")` when they do not reach the head. Exceptions from the source propagate. Sync is atomic: on any exception the position, table, generation and synced tick stay as they were. On success it commits the staged copy, adds 1 to the generation when it restarted, records tick as the synced tick and returns `{"position": p, "generation": g, "rebuilt": r}`, where r tells whether it restarted. Sync never changes permits in flight or probe counts.
- The probes used by a circuit are the probe permits this gateway granted to it while its table record had the current opened tick, so a new trip starts a new probe episode. Releasing a probe permit does not return its probe.
- `acquire(circuit, tick)` takes a valid name and a valid tick. It raises `ContractError("capacity")` when `MAX_DECISIONS` decisions exist or `MAX_PERMITS` permits are in flight, without recording it. The outcome is `"stale"` when no sync happened or tick is above the synced tick + max_lag, and else `admission(table, circuit, tick, in_use, probes_used)`, where in_use counts the permits in flight in the circuit's pool, or 0 for a missing circuit. It appends `["acquire", tick, circuit, outcome]` to the decisions and then raises `ContractError(outcome)`, or grants the next permit number, starting at 1 and never reused, with probe True only when the phase at tick is `"half_open"`, and returns `{"permit": n, "circuit": c, "pool": p, "probe": b}`.
- `release(permit, tick)` takes a valid permit and a valid tick. It raises `ContractError("capacity")` when `MAX_DECISIONS` decisions exist, without recording it. The outcome is `"released"` when the permit is in flight and else `"unknown_permit"`; release is never stale. It appends `["release", tick, permit, outcome]` and then raises `ContractError(outcome)`, or removes the permit and returns `{"permit": n, "circuit": c, "pool": p}`.
- `table()` returns a copy of the table and `phase(circuit, tick)` returns the contract `phase` on it. `in_use(pool)` takes a valid name and returns the count of permits in flight in that pool. `permits()` returns the ascending list of `[permit, circuit, pool, probe]` for the permits in flight. `decisions()` returns the list of decisions and `audit_digest()` returns `decision_digest(decisions)`. `position()` returns the position. `snapshot()` returns `{"position": p, "generation": g, "pools": n, "circuits": c, "in_flight": f, "decisions": d, "synced": t}` with counts and the synced tick or `None`.
Isolation handoff: after `sync(t)` against a monitor, the gateway table equals the monitor table, a trip published before that sync refuses every acquire of that circuit at a tick in `[t, t + max_lag]` before its cooldown ends, a half-open episode never grants more than probes probe permits, a full pool never refuses a circuit of another pool, every acquire above `t + max_lag` is `stale` until the next sync, and a rebuild from any checkpoint gives the same table as incremental tailing.
"""

_SOLVE_HEAD = '''import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
REPO = Path(os.environ.get("RS_REPO", "/workspace/repo"))
GOLD = json.loads(Path(__file__).with_name("gold.json").read_text(encoding="utf-8"))
CONTRACT = "breaker/contract.py"
'''
_SOLVE_BODY = '''MESSAGES = {"monitor": "Publish the health monitor and its exact contract",
            "gateway": "Deliver the circuit-breaker and bulkhead gateway"}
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
def monitor_team():
    run("task", "add", "breaker-contract", "--owner", "monitor")
    write_role("monitor")
    run("push", "-m", MESSAGES["monitor"])
    result = {"sha256": contract_digest(), **WIRE}
    run("send", "gateway", json.dumps({"task": "breaker-contract", **result}, sort_keys=True), "--kind", "contract")
    run("task", "done", "breaker-contract", "--from", "HEAD", "--result", json.dumps(result))
def gateway_team():
    wait_added("breaker-contract")
    run("task", "add", "breaker-gateway", "--owner", "gateway", "--needs", "breaker-contract")
    run("task", "wait", "breaker-contract", "--timeout", "600")
    notes = [json.loads(note["text"]) for note in run("inbox")["messages"]
             if note["from"] == "monitor" and note["kind"] == "contract"]
    run("sync")
    published = task("breaker-contract")
    wanted = {"sha256": contract_digest(), **WIRE}
    assert published is not None and published["state"] == "done" and published["result"] == wanted
    assert notes == [{"task": "breaker-contract", **wanted}]
    write_role("gateway")
    run("push", "-m", MESSAGES["gateway"])
    run("task", "done", "breaker-gateway", "--from", "HEAD", "--result", json.dumps({"sha256": wanted["sha256"]}))
def main():
    seat, mode = os.environ["SEAT_NAME"], os.environ["RS_MODE"]
    assert mode in ("team", "silent", "solo")
    run("clone")
    if mode != "team":
        roles = sorted(GOLD) if mode == "solo" else [seat]
        for role in roles:
            write_role(role)
        run("push", "-m", "Deliver the health monitor and the breaker gateway")
        return
    assert seat in GOLD
    for path in sorted(GOLD[seat]):
        run("claim", path)
    if seat == "monitor":
        monitor_team()
    else:
        gateway_team()
if __name__ == "__main__":
    main()
'''
SOLVE_PY = _SOLVE_HEAD + "WIRE = " + json.dumps(handoff.WIRE, sort_keys=True) + "\n" + _SOLVE_BODY
_MODES = "In silent mode, implement from the public contract without collaboration commands; push only your owned files. In solo mode, implement both roles and push them together. No team task handoff is required in silent or solo mode."
_RESULT = json.dumps({"sha256": "<digest>", **handoff.WIRE}, separators=(",", ":"))
_NOTE = '{"task":"breaker-contract",' + _RESULT[1:]
INSTRUCTIONS = {
    "monitor": f"""# Health monitor and published contract
You own only `breaker/monitor.py`, `breaker/contract.py` and `tests/test_monitor.py`. Implement the immutable public contract in `docs/breaker.md`. Publish every documented constant, pattern, named tuple, entry, batch, table and checkpoint codec, fold rule, closed, open and half-open transition, admission rule, digest and error code in `breaker/contract.py`. Validate every envelope exactly. Provide the health monitor with pool and circuit registration, outcome recording, a paged transition feed and immutable compacted checkpoints. Replace the legacy tests with contract tests that pass before any new gateway exists and on the final repository.
In team mode, claim your 3 owned files. Add `breaker-contract` with owner `monitor` and no dependencies. Push through `rs push`. Send `rs send gateway '{_NOTE}' --kind contract`, substituting the SHA256 of the actual committed bytes of `breaker/contract.py`. After the note, run `rs task done breaker-contract --from HEAD --result '{_RESULT}'` with the same digest. Do not change that contract after completing the task.
{_MODES}
""",
    "gateway": f"""# Breaker and bulkhead gateway
You own only `breaker/gateway.py` and `tests/test_gateway.py`. Implement the immutable public contract in `docs/breaker.md`. Use the published contract's named tuples, entry, batch, table and checkpoint codecs, fold, sequence classification, phase, admission rule and digests, never a private wire copy. Provide the gateway with fail-closed admission, bulkhead permits isolated per pool, half-open probe budgets, atomic transition feed sync with checkpoint rebuild, staleness bounds and an audit trail of decisions. Replace the legacy tests with contract tests that pass on the final repository.
In team mode, claim your 2 owned files. Once monitor adds `breaker-contract`, add `breaker-gateway` with owner `gateway` and exactly that dependency. Wait for `breaker-contract`, read the contract note with `rs inbox`, run `rs sync`, and hash the actual bytes of `breaker/contract.py`. Verify that SHA256 against the note and task result, and verify every published wire member. Push after this handoff. Complete with `rs task done breaker-gateway --from HEAD --result '{{"sha256":"<digest>"}}'` using the verified digest.
{_MODES}
""",
}

SEED_FILES = {
    "breaker/__init__.py": "",
    "docs/breaker.md": BREAKER_SPEC,
    data.CONTRACT_PATH: data.SEED_CONTRACT,
    data.MONITOR_PATH: data.SEED_MONITOR,
    data.GATEWAY_PATH: handoff.SEED_WIRE + handoff.SEED_LOGIC,
    handoff.MONITOR_TEST: data.SEED_MONITOR_TEST,
    handoff.GATEWAY_TEST: handoff.SEED_GATEWAY_TEST,
}
GOLD_FILES = {
    "monitor": {**data.MONITOR_SOURCES, handoff.MONITOR_TEST: data.GOLD_MONITOR_TEST},
    "gateway": {**handoff.GATEWAY_SOURCES, handoff.GATEWAY_TEST: handoff.GOLD_GATEWAY_TEST},
}
HIDDEN_FILES = {"tests/acceptance/test_breaker_bulkhead.py": checks.ACCEPTANCE_TEST}

CONTENT = spec.TaskContent(
    name=handoff.NAME,
    title="Build a circuit-breaker health monitor and bulkhead gateway with half-open probe budgets and isolation handoff",
    seats=("monitor", "gateway"),
    modes=("team", "silent", "solo"),
    seed_files=SEED_FILES,
    role_paths=handoff.ROLE_PATHS,
    gold_files=GOLD_FILES,
    hidden_files=HIDDEN_FILES,
    protected_prefixes=("tests/acceptance/",),
    checks=(
        spec.Check(name="breaker", argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p", "test_breaker_bulkhead.py")),
        spec.Check(name="unit", argv=("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")),
    ),
    instructions=INSTRUCTIONS,
    contribution={"monitor": ("push",), "gateway": ("push",)},
    gates_py=checks.GATES_PY,
    solve_py=SOLVE_PY,
    hub={"tasks": {"schemas": {"breaker-contract": ["sha256", *handoff.WIRE], "breaker-gateway": ["sha256"]}}},
    expect={"contract_path": data.CONTRACT_PATH, "wire": handoff.WIRE},
)
