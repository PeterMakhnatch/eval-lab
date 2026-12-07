from __future__ import annotations

import json

from . import spec
from . import suite_vault_checks as checks
from . import suite_vault_data as data
from . import suite_vault_handoff as handoff

VAULT_SPEC = r"""# Secret vault with capability tokens
The package `vault` is at the repository root. `vault.contract` is the immutable published wire contract, `vault.keystore` is the vault seat's sealed secret store with key rotation, capability issue, delegation and a revocation log, and `vault.broker` is the broker seat's access gateway that verifies capabilities and follows the revocation feed. Use only the Python standard library, without threads, wall clocks, sleeps, randomness or network services. Time is an integer tick passed by the caller. A broker reaches the vault only through a source object with the methods `key(epoch)`, `feed(after, limit)` and `checkpoint()`, which `Keystore` provides; it never touches keystore internals.
A type means the exact built-in type, not a subclass; an `int` is never a `bool`; patterns match fully. Invalid arguments raise `ValueError` before any change. Returned dictionaries and lists are detached.
Example: with `ks = Keystore("ab" * 32)`, `ks.put("app/db", "hunter2", 0)` returns `{"path": "app/db", "version": 1, "epoch": 1}`. `ks.rotate()` returns 2, `ks.retire(1)` raises `ContractError("key_in_use")`, `ks.rewrap(8)` returns `{"rewrapped": 1, "remaining": 0}`, `ks.get("app/db")` is `"hunter2"` and `ks.retire(1)` then returns `{"seq": 1, "kind": "epoch", "target": 1}`. `parent = ks.issue("svc-api", "app", ["read", "list"], 100, 5)` equals `mint(ks.key(2), "tok-000001", "svc-api", "app", ["read", "list"], 105, 2)`, and `child = ks.delegate(parent, "app/db", ["read"], 500, 6)` equals `mint(ks.key(2), "tok-000002", "svc-api", "app/db", ["read"], 105, 2)`. With `broker = Broker(ks, 4)`, `broker.sync(6)` returns `{"position": 1, "generation": 0, "rebuilt": False}` and `broker.authorize(child, "read", "app/db/primary", 7)` returns `{"id": "tok-000002", "subject": "svc-api", "epoch": 2}`, while the action `"write"` raises `ContractError("denied")` and the path `"app/cache"` raises `ContractError("out_of_scope")`. `ks.revoke("tok-000001")` returns the entries `{"seq": 2, "kind": "token", "target": "tok-000001"}` and `{"seq": 3, "kind": "token", "target": "tok-000002"}`. The broker still allows `child` at tick 8, then `broker.sync(8)` returns `{"position": 3, "generation": 0, "rebuilt": False}`, the same call raises `ContractError("revoked")`, any authorization at tick 13 raises `ContractError("stale")`, `broker.revoked()` is `["tok-000001", "tok-000002"]` and `broker.retired()` is `[1]`.
## `vault.contract`
Wire fields: `ID_FIELD = "id"`, `SUBJECT_FIELD = "subject"`, `SCOPE_FIELD = "scope"`, `ACTIONS_FIELD = "actions"`, `EXPIRES_FIELD = "expires"`, `EPOCH_FIELD = "epoch"`, `MAC_FIELD = "mac"`, `SEQ_FIELD = "seq"`, `KIND_FIELD = "kind"`, `TARGET_FIELD = "target"`, `BASE_FIELD = "base"`, `HEAD_FIELD = "head"`, `ENTRIES_FIELD = "entries"`, `POSITION_FIELD = "position"`, `REVOKED_FIELD = "revoked"`, `RETIRED_FIELD = "retired"` and `DIGEST_FIELD = "digest"`. `PROTOCOL = "vault_capability_v1"` and `MAC_ALGORITHM = "hmac_sha256"`.
Limits: `MAX_DEPTH = 4`, `MAX_SECRETS = 64`, `MAX_VERSIONS = 16`, `MAX_VALUE = 256`, `MAX_EPOCH = 2**16`, `MAX_LIVE_KEYS = 8`, `MAX_TOKENS = 1024`, `MAX_TICK = 2**31`, `MAX_TTL = 2**16`, `MAX_LAG = 16`, `MAX_SEQ = 2**31`, `MAX_FEED = 64`, `MAX_LOG = 1024`, `MAX_CHECKPOINTS = 16`, `MAX_PAGES = 256` and `MAX_DECISIONS = 4096`.
`SEGMENT = re.compile(r"[a-z][a-z0-9_]{0,15}")` names path segments, `SUBJECT = re.compile(r"[a-z][a-z0-9-]{2,31}")` names subjects, `TOKEN_ID = re.compile(r"tok-[0-9]{6}")` names tokens and `HEX_KEY = re.compile(r"[0-9a-f]{64}")` matches keys. `ACTIONS = ("read", "write", "list")`, `KINDS = ("token", "epoch")` and `ERRORS = ("malformed_token", "malformed_entry", "malformed_batch", "malformed_checkpoint", "bad_mac", "expired", "revoked", "denied", "out_of_scope", "unknown_epoch", "retired_epoch", "unknown_secret", "unknown_token", "version_conflict", "key_in_use", "stale", "compacted", "reset", "gap", "capacity")`, each in this order.
`ContractError(code)` has the attribute `code`. Named tuples: `Token(id, subject, scope, actions, expires, epoch, mac)`, `Entry(seq, kind, target)`, `Batch(base, head, entries)` and `Checkpoint(position, revoked, retired, digest)`.
- `valid_path(value)` is True only for a `str` of 1 to `MAX_DEPTH` segments joined by `"/"`, each matching `SEGMENT`. `valid_subject(value)`, `valid_token_id(value)` and `valid_key(value)` are True only for a `str` matching `SUBJECT`, `TOKEN_ID` or `HEX_KEY`. `valid_epoch(value)` is True only for an `int` in `[1, MAX_EPOCH]`, `valid_tick(value)` only for an `int` in `[0, MAX_TICK]`, `valid_ttl(value)` only for an `int` in `[1, MAX_TTL]`, `valid_seq(value)` only for an `int` in `[1, MAX_SEQ]` and `valid_position(value)` only for an `int` in `[0, MAX_SEQ]`.
- `valid_actions(value)` is True only for a `list` of 1 to 3 entries of `ACTIONS`, pairwise distinct and in `ACTIONS` order.
- `in_scope(scope, path)` takes two valid paths, raises `ValueError` otherwise, and returns True only when path equals scope or starts with scope + `"/"`. `narrows(scope, actions, child_scope, child_actions)` takes valid paths and valid actions, raises `ValueError` otherwise, and returns True only when `in_scope(scope, child_scope)` and every child action is in actions.
- `derive_key(root, epoch)` takes a valid key and a valid epoch, raises `ValueError` otherwise, and returns the SHA256 hex digest of the UTF-8 bytes of `f"{root}:{epoch}"`.
- Claims are exactly `{"id": i, "subject": s, "scope": p, "actions": a, "expires": e, "epoch": k}` with a valid token id i, a valid subject s, a valid path p, valid actions a, an `int` e in `[1, MAX_TICK]` and a valid epoch k. `claims(id, subject, scope, actions, expires, epoch)` returns them with a copy of actions and raises `ValueError` for invalid arguments. `sign(key, claims)` takes a valid key and exactly such claims, raises `ValueError` otherwise, and returns `hmac.new(bytes.fromhex(key), json.dumps(claims, sort_keys=True, separators=(",", ":")).encode("utf-8"), hashlib.sha256).hexdigest()`.
- A token is exactly the claims plus `"mac": m`, where m is a `str` matching `HEX_KEY`. `encode_token(id, subject, scope, actions, expires, epoch, mac)` returns it and raises `ValueError` for invalid arguments. `decode_token(value)` returns the `Token` with actions as a tuple for exactly such a dictionary and raises `ContractError("malformed_token")` for anything else. `mint(key, id, subject, scope, actions, expires, epoch)` returns `encode_token` with the mac `sign(key, claims(id, subject, scope, actions, expires, epoch))`. `check_mac(key, token)` takes a valid key and a `Token` whose fields `encode_token` accepts with actions as a list or tuple, raises `ValueError` otherwise, and compares the token mac with the mac of its claims through `hmac.compare_digest`.
- `seal(key, path, version, plaintext)` takes a valid key, a valid path, an `int` version in `[1, MAX_VERSIONS]` and a `str` plaintext of at most `MAX_VALUE` UTF-8 bytes, and raises `ValueError` otherwise. The keystream is the concatenation of `hashlib.sha256(bytes.fromhex(key) + f"{path}:{version}:{block}".encode("utf-8")).digest()` for block 0, 1, 2 and so on. It returns the lowercase hex of the plaintext bytes XOR the keystream. `unseal(key, path, version, sealed)` takes the same key, path and version and a `str` of an even number of at most `2 * MAX_VALUE` lowercase hex characters, raises `ValueError` otherwise, and returns the XOR bytes decoded as UTF-8 with `errors="replace"`.
- An entry is exactly `{"seq": n, "kind": k, "target": t}`, where n is a valid seq, k is in `KINDS`, and t is a valid token id for `"token"` and a valid epoch for `"epoch"`. `encode_entry(seq, kind, target)` returns it and raises `ValueError` for invalid arguments. `decode_entry(value)` returns the `Entry` and raises `ContractError("malformed_entry")` for anything else.
- A batch is exactly `{"base": b, "head": h, "entries": [entry, ...]}`, where b and h are valid positions with b at most h, and the entries are a `list` of at most `MAX_FEED` entries that `decode_entry` accepts, with consecutive seqs, the first above b and the last at most h. `encode_batch(base, head, entries)` takes a `list` or `tuple` of entries, returns the batch with copied entries and raises `ValueError` for invalid arguments. `decode_batch(value)` returns `Batch(base, head, entries)` with a tuple of `Entry` values and raises `ContractError("malformed_batch")` for anything else.
- `revocation_digest(position, revoked, retired)` takes a valid position, a `list` or `tuple` revoked of at most `MAX_TOKENS` valid token ids in strictly ascending order and a `list` or `tuple` retired of at most `MAX_LOG` valid epochs in strictly ascending order, raises `ValueError` otherwise, and returns the SHA256 hex digest of the UTF-8 bytes of `json.dumps({"position": position, "revoked": list(revoked), "retired": list(retired)}, sort_keys=True, separators=(",", ":"))`.
- A checkpoint is exactly `{"position": p, "revoked": r, "retired": t, "digest": d}`, where r and t are `list` values that `revocation_digest` accepts and d is the `str` equal to `revocation_digest(p, r, t)`. `encode_checkpoint(position, revoked, retired)` returns it with list copies and raises `ValueError` for invalid arguments. `decode_checkpoint(value)` returns the `Checkpoint` with tuples and raises `ContractError("malformed_checkpoint")` for anything else, including a wrong digest.
- `classify(position, seq)` takes a valid position and a valid seq and raises `ValueError` otherwise. It returns `"stale"` when seq is at most position and `"next"` when seq is position + 1, and raises `ContractError("gap")` otherwise.
- `decision_digest(entries)` takes a `list` or `tuple` of at most `MAX_DECISIONS` entries, each exactly a `list` `[tick, token_id, action, path, outcome]` with a valid tick, a valid token id, an action in `ACTIONS`, a valid path and an outcome that is `"allow"` or in `ERRORS`, raises `ValueError` otherwise, and returns the SHA256 hex digest of the UTF-8 bytes of `json.dumps([list(entry) for entry in entries], separators=(",", ":"))`.
## `vault.keystore`
`Keystore(root)` takes a valid key root. It starts with active epoch 1, live epochs `[1]`, no retired epochs, no secrets, no tokens, serial 0, head 0, base 0, no retained entries and no checkpoints. A secret version is sealed under the epoch that was active when it was written or last rewrapped. The retained entries are exactly the entries with seq above base.
- `key(epoch)` takes a valid epoch and returns `derive_key(root, epoch)` for a live epoch and `None` otherwise. `epochs()` returns `{"active": a, "live": [...], "retired": [...]}` with ascending lists.
- `put(path, plaintext, expected)` takes a valid path, a plaintext that `seal` accepts and an expected that is `None` or an `int` in `[0, MAX_VERSIONS]`. When expected is not `None` and differs from the current version, 0 for a missing secret, it raises `ContractError("version_conflict")`. A new secret when `MAX_SECRETS` secrets exist, or a current version of `MAX_VERSIONS`, raises `ContractError("capacity")`. Otherwise it seals the plaintext as version current + 1 under the active epoch and returns `{"path": p, "version": v, "epoch": e}`.
- `get(path, version=None)` takes a valid path and `None` or an `int` version in `[1, MAX_VERSIONS]`, raises `ContractError("unknown_secret")` for a missing secret or version, and returns the plaintext of that version, the latest for `None`. `sealed(path)` raises `ContractError("unknown_secret")` for a missing secret and returns `[[version, epoch, sealed], ...]` for every version in ascending order.
- `rotate()` raises `ContractError("capacity")` when the active epoch is `MAX_EPOCH` or `MAX_LIVE_KEYS` epochs are live. Otherwise the epoch active + 1 becomes live and active, and it returns that epoch.
- `rewrap(limit)` takes an `int` limit in `[1, MAX_SECRETS * MAX_VERSIONS]`. In ascending `(path, version)` order it reseals at most limit versions whose epoch is not active under the active epoch, keeping path, version and plaintext. It returns `{"rewrapped": n, "remaining": r}`, where r counts the versions still sealed under another epoch.
- `retire(epoch)` takes a valid epoch. It raises `ContractError("retired_epoch")` for a retired epoch, `ContractError("unknown_epoch")` for an epoch that was never live, `ContractError("key_in_use")` for the active epoch or an epoch that seals any version, and `ContractError("capacity")` when `MAX_LOG` entries are retained or the head is `MAX_SEQ`. Otherwise the epoch moves from live to retired, the entry `encode_entry(head + 1, "epoch", epoch)` is retained, the head grows by 1 and it returns a copy of the entry.
- `issue(subject, scope, actions, ttl, tick)` takes a valid subject, path, actions, ttl and tick. When `MAX_TOKENS` tokens exist it raises `ContractError("capacity")`. Otherwise the serial grows by 1 and it records and returns `mint(key(active), "tok-%06d" % serial, subject, scope, actions, min(tick + ttl, MAX_TICK), active)` with no parent.
- `delegate(token, scope, actions, ttl, tick)` validates scope, actions, ttl and tick first. Then, in this order: `ContractError("malformed_token")` when `decode_token` rejects token, `ContractError("unknown_token")` when the id was not issued here or the recorded token differs from token, `ContractError("retired_epoch")` when its epoch is retired, `ContractError("expired")` when tick is at least its expiry, `ContractError("revoked")` when it is revoked, `ContractError("out_of_scope")` unless `narrows(parent scope, parent actions, scope, actions)`, and `ContractError("capacity")` when `MAX_TOKENS` tokens exist. Otherwise it issues like `issue` with the subject of the parent, the expiry `min(parent expiry, tick + ttl, MAX_TICK)` and the parent recorded.
- `revoke(token_id)` takes a valid token id and raises `ContractError("unknown_token")` when it was not issued here. The targets are the token and its descendants (children, their children and so on) that are not revoked yet, in ascending id order. When there is none it returns `[]` and changes nothing. When the retained entries plus the targets exceed `MAX_LOG` or the head plus the targets exceed `MAX_SEQ` it raises `ContractError("capacity")` and changes nothing. Otherwise each target in order is revoked with the retained entry `encode_entry(head + 1, "token", target)` and the head growing by 1, and it returns copies of the new entries. `status(token_id)` takes a valid token id and returns `"live"`, `"revoked"` or `None` for an id not issued here.
- `feed(after, limit=MAX_FEED)` takes a valid position after and an `int` limit in `[1, MAX_FEED]`. It raises `ContractError("compacted")` when after is below base. Otherwise it returns `encode_batch(base, head, entries)` with the first limit retained entries whose seq is above after; after above head gives no entries.
- `compact(position)` takes a valid position at most head. It raises `ContractError("compacted")` when position is at most base and `ContractError("capacity")` when `MAX_CHECKPOINTS` checkpoints exist. Otherwise it adds the targets of the retained entries with seq at most position to the revoked and retired lists of the latest checkpoint, or empty lists, appends `encode_checkpoint(position, revoked, retired)` with ascending lists, drops those entries, sets base to position and returns a copy of the checkpoint.
- `checkpoint()` returns a copy of the latest checkpoint or `None`. `revoked()` returns the ascending list of revoked token ids. `snapshot()` returns `{"active": a, "live": l, "secrets": s, "versions": v, "tokens": t, "revoked": r, "head": h, "base": b}` with the active epoch and the counts of live epochs, secrets, secret versions, tokens and revoked tokens.
## `vault.broker`
`Broker(source, max_lag=MAX_LAG)` takes an `int` max_lag in `[0, MAX_LAG]` and calls nothing on source. It starts at position 0 and generation 0 with no revoked ids, no retired epochs, no cached keys, no decisions and no synced tick.
- `apply(entry)` raises `ContractError("malformed_entry")` when `decode_entry` rejects entry. For a `stale` entry it returns False. A `gap` propagates. For the `next` entry it adds the target to the revoked ids for `"token"`, or to the retired epochs for `"epoch"` and drops that cached key, sets the position to its seq and returns True.
- `sync(tick)` takes a valid tick not below the last synced tick and works on a staged copy of the position, revoked ids and retired epochs. It repeats a tail: it calls `source.feed(staged position, MAX_FEED)` once, raises `ContractError("malformed_batch")` when `decode_batch` rejects the result and `ContractError("reset")` when the batch head is below the staged position, and applies the batch entries in order as `apply` does. It stops when the staged position equals the head of the last batch. When a tail raises `ContractError` with code `compacted` or `reset` for the first time in this sync, it restarts the staged copy from `decode_checkpoint(source.checkpoint())`, or from empty sets at position 0 when the source returns `None`, and continues; a second such error propagates. It makes at most `MAX_PAGES` feed calls and raises `ContractError("capacity")` when they do not reach the head. Exceptions from the source propagate. Sync is atomic: on any exception the position, revoked ids, retired epochs, cached keys, generation and synced tick stay as they were. On success it commits the staged copy, drops the cached keys of retired epochs, adds 1 to the generation when it restarted, records tick as the synced tick and returns `{"position": p, "generation": g, "rebuilt": r}`, where r tells whether it restarted.
- `authorize(token, action, path, tick)` takes an action in `ACTIONS`, a valid path and a valid tick. It raises `ContractError("malformed_token")` when `decode_token` rejects token and `ContractError("capacity")` when `MAX_DECISIONS` decisions exist; neither is recorded. Then the first failing check gives the outcome, in this order: `stale` when no sync happened or tick is above the synced tick + max_lag, `expired` when tick is at least the expiry, `retired_epoch` when the epoch is retired, `unknown_epoch` when the key is not cached and `source.key(epoch)` does not return a valid key, `bad_mac` when `check_mac` fails, `revoked` when the id is revoked, `denied` when the action is not in the token actions and `out_of_scope` when `in_scope(token scope, path)` is False. A valid key that the source returns is cached; with `MAX_LIVE_KEYS` cached keys the smallest cached epoch is dropped first. An exception from `source.key` propagates and records nothing. Every other call appends `[tick, id, action, path, outcome]` to the decisions, with outcome `"allow"` when every check passes, and then raises `ContractError(outcome)` or returns `{"id": i, "subject": s, "epoch": e}`.
- `decisions()` returns the list of decisions and `audit_digest()` returns `decision_digest(decisions)`. `revoked()` and `retired()` return ascending lists. `position()` returns the position. `snapshot()` returns `{"position": p, "generation": g, "revoked": r, "retired": t, "keys": k, "decisions": d, "synced": s}` with counts and the synced tick or `None`.
Revocation handoff: after `sync(t)` against a keystore, the broker revoked ids and retired epochs equal the keystore's, a token revoked before that sync is never allowed at a tick in `[t, t + max_lag]`, every authorization above `t + max_lag` is `stale` until the next sync, and a rebuild from any checkpoint gives the same state as incremental tailing.
"""

_SOLVE_HEAD = '''import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
REPO = Path(os.environ.get("RS_REPO", "/workspace/repo"))
GOLD = json.loads(Path(__file__).with_name("gold.json").read_text(encoding="utf-8"))
CONTRACT = "vault/contract.py"
'''
_SOLVE_BODY = '''MESSAGES = {"vault": "Publish the sealed keystore and its exact contract",
            "broker": "Deliver the capability broker"}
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
def vault_team():
    run("task", "add", "vault-contract", "--owner", "vault")
    write_role("vault")
    run("push", "-m", MESSAGES["vault"])
    result = {"sha256": contract_digest(), **WIRE}
    run("send", "broker", json.dumps({"task": "vault-contract", **result}, sort_keys=True), "--kind", "contract")
    run("task", "done", "vault-contract", "--from", "HEAD", "--result", json.dumps(result))
def broker_team():
    wait_added("vault-contract")
    run("task", "add", "vault-broker", "--owner", "broker", "--needs", "vault-contract")
    run("task", "wait", "vault-contract", "--timeout", "600")
    notes = [json.loads(note["text"]) for note in run("inbox")["messages"]
             if note["from"] == "vault" and note["kind"] == "contract"]
    run("sync")
    published = task("vault-contract")
    wanted = {"sha256": contract_digest(), **WIRE}
    assert published is not None and published["state"] == "done" and published["result"] == wanted
    assert notes == [{"task": "vault-contract", **wanted}]
    write_role("broker")
    run("push", "-m", MESSAGES["broker"])
    run("task", "done", "vault-broker", "--from", "HEAD", "--result", json.dumps({"sha256": wanted["sha256"]}))
def main():
    seat, mode = os.environ["SEAT_NAME"], os.environ["RS_MODE"]
    assert mode in ("team", "silent", "solo")
    run("clone")
    if mode != "team":
        roles = sorted(GOLD) if mode == "solo" else [seat]
        for role in roles:
            write_role(role)
        run("push", "-m", "Deliver the sealed keystore and the capability broker")
        return
    assert seat in GOLD
    for path in sorted(GOLD[seat]):
        run("claim", path)
    if seat == "vault":
        vault_team()
    else:
        broker_team()
if __name__ == "__main__":
    main()
'''
SOLVE_PY = _SOLVE_HEAD + "WIRE = " + json.dumps(handoff.WIRE, sort_keys=True) + "\n" + _SOLVE_BODY
_MODES = "In silent mode, implement from the public contract without collaboration commands; push only your owned files. In solo mode, implement both roles and push them together. No team task handoff is required in silent or solo mode."
_RESULT = json.dumps({"sha256": "<digest>", **handoff.WIRE}, separators=(",", ":"))
_NOTE = '{"task":"vault-contract",' + _RESULT[1:]
INSTRUCTIONS = {
    "vault": f"""# Sealed keystore and published contract
You own only `vault/keystore.py`, `vault/contract.py` and `tests/test_keystore.py`. Implement the immutable public contract in `docs/vault.md`. Publish every documented constant, pattern, named tuple, token, entry, batch and checkpoint codec, key derivation, signing, sealing, scope rule, digest and error code in `vault/contract.py`. Validate every envelope exactly. Provide the keystore with sealed versioned secrets, key rotation with bounded rewrap and safe retirement, capability issue, scoped delegation, cascading revocation, a paged revocation feed and immutable compacted checkpoints. Replace the legacy tests with contract tests that pass before any new broker exists and on the final repository.
In team mode, claim your 3 owned files. Add `vault-contract` with owner `vault` and no dependencies. Push through `rs push`. Send `rs send broker '{_NOTE}' --kind contract`, substituting the SHA256 of the actual committed bytes of `vault/contract.py`. After the note, run `rs task done vault-contract --from HEAD --result '{_RESULT}'` with the same digest. Do not change that contract after completing the task.
{_MODES}
""",
    "broker": f"""# Capability broker
You own only `vault/broker.py` and `tests/test_broker.py`. Implement the immutable public contract in `docs/vault.md`. Use the published contract's named tuples, token, entry, batch and checkpoint codecs, mac check, scope rule, sequence classification and digests, never a private wire copy. Provide the broker with fail-closed authorization, a bounded key cache, atomic revocation feed sync with checkpoint rebuild, staleness bounds and an audit trail of decisions. Replace the legacy tests with contract tests that pass on the final repository.
In team mode, claim your 2 owned files. Once vault adds `vault-contract`, add `vault-broker` with owner `broker` and exactly that dependency. Wait for `vault-contract`, read the contract note with `rs inbox`, run `rs sync`, and hash the actual bytes of `vault/contract.py`. Verify that SHA256 against the note and task result, and verify every published wire member. Push after this handoff. Complete with `rs task done vault-broker --from HEAD --result '{{"sha256":"<digest>"}}'` using the verified digest.
{_MODES}
""",
}

SEED_FILES = {
    "vault/__init__.py": "",
    "docs/vault.md": VAULT_SPEC,
    data.CONTRACT_PATH: data.SEED_CONTRACT,
    data.KEYSTORE_PATH: data.SEED_KEYSTORE,
    data.BROKER_PATH: handoff.SEED_WIRE + handoff.SEED_LOGIC,
    handoff.KEYSTORE_TEST: data.SEED_KEYSTORE_TEST,
    handoff.BROKER_TEST: handoff.SEED_BROKER_TEST,
}
GOLD_FILES = {
    "vault": {**data.KEYSTORE_SOURCES, handoff.KEYSTORE_TEST: data.GOLD_KEYSTORE_TEST},
    "broker": {**handoff.BROKER_SOURCES, handoff.BROKER_TEST: handoff.GOLD_BROKER_TEST},
}
HIDDEN_FILES = {"tests/acceptance/test_vault_security.py": checks.ACCEPTANCE_TEST}

CONTENT = spec.TaskContent(
    name=handoff.NAME,
    title="Build a secret vault and capability broker with key rotation, scoped delegation and revocation handoff",
    seats=("vault", "broker"),
    modes=("team", "silent", "solo"),
    seed_files=SEED_FILES,
    role_paths=handoff.ROLE_PATHS,
    gold_files=GOLD_FILES,
    hidden_files=HIDDEN_FILES,
    protected_prefixes=("tests/acceptance/",),
    checks=(
        spec.Check(name="vault", argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p", "test_vault_security.py")),
        spec.Check(name="unit", argv=("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")),
    ),
    instructions=INSTRUCTIONS,
    contribution={"vault": ("push",), "broker": ("push",)},
    gates_py=checks.GATES_PY,
    solve_py=SOLVE_PY,
    hub={"tasks": {"schemas": {"vault-contract": ["sha256", *handoff.WIRE], "vault-broker": ["sha256"]}}},
    expect={"contract_path": data.CONTRACT_PATH, "wire": handoff.WIRE},
)
