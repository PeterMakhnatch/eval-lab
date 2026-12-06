from __future__ import annotations

import json

from . import spec
from . import suite_ring_checks as checks
from . import suite_ring_data as data
from . import suite_ring_handoff as handoff

RING_SPEC = r"""# Consistent hash ring with quorum routing
The package `ring` is at the repository root. `ring.contract` is the immutable published wire contract, `ring.topology` is the coordinator seat's virtual-node ring and replica nodes, and `ring.router` is the router seat's quorum router. Use only the Python standard library, without threads, wall clocks, sleeps, randomness or network services. The router talks to replica nodes only through plain request dictionaries that a `send(node, request)` callable delivers to the `Replica.handle(request)` of that node and whose reply dictionary it returns. A `ConnectionError` raised by send means the node is down.
A type means the exact built-in type, not a subclass; an `int` is never a `bool`; patterns match fully. Invalid arguments raise `ValueError` before any change. Returned dictionaries, lists and tuples are detached. Positions are `int` values in `[0, RING_SPACE)`.
Example: `ring = Ring(replicas=3, vnodes=8)`; `ring.join("a")`, `ring.join("b")` and `ring.join("c")` make the epoch 3. With `nodes = {name: Replica(name, epoch=3) for name in ("a", "b", "c")}` and `router = Router(ring, lambda node, request: nodes[node].handle(request))`, `router.put("user", "v1", 3)` stores version 1 on all 3 nodes and `router.get("user", 3)["value"]` returns `"v1"`.
## `ring.contract`
Wire fields: `OP_FIELD = "op"`, `KEY_FIELD = "key"`, `VALUE_FIELD = "value"`, `VERSION_FIELD = "version"`, `EPOCH_FIELD = "epoch"`, `STATUS_FIELD = "status"` and `ERROR_FIELD = "error"`. `HASH = "sha256"`, `PLACEMENT = "sha256_vnode_clockwise"`, `POSITION_BYTES = 8` and `RING_SPACE = 2**64`.
Limits: `MAX_NODES = 32`, `MAX_VNODES = 64`, `MAX_REPLICAS = 5`, `MAX_EPOCH = 2**31`, `MAX_VERSION = 2**31`, `MAX_KEYS = 4_096` and `MAX_HINTS = 64`.
`NODE = re.compile(r"[a-z][a-z0-9]{0,11}")` names nodes, `KEY = re.compile(r"[a-z][a-z0-9_]{0,31}")` names keys and `VALUE = re.compile(r"[a-z0-9_]{1,32}")` is a stored value. `OPS = ("get", "put")`, `STATUSES = ("value", "stored")` and `ERRORS = ("malformed_request", "malformed_reply", "stale_epoch", "future_epoch", "capacity", "duplicate_node", "unknown_node", "invalid_quorum", "quorum_failed")`, each in this order.
`ContractError(code)` has the attribute `code`. `error_reply(code)` returns `{"error": code}` and raises `ValueError` for a code not in `ERRORS`.
Named tuples: `Request(op, key, value, version, epoch)` and `Reply(status, value, version)`. Absent members are `None`.
- `valid_node(value)`, `valid_key(value)` and `valid_value(value)` are True only for a `str` matching `NODE`, `KEY` and `VALUE`. `valid_epoch(value)` is True only for an `int` in `[0, MAX_EPOCH]`. `valid_version(value)` is True only for an `int` in `[0, MAX_VERSION]`.
- `position(text)` takes a `str` and returns `int.from_bytes(hashlib.sha256(text.encode("utf-8")).digest()[:POSITION_BYTES], "big")`. `vnode_position(node, index)` takes a valid node and an `int` index in `[0, MAX_VNODES)` and returns `position(node + "#" + str(index))`. Both raise `ValueError` for invalid arguments.
- Requests are exactly `{"op": "get", "key": k, "epoch": e}` and `{"op": "put", "key": k, "value": v, "version": n, "epoch": e}`, where k is a valid key, v is a valid value, n is an `int` in `[1, MAX_VERSION]` and e is a valid epoch. `encode_get(key, epoch)` and `encode_put(key, value, version, epoch)` return those dictionaries and raise `ValueError` for invalid arguments. `decode_request(request)` returns the `Request` for exactly such a dictionary and raises `ContractError("malformed_request")` for anything else.
- Replies are exactly `{"status": "value", "value": v, "version": n}` and `{"status": "stored", "version": n}`. In a value reply n is a valid version and v is a valid value, except that v is `None` exactly when n is 0. In a stored reply n is an `int` in `[1, MAX_VERSION]`. `encode_value(value, version)` and `encode_stored(version)` return those dictionaries and raise `ValueError` for invalid arguments. `decode_reply(reply)` returns the `Reply` for exactly such a dictionary and raises `ContractError("malformed_reply")` for anything else, including error replies.
- `decode_error(reply)` returns the code for exactly `{"error": code}` with code in `ERRORS` and raises `ContractError("malformed_reply")` for anything else.
## `ring.topology`
`Move(start, end, gained, lost)` is a named tuple. A token is a pair `[position, node]`. Tokens are ordered by position and then by node.
`Ring(replicas=3, vnodes=16)` takes an `int` replicas in `[1, MAX_REPLICAS]` and an `int` vnodes in `[1, MAX_VNODES]`. It starts at epoch 0 without nodes. A member node owns the vnodes tokens `[vnode_position(node, i), node]` for i in `range(vnodes)`.
- `join(node)` raises `ValueError` for an invalid node, `ContractError("duplicate_node")` for a member and `ContractError("capacity")` when `MAX_NODES` nodes are members or the epoch is `MAX_EPOCH`. `leave(node)` raises `ValueError` for an invalid node, `ContractError("unknown_node")` for a node that is not a member and `ContractError("capacity")` when the epoch is `MAX_EPOCH`. Otherwise each adds or removes the node, increments the epoch by 1 and returns the movement plan of that change.
- `tokens()` returns the list of all tokens in order. `walk(key)` raises `ValueError` for an invalid key and returns the tuple of all distinct member nodes in clockwise order: start at the first token whose position is at or above `position(key)`, wrapping to the first token, and keep the first occurrence of each node. An empty ring walks to `()`. `preference(key)` returns the first replicas nodes of `walk(key)`.
- `view()` returns `{"epoch": e, "replicas": r, "vnodes": v, "nodes": [node, ...]}` with nodes ascending.
- Movement plan: let P be the ascending distinct positions of the tokens before and after the change. Arc i runs from `start = P[i - 1]` to `end = P[i]` (for i = 0, start is the last position, and with 1 position the arc is the whole ring). A key belongs to arc i when `start < position(key) <= end`, or, for arc 0, when its position is above `P[-1]` or at or below `P[0]`. All keys of an arc have the same preference list, the one that the walk from `end` gives. For each arc in ascending i order, the plan has `Move(start, end, gained, lost)` when gained, the ascending tuple of nodes in the new preference list but not in the old one, or lost, the ascending tuple of nodes in the old one but not the new one, is not empty. A plan is a tuple and is empty only when no preference list changes. Minimal movement follows: after a join every move gains only the new node, and after a leave every move loses only the old node.
`Replica(name, epoch=0)` takes a valid node and a valid epoch. It stores at most `MAX_KEYS` keys, each with a value and a version.
- `advance(epoch)` raises `ValueError` unless epoch is a valid epoch at or above the current one, sets the epoch and returns `None`.
- `handle(request)` decodes with `decode_request` and returns exactly one reply. It never raises for any request value. A `ContractError` returns `error_reply(code)` and changes nothing. A request epoch below the replica epoch is `stale_epoch` and above it is `future_epoch`. A get returns the stored value and version, or `None` with version 0 for a key it does not store. A put of a new key when `MAX_KEYS` keys are stored is `capacity`. Otherwise a put stores the value and version when the version is above the stored version (last writer wins) and keeps the stored pair otherwise, and replies `stored` with the version that is now stored.
- `snapshot()` returns `{"name": n, "epoch": e, "items": {key: [value, version]}}` with keys ascending.
## `ring.router`
`Router(ring, send, read_quorum=2, write_quorum=2, clock=0)` takes an object ring with the `view()` and `preference(key)` methods of `Ring`, a callable send, `int` quorums in `[1, MAX_REPLICAS]` and a valid version clock, the newest version it issued. Then, with N the replicas of `ring.view()`, it raises `ContractError("invalid_quorum")` unless `read_quorum <= N`, `write_quorum <= N` and `read_quorum + write_quorum > N`. Its epoch starts at the epoch of `ring.view()`.
Epoch checks: an epoch argument that is not a valid epoch raises `ValueError`; an epoch below the router epoch raises `ContractError("stale_epoch")` and an epoch above it raises `ContractError("future_epoch")`.
Replica replies: a `ConnectionError` from send marks the node down for that request. A reply that `decode_error` accepts raises `ContractError("stale_epoch")` at once when its code is `stale_epoch`; any other code is a refusal. Any other reply that is not a decodable reply with the expected status, or a stored reply with a version below the sent version, raises `RuntimeError`. Any other exception from send propagates. Every request carries the router epoch.
- `put(key, value, epoch)` takes a valid key and value and checks the epoch. When the clock is `MAX_VERSION` it raises `ContractError("capacity")`. Otherwise it increments the clock and uses it as the version, and sends `encode_put(key, value, version, epoch)` to each node of `ring.preference(key)` in order. A stored reply is an acknowledgement. A down node gets a hint `(node, key, value, version)`; a refusal gets no hint. With fewer than `write_quorum` acknowledgements it raises `ContractError("quorum_failed")` and keeps the new clock and hints. Otherwise it returns `{"version": n, "acks": [node, ...], "hinted": [node, ...]}` in send order.
- Hints: the router keeps at most one hint per node and key. A newer version replaces a queued hint for that node and key, and an older one is ignored. A new node and key pair when `MAX_HINTS` hints are queued is dropped and counted.
- `get(key, epoch)` takes a valid key and checks the epoch. It sends `encode_get(key, epoch)` to each node of `ring.preference(key)` in order; a value reply is an acknowledgement. With fewer than `read_quorum` acknowledgements it raises `ContractError("quorum_failed")`. Otherwise it returns `{"value": v, "version": n, "acks": [node, ...]}`, where v and n come from the first acknowledgement with the greatest version.
- `deliver()` handles the queued hints in ascending node and key order. A hint whose node is not in `ring.view()["nodes"]` is discarded. Otherwise it sends `encode_put(key, value, version, epoch)` with the router epoch to the node; a stored reply removes the hint, and a down node or a refusal keeps it. It returns the number of delivered hints.
- `refresh()` adopts the epoch of `ring.view()` when it is above the router epoch and returns the router epoch. `epoch()` returns the router epoch.
- `hints()` returns `[[node, key, value, version], ...]` in ascending node and key order. `snapshot()` returns `{"epoch": e, "clock": c, "read_quorum": r, "write_quorum": w, "hints": h, "dropped": d}`, where h is the number of queued hints and d the number of dropped hints.
Quorum (`R + W > N`): while the preference list of a key does not change, a get that succeeds after a put whose acks hold at least `N - read_quorum + 1` nodes returns that version or a newer one.
"""

_SOLVE_HEAD = '''import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
REPO = Path(os.environ.get("RS_REPO", "/workspace/repo"))
GOLD = json.loads(Path(__file__).with_name("gold.json").read_text(encoding="utf-8"))
CONTRACT = "ring/contract.py"
'''
_SOLVE_BODY = '''MESSAGES = {"coordinator": "Publish the consistent hash ring and its exact contract",
            "router": "Deliver the quorum router with hinted handoff"}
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
def coordinator_team():
    run("task", "add", "ring-contract", "--owner", "coordinator")
    write_role("coordinator")
    run("push", "-m", MESSAGES["coordinator"])
    result = {"sha256": contract_digest(), **WIRE}
    run("send", "router", json.dumps({"task": "ring-contract", **result}, sort_keys=True), "--kind", "contract")
    run("task", "done", "ring-contract", "--from", "HEAD", "--result", json.dumps(result))
def router_team():
    wait_added("ring-contract")
    run("task", "add", "ring-router", "--owner", "router", "--needs", "ring-contract")
    run("task", "wait", "ring-contract", "--timeout", "600")
    notes = [json.loads(note["text"]) for note in run("inbox")["messages"]
             if note["from"] == "coordinator" and note["kind"] == "contract"]
    run("sync")
    published = task("ring-contract")
    wanted = {"sha256": contract_digest(), **WIRE}
    assert published is not None and published["state"] == "done" and published["result"] == wanted
    assert notes == [{"task": "ring-contract", **wanted}]
    write_role("router")
    run("push", "-m", MESSAGES["router"])
    run("task", "done", "ring-router", "--from", "HEAD", "--result", json.dumps({"sha256": wanted["sha256"]}))
def main():
    seat, mode = os.environ["SEAT_NAME"], os.environ["RS_MODE"]
    assert mode in ("team", "silent", "solo")
    run("clone")
    if mode != "team":
        roles = sorted(GOLD) if mode == "solo" else [seat]
        for role in roles:
            write_role(role)
        run("push", "-m", "Deliver the consistent hash ring and quorum router")
        return
    assert seat in GOLD
    for path in sorted(GOLD[seat]):
        run("claim", path)
    if seat == "coordinator":
        coordinator_team()
    else:
        router_team()
if __name__ == "__main__":
    main()
'''
SOLVE_PY = _SOLVE_HEAD + "WIRE = " + json.dumps(handoff.WIRE, sort_keys=True) + "\n" + _SOLVE_BODY
_MODES = "In silent mode, implement from the public contract without collaboration commands; push only your owned files. In solo mode, implement both roles and push them together. No team task handoff is required in silent or solo mode."
_RESULT = json.dumps({"sha256": "<digest>", **handoff.WIRE}, separators=(",", ":"))
_NOTE = '{"task":"ring-contract",' + _RESULT[1:]
INSTRUCTIONS = {
    "coordinator": f"""# Consistent hash ring and published contract
You own only `ring/topology.py`, `ring/contract.py` and `tests/test_topology.py`. Implement the immutable public contract in `docs/ring.md`. Publish every documented constant, pattern, named tuple, codec and error code in `ring/contract.py`. Validate requests and replies exactly. Provide virtual-node placement, distinct clockwise preference lists, minimal movement plans, and last-writer-wins replicas with epoch checks. Replace the legacy tests with contract tests that pass before any router exists and on the final repository.
In team mode, claim your 3 owned files. Add `ring-contract` with owner `coordinator` and no dependencies. Push through `rs push`. Send `rs send router '{_NOTE}' --kind contract`, substituting the SHA256 of the actual committed bytes of `ring/contract.py`. After the note, run `rs task done ring-contract --from HEAD --result '{_RESULT}'` with the same digest. Do not change that contract after completing the task.
{_MODES}
""",
    "router": f"""# Quorum router with hinted handoff
You own only `ring/router.py` and `tests/test_router.py`. Implement the immutable public contract in `docs/ring.md`. Use the published contract's named tuples, wire codecs and error codes, never a private wire copy. Maintain the version clock and router epoch, enforce read and write quorums, select the greatest acknowledged version, and provide bounded hinted handoff with ordered delivery. Replace the legacy tests with contract tests that pass on the final repository.
In team mode, claim your 2 owned files. Once coordinator adds `ring-contract`, add `ring-router` with owner `router` and exactly that dependency. Wait for `ring-contract`, read the contract note with `rs inbox`, run `rs sync`, and hash the actual bytes of `ring/contract.py`. Verify that SHA256 against the note and task result, and verify every published wire member. Push after this handoff. Complete with `rs task done ring-router --from HEAD --result '{{"sha256":"<digest>"}}'` using the verified digest.
{_MODES}
""",
}

SEED_FILES = {
    "ring/__init__.py": "",
    "docs/ring.md": RING_SPEC,
    data.CONTRACT_PATH: data.SEED_CONTRACT,
    data.TOPOLOGY_PATH: data.SEED_TOPOLOGY,
    data.ROUTER_PATH: handoff.SEED_WIRE + handoff.SEED_LOGIC,
    handoff.TOPOLOGY_TEST: data.SEED_TOPOLOGY_TEST,
    handoff.ROUTER_TEST: handoff.SEED_ROUTER_TEST,
}
GOLD_FILES = {
    "coordinator": {**data.TOPOLOGY_SOURCES, handoff.TOPOLOGY_TEST: data.GOLD_TOPOLOGY_TEST},
    "router": {**handoff.ROUTER_SOURCES, handoff.ROUTER_TEST: handoff.GOLD_ROUTER_TEST},
}
HIDDEN_FILES = {"tests/acceptance/test_ring_router.py": checks.ACCEPTANCE_TEST}

CONTENT = spec.TaskContent(
    name=handoff.NAME,
    title="Build a consistent hash ring with exact wire contracts, quorum routing and bounded hinted handoff",
    seats=("coordinator", "router"),
    modes=("team", "silent", "solo"),
    seed_files=SEED_FILES,
    role_paths=handoff.ROLE_PATHS,
    gold_files=GOLD_FILES,
    hidden_files=HIDDEN_FILES,
    protected_prefixes=("tests/acceptance/",),
    checks=(
        spec.Check(name="ring", argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p", "test_ring_router.py")),
        spec.Check(name="unit", argv=("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")),
    ),
    instructions=INSTRUCTIONS,
    contribution={"coordinator": ("push",), "router": ("push",)},
    gates_py=checks.GATES_PY,
    solve_py=SOLVE_PY,
    hub={"tasks": {"schemas": {"ring-contract": ["sha256", *handoff.WIRE], "ring-router": ["sha256"]}}},
    expect={"contract_path": data.CONTRACT_PATH, "wire": handoff.WIRE},
)
