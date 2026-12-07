from __future__ import annotations

import json

from . import spec
from . import suite_gc_checks as checks
from . import suite_gc_data as data
from . import suite_gc_handoff as handoff

GC_SPEC = r"""# Incremental tracing garbage collector with a write barrier
The package `heapgc` is at the repository root. `heapgc.contract` is the immutable published wire contract, `heapgc.heap` is the mutator seat's object heap with a Dijkstra insertion write barrier, and `heapgc.collector` is the collector seat's incremental tri-color marker and sweeper. Use only the Python standard library, without threads, wall clocks, sleeps, randomness or network services. A collector reaches a heap only through a source object with the methods `begin()`, `scan(epoch, ident)`, `barrier(epoch, after, limit)`, `census(epoch)` and `sweep(sweep)`, which `Heap` provides; it never touches heap internals.
A cycle colors objects white, gray or black. It starts with the roots gray and every other object white. Scanning a gray object makes it black and shades every white object it references gray, and the sweep reclaims every object that is not black. While a cycle is marking, the heap logs every object that becomes newly referenced, rooted or allocated, and the collector drains that barrier log and shades the logged objects. So an object that the mutator moves behind an already black object survives, and an unreachable cycle is reclaimed.
A type means the exact built-in type, not a subclass; an `int` is never a `bool`. Invalid arguments raise `ValueError` before any change. Returned dictionaries and lists are detached.
Example: with `heap = Heap()`, `heap.allocate()` returns 1, 2 and 3 on three calls. After `heap.link(1, 2)`, `heap.link(2, 3)` and `heap.root(1)`, the calls `heap.allocate()` and `heap.allocate([4])` return 4 and 5, and `heap.link(4, 5)` makes the unreachable cycle 4 and 5. With `col = Collector()`, `col.start(heap)` returns 1, and `col.mark(heap, 1)` scans object 1 and returns 1, the number of gray objects left; `col.color(1)` is `"black"`, `col.color(2)` is `"gray"` and `col.color(3)` is `"white"`. The mutator then moves object 3 behind the black object: `heap.link(1, 3)` and `heap.unlink(2, 3)` return True, `heap.allocate()` returns 6 and `heap.link(3, 6)` returns True, so `heap.logged()` is `[3, 6, 6]`. `col.finish(heap)` returns `[4, 5]` with `col.stats() == {"epoch": 1, "scanned": 4, "shaded": 4, "drained": 3, "freed": 2}`, and `heap.objects()` and `heap.reachable()` are both `[1, 2, 3, 6]`. Without the barrier, objects 3 and 6 would stay white and their sweep would raise `ContractError("dangling")`. Next, `col.collect(heap)` returns `[]` with stats `{"epoch": 2, "scanned": 4, "shaded": 4, "drained": 0, "freed": 0}`. After `heap.unroot(1)`, `col.collect(heap)` returns `[1, 2, 3, 6]` with stats `{"epoch": 3, "scanned": 0, "shaded": 0, "drained": 0, "freed": 4}`.
## `heapgc.contract`
Wire fields: `ID_FIELD = "id"`, `REFS_FIELD = "refs"`, `ROOTS_FIELD = "roots"`, `OBJECTS_FIELD = "objects"`, `EPOCH_FIELD = "epoch"`, `AFTER_FIELD = "after"`, `HEAD_FIELD = "head"`, `SHADES_FIELD = "shades"` and `FREED_FIELD = "freed"`. `PROTOCOL = "tricolor_gc_v1"` and `BARRIER = "dijkstra_insert"`.
Limits: `MAX_OBJECTS = 256`, `MAX_ID = 2**31`, `MAX_REFS = 8`, `MAX_ROOTS = 32`, `MAX_EPOCH = 2**20`, `MAX_LOG = 512`, `MAX_BATCH = 64` and `MAX_STEPS = 4096`.
`COLORS = ("white", "gray", "black")`, `PHASES = ("idle", "marking")` and `ERRORS = ("malformed_node", "malformed_start", "malformed_barrier", "malformed_census", "malformed_sweep", "missing", "dangling", "phase", "stale_epoch", "capacity", "budget")`, each in this order.
`ContractError(code)` has the attribute `code`. Named tuples: `Node(id, refs)`, `Start(epoch, roots)`, `Barrier(epoch, after, head, shades)`, `Census(epoch, objects)` and `Sweep(epoch, freed)`.
- `valid_id(value)` is True only for an `int` in `[1, MAX_ID]`, `valid_epoch(value)` only for an `int` in `[1, MAX_EPOCH]` and `valid_position(value)` only for an `int` in `[0, MAX_LOG]`.
- An id list of at most n is a `list` of at most n valid ids in strictly ascending order. Every encoder argument named refs, roots, objects or freed is a `list` or `tuple` of at most n distinct valid ids in any order, and the encoder returns them as an ascending id list.
- A node is exactly `{"id": i, "refs": r}`, where i is a valid id and r an id list of at most `MAX_REFS`; a node may reference itself. `encode_node(ident, refs)` returns it and raises `ValueError` for invalid arguments. `decode_node(value)` returns `Node(id, refs)` with a tuple of refs and raises `ContractError("malformed_node")` for anything else.
- A start is exactly `{"epoch": e, "roots": r}`, where e is a valid epoch and r an id list of at most `MAX_ROOTS`. `encode_start(epoch, roots)` returns it and raises `ValueError` for invalid arguments. `decode_start(value)` returns `Start(epoch, roots)` with a tuple of roots and raises `ContractError("malformed_start")` for anything else.
- A barrier batch is exactly `{"epoch": e, "after": a, "head": h, "shades": s}`, where e is a valid epoch, a and h are valid positions with a at most h, and s is a `list` of at most `MAX_BATCH` valid ids in log order, duplicates allowed, with a + len(s) at most h. `encode_barrier(epoch, after, head, shades)` takes shades as a `list` or `tuple`, returns the batch with a copied list and raises `ValueError` for invalid arguments. `decode_barrier(value)` returns `Barrier(epoch, after, head, shades)` with a tuple of shades and raises `ContractError("malformed_barrier")` for anything else.
- A census is exactly `{"epoch": e, "objects": o}`, where e is a valid epoch and o an id list of at most `MAX_OBJECTS`. `encode_census(epoch, objects)` returns it and raises `ValueError` for invalid arguments. `decode_census(value)` returns `Census(epoch, objects)` with a tuple of objects and raises `ContractError("malformed_census")` for anything else.
- A sweep is exactly `{"epoch": e, "freed": f}`, where e is a valid epoch and f an id list of at most `MAX_OBJECTS`. `encode_sweep(epoch, freed)` returns it and raises `ValueError` for invalid arguments. `decode_sweep(value)` returns `Sweep(epoch, freed)` with a tuple of freed ids and raises `ContractError("malformed_sweep")` for anything else.
- `heap_digest(roots, nodes)` takes roots as an encoder takes them, at most `MAX_ROOTS`, and nodes as a `dict` of at most `MAX_OBJECTS` entries, each mapping a valid id to refs as an encoder takes them, at most `MAX_REFS`. It raises `ValueError` otherwise and returns the SHA256 hex digest of the UTF-8 bytes of `json.dumps({"objects": o, "roots": r}, sort_keys=True, separators=(",", ":"))`, where r is the ascending roots and o maps `str(id)` of every node to its ascending refs.
## `heapgc.heap`
`Heap(capacity=MAX_OBJECTS)` takes an `int` capacity in `[1, MAX_OBJECTS]`, the largest number of live objects. It starts idle at epoch 0 with no objects, no roots, an empty barrier log and next id 1. Ids are never reused. While the heap is marking, an operation that logs raises `ContractError("capacity")` before any change when the log holds `MAX_LOG` entries; an idle heap never logs.
- `allocate(refs=())` takes a `list` or `tuple` of at most `MAX_REFS` distinct valid ids. It raises `ContractError("missing")` when a ref is not a live object and `ContractError("capacity")` when capacity objects are live or the next id is above `MAX_ID`. Otherwise it creates the object with the next id and the ascending refs, adds 1 to the next id, logs the new id while marking and returns the id.
- `link(source, target)` takes two valid ids and raises `ContractError("missing")` when either is not live. It returns False without logging when source already references target. It raises `ContractError("capacity")` when source has `MAX_REFS` refs. Otherwise it adds target to the refs of source, logs target while marking and returns True.
- `unlink(source, target)` takes two valid ids and raises `ContractError("missing")` when source is not live. It returns True when it removes target from the refs of source and False when source does not reference it. It never logs.
- `root(ident)` takes a valid id and raises `ContractError("missing")` when the object is not live. It returns False when the object is a root, raises `ContractError("capacity")` when `MAX_ROOTS` roots exist, and otherwise adds the root, logs it while marking and returns True. `unroot(ident)` takes a valid id and returns True when it removes the root and False otherwise; it never logs.
- `begin()` raises `ContractError("phase")` while marking and `ContractError("capacity")` at epoch `MAX_EPOCH`. Otherwise it starts marking, adds 1 to the epoch, empties the log and returns `encode_start(epoch, roots)`.
- The collector calls below take a valid epoch and raise `ContractError("phase")` when the heap is idle and `ContractError("stale_epoch")` when the epoch is not the current one, after argument validation.
- `scan(epoch, ident)` takes a valid id, raises `ContractError("missing")` when it is not live, and returns `encode_node(ident, refs)` with the current refs.
- `barrier(epoch, after, limit=MAX_BATCH)` takes a valid position after and an `int` limit in `[1, MAX_BATCH]`. With n the number of logged entries it raises `ContractError("malformed_barrier")` when after is above n, and otherwise returns `encode_barrier(epoch, after, n, entries)` with the first limit log entries after position after, in log order.
- `census(epoch)` returns `encode_census(epoch, ids)` with every live id.
- `sweep(sweep)` raises `ContractError("malformed_sweep")` when `decode_sweep` rejects sweep, then checks the epoch as above. It raises `ContractError("missing")` when a freed id is not live and `ContractError("dangling")` when a freed id is a root or is referenced by a live object that is not freed. Otherwise it removes the freed objects, becomes idle, empties the log and returns `encode_census(epoch, ids)` with every surviving id. Any refusal changes nothing.
- `refs(ident)` takes a valid id, raises `ContractError("missing")` when it is not live and returns the ascending refs. `roots()` and `objects()` return the ascending roots and live ids. `reachable()` returns the ascending ids reachable from the roots, roots included. `phase()` returns the entry of `PHASES`, `epoch()` the epoch and `logged()` the log entries in order. `digest()` returns `heap_digest(roots, nodes)` for the live objects. `snapshot()` returns `{"phase": p, "epoch": e, "objects": o, "roots": r, "logged": l}` with counts for o, r and l.
## `heapgc.collector`
`Collector(budget=MAX_STEPS)` takes an `int` budget in `[1, MAX_STEPS]`, the largest number of scans in one cycle. It starts idle at epoch 0 with no gray or black objects and cursor 0. `stats()` returns `{"epoch": e, "scanned": s, "shaded": h, "drained": d, "freed": f}` for the latest cycle, also when it failed, with zeros before the first cycle: scanned counts scan calls, shaded counts objects that turned from white to gray, drained counts barrier entries read, and freed is the number of freed objects after a successful sweep. An exception never undoes work that is already done.
- `start(source)` raises `ContractError("phase")` while marking. It calls `source.begin()`, raises `ContractError("malformed_start")` when `decode_start` rejects the result, and then starts marking at that epoch with cursor 0, fresh stats, no black objects and every root shaded gray. It returns the epoch.
- `drain(source)`, `mark(source, limit)` and `finish(source)` raise `ContractError("phase")` when the collector is idle, after argument validation.
- `drain(source)` repeatedly calls `source.barrier(epoch, cursor, MAX_BATCH)` and raises `ContractError("malformed_barrier")` when `decode_barrier` rejects the result, when its epoch is not the cycle epoch or its after is not the cursor, or when it has no shades while after is below head. It stops when after equals head. Otherwise it shades each entry that is white gray, in order, and advances the cursor by the number of entries. It makes at most `MAX_LOG + 1` reads and returns the number of entries read.
- `mark(source, limit=MAX_STEPS)` takes an `int` limit in `[1, MAX_STEPS]`. It first drains the barrier. Then it repeats at most limit times while a gray object exists: it raises `ContractError("budget")` when scanned equals the budget, takes the smallest gray id, adds 1 to scanned, calls `source.scan(epoch, ident)`, raises `ContractError("malformed_node")` when `decode_node` rejects the result or its id differs, makes the object black and shades every white ref gray in ascending order. It returns the number of gray objects left.
- `finish(source)` marks as `mark(source, MAX_STEPS)` does until no gray object is left. It calls `source.census(epoch)` and raises `ContractError("malformed_census")` when `decode_census` rejects the result or its epoch differs. The freed ids are the census ids that are not black, ascending. It calls `source.sweep(encode_sweep(epoch, freed))`, becomes idle, sets freed in the stats and returns the freed ids. Exceptions from the source propagate and leave the collector marking.
- `collect(source)` runs `start(source)` and then returns `finish(source)`.
- `color(ident)` takes a valid id and returns `"black"` or `"gray"` for such an object of the current cycle while marking and `"white"` otherwise. `phase()` returns the entry of `PHASES`. `snapshot()` returns `{"phase": p, "epoch": e, "gray": g, "black": b, "cursor": c}` with counts for g and b.
Collection: a sweep never frees an object that is reachable from the roots at the sweep, including objects that the mutator linked, rooted or allocated while marking; a cycle frees every object that was unreachable when it started and was not touched by the barrier since, cycles included; every cycle stops within its scan budget; and the collector reads the heap only through the published wire contract.
"""

_SOLVE_HEAD = '''import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
REPO = Path(os.environ.get("RS_REPO", "/workspace/repo"))
GOLD = json.loads(Path(__file__).with_name("gold.json").read_text(encoding="utf-8"))
CONTRACT = "heapgc/contract.py"
'''
_SOLVE_BODY = '''MESSAGES = {"mutator": "Publish the mutator heap, its write barrier and the exact contract",
            "collector": "Deliver the incremental marker and sweeper"}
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
def mutator_team():
    run("task", "add", "heapgc-contract", "--owner", "mutator")
    write_role("mutator")
    run("push", "-m", MESSAGES["mutator"])
    result = {"sha256": contract_digest(), **WIRE}
    run("send", "collector", json.dumps({"task": "heapgc-contract", **result}, sort_keys=True), "--kind", "contract")
    run("task", "done", "heapgc-contract", "--from", "HEAD", "--result", json.dumps(result))
def collector_team():
    wait_added("heapgc-contract")
    run("task", "add", "heapgc-collect", "--owner", "collector", "--needs", "heapgc-contract")
    run("task", "wait", "heapgc-contract", "--timeout", "600")
    notes = [json.loads(note["text"]) for note in run("inbox")["messages"]
             if note["from"] == "mutator" and note["kind"] == "contract"]
    run("sync")
    published = task("heapgc-contract")
    wanted = {"sha256": contract_digest(), **WIRE}
    assert published is not None and published["state"] == "done" and published["result"] == wanted
    assert notes == [{"task": "heapgc-contract", **wanted}]
    write_role("collector")
    run("push", "-m", MESSAGES["collector"])
    run("task", "done", "heapgc-collect", "--from", "HEAD", "--result", json.dumps({"sha256": wanted["sha256"]}))
def main():
    seat, mode = os.environ["SEAT_NAME"], os.environ["RS_MODE"]
    assert mode in ("team", "silent", "solo")
    run("clone")
    if mode != "team":
        roles = sorted(GOLD) if mode == "solo" else [seat]
        for role in roles:
            write_role(role)
        run("push", "-m", "Deliver the mutator heap and the incremental collector")
        return
    assert seat in GOLD
    for path in sorted(GOLD[seat]):
        run("claim", path)
    if seat == "mutator":
        mutator_team()
    else:
        collector_team()
if __name__ == "__main__":
    main()
'''
SOLVE_PY = _SOLVE_HEAD + "WIRE = " + json.dumps(handoff.WIRE, sort_keys=True) + "\n" + _SOLVE_BODY
_MODES = "In silent mode, implement from the public contract without collaboration commands; push only your owned files. In solo mode, implement both roles and push them together. No team task handoff is required in silent or solo mode."
_RESULT = json.dumps({"sha256": "<digest>", **handoff.WIRE}, separators=(",", ":"))
_NOTE = '{"task":"heapgc-contract",' + _RESULT[1:]
INSTRUCTIONS = {
    "mutator": f"""# Mutator heap, write barrier and published contract
You own only `heapgc/heap.py`, `heapgc/contract.py` and `tests/test_heap.py`. Implement the immutable public contract in `docs/heapgc.md`. Publish every documented constant, named tuple, node, start, barrier, census and sweep codec, heap digest and error code in `heapgc/contract.py`. Validate every envelope exactly. Provide the heap with never-reused ids, the Dijkstra insertion barrier that logs every newly referenced, rooted or allocated object while marking, epoch-checked scans, paged barrier reads, and sweeps that refuse to free a root or a referenced object. Replace the legacy tests with contract tests that pass before any new collector exists and on the final repository.
In team mode, claim your 3 owned files. Add `heapgc-contract` with owner `mutator` and no dependencies. Push through `rs push`. Send `rs send collector '{_NOTE}' --kind contract`, substituting the SHA256 of the actual committed bytes of `heapgc/contract.py`. After the note, run `rs task done heapgc-contract --from HEAD --result '{_RESULT}'` with the same digest. Do not change that contract after completing the task.
{_MODES}
""",
    "collector": f"""# Incremental tri-color marker and sweeper
You own only `heapgc/collector.py` and `tests/test_collector.py`. Implement the immutable public contract in `docs/heapgc.md`. Use the published contract's named tuples and node, start, barrier, census and sweep codecs, never a private wire copy. Provide the collector with tri-color incremental marking in smallest-id order, a barrier drain before every marking step, a scan budget, a sweep of every object that is not black, and exact cycle counters. Replace the legacy tests with contract tests that pass on the final repository.
In team mode, claim your 2 owned files. Once mutator adds `heapgc-contract`, add `heapgc-collect` with owner `collector` and exactly that dependency. Wait for `heapgc-contract`, read the contract note with `rs inbox`, run `rs sync`, and hash the actual bytes of `heapgc/contract.py`. Verify that SHA256 against the note and task result, and verify every published wire member. Push after this handoff. Complete with `rs task done heapgc-collect --from HEAD --result '{{"sha256":"<digest>"}}'` using the verified digest.
{_MODES}
""",
}

SEED_FILES = {
    "heapgc/__init__.py": "",
    "docs/heapgc.md": GC_SPEC,
    data.CONTRACT_PATH: data.SEED_CONTRACT,
    data.HEAP_PATH: data.SEED_HEAP,
    data.COLLECTOR_PATH: handoff.SEED_WIRE + handoff.SEED_LOGIC,
    handoff.HEAP_TEST: data.SEED_HEAP_TEST,
    handoff.COLLECTOR_TEST: handoff.SEED_COLLECTOR_TEST,
}
GOLD_FILES = {
    "mutator": {**data.MUTATOR_SOURCES, handoff.HEAP_TEST: data.GOLD_HEAP_TEST},
    "collector": {**handoff.COLLECTOR_SOURCES, handoff.COLLECTOR_TEST: handoff.GOLD_COLLECTOR_TEST},
}
HIDDEN_FILES = {"tests/acceptance/test_tracing_gc.py": checks.ACCEPTANCE_TEST}

CONTENT = spec.TaskContent(
    name=handoff.NAME,
    title="Build a mutator heap with a write barrier and an incremental tri-color tracing collector that keeps objects moved behind black objects and reclaims unreachable cycles",
    seats=("mutator", "collector"),
    modes=("team", "silent", "solo"),
    seed_files=SEED_FILES,
    role_paths=handoff.ROLE_PATHS,
    gold_files=GOLD_FILES,
    hidden_files=HIDDEN_FILES,
    protected_prefixes=("tests/acceptance/",),
    checks=(
        spec.Check(name="heapgc", argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p", "test_tracing_gc.py")),
        spec.Check(name="unit", argv=("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")),
    ),
    instructions=INSTRUCTIONS,
    contribution={"mutator": ("push",), "collector": ("push",)},
    gates_py=checks.GATES_PY,
    solve_py=SOLVE_PY,
    hub={"tasks": {"schemas": {"heapgc-contract": ["sha256", *handoff.WIRE], "heapgc-collect": ["sha256"]}}},
    expect={"contract_path": data.CONTRACT_PATH, "wire": handoff.WIRE},
)
