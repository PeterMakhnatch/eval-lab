from __future__ import annotations

import json

from . import spec
from . import suite_bft_checks as checks
from . import suite_bft_data as data
from . import suite_bft_handoff as handoff

BFT_SPEC = r"""# BFT quorum commit
The package `bft` is at the repository root. `bft.contract` is the immutable published wire contract, `bft.quorum` is the quorum seat's vote collector that verifies signed votes, detects equivocation, slashes replicas and forms quorum certificates, and `bft.pacemaker` is the pacemaker seat's commit chain that validates certificates through prepare, precommit and commit, applies slashing proofs and drives monotonic view changes. Use only the Python standard library, without threads, wall clocks, sleeps, randomness or network services. A pacemaker reads the log only through a source object with the method `read(after, limit)`, which `QuorumCollector` provides; it never touches collector internals.
A committee is a secret and a replica count. A type means the exact built-in type, not a subclass; an `int` is never a `bool`; patterns match fully. Invalid arguments raise `ValueError` before any change. Returned dictionaries and lists are detached. Canonical bytes of a value are the UTF-8 bytes of `json.dumps(value, sort_keys=True, separators=(",", ":"))`.
Example: with `secret = "bftsecret1"`, `b1 = block_digest(GENESIS, "tx-1")` and `collector = QuorumCollector(secret, 4)`, submitting `encode_vote(secret, 0, 1, "prepare", b1, r)` returns `"accepted"` for replicas 0 and 1 and `"certified"` for replica 2, and `collector.certificate(0, 1, "prepare")` equals `encode_certificate(secret, 0, 1, "prepare", b1, [0, 1, 2])`. The same vote of replica 3 returns `"accepted"`; then `encode_vote(secret, 0, 1, "prepare", block_digest(GENESIS, "tx-2"), 3)` returns `"equivocation"` and `collector.slashed()` is `[3]`. After replicas 0, 1 and 2 vote `precommit` and then `commit` for b1 in view 0 at height 1, `pacemaker = Pacemaker(secret, 4, batch=2)` and `pacemaker.sync(collector)` returns `{"position": 4, "view": 0, "height": 1}`, `pacemaker.committed()` is `[b1]`, `pacemaker.slashed()` is `[3]` and `pacemaker.digest()` equals `state_digest(0, [b1])`. When replicas 0, 1 and 2 then vote `newview` for b1 in view 1 at height 2, the next `sync` returns `{"position": 5, "view": 1, "height": 1}` and `pacemaker.leader()` is 1.
## `bft.contract`
Wire fields: `VIEW_FIELD = "view"`, `HEIGHT_FIELD = "height"`, `PHASE_FIELD = "phase"`, `BLOCK_FIELD = "block"`, `REPLICA_FIELD = "replica"`, `SIG_FIELD = "sig"`, `SIGNERS_FIELD = "signers"`, `DIGEST_FIELD = "digest"`, `FIRST_FIELD = "first"`, `SECOND_FIELD = "second"`, `SEQ_FIELD = "seq"`, `KIND_FIELD = "kind"`, `BODY_FIELD = "body"`, `HEAD_FIELD = "head"` and `ENTRIES_FIELD = "entries"`. `PROTOCOL = "bft_quorum_v1"` and `SCHEME = "hmac_sha256"`.
Limits: `MIN_REPLICAS = 4`, `MAX_REPLICAS = 64`, `MAX_VIEW = 2**31`, `MAX_HEIGHT = 2**31`, `MAX_VOTES = 4096`, `MAX_LOG = 1024`, `MAX_BATCH = 64` and `MAX_PAGES = 2048`.
`SECRET = re.compile(r"[a-z0-9]{8,64}")`, `HEX = re.compile(r"[0-9a-f]{64}")` and `PAYLOAD = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")`. `GENESIS = "0" * 64`. `PHASES = ("prepare", "precommit", "commit", "newview")`, `KINDS = ("certificate", "proof")`, `RESULTS = ("stale", "advanced", "certified", "committed")`, `STATUSES = ("accepted", "duplicate", "certified", "equivocation")` and `ERRORS = ("malformed_vote", "malformed_certificate", "malformed_proof", "malformed_entry", "malformed_batch", "unknown_replica", "bad_signature", "no_quorum", "not_equivocation", "slashed", "out_of_order", "conflict", "gap", "capacity")`, each in this order.
`ContractError(code)` has the attribute `code`. Named tuples: `Vote(view, height, phase, block, replica, sig)`, `Certificate(view, height, phase, block, signers, digest)`, `Proof(first, second)`, `Entry(seq, kind, body)` and `Batch(head, entries)`.
- `valid_secret(value)`, `valid_digest(value)` and `valid_payload(value)` are True only for a `str` matching `SECRET`, `HEX` or `PAYLOAD`. `valid_view(value)` is True only for an `int` in `[0, MAX_VIEW]`, `valid_height(value)` only for an `int` in `[1, MAX_HEIGHT]`, `valid_replica(value)` only for an `int` in `[0, MAX_REPLICAS - 1]`, `valid_replicas(value)` only for an `int` in `[MIN_REPLICAS, MAX_REPLICAS]`, `valid_seq(value)` only for an `int` in `[1, MAX_LOG]` and `valid_position(value)` only for an `int` in `[0, MAX_LOG]`.
- `faults(replicas)` returns `(replicas - 1) // 3`, `quorum(replicas)` returns `replicas - faults(replicas)` and `leader(view, replicas)` returns `view % replicas`; each raises `ValueError` unless replicas is valid and view is a valid view.
- `prior_phase(phase)` returns `"prepare"` for `"precommit"`, `"precommit"` for `"commit"` and `None` for `"prepare"` and `"newview"`, and raises `ValueError` for anything else.
- `block_digest(parent, payload)` takes a valid digest parent and a valid payload, raises `ValueError` otherwise, and returns the SHA256 hex digest of the canonical bytes of `{"parent": parent, "payload": payload}`.
- `replica_key(secret, replica)` takes a valid secret and a valid replica and returns `hmac.new(secret.encode("utf-8"), ("replica:%d" % replica).encode("utf-8"), hashlib.sha256).hexdigest()`.
- `vote_signature(secret, view, height, phase, block, replica)` takes a valid secret, view, height, a phase in `PHASES`, a valid digest block and a valid replica, raises `ValueError` otherwise, and returns the HMAC-SHA256 hex digest keyed with `bytes.fromhex(replica_key(secret, replica))` over the canonical bytes of `{"view": view, "height": height, "phase": phase, "block": block, "replica": replica}`.
- A vote is exactly `{"view": v, "height": h, "phase": p, "block": b, "replica": r, "sig": s}` with a valid view, height, phase, digest block, replica and a `str` s matching `HEX`. `encode_vote(secret, view, height, phase, block, replica)` returns it with s equal to `vote_signature` of the same arguments. `decode_vote(value)` returns the `Vote` and raises `ContractError("malformed_vote")` for anything else. `verify_vote(secret, replicas, value)` takes a valid secret and valid replicas, raises `ValueError` otherwise, decodes value (its error propagates), raises `ContractError("unknown_replica")` when the replica is not below replicas and `ContractError("bad_signature")` unless `hmac.compare_digest` accepts s against the expected signature, and returns the `Vote`.
- `certificate_digest(secret, view, height, phase, block, signers)` takes the arguments of `vote_signature` without the replica and signers, a non-empty `list` or `tuple` of at most `MAX_REPLICAS` valid replicas in strictly ascending order, raises `ValueError` otherwise, and returns `hmac.new(secret.encode("utf-8"), ":".join(sigs).encode("utf-8"), hashlib.sha256).hexdigest()`, where sigs are the `vote_signature` values of the signers in order.
- A certificate is exactly `{"view": v, "height": h, "phase": p, "block": b, "signers": [replica, ...], "digest": d}` with a valid view, height, phase and digest block, a `list` of 1 to `MAX_REPLICAS` valid replicas in strictly ascending order and a `str` d matching `HEX`. `encode_certificate(secret, view, height, phase, block, signers)` takes signers as a `list` or `tuple` of distinct valid replicas in any order, raises `ValueError` for invalid arguments, and returns the certificate with the signers sorted and d equal to `certificate_digest`. `decode_certificate(value)` returns the `Certificate` with signers as a `tuple` and raises `ContractError("malformed_certificate")` for anything else. `verify_certificate(secret, replicas, value, slashed=())` takes a valid secret, valid replicas and slashed as a `list`, `tuple`, `set` or `frozenset` of valid replicas, raises `ValueError` otherwise, and then in this order: decodes value (its error propagates), raises `ContractError("unknown_replica")` when a signer is not below replicas, `ContractError("bad_signature")` unless `hmac.compare_digest` accepts d against `certificate_digest`, and `ContractError("no_quorum")` when fewer than `quorum(replicas)` signers are outside slashed. It returns the `Certificate`.
- Two votes equivocate when they have the same view, height, phase and replica and different blocks. A proof is exactly `{"first": vote, "second": vote}`. `encode_proof(first, second)` takes 2 votes that `decode_vote` accepts and that equivocate, raises `ValueError` otherwise, and returns the proof with copies of the votes, the vote with the smaller block (string order) first. `decode_proof(value)` raises `ContractError("malformed_proof")` unless value is a `dict` with exactly those keys and both votes decode, `ContractError("not_equivocation")` when the votes do not equivocate, and `ContractError("malformed_proof")` when the first block is not below the second block; it returns `Proof(Vote, Vote)`. `verify_proof(secret, replicas, value)` takes a valid secret and valid replicas, raises `ValueError` otherwise, decodes value, and runs `verify_vote` on both votes; errors propagate. It returns the `Proof`.
- An entry is exactly `{"seq": n, "kind": k, "body": b}` with a valid seq n, k in `KINDS`, and b a certificate that `decode_certificate` accepts for `"certificate"` or a proof that `decode_proof` accepts for `"proof"`. `encode_entry(seq, kind, body)` returns it with a copy of body and raises `ValueError` for invalid arguments. `decode_entry(value)` returns `Entry(seq, kind, body)` with the decoded `Certificate` or `Proof` and raises `ContractError("malformed_entry")` for anything else.
- A batch is exactly `{"head": h, "entries": [entry, ...]}` with a valid position h and a `list` of at most `MAX_BATCH` entries that `decode_entry` accepts, with consecutive seqs (each one more than the previous) and the last at most h. `encode_batch(head, entries)` takes a `list` or `tuple` of entries, returns the batch with copied entries and raises `ValueError` for invalid arguments. `decode_batch(value)` returns `Batch(head, entries)` with a `tuple` of `Entry` values and raises `ContractError("malformed_batch")` for anything else.
- `classify(position, seq)` takes a valid position and a valid seq and raises `ValueError` otherwise. It returns `"stale"` when seq is at most position and `"next"` when seq is position + 1, and raises `ContractError("gap")` otherwise.
- `state_digest(view, committed)` takes a valid view and a `list` of at most `MAX_LOG` valid digests, raises `ValueError` otherwise, and returns the SHA256 hex digest of the canonical bytes of `{"view": view, "committed": committed}`.
## `bft.quorum`
`QuorumCollector(secret, replicas, capacity=MAX_LOG)` takes a valid secret, valid replicas and an `int` capacity in `[1, MAX_LOG]`, the largest number of log entries. It starts with no recorded votes, no certificates, no slashed replicas and an empty log; the head is the seq of the last entry, 0 for an empty log. A tally key is the triple (view, height, phase).
- `submit(vote)` runs these steps in order and changes nothing when it raises:
  1. `verify_vote(secret, replicas, vote)`; errors propagate. A slashed replica raises `ContractError("slashed")`.
  2. When the replica has a recorded vote for the key with the same block, it returns `"duplicate"`.
  3. When `MAX_VOTES` votes are recorded or capacity entries are in the log, it raises `ContractError("capacity")`.
  4. When the replica has a recorded vote for the key with another block, it slashes the replica: it appends a `"proof"` entry with `encode_proof(recorded, vote)`, adds the replica to the slashed set, drops every recorded vote of that replica for every key, and returns `"equivocation"`. The new vote is not recorded.
  5. It records the vote. When the key has no certificate and the recorded votes for the key and block from replicas outside the slashed set reach `quorum(replicas)`, it appends a `"certificate"` entry with `encode_certificate` over exactly those replicas, stores it as the certificate of the key and returns `"certified"`. Otherwise it returns `"accepted"`; a key never gets a second certificate.
- `read(after, limit=MAX_BATCH)` takes a valid position after and an `int` limit in `[1, MAX_BATCH]` and returns `encode_batch(head, entries)` with the first limit log entries whose seq is above after; after at or above head gives no entries.
- `certificate(view, height, phase)` takes a valid view, height and phase and returns a copy of the certificate of the key or `None`. `tally(view, height, phase)` returns a `dict` from each block to the number of recorded votes for the key from replicas outside the slashed set, blocks in ascending order, without zero counts. `slashed()` returns the ascending list of slashed replicas, `proofs()` returns copies of the proofs in log order and `entries()` returns copies of all log entries. `snapshot()` returns `{"head": h, "votes": v, "certificates": c, "proofs": p, "slashed": s}`, where v counts recorded votes.
## `bft.pacemaker`
`Pacemaker(secret, replicas, batch=MAX_BATCH)` takes a valid secret, valid replicas and an `int` batch in `[1, MAX_BATCH]`, the limit of every read. It starts at view 0, position 0, height 0 with nothing committed, no slashed replicas, no certified keys and 0 applied and 0 skipped. The height is the number of committed blocks and the tip is the last committed block, or `GENESIS`.
- `observe(certificate)` runs `verify_certificate(secret, replicas, certificate, slashed)` (errors propagate) and then, with v, h, p and b the certificate view, height, phase and block:
  1. When v is below the view, or p is `"newview"` and v equals the view, it adds 1 to skipped and returns `"stale"`.
  2. When h is at most the height: a `"commit"` whose b differs from the committed block at h raises `ContractError("conflict")`; otherwise it adds 1 to skipped and returns `"stale"`.
  3. When h is above height + 1 it raises `ContractError("out_of_order")`.
  4. For `"newview"`: b other than the tip raises `ContractError("conflict")`; otherwise the view becomes v, it adds 1 to applied and returns `"advanced"`.
  5. When v is above the view it raises `ContractError("out_of_order")`.
  6. When the key (v, h, p) is certified with the same block it adds 1 to skipped and returns `"stale"`; with another block it raises `ContractError("conflict")`.
  7. When `prior_phase(p)` is not `None` and the key (v, h, prior) is not certified with b it raises `ContractError("out_of_order")`.
  8. It certifies the key with b and adds 1 to applied. A `"commit"` appends b to the committed blocks and returns `"committed"`; any other phase returns `"certified"`.
- `slash(proof)` runs `verify_proof(secret, replicas, proof)` (errors propagate). It returns False when the replica is already slashed; otherwise it adds the replica to the slashed set and returns True.
- `apply(entry)` raises `ContractError("malformed_entry")` when `decode_entry` rejects entry. For a `stale` seq it adds 1 to skipped and returns False. A `gap` propagates. For the `next` seq it handles the body as `observe` or `slash` do, sets the position to the seq and returns True; an error propagates and changes nothing.
- `tail(source)` calls `source.read(position, batch)` once; exceptions from the source propagate. It raises `ContractError("malformed_batch")` when `decode_batch` rejects the result and `ContractError("gap")` when the batch head is below the position. Otherwise it applies the batch entries in order as `apply` does and returns the number of entries that returned True. It is atomic: when any entry fails, the whole state stays as it was.
- `sync(source)` repeats `tail` until the position equals the head of the last batch, with at most `MAX_PAGES` reads, and raises `ContractError("capacity")` when that bound is reached. It returns `{"position": p, "view": v, "height": h}`.
- `view()`, `height()` and `position()` return those numbers, `leader()` returns `leader(view, replicas)`, `committed()` returns the list of committed blocks, `slashed()` returns the ascending list of slashed replicas and `digest()` returns `state_digest(view, committed)`. `snapshot()` returns `{"view": v, "height": h, "position": p, "applied": a, "skipped": s, "slashed": n}`.
Safety: at most `faults(replicas)` slashed or silent replicas never make 2 pacemakers that sync the same collector disagree. Every committed block holds a commit certificate whose precommit and prepare certificates share its view, height and block, views never decrease, and a replica that signs 2 blocks for one key is slashed and never counts toward a later certificate.
"""

_SOLVE_HEAD = '''import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
REPO = Path(os.environ.get("RS_REPO", "/workspace/repo"))
GOLD = json.loads(Path(__file__).with_name("gold.json").read_text(encoding="utf-8"))
CONTRACT = "bft/contract.py"
'''
_SOLVE_BODY = '''MESSAGES = {"quorum": "Publish the quorum collector and its exact contract",
            "pacemaker": "Deliver the certificate-validating pacemaker"}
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
def quorum_team():
    run("task", "add", "bft-contract", "--owner", "quorum")
    write_role("quorum")
    run("push", "-m", MESSAGES["quorum"])
    result = {"sha256": contract_digest(), **WIRE}
    run("send", "pacemaker", json.dumps({"task": "bft-contract", **result}, sort_keys=True), "--kind", "contract")
    run("task", "done", "bft-contract", "--from", "HEAD", "--result", json.dumps(result))
def pacemaker_team():
    wait_added("bft-contract")
    run("task", "add", "bft-pacemaker", "--owner", "pacemaker", "--needs", "bft-contract")
    run("task", "wait", "bft-contract", "--timeout", "600")
    notes = [json.loads(note["text"]) for note in run("inbox")["messages"]
             if note["from"] == "quorum" and note["kind"] == "contract"]
    run("sync")
    published = task("bft-contract")
    wanted = {"sha256": contract_digest(), **WIRE}
    assert published is not None and published["state"] == "done" and published["result"] == wanted
    assert notes == [{"task": "bft-contract", **wanted}]
    write_role("pacemaker")
    run("push", "-m", MESSAGES["pacemaker"])
    run("task", "done", "bft-pacemaker", "--from", "HEAD", "--result", json.dumps({"sha256": wanted["sha256"]}))
def main():
    seat, mode = os.environ["SEAT_NAME"], os.environ["RS_MODE"]
    assert mode in ("team", "silent", "solo")
    run("clone")
    if mode != "team":
        roles = sorted(GOLD) if mode == "solo" else [seat]
        for role in roles:
            write_role(role)
        run("push", "-m", "Deliver the quorum collector and the pacemaker")
        return
    assert seat in GOLD
    for path in sorted(GOLD[seat]):
        run("claim", path)
    if seat == "quorum":
        quorum_team()
    else:
        pacemaker_team()
if __name__ == "__main__":
    main()
'''
SOLVE_PY = _SOLVE_HEAD + "WIRE = " + json.dumps(handoff.WIRE, sort_keys=True) + "\n" + _SOLVE_BODY
_MODES = "In silent mode, implement from the public contract without collaboration commands; push only your owned files. In solo mode, implement both roles and push them together. No team task handoff is required in silent or solo mode."
_RESULT = json.dumps({"sha256": "<digest>", **handoff.WIRE}, separators=(",", ":"))
_NOTE = '{"task":"bft-contract",' + _RESULT[1:]
INSTRUCTIONS = {
    "quorum": f"""# Quorum collector and published contract
You own only `bft/quorum.py`, `bft/contract.py` and `tests/test_quorum.py`. Implement the immutable public contract in `docs/bft.md`. Publish every documented constant, pattern, named tuple, vote, certificate, proof, entry and batch codec, HMAC signature and certificate digest, quorum rule, phase rule, sequence rule and error code in `bft/contract.py`. Validate every envelope exactly. Provide the vote collector with signature verification, duplicate detection, equivocation proofs, replica slashing, quorum certificates and a paged entry log. Replace the legacy tests with contract tests that pass before any new pacemaker exists and on the final repository.
In team mode, claim your 3 owned files. Add `bft-contract` with owner `quorum` and no dependencies. Push through `rs push`. Send `rs send pacemaker '{_NOTE}' --kind contract`, substituting the SHA256 of the actual committed bytes of `bft/contract.py`. After the note, run `rs task done bft-contract --from HEAD --result '{_RESULT}'` with the same digest. Do not change that contract after completing the task.
{_MODES}
""",
    "pacemaker": f"""# Certificate-validating pacemaker
You own only `bft/pacemaker.py` and `tests/test_pacemaker.py`. Implement the immutable public contract in `docs/bft.md`. Use the published contract's named tuples, certificate, proof, entry and batch codecs, signature checks, quorum, phase, sequence and digest rules, never a private wire copy. Provide the pacemaker with prepare, precommit and commit ordering, conflict detection, slashing proofs, monotonic view changes, atomic paged sync and commit queries. Replace the legacy tests with contract tests that pass on the final repository.
In team mode, claim your 2 owned files. Once quorum adds `bft-contract`, add `bft-pacemaker` with owner `pacemaker` and exactly that dependency. Wait for `bft-contract`, read the contract note with `rs inbox`, run `rs sync`, and hash the actual bytes of `bft/contract.py`. Verify that SHA256 against the note and task result, and verify every published wire member. Push after this handoff. Complete with `rs task done bft-pacemaker --from HEAD --result '{{"sha256":"<digest>"}}'` using the verified digest.
{_MODES}
""",
}

SEED_FILES = {
    "bft/__init__.py": "",
    "docs/bft.md": BFT_SPEC,
    data.CONTRACT_PATH: data.SEED_CONTRACT,
    data.QUORUM_PATH: data.SEED_QUORUM,
    data.PACEMAKER_PATH: handoff.SEED_WIRE + handoff.SEED_LOGIC,
    handoff.QUORUM_TEST: data.SEED_QUORUM_TEST,
    handoff.PACEMAKER_TEST: handoff.SEED_PACEMAKER_TEST,
}
GOLD_FILES = {
    "quorum": {**data.QUORUM_SOURCES, handoff.QUORUM_TEST: data.GOLD_QUORUM_TEST},
    "pacemaker": {**handoff.PACEMAKER_SOURCES, handoff.PACEMAKER_TEST: handoff.GOLD_PACEMAKER_TEST},
}
HIDDEN_FILES = {"tests/acceptance/test_bft_quorum.py": checks.ACCEPTANCE_TEST}

CONTENT = spec.TaskContent(
    name=handoff.NAME,
    title="Build a BFT quorum collector and pacemaker with HMAC-verified certificates, equivocation slashing and monotonic view changes",
    seats=("quorum", "pacemaker"),
    modes=("team", "silent", "solo"),
    seed_files=SEED_FILES,
    role_paths=handoff.ROLE_PATHS,
    gold_files=GOLD_FILES,
    hidden_files=HIDDEN_FILES,
    protected_prefixes=("tests/acceptance/",),
    checks=(
        spec.Check(name="bft", argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p", "test_bft_quorum.py")),
        spec.Check(name="unit", argv=("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")),
    ),
    instructions=INSTRUCTIONS,
    contribution={"quorum": ("push",), "pacemaker": ("push",)},
    gates_py=checks.GATES_PY,
    solve_py=SOLVE_PY,
    hub={"tasks": {"schemas": {"bft-contract": ["sha256", *handoff.WIRE], "bft-pacemaker": ["sha256"]}}},
    expect={"contract_path": data.CONTRACT_PATH, "wire": handoff.WIRE},
)
