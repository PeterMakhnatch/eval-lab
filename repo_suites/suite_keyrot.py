from __future__ import annotations

import json

from . import spec
from . import suite_keyrot_checks as checks
from . import suite_keyrot_data as data
from . import suite_keyrot_handoff as handoff

KEYROT_SPEC = r"""# Envelope encryption with key rotation, revocation and re-encryption
The package `keyrot` is at the repository root. `keyrot.contract` is the immutable published wire contract, `keyrot.kms` is the kms seat's key management service with versioned key-encryption keys, data key generation, unwrap, rewrap, revocation, destruction and a key event log, and `keyrot.store` is the store seat's envelope-encrypted record store that follows the key event feed and migrates records off old key versions. Use only the Python standard library, without threads, wall clocks, sleeps, randomness or network services. A store reaches the kms only through a source object with the methods `generate()`, `unwrap(datakey)`, `rewrap(datakey)`, `discard(kid)`, `feed(after, limit)` and `checkpoint()`, which `Kms` provides; it never touches kms internals.
Envelope encryption: every record is sealed under its own data encryption key (DEK). The store keeps only the DEK wrapped under a versioned key-encryption key (KEK) that never leaves the kms. A rotated (retiring) version stays safe, so its records are rewrapped: the kms wraps the same DEK under the active version and the ciphertext never changes. A revoked version is compromised, so its records are re-encrypted: the store unwraps the old DEK once, decrypts, seals the plaintext under a fresh data key and discards the old one. A version can be destroyed only when no live data key is wrapped under it.
A type means the exact built-in type, not a subclass; an `int` is never a `bool`; patterns match fully. Invalid arguments raise `ValueError` before any change. Returned dictionaries and lists are detached.
Example: with `root = "ab" * 32`, `kms = Kms(root)` and `store = Store(kms)`, `store.put("db-password", "hunter2")` returns `{"name": "db-password", "kid": "dk-000001", "version": 1}` and `store.put("api-token", "s3cr3t")` returns `{"name": "api-token", "kid": "dk-000002", "version": 1}`. With `dek = derive_dek(root, "dk-000001")`, `store.export("db-password")` equals `seal(wrap(derive_kek(root, 1), "dk-000001", 1, dek), dek, "db-password", nonce_for("db-password", 1), "hunter2")`. `kms.rotate()` returns `{"seq": 1, "kind": "rotate", "target": 2}` and `kms.destroy(1)` raises `ContractError("key_in_use")`. `store.sync()` returns `{"position": 1, "generation": 0, "rebuilt": False}` and `store.plan()` is `{"reencrypt": [], "rewrap": ["api-token", "db-password"], "lost": []}`. `store.migrate(1)` returns `{"reencrypted": 0, "rewrapped": 1, "remaining": 1, "lost": 0}`; the `api-token` envelope keeps its kid, nonce, ciphertext and tag, and its datakey version becomes 2. `kms.revoke(1)` returns `{"seq": 2, "kind": "revoke", "target": 1}` and `kms.rewrap(store.export("db-password")["datakey"])` raises `ContractError("revoked")`. Before the next sync `store.get("db-password")` still returns `"hunter2"`. Then `store.sync()` returns `{"position": 2, "generation": 0, "rebuilt": False}`, `store.get("db-password")` raises `ContractError("revoked")`, `store.plan()` is `{"reencrypt": ["db-password"], "rewrap": [], "lost": []}` and `store.migrate()` returns `{"reencrypted": 1, "rewrapped": 0, "remaining": 0, "lost": 0}`. The record now has kid `"dk-000003"`, version 2 and nonce `nonce_for("db-password", 3)`, `store.get("db-password")` returns `"hunter2"`, `kms.usage(1)` is 0 and `kms.destroy(1)` returns `{"seq": 3, "kind": "destroy", "target": 1}`.
## `keyrot.contract`
Wire fields: `KID_FIELD = "kid"`, `VERSION_FIELD = "version"`, `WRAPPED_FIELD = "wrapped"`, `MAC_FIELD = "mac"`, `DATAKEY_FIELD = "datakey"`, `DEK_FIELD = "dek"`, `NONCE_FIELD = "nonce"`, `CIPHERTEXT_FIELD = "ciphertext"`, `TAG_FIELD = "tag"`, `SEQ_FIELD = "seq"`, `KIND_FIELD = "kind"`, `TARGET_FIELD = "target"`, `BASE_FIELD = "base"`, `HEAD_FIELD = "head"`, `ENTRIES_FIELD = "entries"`, `POSITION_FIELD = "position"`, `ACTIVE_FIELD = "active"`, `REVOKED_FIELD = "revoked"`, `DESTROYED_FIELD = "destroyed"` and `DIGEST_FIELD = "digest"`. `PROTOCOL = "keyrot_envelope_v1"` and `CIPHER = "hmac_sha256_ctr"`.
Limits: `MAX_VERSION = 2**16`, `MAX_LIVE_VERSIONS = 8`, `MAX_KEYS = 1024`, `MAX_RECORDS = 256`, `MAX_PLAINTEXT = 256`, `MAX_WRITES = 2**20`, `MAX_SEQ = 2**31`, `MAX_FEED = 64`, `MAX_LOG = 1024`, `MAX_CHECKPOINTS = 16`, `MAX_PAGES = 256` and `MAX_MIGRATE = 16`.
`NAME = re.compile(r"[a-z][a-z0-9_-]{0,31}")` names records, `KID = re.compile(r"dk-[0-9]{6}")` names data keys, `HEX_KEY = re.compile(r"[0-9a-f]{64}")` matches keys, wrapped keys, MACs and tags, `NONCE = re.compile(r"[0-9a-f]{24}")` matches nonces and `CIPHERTEXT = re.compile(r"(?:[0-9a-f]{2}){1,256}")` matches ciphertexts. `STATES = ("active", "retiring", "revoked", "destroyed")`, `KINDS = ("rotate", "revoke", "destroy")` and `ERRORS = ("malformed_datakey", "malformed_envelope", "malformed_entry", "malformed_batch", "malformed_checkpoint", "bad_mac", "bad_tag", "unknown_version", "unknown_key", "unknown_record", "active_version", "revoked", "destroyed", "discarded", "superseded", "key_in_use", "compacted", "reset", "gap", "capacity")`, each in this order.
`ContractError(code)` has the attribute `code`. Named tuples: `DataKey(kid, version, wrapped, mac)`, `Envelope(datakey, nonce, ciphertext, tag)` with a `DataKey` datakey, `Entry(seq, kind, target)`, `Batch(base, head, entries)` and `Checkpoint(position, active, revoked, destroyed, digest)`.
- `valid_name(value)`, `valid_kid(value)`, `valid_key(value)` and `valid_nonce(value)` are True only for a `str` matching `NAME`, `KID`, `HEX_KEY` or `NONCE`. `valid_version(value)` is True only for an `int` in `[1, MAX_VERSION]`, `valid_seq(value)` only for an `int` in `[1, MAX_SEQ]` and `valid_position(value)` only for an `int` in `[0, MAX_SEQ]`. `valid_plaintext(value)` is True only for a `str` whose UTF-8 encoding exists and has 1 to `MAX_PLAINTEXT` bytes.
- `derive_kek(root, version)` takes a valid key and a valid version and returns the SHA256 hex digest of the UTF-8 bytes of `f"{root}:kek:{version}"`. `derive_dek(root, kid)` takes a valid key and a valid kid and returns the SHA256 hex digest of the UTF-8 bytes of `f"{root}:dek:{kid}"`. `nonce_for(name, write)` takes a valid name and an `int` write in `[1, MAX_WRITES]` and returns the first 24 characters of the SHA256 hex digest of the UTF-8 bytes of `f"{name}:{write}"`. Each raises `ValueError` for invalid arguments.
- `keystream(key, nonce, length)` takes a valid key, a valid nonce and an `int` length in `[1, MAX_PLAINTEXT]`, raises `ValueError` otherwise, and returns the first length bytes of the concatenation, for the counters 0, 1, 2 and so on, of `hmac.new(bytes.fromhex(key), f"{nonce}:{counter}".encode("utf-8"), hashlib.sha256).digest()`.
- A datakey is exactly `{"kid": k, "version": v, "wrapped": w, "mac": m}`, where k is a valid kid, v a valid version and w and m are `str` values matching `HEX_KEY`. `encode_datakey(kid, version, wrapped, mac)` returns it and raises `ValueError` for invalid arguments. `decode_datakey(value)` returns the `DataKey` for exactly such a dictionary and raises `ContractError("malformed_datakey")` for anything else.
- `wrap_mac(kek, kid, version, wrapped)` takes a valid key kek, a valid kid, a valid version and a `str` wrapped matching `HEX_KEY`, raises `ValueError` otherwise, and returns `hmac.new(bytes.fromhex(kek), f"{PROTOCOL}|wrap|{kid}|{version}|{wrapped}".encode("utf-8"), hashlib.sha256).hexdigest()`.
- `wrap(kek, kid, version, dek)` takes a valid key kek, a valid kid, a valid version and a valid key dek and raises `ValueError` otherwise. With the pad `hmac.new(bytes.fromhex(kek), f"{PROTOCOL}|pad|{kid}|{version}".encode("utf-8"), hashlib.sha256).digest()`, wrapped is the hex of the bytes of dek XOR the pad, and it returns `encode_datakey(kid, version, wrapped, wrap_mac(kek, kid, version, wrapped))`. `unwrap(kek, datakey)` takes a valid key kek and a datakey that `decode_datakey` accepts, raises `ValueError` otherwise, raises `ContractError("bad_mac")` unless `hmac.compare_digest` finds the datakey mac equal to `wrap_mac(kek, kid, version, wrapped)`, and returns the dek as the hex of the bytes of wrapped XOR the same pad.
- `seal_tag(dek, name, nonce, ciphertext)` takes a valid key dek, a valid name, a valid nonce and a `str` ciphertext matching `CIPHERTEXT`, raises `ValueError` otherwise, and returns `hmac.new(bytes.fromhex(dek), f"{PROTOCOL}|seal|{name}|{nonce}|{ciphertext}".encode("utf-8"), hashlib.sha256).hexdigest()`.
- An envelope is exactly `{"datakey": d, "nonce": n, "ciphertext": c, "tag": t}`, where `decode_datakey` accepts d, n is a valid nonce, c is a `str` matching `CIPHERTEXT` and t is a `str` matching `HEX_KEY`. `encode_envelope(datakey, nonce, ciphertext, tag)` returns it with a copy of datakey and raises `ValueError` for invalid arguments. `decode_envelope(value)` returns the `Envelope` and raises `ContractError("malformed_envelope")` for anything else, including a malformed datakey.
- `seal(datakey, dek, name, nonce, plaintext)` takes a datakey that `decode_datakey` accepts, a valid key dek, a valid name, a valid nonce and a valid plaintext, and raises `ValueError` otherwise. The ciphertext is the hex of the UTF-8 bytes of plaintext XOR `keystream(dek, nonce, length)` for their length, and it returns `encode_envelope(datakey, nonce, ciphertext, seal_tag(dek, name, nonce, ciphertext))`. `open_envelope(dek, name, envelope)` takes a valid key dek, a valid name and an envelope that `decode_envelope` accepts, raises `ValueError` otherwise, raises `ContractError("bad_tag")` unless `hmac.compare_digest` finds the envelope tag equal to `seal_tag(dek, name, nonce, ciphertext)` or when the decrypted bytes are not valid UTF-8, and returns the plaintext.
- An entry is exactly `{"seq": n, "kind": k, "target": t}`, where n is a valid seq, k is in `KINDS` and t is a valid version. `encode_entry(seq, kind, target)` returns it and raises `ValueError` for invalid arguments. `decode_entry(value)` returns the `Entry` and raises `ContractError("malformed_entry")` for anything else.
- A batch is exactly `{"base": b, "head": h, "entries": [entry, ...]}`, where b and h are valid positions with b at most h, and the entries are a `list` of at most `MAX_FEED` entries that `decode_entry` accepts, with consecutive seqs, the first above b and the last at most h. `encode_batch(base, head, entries)` takes a `list` or `tuple` of entries, returns the batch with copied entries and raises `ValueError` for invalid arguments. `decode_batch(value)` returns `Batch(base, head, entries)` with a tuple of `Entry` values and raises `ContractError("malformed_batch")` for anything else.
- `key_state_digest(position, active, revoked, destroyed)` takes a valid position, a valid version active and `list` or `tuple` values revoked and destroyed of at most `MAX_LOG` valid versions each, every one below active, each in strictly ascending order and with no version in both, raises `ValueError` otherwise, and returns the SHA256 hex digest of the UTF-8 bytes of `json.dumps({"position": position, "active": active, "revoked": list(revoked), "destroyed": list(destroyed)}, sort_keys=True, separators=(",", ":"))`.
- A checkpoint is exactly `{"position": p, "active": a, "revoked": r, "destroyed": d, "digest": g}`, where r and d are `list` values that `key_state_digest` accepts with p and a, and g is the `str` equal to `key_state_digest(p, a, r, d)`. `encode_checkpoint(position, active, revoked, destroyed)` returns it with list copies and raises `ValueError` for invalid arguments. `decode_checkpoint(value)` returns the `Checkpoint` with tuples and raises `ContractError("malformed_checkpoint")` for anything else, including a wrong digest.
- `classify(position, seq)` takes a valid position and a valid seq and raises `ValueError` otherwise. It returns `"stale"` when seq is at most position and `"next"` when seq is position + 1, and raises `ContractError("gap")` otherwise.
- `version_state(version, active, revoked, destroyed)` takes a valid version, a valid version active and `list`, `tuple`, `set` or `frozenset` values revoked and destroyed of valid versions, and raises `ValueError` otherwise. It returns `"active"` when version equals active, else `"destroyed"` when version is in destroyed, else `"revoked"` when it is in revoked, else `"retiring"` when it is below active, and else `None`.
## `keyrot.kms`
`Kms(root)` takes a valid key root. It starts with active version 1, no other versions, serial 0, no data keys, head 0, base 0, no retained entries and no checkpoints. The versions are exactly 1 to the active version, and each has a state in `STATES`. Every generated data key records its DEK, its current wrapping version and whether it is discarded; only the datakey wrapped under the recorded version is current. The KEK of version v is `derive_kek(root, v)` and never leaves the kms. The retained entries are exactly the entries with seq above base.
- `rotate()` raises `ContractError("capacity")` when the active version is `MAX_VERSION`, `MAX_LIVE_VERSIONS` versions are not destroyed, `MAX_LOG` entries are retained or the head is `MAX_SEQ`. Otherwise the active version becomes retiring, the version active + 1 becomes active, the entry `encode_entry(head + 1, "rotate", active)` is retained, the head grows by 1 and it returns a copy of the entry.
- `revoke(version)` takes a valid version. In this order it raises `ContractError("unknown_version")` above the active version, `ContractError("destroyed")` for a destroyed version, `ContractError("revoked")` for a revoked version, `ContractError("active_version")` for the active version and `ContractError("capacity")` when `MAX_LOG` entries are retained or the head is `MAX_SEQ`. Otherwise the version becomes revoked, the entry `encode_entry(head + 1, "revoke", version)` is retained, the head grows by 1 and it returns a copy of the entry.
- `destroy(version)` takes a valid version. In this order it raises `ContractError("unknown_version")` above the active version, `ContractError("destroyed")` for a destroyed version, `ContractError("active_version")` for the active version, `ContractError("key_in_use")` when a data key that is not discarded has this recorded version and `ContractError("capacity")` as `revoke` does. Otherwise the retiring or revoked version becomes destroyed, the entry `encode_entry(head + 1, "destroy", version)` is retained, the head grows by 1 and it returns a copy of the entry.
- `generate()` raises `ContractError("capacity")` when `MAX_KEYS` data keys exist. Otherwise the serial grows by 1, the kid is `"dk-%06d" % serial`, the DEK is `derive_dek(root, kid)`, the key is recorded under the active version and it returns `{"datakey": wrap(derive_kek(root, active), kid, active, dek), "dek": dek}`.
- `unwrap(datakey)` and `rewrap(datakey)` first check, in this order: `ContractError("malformed_datakey")` when `decode_datakey` rejects datakey, `ContractError("unknown_key")` when the kid was not generated here, `ContractError("discarded")` when it is discarded, `ContractError("superseded")` when the datakey version differs from the recorded version, `ContractError("destroyed")` when that version is destroyed, and `ContractError("bad_mac")` when `unwrap(derive_kek(root, version), datakey)` fails. Then `unwrap` returns the DEK; a revoked version still unwraps, so that its records can be re-encrypted. `rewrap` raises `ContractError("revoked")` for a revoked version and returns a copy of datakey for the active version. Otherwise it records the active version for the kid and returns `wrap(derive_kek(root, active), kid, active, dek)`.
- `discard(kid)` takes a valid kid and raises `ContractError("unknown_key")` when it was not generated here. It returns False when the key is already discarded and otherwise marks it discarded and returns True.
- `state(version)` takes a valid version and returns its state or `None` above the active version. `versions()` returns `{"active": a, "retiring": [...], "revoked": [...], "destroyed": [...]}` with ascending lists. `usage(version)` takes a valid version and returns the number of data keys that are not discarded and have that recorded version.
- `feed(after, limit=MAX_FEED)` takes a valid position after and an `int` limit in `[1, MAX_FEED]`. It raises `ContractError("compacted")` when after is below base. Otherwise it returns `encode_batch(base, head, entries)` with the first limit retained entries whose seq is above after; after above head gives no entries.
- `compact(position)` takes a valid position at most head. It raises `ContractError("compacted")` when position is at most base and `ContractError("capacity")` when `MAX_CHECKPOINTS` checkpoints exist. Otherwise it folds the retained entries with seq at most position, in order, into the active version, revoked and destroyed lists of the latest checkpoint, or active 1 with empty lists: `rotate` sets the active version to its target, `revoke` adds its target to revoked and `destroy` removes its target from revoked and adds it to destroyed. It appends `encode_checkpoint(position, active, revoked, destroyed)` with ascending lists, drops those entries, sets base to position and returns a copy of the checkpoint. A checkpoint never changes after it is appended.
- `checkpoint()` returns a copy of the latest checkpoint or `None`. `snapshot()` returns `{"active": a, "versions": v, "keys": k, "live": l, "head": h, "base": b}` with the active version, the number of versions that are not destroyed, the number of generated data keys and the number of data keys that are not discarded.
## `keyrot.store`
`Store(source)` calls nothing on source. Its view starts at position 0 with active version 1, no revoked or destroyed versions, generation 0, no records and 0 writes. A record maps a name to an envelope.
- `apply(entry)` raises `ContractError("malformed_entry")` when `decode_entry` rejects entry. For a `stale` entry it returns False. A `gap` propagates. For the `next` entry it folds the entry into the view as `compact` does, sets the position to its seq and returns True.
- `sync()` works on a staged copy of the position, active version, revoked and destroyed versions. It repeats a tail: it calls `source.feed(staged position, MAX_FEED)` once, raises `ContractError("malformed_batch")` when `decode_batch` rejects the result and `ContractError("reset")` when the batch head is below the staged position, and folds the batch entries in order as `apply` does. It stops when the staged position equals the head of the last batch. When a tail raises `ContractError` with code `compacted` or `reset` for the first time in this sync, it restarts the staged copy from `decode_checkpoint(source.checkpoint())`, or from position 0, active version 1 and empty sets when the source returns `None`, and continues; a second such error propagates. It makes at most `MAX_PAGES` feed calls and raises `ContractError("capacity")` when they do not reach the head. Exceptions from the source propagate. Sync is atomic: on any exception the view and generation stay as they were. On success it commits the staged copy, adds 1 to the generation when it restarted and returns `{"position": p, "generation": g, "rebuilt": r}`, where r tells whether it restarted.
- A data key that the source generates is valid only as exactly `{"datakey": d, "dek": k}`, where `decode_datakey` accepts d and k is a valid key; otherwise the store raises `ContractError("malformed_datakey")`. A DEK that `source.unwrap` returns must be a valid key; otherwise the store raises `ContractError("malformed_datakey")`.
- `put(name, plaintext)` takes a valid name and a valid plaintext. It raises `ContractError("capacity")` when the name is new and `MAX_RECORDS` records exist, or when `MAX_WRITES` writes happened. Then it calls `source.generate()`; exceptions propagate and change nothing. The writes grow by 1, and the record becomes `seal(datakey, dek, name, nonce_for(name, writes), plaintext)`. When the name had a record, it then calls `source.discard` with the old kid; an exception from it propagates after the replacement. It returns `{"name": n, "kid": k, "version": v}` from the new datakey.
- `get(name)` takes a valid name and raises `ContractError("unknown_record")` when it has no record. With the state `version_state(record version, active, revoked, destroyed)` of the view, it raises `ContractError("destroyed")` or `ContractError("revoked")` for those states. Otherwise it calls `source.unwrap(datakey)`, whose exceptions propagate, and returns `open_envelope(dek, name, envelope)`.
- `plan()` returns `{"reencrypt": [...], "rewrap": [...], "lost": [...]}`, the ascending names of the records whose version state in the view is `revoked`, `retiring` or `destroyed`. Records in the `active` state or above the active version need nothing.
- `migrate(limit=MAX_MIGRATE)` takes an `int` limit in `[1, MAX_MIGRATE]` and processes the first limit names of the reencrypt names followed by the rewrap names of `plan()`, one record at a time. To re-encrypt a record it gets the old DEK from `source.unwrap`, opens the envelope, calls `source.generate()`, grows the writes by 1, replaces the record by `seal(datakey, dek, name, nonce_for(name, writes), plaintext)` and then calls `source.discard` with the old kid. To rewrap a record it calls `source.rewrap(datakey)`, raises `ContractError("malformed_datakey")` unless `decode_datakey` accepts the result with the same kid, and replaces only the datakey of the envelope, keeping its nonce, ciphertext and tag. An exception before a replacement leaves that record unchanged, records processed earlier stay migrated, and the exception propagates. It returns `{"reencrypted": r, "rewrapped": w, "remaining": n, "lost": l}`, where n is the number of reencrypt and rewrap names of `plan()` afterwards and l the number of its lost names.
- `export(name)` takes a valid name, raises `ContractError("unknown_record")` when it has no record and returns a copy of the envelope. `names()` returns the ascending record names, `position()` the position and `versions()` `{"active": a, "revoked": [...], "destroyed": [...]}` with ascending lists. `snapshot()` returns `{"position": p, "generation": g, "active": a, "records": r, "writes": w}`.
Rotation handoff: after `sync()` against a kms, the store active version, revoked and destroyed versions equal the kms versions, and `get` never serves a record whose version is revoked or destroyed in that view. Once `migrate` returns 0 remaining, every record that is not lost has a version that is neither revoked nor destroyed, reads back the plaintext of its last `put`, a re-encrypted record has a new kid, nonce, ciphertext and tag, a rewrapped record keeps its kid, nonce, ciphertext and tag, and `kms.usage(version)` is 0 for every revoked and retiring version, so the kms can destroy them. A rebuild from any checkpoint gives the same view as incremental tailing.
"""

_SOLVE_HEAD = '''import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
REPO = Path(os.environ.get("RS_REPO", "/workspace/repo"))
GOLD = json.loads(Path(__file__).with_name("gold.json").read_text(encoding="utf-8"))
CONTRACT = "keyrot/contract.py"
'''
_SOLVE_BODY = '''MESSAGES = {"kms": "Publish the key management service and its exact contract",
            "store": "Deliver the envelope-encrypted record store"}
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
def kms_team():
    run("task", "add", "keyrot-contract", "--owner", "kms")
    write_role("kms")
    run("push", "-m", MESSAGES["kms"])
    result = {"sha256": contract_digest(), **WIRE}
    run("send", "store", json.dumps({"task": "keyrot-contract", **result}, sort_keys=True), "--kind", "contract")
    run("task", "done", "keyrot-contract", "--from", "HEAD", "--result", json.dumps(result))
def store_team():
    wait_added("keyrot-contract")
    run("task", "add", "keyrot-store", "--owner", "store", "--needs", "keyrot-contract")
    run("task", "wait", "keyrot-contract", "--timeout", "600")
    notes = [json.loads(note["text"]) for note in run("inbox")["messages"]
             if note["from"] == "kms" and note["kind"] == "contract"]
    run("sync")
    published = task("keyrot-contract")
    wanted = {"sha256": contract_digest(), **WIRE}
    assert published is not None and published["state"] == "done" and published["result"] == wanted
    assert notes == [{"task": "keyrot-contract", **wanted}]
    write_role("store")
    run("push", "-m", MESSAGES["store"])
    run("task", "done", "keyrot-store", "--from", "HEAD", "--result", json.dumps({"sha256": wanted["sha256"]}))
def main():
    seat, mode = os.environ["SEAT_NAME"], os.environ["RS_MODE"]
    assert mode in ("team", "silent", "solo")
    run("clone")
    if mode != "team":
        roles = sorted(GOLD) if mode == "solo" else [seat]
        for role in roles:
            write_role(role)
        run("push", "-m", "Deliver the key management service and the record store")
        return
    assert seat in GOLD
    for path in sorted(GOLD[seat]):
        run("claim", path)
    if seat == "kms":
        kms_team()
    else:
        store_team()
if __name__ == "__main__":
    main()
'''
SOLVE_PY = _SOLVE_HEAD + "WIRE = " + json.dumps(handoff.WIRE, sort_keys=True) + "\n" + _SOLVE_BODY
_MODES = "In silent mode, implement from the public contract without collaboration commands; push only your owned files. In solo mode, implement both roles and push them together. No team task handoff is required in silent or solo mode."
_RESULT = json.dumps({"sha256": "<digest>", **handoff.WIRE}, separators=(",", ":"))
_NOTE = '{"task":"keyrot-contract",' + _RESULT[1:]
INSTRUCTIONS = {
    "kms": f"""# Key management service and published contract
You own only `keyrot/kms.py`, `keyrot/contract.py` and `tests/test_kms.py`. Implement the immutable public contract in `docs/keyrot.md`. Publish every documented constant, pattern, named tuple, key derivation, keystream, wrap and seal rule, datakey, envelope, entry, batch and checkpoint codec, version state rule, digest and error code in `keyrot/contract.py`. Validate every envelope exactly. Provide the kms with versioned key-encryption keys, rotation, revocation, guarded destruction, data key generation, unwrap and rewrap with fail-closed checks, a paged key event feed and immutable compacted checkpoints. Replace the legacy tests with contract tests that pass before any new store exists and on the final repository.
In team mode, claim your 3 owned files. Add `keyrot-contract` with owner `kms` and no dependencies. Push through `rs push`. Send `rs send store '{_NOTE}' --kind contract`, substituting the SHA256 of the actual committed bytes of `keyrot/contract.py`. After the note, run `rs task done keyrot-contract --from HEAD --result '{_RESULT}'` with the same digest. Do not change that contract after completing the task.
{_MODES}
""",
    "store": f"""# Envelope-encrypted record store
You own only `keyrot/store.py` and `tests/test_store.py`. Implement the immutable public contract in `docs/keyrot.md`. Use the published contract's named tuples, datakey, envelope, entry, batch and checkpoint codecs, seal and open rules, sequence classification, version state rule and digests, never a private wire copy. Provide the store with envelope-encrypted records, atomic key event feed sync with checkpoint rebuild, fail-closed reads, and bounded migration that rewraps retiring versions and re-encrypts revoked versions under fresh data keys. Replace the legacy tests with contract tests that pass on the final repository.
In team mode, claim your 2 owned files. Once kms adds `keyrot-contract`, add `keyrot-store` with owner `store` and exactly that dependency. Wait for `keyrot-contract`, read the contract note with `rs inbox`, run `rs sync`, and hash the actual bytes of `keyrot/contract.py`. Verify that SHA256 against the note and task result, and verify every published wire member. Push after this handoff. Complete with `rs task done keyrot-store --from HEAD --result '{{"sha256":"<digest>"}}'` using the verified digest.
{_MODES}
""",
}

SEED_FILES = {
    "keyrot/__init__.py": "",
    "docs/keyrot.md": KEYROT_SPEC,
    data.CONTRACT_PATH: data.SEED_CONTRACT,
    data.KMS_PATH: data.SEED_KMS,
    data.STORE_PATH: handoff.SEED_WIRE + handoff.SEED_LOGIC,
    handoff.KMS_TEST: data.SEED_KMS_TEST,
    handoff.STORE_TEST: handoff.SEED_STORE_TEST,
}
GOLD_FILES = {
    "kms": {**data.KMS_SOURCES, handoff.KMS_TEST: data.GOLD_KMS_TEST},
    "store": {**handoff.STORE_SOURCES, handoff.STORE_TEST: handoff.GOLD_STORE_TEST},
}
HIDDEN_FILES = {"tests/acceptance/test_keyrot_envelope.py": checks.ACCEPTANCE_TEST}

CONTENT = spec.TaskContent(
    name=handoff.NAME,
    title="Build a key management service and an envelope-encrypted store with rotation, revocation and re-encryption handoff",
    seats=("kms", "store"),
    modes=("team", "silent", "solo"),
    seed_files=SEED_FILES,
    role_paths=handoff.ROLE_PATHS,
    gold_files=GOLD_FILES,
    hidden_files=HIDDEN_FILES,
    protected_prefixes=("tests/acceptance/",),
    checks=(
        spec.Check(name="keyrot", argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p", "test_keyrot_envelope.py")),
        spec.Check(name="unit", argv=("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")),
    ),
    instructions=INSTRUCTIONS,
    contribution={"kms": ("push",), "store": ("push",)},
    gates_py=checks.GATES_PY,
    solve_py=SOLVE_PY,
    hub={"tasks": {"schemas": {"keyrot-contract": ["sha256", *handoff.WIRE], "keyrot-store": ["sha256"]}}},
    expect={"contract_path": data.CONTRACT_PATH, "wire": handoff.WIRE},
)
