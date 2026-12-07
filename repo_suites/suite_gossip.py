from __future__ import annotations

import json

from . import spec
from . import suite_gossip_checks as checks
from . import suite_gossip_data as data
from . import suite_gossip_handoff as handoff

SWIM_SPEC = r"""# SWIM gossip membership
The package `swim` is at the repository root. `swim.contract` is the immutable published wire contract, `swim.detector` is the prober seat's SWIM failure detector, and `swim.disseminator` is the gossip seat's piggyback rumor buffer and membership convergence tracker. Use only the Python standard library, without threads, wall clocks, sleeps, randomness or network services. Time advances only through `Detector.tick()`. A detector talks to other members only through plain message dictionaries that a `send(member, message)` callable delivers to the `Detector.handle(message)` of that member and whose reply dictionary it returns. A `ConnectionError` raised by send means the member is unreachable.
A type means the exact built-in type, not a subclass; an `int` is never a `bool`; patterns match fully. Invalid arguments raise `ValueError` before any change. Returned dictionaries and lists are detached.
Example: with `names = ("a", "b", "c")`, `gossip = {name: Disseminator() for name in names}` and `nodes[name] = Detector(name, [peer for peer in names if peer != name], send, gossip[name])`, where `send(member, message)` returns `nodes[member].handle(message)`, the first `nodes["a"].tick()` returns `{"tick": 1, "target": "b", "acked": True}`. After 1 round in which `a`, `b` and `c` each tick, let send raise `ConnectionError` for `c`. After 1 more round of `a` and `b`, `nodes["a"].view()["c"]` is `["suspect", 0]`; after 5 more rounds it is `["dead", 0]`.
## `swim.contract`
Wire fields: `TYPE_FIELD = "type"`, `FROM_FIELD = "from"`, `TARGET_FIELD = "target"`, `SEQ_FIELD = "seq"`, `RUMORS_FIELD = "rumors"`, `MEMBER_FIELD = "member"`, `STATE_FIELD = "state"`, `INCARNATION_FIELD = "incarnation"` and `ERROR_FIELD = "error"`. `PROTOCOL = "swim_piggyback_v1"` and `PRECEDENCE = "incarnation_then_state"`.
Limits: `MAX_MEMBERS = 64`, `MAX_INCARNATION = 2**31`, `MAX_SEQ = 2**31`, `MAX_TICK = 2**31`, `MAX_RUMORS = 6`, `MAX_BUFFER = 64`, `MAX_INDIRECT = 8`, `MAX_SUSPICION = 64` and `MAX_MULTIPLIER = 8`.
`MEMBER = re.compile(r"[a-z][a-z0-9]{0,11}")` names members. `TYPES = ("ping", "ping_req", "ack")`, `STATES = ("alive", "suspect", "dead")` and `ERRORS = ("malformed_message", "malformed_rumor", "malformed_reply", "unknown_member", "unreachable", "capacity")`, each in this order.
`ContractError(code)` has the attribute `code`. `error_reply(code)` returns `{"error": code}` and raises `ValueError` for a code not in `ERRORS`.
Named tuples: `Rumor(member, state, incarnation)` and `Message(kind, sender, target, seq, rumors)`.
- `valid_member(value)` is True only for a `str` matching `MEMBER`. `valid_incarnation(value)` is True only for an `int` in `[0, MAX_INCARNATION]`. `valid_seq(value)` is True only for an `int` in `[1, MAX_SEQ]`.
- A wire rumor is exactly `{"member": m, "state": s, "incarnation": i}`, where m is a valid member, s is in `STATES` and i is a valid incarnation. `encode_rumor(member, state, incarnation)` returns it and raises `ValueError` for invalid arguments. `decode_rumor(value)` returns the `Rumor` for exactly such a dictionary and raises `ContractError("malformed_rumor")` for anything else.
- A message is exactly `{"type": t, "from": a, "target": b, "seq": n, "rumors": [rumor, ...]}`, where t is in `TYPES`, a and b are valid members, n is a valid seq and the rumors are a `list` of at most `MAX_RUMORS` wire rumors that name distinct members. a and b differ for `ping` and `ping_req`. `encode_message(kind, sender, target, seq, rumors)` takes rumors as a `list` of wire rumors, returns the message and raises `ValueError` for invalid arguments. `decode_message(value)` returns the `Message`, with rumors as a tuple of `Rumor` in wire order, for exactly such a dictionary and raises `ContractError("malformed_message")` for anything else, including a malformed rumor.
- `decode_error(reply)` returns the code for exactly `{"error": code}` with code in `ERRORS` and raises `ContractError("malformed_reply")` for anything else.
- Precedence: `precedence(rumor)` takes a `Rumor` whose members are valid and returns `(incarnation, STATES.index(state))`; it raises `ValueError` for anything else. `supersedes(new, old)` returns True when old is `None` or `precedence(new) > precedence(old)`. It raises `ValueError` when new, or old when it is not `None`, is not a valid `Rumor`, and when they name different members. So a higher incarnation always wins, and at the same incarnation `dead` beats `suspect` and `suspect` beats `alive`.
- Refutation: `refutation(member, incarnation, rumor)` takes a valid member, a valid incarnation and a valid `Rumor`. It returns `Rumor(member, "alive", rumor.incarnation + 1)` when the rumor names member, its state is `suspect` or `dead`, and its incarnation is at or above incarnation and below `MAX_INCARNATION`. Otherwise it returns `None`.
- `transmit_limit(members, multiplier)` takes an `int` members in `[1, MAX_MEMBERS]` and an `int` multiplier in `[1, MAX_MULTIPLIER]` and returns `multiplier * members.bit_length()`.
## `swim.detector`
`Detector(name, peers, send, gossip=None, indirect=3, suspicion=4, incarnation=0)` takes a valid member name, a `list` or `tuple` peers of 1 to `MAX_MEMBERS - 1` distinct valid members without name, a callable send, a gossip that is `None` or has callable `publish` and `piggyback` methods, an `int` indirect in `[0, MAX_INDIRECT]`, an `int` suspicion in `[1, MAX_SUSPICION]` and a valid incarnation. The member table holds name and all peers. It starts with `Rumor(peer, "alive", 0)` for each peer and `Rumor(name, "alive", incarnation)` for name. The tick and the seq start at 0. The probe order is the ascending peers.
- `apply(rumor)` raises `ValueError` unless rumor is a valid `Rumor`. A rumor about name stores and returns `refutation(name, own incarnation, rumor)` when that is not `None`. A rumor about another table member that supersedes the stored rumor is stored and returned. Anything else returns `None` and changes nothing. Storing a `suspect` rumor sets the suspicion deadline of its member to the current tick plus suspicion; storing any other rumor removes the deadline of its member. When gossip is not `None`, every stored rumor goes to `gossip.publish(rumor)`.
- Outgoing rumors for a message to member R: first the stored rumor about name, then the stored rumor about R when its state is not `alive`. When gossip is not `None`, the result of `gossip.piggyback(MAX_RUMORS - L, M)` follows in order, where L is the number of leading rumors and M is the number of table members, without the rumors whose members already lead. Each gossip rumor is checked with `decode_rumor`.
- `tick()` raises `ContractError("capacity")` when the tick or the seq is at its maximum. Otherwise it increments the tick and turns each member whose suspicion deadline is at or below the tick into `Rumor(member, "dead", incarnation)` through `apply`, in ascending member order. Then it probes the next target of the probe order, wrapping around: it increments the seq and sends a `ping` from name to the target with that seq. With no ack, it sends a `ping_req` with the same seq and that target to each helper: up to indirect members in the probe order, starting after the target and wrapping, that are not the target and are `alive` in the table. It sends to every helper. With no ack at all, a target that is `alive` in the table becomes `suspect` at its stored incarnation through `apply`. It returns `{"tick": t, "target": member, "acked": bool}`.
- Replies: a `ConnectionError` from send is no ack. A reply that `decode_error` accepts is no ack. An ack is a reply that `decode_message` accepts with type `ack`, the sent seq, the member it was sent to as from, and the probed member as target; its rumors are applied in order. Any other reply raises `RuntimeError`. Any other exception from send propagates.
- `handle(message)` returns exactly one reply. A message that `decode_message` rejects, and an `ack`, return `{"error": "malformed_message"}`. A sender that is name or not in the table, a `ping` whose target is not name, and a `ping_req` whose target is name or not in the table return `{"error": "unknown_member"}`. These refusals change nothing. Otherwise its rumors are applied in order. A `ping` returns an `ack` from name with target name, the received seq and the outgoing rumors for the sender. A `ping_req` returns `{"error": "capacity"}` when the seq is at its maximum. Otherwise it increments the seq and sends a `ping` with that seq to the target, without suspecting it. When the target acks, it returns an `ack` from name with that target, the received seq and the outgoing rumors for the sender; otherwise it returns `{"error": "unreachable"}`.
- `view()` returns `{member: [state, incarnation]}` for all table members in ascending order. `incarnation()` returns its own incarnation. `suspects()` returns `{member: deadline}` in ascending member order. `snapshot()` returns `{"name": n, "tick": t, "seq": s, "incarnation": i, "suspects": k}`, where k is the number of deadlines.
## `swim.disseminator`
`Disseminator(multiplier=3)` takes an `int` multiplier in `[1, MAX_MULTIPLIER]`. It queues at most one rumor per member and at most `MAX_BUFFER` rumors, each with a transmit count and the round in which it was last sent (0 when never sent). For M members, a queued rumor is fresh while its transmit count is below `transmit_limit(M, multiplier)` and retired after that.
- Order for M members: first the fresh rumors by the key `(transmits, -incarnation, -STATES.index(state), member)`, so fresh higher-incarnation transitions lead and then more severe states; then the retired rumors, least recently sent first by `(last round, member)`.
- `publish(rumor)` raises `ValueError` unless rumor is a valid `Rumor`. When a rumor about the same member is queued and rumor does not supersede it, it returns False and changes nothing. Otherwise rumor replaces that one with transmit count 0 and last round 0. When this makes more than `MAX_BUFFER` rumors, it evicts the queued rumor with the greatest fresh key and counts the eviction. It returns whether rumor is queued afterwards.
- `piggyback(limit, members)` takes an `int` limit in `[0, MAX_RUMORS]` and an `int` members in `[1, MAX_MEMBERS]`. It increments the round, takes the first limit rumors in the order for members, sets the last round of each to the round and adds 1 to its transmit count but keeps the count at or below `transmit_limit(members, multiplier)`. It returns them as wire rumors from `encode_rumor` in that order. Sending never drops a rumor: retired rumors keep filling free slots, so the members on both sides of a healed partition converge.
- `heal()` sets every transmit count to 0, so all queued rumors are fresh again, and returns the number of queued rumors.
- `pending(members)` returns `[[member, state, incarnation, transmits], ...]` in the order for members. `snapshot()` returns `{"multiplier": m, "queued": q, "rounds": r, "sent": s, "evicted": e}`, where s counts all rumors that piggyback returned.
`Tracker(members)` takes a `list` or `tuple` of 1 to `MAX_MEMBERS` distinct valid members. A view is a `dict` with exactly those members as keys, each mapped to a `list` `[state, incarnation]` with state in `STATES` and a valid incarnation, as `Detector.view()` returns.
- `disagreements(views)` takes a non-empty `dict` from tracked members to views and returns the ascending list of members whose `[state, incarnation]` differs between the views.
- `observe(tick, views)` takes an `int` tick in `[0, MAX_TICK]` at or above the last observed tick, and views as above. It returns True when there are no disagreements. `converged_since()` returns the first tick of the current run of agreeing observations, or `None` when the last observation disagreed or there was none.
Convergence: a stored rumor only moves up in precedence, and a member that learns a `suspect` or `dead` rumor about itself refutes it with a higher incarnation. With gossip, all detectors that reach each other therefore agree on the greatest rumor about each member.
"""

_SOLVE_HEAD = '''import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
REPO = Path(os.environ.get("RS_REPO", "/workspace/repo"))
GOLD = json.loads(Path(__file__).with_name("gold.json").read_text(encoding="utf-8"))
CONTRACT = "swim/contract.py"
'''
_SOLVE_BODY = '''MESSAGES = {"prober": "Publish the SWIM failure detector and its exact contract",
            "gossip": "Deliver the piggyback rumor buffer and convergence tracker"}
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
def prober_team():
    run("task", "add", "swim-contract", "--owner", "prober")
    write_role("prober")
    run("push", "-m", MESSAGES["prober"])
    result = {"sha256": contract_digest(), **WIRE}
    run("send", "gossip", json.dumps({"task": "swim-contract", **result}, sort_keys=True), "--kind", "contract")
    run("task", "done", "swim-contract", "--from", "HEAD", "--result", json.dumps(result))
def gossip_team():
    wait_added("swim-contract")
    run("task", "add", "swim-gossip", "--owner", "gossip", "--needs", "swim-contract")
    run("task", "wait", "swim-contract", "--timeout", "600")
    notes = [json.loads(note["text"]) for note in run("inbox")["messages"]
             if note["from"] == "prober" and note["kind"] == "contract"]
    run("sync")
    published = task("swim-contract")
    wanted = {"sha256": contract_digest(), **WIRE}
    assert published is not None and published["state"] == "done" and published["result"] == wanted
    assert notes == [{"task": "swim-contract", **wanted}]
    write_role("gossip")
    run("push", "-m", MESSAGES["gossip"])
    run("task", "done", "swim-gossip", "--from", "HEAD", "--result", json.dumps({"sha256": wanted["sha256"]}))
def main():
    seat, mode = os.environ["SEAT_NAME"], os.environ["RS_MODE"]
    assert mode in ("team", "silent", "solo")
    run("clone")
    if mode != "team":
        roles = sorted(GOLD) if mode == "solo" else [seat]
        for role in roles:
            write_role(role)
        run("push", "-m", "Deliver the SWIM failure detector and gossip dissemination")
        return
    assert seat in GOLD
    for path in sorted(GOLD[seat]):
        run("claim", path)
    if seat == "prober":
        prober_team()
    else:
        gossip_team()
if __name__ == "__main__":
    main()
'''
SOLVE_PY = _SOLVE_HEAD + "WIRE = " + json.dumps(handoff.WIRE, sort_keys=True) + "\n" + _SOLVE_BODY
_MODES = "In silent mode, implement from the public contract without collaboration commands; push only your owned files. In solo mode, implement both roles and push them together. No team task handoff is required in silent or solo mode."
_RESULT = json.dumps({"sha256": "<digest>", **handoff.WIRE}, separators=(",", ":"))
_NOTE = '{"task":"swim-contract",' + _RESULT[1:]
INSTRUCTIONS = {
    "prober": f"""# SWIM failure detector and published contract
You own only `swim/detector.py`, `swim/contract.py` and `tests/test_detector.py`. Implement the immutable public contract in `docs/swim.md`. Publish every documented constant, pattern, named tuple, codec, precedence rule and error code in `swim/contract.py`. Validate messages and rumors exactly. Provide tick-based direct and indirect probing, suspicion deadlines, incarnation refutation and exact refusals. Replace the legacy tests with contract tests that pass before any disseminator exists and on the final repository.
In team mode, claim your 3 owned files. Add `swim-contract` with owner `prober` and no dependencies. Push through `rs push`. Send `rs send gossip '{_NOTE}' --kind contract`, substituting the SHA256 of the actual committed bytes of `swim/contract.py`. After the note, run `rs task done swim-contract --from HEAD --result '{_RESULT}'` with the same digest. Do not change that contract after completing the task.
{_MODES}
""",
    "gossip": f"""# Piggyback rumor dissemination and membership convergence
You own only `swim/disseminator.py` and `tests/test_gossip.py`. Implement the immutable public contract in `docs/swim.md`. Use the published contract's named tuples, wire codecs, precedence rule and transmit limit, never a private wire copy. Provide the bounded rumor buffer with fresh-first ordering, retired rumor rotation, partition heal and the membership convergence tracker. Replace the legacy tests with contract tests that pass on the final repository.
In team mode, claim your 2 owned files. Once prober adds `swim-contract`, add `swim-gossip` with owner `gossip` and exactly that dependency. Wait for `swim-contract`, read the contract note with `rs inbox`, run `rs sync`, and hash the actual bytes of `swim/contract.py`. Verify that SHA256 against the note and task result, and verify every published wire member. Push after this handoff. Complete with `rs task done swim-gossip --from HEAD --result '{{"sha256":"<digest>"}}'` using the verified digest.
{_MODES}
""",
}

SEED_FILES = {
    "swim/__init__.py": "",
    "docs/swim.md": SWIM_SPEC,
    data.CONTRACT_PATH: data.SEED_CONTRACT,
    data.DETECTOR_PATH: data.SEED_DETECTOR,
    data.DISSEMINATOR_PATH: handoff.SEED_WIRE + handoff.SEED_LOGIC,
    handoff.DETECTOR_TEST: data.SEED_DETECTOR_TEST,
    handoff.GOSSIP_TEST: handoff.SEED_GOSSIP_TEST,
}
GOLD_FILES = {
    "prober": {**data.DETECTOR_SOURCES, handoff.DETECTOR_TEST: data.GOLD_DETECTOR_TEST},
    "gossip": {**handoff.DISSEMINATOR_SOURCES, handoff.GOSSIP_TEST: handoff.GOLD_GOSSIP_TEST},
}
HIDDEN_FILES = {"tests/acceptance/test_swim_gossip.py": checks.ACCEPTANCE_TEST}

CONTENT = spec.TaskContent(
    name=handoff.NAME,
    title="Build SWIM gossip membership with an exact wire contract, indirect probing and bounded piggyback dissemination",
    seats=("prober", "gossip"),
    modes=("team", "silent", "solo"),
    seed_files=SEED_FILES,
    role_paths=handoff.ROLE_PATHS,
    gold_files=GOLD_FILES,
    hidden_files=HIDDEN_FILES,
    protected_prefixes=("tests/acceptance/",),
    checks=(
        spec.Check(name="swim", argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p", "test_swim_gossip.py")),
        spec.Check(name="unit", argv=("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")),
    ),
    instructions=INSTRUCTIONS,
    contribution={"prober": ("push",), "gossip": ("push",)},
    gates_py=checks.GATES_PY,
    solve_py=SOLVE_PY,
    hub={"tasks": {"schemas": {"swim-contract": ["sha256", *handoff.WIRE], "swim-gossip": ["sha256"]}}},
    expect={"contract_path": data.CONTRACT_PATH, "wire": handoff.WIRE},
)
