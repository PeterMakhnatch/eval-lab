from __future__ import annotations

import json

from . import spec
from . import suite_capauth_checks as checks
from . import suite_capauth_data as data
from . import suite_capauth_handoff as handoff

CAPAUTH_SPEC = r"""# Capability tokens with delegation, attenuation and revocation
The package `capauth` is at the repository root. `capauth.contract` is the immutable published wire contract, `capauth.issuer` is the issuer seat's authority with key rotation, capability issue, issuer-mediated delegation, cascading revocation and a revocation log, and `capauth.verifier` is the verifier seat's gateway that checks capability chains and follows the revocation feed. Use only the Python standard library, without threads, wall clocks, sleeps, randomness or network services. Time is an integer tick passed by the caller. A verifier reaches the issuer only through a source object with the methods `key(epoch)`, `feed(after, limit)` and `checkpoint()`, which `Issuer` provides; it never touches issuer internals.
A capability is a chain: a root signature over its id and epoch, then one chained signature per caveat. Any holder can attenuate a capability offline by appending a caveat, without a key. Caveats are conjunctive, so attenuation only narrows: every caveat must hold, and dropping, editing or reordering a caveat breaks the signature.
A type means the exact built-in type, not a subclass; an `int` is never a `bool`; patterns match fully. Invalid arguments raise `ValueError` before any change. Returned dictionaries and lists are detached.
Example: with `iss = Issuer("cd" * 32)`, `root = iss.issue("svc-api", "app", ["read", "list"], 100, 5)` equals `mint(iss.key(1), "cap-000001", 1, [encode_caveat("audience", "svc-api"), encode_caveat("scope", "app"), encode_caveat("actions", ["read", "list"]), encode_caveat("expires", 105)])`. `narrow = attenuate(root, encode_caveat("scope", "app/db"))` keeps the id and has 5 caveats. `iss.rotate()` returns 2, and `child = iss.delegate(narrow, "svc-api", "svc-batch", 500, 6)` equals `mint(iss.key(2), "cap-000002", 2, [encode_caveat("scope", "app"), encode_caveat("actions", ["read", "list"]), encode_caveat("expires", 105), encode_caveat("scope", "app/db"), encode_caveat("audience", "svc-batch"), encode_caveat("expires", 506)])`. `iss.lineage("cap-000002")` is `["cap-000001", "cap-000002"]`, `iss.delegate(narrow, "svc-batch", "svc-ops", 10, 6)` raises `ContractError("wrong_audience")` and `iss.retire(1)` raises `ContractError("key_in_use")`. With `gate = Verifier(iss, 4)`, `gate.sync(6)` returns `{"position": 0, "generation": 0, "rebuilt": False}` and `gate.authorize(child, "svc-batch", "read", "app/db/main", 7)` returns `{"id": "cap-000002", "subject": "svc-batch", "epoch": 2, "caveats": 6}`. At tick 7 the subject `"svc-api"` raises `ContractError("wrong_audience")`, the action `"write"` raises `ContractError("denied")`, the path `"app/cache"` raises `ContractError("out_of_scope")`, `attenuate(child, encode_caveat("actions", ["read", "write"]))` with the action `"write"` still raises `ContractError("denied")`, and `dict(child, caveats=child["caveats"][:-1])` raises `ContractError("bad_sig")`. `iss.revoke("cap-000001")` returns the entries `{"seq": 1, "kind": "cap", "target": "cap-000001"}` and `{"seq": 2, "kind": "cap", "target": "cap-000002"}`, and `iss.retire(1)` then returns `{"seq": 3, "kind": "epoch", "target": 1}`. The verifier still allows `child` at tick 8, then `gate.sync(8)` returns `{"position": 3, "generation": 0, "rebuilt": False}`, the same call raises `ContractError("revoked")`, `gate.authorize(root, "svc-api", "read", "app", 8)` raises `ContractError("retired_epoch")`, any authorization at tick 13 raises `ContractError("stale")`, `gate.revoked()` is `["cap-000001", "cap-000002"]` and `gate.retired()` is `[1]`.
## `capauth.contract`
Wire fields: `ID_FIELD = "id"`, `EPOCH_FIELD = "epoch"`, `CAVEATS_FIELD = "caveats"`, `SIG_FIELD = "sig"`, `KIND_FIELD = "kind"`, `VALUE_FIELD = "value"`, `SEQ_FIELD = "seq"`, `TARGET_FIELD = "target"`, `BASE_FIELD = "base"`, `HEAD_FIELD = "head"`, `ENTRIES_FIELD = "entries"`, `POSITION_FIELD = "position"`, `REVOKED_FIELD = "revoked"`, `RETIRED_FIELD = "retired"` and `DIGEST_FIELD = "digest"`. `PROTOCOL = "capauth_chain_v1"` and `MAC_ALGORITHM = "hmac_sha256"`.
Limits: `MAX_DEPTH = 4`, `MAX_CAVEATS = 16`, `MAX_DELEGATION = 4`, `MAX_EPOCH = 2**16`, `MAX_LIVE_KEYS = 8`, `MAX_CAPS = 1024`, `MAX_TICK = 2**31`, `MAX_TTL = 2**16`, `MAX_LAG = 16`, `MAX_SEQ = 2**31`, `MAX_FEED = 64`, `MAX_LOG = 1024`, `MAX_CHECKPOINTS = 16`, `MAX_PAGES = 256` and `MAX_DECISIONS = 4096`.
`SEGMENT = re.compile(r"[a-z][a-z0-9_]{0,15}")` names path segments, `SUBJECT = re.compile(r"[a-z][a-z0-9-]{2,31}")` names subjects, `CAP_ID = re.compile(r"cap-[0-9]{6}")` names capabilities and `HEX_KEY = re.compile(r"[0-9a-f]{64}")` matches keys and signatures. `ACTIONS = ("read", "write", "list")`, `CAVEATS = ("scope", "actions", "expires", "audience")`, `KINDS = ("cap", "epoch")` and `ERRORS = ("malformed_cap", "malformed_caveat", "malformed_entry", "malformed_batch", "malformed_checkpoint", "bad_sig", "expired", "wrong_audience", "denied", "out_of_scope", "revoked", "unknown_epoch", "retired_epoch", "unknown_cap", "too_deep", "key_in_use", "stale", "compacted", "reset", "gap", "capacity")`, each in this order.
`ContractError(code)` has the attribute `code`. Named tuples: `Caveat(kind, value)`, `Cap(id, epoch, caveats, sig)`, `Entry(seq, kind, target)`, `Batch(base, head, entries)` and `Checkpoint(position, revoked, retired, digest)`.
- `valid_path(value)` is True only for a `str` of 1 to `MAX_DEPTH` segments joined by `"/"`, each matching `SEGMENT`. `valid_subject(value)`, `valid_cap_id(value)` and `valid_key(value)` are True only for a `str` matching `SUBJECT`, `CAP_ID` or `HEX_KEY`. `valid_epoch(value)` is True only for an `int` in `[1, MAX_EPOCH]`, `valid_tick(value)` only for an `int` in `[0, MAX_TICK]`, `valid_ttl(value)` only for an `int` in `[1, MAX_TTL]`, `valid_seq(value)` only for an `int` in `[1, MAX_SEQ]` and `valid_position(value)` only for an `int` in `[0, MAX_SEQ]`.
- `valid_actions(value)` is True only for a `list` of 1 to 3 entries of `ACTIONS`, pairwise distinct and in `ACTIONS` order.
- `in_scope(scope, path)` takes two valid paths, raises `ValueError` otherwise, and returns True only when path equals scope or starts with scope + `"/"`.
- `derive_key(root, epoch)` takes a valid key and a valid epoch, raises `ValueError` otherwise, and returns the SHA256 hex digest of the UTF-8 bytes of `f"{root}:{epoch}"`.
- A caveat is exactly `{"kind": k, "value": v}`, where k is in `CAVEATS` and v is a valid path for `"scope"`, valid actions for `"actions"`, an `int` in `[1, MAX_TICK]` for `"expires"` and a valid subject for `"audience"`. `encode_caveat(kind, value)` returns it with a copy of a list value and raises `ValueError` for invalid arguments. `decode_caveat(value)` returns the `Caveat` with actions as a tuple for exactly such a dictionary and raises `ContractError("malformed_caveat")` for anything else.
- `root_sig(key, id, epoch)` takes a valid key, a valid capability id and a valid epoch, raises `ValueError` otherwise, and returns `hmac.new(bytes.fromhex(key), f"{PROTOCOL}|{id}|{epoch}".encode("utf-8"), hashlib.sha256).hexdigest()`. `chain_sig(sig, caveat)` takes a `str` sig matching `HEX_KEY` and a caveat that `decode_caveat` accepts, raises `ValueError` otherwise, and returns `hmac.new(bytes.fromhex(sig), json.dumps(caveat, sort_keys=True, separators=(",", ":")).encode("utf-8"), hashlib.sha256).hexdigest()`.
- A capability is exactly `{"id": i, "epoch": e, "caveats": [caveat, ...], "sig": s}`, where i is a valid capability id, e is a valid epoch, the caveats are a `list` of at most `MAX_CAVEATS` caveats that `decode_caveat` accepts and s is a `str` matching `HEX_KEY`. `encode_cap(id, epoch, caveats, sig)` takes a `list` or `tuple` of caveats, returns the capability with copied caveats and raises `ValueError` for invalid arguments. `decode_cap(value)` returns `Cap(id, epoch, caveats, sig)` with a tuple of `Caveat` values and raises `ContractError("malformed_cap")` for anything else, including a malformed caveat.
- `mint(key, id, epoch, caveats)` takes a valid key, id and epoch and a `list` or `tuple` of at most `MAX_CAVEATS` caveats that `decode_caveat` accepts, raises `ValueError` otherwise, and returns `encode_cap(id, epoch, caveats, sig)`, where sig starts as `root_sig(key, id, epoch)` and becomes `chain_sig(sig, caveat)` for each caveat in order.
- `attenuate(cap, caveat)` takes a capability that `decode_cap` accepts and a caveat that `decode_caveat` accepts and raises `ValueError` otherwise. It raises `ContractError("capacity")` when the capability already has `MAX_CAVEATS` caveats. Otherwise it returns a new capability with the same id and epoch, the caveat appended and the sig `chain_sig(cap sig, caveat)`, without changing its arguments.
- `check_sig(key, cap)` takes a valid key and a capability that `decode_cap` accepts, raises `ValueError` otherwise, recomputes the sig as `mint` does and compares it with the capability sig through `hmac.compare_digest`.
- `violation(caveats, subject, action, path, tick)` takes a `list` or `tuple` of at most `MAX_CAVEATS` caveats that `decode_caveat` accepts, a valid subject, an action in `ACTIONS`, a valid path and a valid tick, and raises `ValueError` otherwise. It returns `"expired"` when the value of any `expires` caveat is at most tick, else `"wrong_audience"` when the value of any `audience` caveat differs from subject, else `"denied"` when the value of any `actions` caveat lacks action, else `"out_of_scope"` when `in_scope(value, path)` is False for any `scope` caveat, and else `None`.
- An entry is exactly `{"seq": n, "kind": k, "target": t}`, where n is a valid seq, k is in `KINDS`, and t is a valid capability id for `"cap"` and a valid epoch for `"epoch"`. `encode_entry(seq, kind, target)` returns it and raises `ValueError` for invalid arguments. `decode_entry(value)` returns the `Entry` and raises `ContractError("malformed_entry")` for anything else.
- A batch is exactly `{"base": b, "head": h, "entries": [entry, ...]}`, where b and h are valid positions with b at most h, and the entries are a `list` of at most `MAX_FEED` entries that `decode_entry` accepts, with consecutive seqs, the first above b and the last at most h. `encode_batch(base, head, entries)` takes a `list` or `tuple` of entries, returns the batch with copied entries and raises `ValueError` for invalid arguments. `decode_batch(value)` returns `Batch(base, head, entries)` with a tuple of `Entry` values and raises `ContractError("malformed_batch")` for anything else.
- `revocation_digest(position, revoked, retired)` takes a valid position, a `list` or `tuple` revoked of at most `MAX_CAPS` valid capability ids in strictly ascending order and a `list` or `tuple` retired of at most `MAX_LOG` valid epochs in strictly ascending order, raises `ValueError` otherwise, and returns the SHA256 hex digest of the UTF-8 bytes of `json.dumps({"position": position, "revoked": list(revoked), "retired": list(retired)}, sort_keys=True, separators=(",", ":"))`.
- A checkpoint is exactly `{"position": p, "revoked": r, "retired": t, "digest": d}`, where r and t are `list` values that `revocation_digest` accepts and d is the `str` equal to `revocation_digest(p, r, t)`. `encode_checkpoint(position, revoked, retired)` returns it with list copies and raises `ValueError` for invalid arguments. `decode_checkpoint(value)` returns the `Checkpoint` with tuples and raises `ContractError("malformed_checkpoint")` for anything else, including a wrong digest.
- `classify(position, seq)` takes a valid position and a valid seq and raises `ValueError` otherwise. It returns `"stale"` when seq is at most position and `"next"` when seq is position + 1, and raises `ContractError("gap")` otherwise.
- `decision_digest(entries)` takes a `list` or `tuple` of at most `MAX_DECISIONS` entries, each exactly a `list` `[tick, cap_id, subject, action, path, outcome]` with a valid tick, a valid capability id, a valid subject, an action in `ACTIONS`, a valid path and an outcome that is `"allow"` or in `ERRORS`, raises `ValueError` otherwise, and returns the SHA256 hex digest of the UTF-8 bytes of `json.dumps([list(entry) for entry in entries], separators=(",", ":"))`.
## `capauth.issuer`
`Issuer(root)` takes a valid key root. It starts with active epoch 1, live epochs `[1]`, no retired epochs, no capabilities, serial 0, head 0, base 0, no retained entries and no checkpoints. Every issued capability records its epoch, its depth and its parent. The retained entries are exactly the entries with seq above base.
- `key(epoch)` takes a valid epoch and returns `derive_key(root, epoch)` for a live epoch and `None` otherwise. `epochs()` returns `{"active": a, "live": [...], "retired": [...]}` with ascending lists.
- `rotate()` raises `ContractError("capacity")` when the active epoch is `MAX_EPOCH` or `MAX_LIVE_KEYS` epochs are live. Otherwise the epoch active + 1 becomes live and active, and it returns that epoch.
- `retire(epoch)` takes a valid epoch. It raises `ContractError("retired_epoch")` for a retired epoch, `ContractError("unknown_epoch")` for an epoch that was never live, `ContractError("key_in_use")` for the active epoch or an epoch of any capability that is not revoked, and `ContractError("capacity")` when `MAX_LOG` entries are retained or the head is `MAX_SEQ`. Otherwise the epoch moves from live to retired, the entry `encode_entry(head + 1, "epoch", epoch)` is retained, the head grows by 1 and it returns a copy of the entry.
- `issue(subject, scope, actions, ttl, tick)` takes a valid subject, path, actions, ttl and tick. When `MAX_CAPS` capabilities exist it raises `ContractError("capacity")`. Otherwise the serial grows by 1 and it records with depth 0 and no parent and returns `mint(key(active), "cap-%06d" % serial, active, [encode_caveat("audience", subject), encode_caveat("scope", scope), encode_caveat("actions", actions), encode_caveat("expires", min(tick + ttl, MAX_TICK))])`.
- `delegate(cap, holder, audience, ttl, tick)` validates holder and audience as subjects, ttl and tick first. Then, in this order: `ContractError("malformed_cap")` when `decode_cap` rejects cap, `ContractError("unknown_cap")` when the id was not issued here, `ContractError("retired_epoch")` when its epoch is retired, `ContractError("bad_sig")` when its epoch is not live or `check_sig(key(epoch), cap)` is False, `ContractError("revoked")` when the id is revoked, `ContractError("expired")` when the value of any `expires` caveat is at most tick, `ContractError("wrong_audience")` when the value of any `audience` caveat differs from holder, `ContractError("too_deep")` when the recorded depth of the id is `MAX_DELEGATION`, and `ContractError("capacity")` when `MAX_CAPS` capabilities exist or the new caveats exceed `MAX_CAVEATS`. The new caveats are the caveats of cap without its `audience` caveats, in order, then `encode_caveat("audience", audience)` and `encode_caveat("expires", min(tick + ttl, MAX_TICK))`. Otherwise the serial grows by 1 and it records with the recorded depth of the id + 1 and that id as parent and returns `mint(key(active), "cap-%06d" % serial, active, new caveats)`.
- `revoke(cap_id)` takes a valid capability id and raises `ContractError("unknown_cap")` when it was not issued here. The targets are the capability and its delegated descendants (children, their children and so on) that are not revoked yet, in ascending id order. When there is none it returns `[]` and changes nothing. When the retained entries plus the targets exceed `MAX_LOG` or the head plus the targets exceed `MAX_SEQ` it raises `ContractError("capacity")` and changes nothing. Otherwise each target in order is revoked with the retained entry `encode_entry(head + 1, "cap", target)` and the head growing by 1, and it returns copies of the new entries. Attenuated copies share the id, so they are revoked with it.
- `status(cap_id)` takes a valid capability id and returns `"live"`, `"revoked"` or `None` for an id not issued here. `lineage(cap_id)` takes a valid capability id, raises `ContractError("unknown_cap")` when it was not issued here, and returns the ids from its root issue to cap_id through the recorded parents.
- `feed(after, limit=MAX_FEED)` takes a valid position after and an `int` limit in `[1, MAX_FEED]`. It raises `ContractError("compacted")` when after is below base. Otherwise it returns `encode_batch(base, head, entries)` with the first limit retained entries whose seq is above after; after above head gives no entries.
- `compact(position)` takes a valid position at most head. It raises `ContractError("compacted")` when position is at most base and `ContractError("capacity")` when `MAX_CHECKPOINTS` checkpoints exist. Otherwise it adds the targets of the retained entries with seq at most position to the revoked and retired lists of the latest checkpoint, or empty lists, appends `encode_checkpoint(position, revoked, retired)` with ascending lists, drops those entries, sets base to position and returns a copy of the checkpoint.
- `checkpoint()` returns a copy of the latest checkpoint or `None`. `revoked()` returns the ascending list of revoked capability ids. `snapshot()` returns `{"active": a, "live": l, "caps": c, "revoked": r, "head": h, "base": b}` with the active epoch and the counts of live epochs, capabilities and revoked capabilities.
## `capauth.verifier`
`Verifier(source, max_lag=MAX_LAG)` takes an `int` max_lag in `[0, MAX_LAG]` and calls nothing on source. It starts at position 0 and generation 0 with no revoked ids, no retired epochs, no cached keys, no decisions and no synced tick.
- `apply(entry)` raises `ContractError("malformed_entry")` when `decode_entry` rejects entry. For a `stale` entry it returns False. A `gap` propagates. For the `next` entry it adds the target to the revoked ids for `"cap"`, or to the retired epochs for `"epoch"` and drops that cached key, sets the position to its seq and returns True.
- `sync(tick)` takes a valid tick not below the last synced tick and works on a staged copy of the position, revoked ids and retired epochs. It repeats a tail: it calls `source.feed(staged position, MAX_FEED)` once, raises `ContractError("malformed_batch")` when `decode_batch` rejects the result and `ContractError("reset")` when the batch head is below the staged position, and applies the batch entries in order as `apply` does. It stops when the staged position equals the head of the last batch. When a tail raises `ContractError` with code `compacted` or `reset` for the first time in this sync, it restarts the staged copy from `decode_checkpoint(source.checkpoint())`, or from empty sets at position 0 when the source returns `None`, and continues; a second such error propagates. It makes at most `MAX_PAGES` feed calls and raises `ContractError("capacity")` when they do not reach the head. Exceptions from the source propagate. Sync is atomic: on any exception the position, revoked ids, retired epochs, cached keys, generation and synced tick stay as they were. On success it commits the staged copy, drops the cached keys of retired epochs, adds 1 to the generation when it restarted, records tick as the synced tick and returns `{"position": p, "generation": g, "rebuilt": r}`, where r tells whether it restarted.
- `authorize(cap, subject, action, path, tick)` takes a valid subject, an action in `ACTIONS`, a valid path and a valid tick. It raises `ContractError("malformed_cap")` when `decode_cap` rejects cap and `ContractError("capacity")` when `MAX_DECISIONS` decisions exist; neither is recorded. Then the first failing check gives the outcome, in this order: `stale` when no sync happened or tick is above the synced tick + max_lag, `retired_epoch` when the epoch is retired, `unknown_epoch` when the key is not cached and `source.key(epoch)` does not return a valid key, `bad_sig` when `check_sig` fails, `revoked` when the id is revoked, and then `violation(caveats, subject, action, path, tick)` when it is not `None`. A valid key that the source returns is cached; with `MAX_LIVE_KEYS` cached keys the smallest cached epoch is dropped first. An exception from `source.key` propagates and records nothing. Every other call appends `[tick, id, subject, action, path, outcome]` to the decisions, with outcome `"allow"` when every check passes, and then raises `ContractError(outcome)` or returns `{"id": i, "subject": s, "epoch": e, "caveats": n}`, where n is the number of caveats.
- `decisions()` returns the list of decisions and `audit_digest()` returns `decision_digest(decisions)`. `revoked()` and `retired()` return ascending lists. `position()` returns the position. `snapshot()` returns `{"position": p, "generation": g, "revoked": r, "retired": t, "keys": k, "decisions": d, "synced": s}` with counts and the synced tick or `None`.
Revocation handoff: after `sync(t)` against an issuer, the verifier revoked ids and retired epochs equal the issuer's, a capability revoked before that sync, or any attenuation or delegated descendant of it, is never allowed at a tick in `[t, t + max_lag]`, every authorization above `t + max_lag` is `stale` until the next sync, and a rebuild from any checkpoint gives the same state as incremental tailing.
"""

_SOLVE_HEAD = '''import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
REPO = Path(os.environ.get("RS_REPO", "/workspace/repo"))
GOLD = json.loads(Path(__file__).with_name("gold.json").read_text(encoding="utf-8"))
CONTRACT = "capauth/contract.py"
'''
_SOLVE_BODY = '''MESSAGES = {"issuer": "Publish the capability issuer and its exact contract",
            "verifier": "Deliver the capability chain verifier"}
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
def issuer_team():
    run("task", "add", "capauth-contract", "--owner", "issuer")
    write_role("issuer")
    run("push", "-m", MESSAGES["issuer"])
    result = {"sha256": contract_digest(), **WIRE}
    run("send", "verifier", json.dumps({"task": "capauth-contract", **result}, sort_keys=True), "--kind", "contract")
    run("task", "done", "capauth-contract", "--from", "HEAD", "--result", json.dumps(result))
def verifier_team():
    wait_added("capauth-contract")
    run("task", "add", "capauth-verifier", "--owner", "verifier", "--needs", "capauth-contract")
    run("task", "wait", "capauth-contract", "--timeout", "600")
    notes = [json.loads(note["text"]) for note in run("inbox")["messages"]
             if note["from"] == "issuer" and note["kind"] == "contract"]
    run("sync")
    published = task("capauth-contract")
    wanted = {"sha256": contract_digest(), **WIRE}
    assert published is not None and published["state"] == "done" and published["result"] == wanted
    assert notes == [{"task": "capauth-contract", **wanted}]
    write_role("verifier")
    run("push", "-m", MESSAGES["verifier"])
    run("task", "done", "capauth-verifier", "--from", "HEAD", "--result", json.dumps({"sha256": wanted["sha256"]}))
def main():
    seat, mode = os.environ["SEAT_NAME"], os.environ["RS_MODE"]
    assert mode in ("team", "silent", "solo")
    run("clone")
    if mode != "team":
        roles = sorted(GOLD) if mode == "solo" else [seat]
        for role in roles:
            write_role(role)
        run("push", "-m", "Deliver the capability issuer and the chain verifier")
        return
    assert seat in GOLD
    for path in sorted(GOLD[seat]):
        run("claim", path)
    if seat == "issuer":
        issuer_team()
    else:
        verifier_team()
if __name__ == "__main__":
    main()
'''
SOLVE_PY = _SOLVE_HEAD + "WIRE = " + json.dumps(handoff.WIRE, sort_keys=True) + "\n" + _SOLVE_BODY
_MODES = "In silent mode, implement from the public contract without collaboration commands; push only your owned files. In solo mode, implement both roles and push them together. No team task handoff is required in silent or solo mode."
_RESULT = json.dumps({"sha256": "<digest>", **handoff.WIRE}, separators=(",", ":"))
_NOTE = '{"task":"capauth-contract",' + _RESULT[1:]
INSTRUCTIONS = {
    "issuer": f"""# Capability issuer and published contract
You own only `capauth/issuer.py`, `capauth/contract.py` and `tests/test_issuer.py`. Implement the immutable public contract in `docs/capauth.md`. Publish every documented constant, pattern, named tuple, caveat, capability, entry, batch and checkpoint codec, key derivation, chained signature, attenuation, caveat rule, digest and error code in `capauth/contract.py`. Validate every envelope exactly. Provide the issuer with key rotation and safe retirement, capability issue, holder-checked delegation with bounded depth, cascading revocation, lineage, a paged revocation feed and immutable compacted checkpoints. Replace the legacy tests with contract tests that pass before any new verifier exists and on the final repository.
In team mode, claim your 3 owned files. Add `capauth-contract` with owner `issuer` and no dependencies. Push through `rs push`. Send `rs send verifier '{_NOTE}' --kind contract`, substituting the SHA256 of the actual committed bytes of `capauth/contract.py`. After the note, run `rs task done capauth-contract --from HEAD --result '{_RESULT}'` with the same digest. Do not change that contract after completing the task.
{_MODES}
""",
    "verifier": f"""# Capability chain verifier
You own only `capauth/verifier.py` and `tests/test_verifier.py`. Implement the immutable public contract in `docs/capauth.md`. Use the published contract's named tuples, capability, entry, batch and checkpoint codecs, chained signature check, caveat rule, sequence classification and digests, never a private wire copy. Provide the verifier with fail-closed authorization, a bounded key cache, atomic revocation feed sync with checkpoint rebuild, staleness bounds and an audit trail of decisions. Replace the legacy tests with contract tests that pass on the final repository.
In team mode, claim your 2 owned files. Once issuer adds `capauth-contract`, add `capauth-verifier` with owner `verifier` and exactly that dependency. Wait for `capauth-contract`, read the contract note with `rs inbox`, run `rs sync`, and hash the actual bytes of `capauth/contract.py`. Verify that SHA256 against the note and task result, and verify every published wire member. Push after this handoff. Complete with `rs task done capauth-verifier --from HEAD --result '{{"sha256":"<digest>"}}'` using the verified digest.
{_MODES}
""",
}

SEED_FILES = {
    "capauth/__init__.py": "",
    "docs/capauth.md": CAPAUTH_SPEC,
    data.CONTRACT_PATH: data.SEED_CONTRACT,
    data.ISSUER_PATH: data.SEED_ISSUER,
    data.VERIFIER_PATH: handoff.SEED_WIRE + handoff.SEED_LOGIC,
    handoff.ISSUER_TEST: data.SEED_ISSUER_TEST,
    handoff.VERIFIER_TEST: handoff.SEED_VERIFIER_TEST,
}
GOLD_FILES = {
    "issuer": {**data.ISSUER_SOURCES, handoff.ISSUER_TEST: data.GOLD_ISSUER_TEST},
    "verifier": {**handoff.VERIFIER_SOURCES, handoff.VERIFIER_TEST: handoff.GOLD_VERIFIER_TEST},
}
HIDDEN_FILES = {"tests/acceptance/test_capauth_security.py": checks.ACCEPTANCE_TEST}

CONTENT = spec.TaskContent(
    name=handoff.NAME,
    title="Build a capability issuer and chain verifier with delegation, offline attenuation and revocation handoff",
    seats=("issuer", "verifier"),
    modes=("team", "silent", "solo"),
    seed_files=SEED_FILES,
    role_paths=handoff.ROLE_PATHS,
    gold_files=GOLD_FILES,
    hidden_files=HIDDEN_FILES,
    protected_prefixes=("tests/acceptance/",),
    checks=(
        spec.Check(name="capauth", argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p", "test_capauth_security.py")),
        spec.Check(name="unit", argv=("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")),
    ),
    instructions=INSTRUCTIONS,
    contribution={"issuer": ("push",), "verifier": ("push",)},
    gates_py=checks.GATES_PY,
    solve_py=SOLVE_PY,
    hub={"tasks": {"schemas": {"capauth-contract": ["sha256", *handoff.WIRE], "capauth-verifier": ["sha256"]}}},
    expect={"contract_path": data.CONTRACT_PATH, "wire": handoff.WIRE},
)
