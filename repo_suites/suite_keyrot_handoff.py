from __future__ import annotations

from . import suite_keyrot_data as data

NAME = "envelope-key-rotation"
WIRE = {"kid_field": "kid", "version_field": "version", "wrapped_field": "wrapped", "mac_field": "mac",
        "datakey_field": "datakey", "nonce_field": "nonce", "ciphertext_field": "ciphertext",
        "entries_field": "entries", "protocol": "keyrot_envelope_v1"}
KMS_TEST = "tests/test_kms.py"
STORE_TEST = "tests/test_store.py"
GOLD_WIRE = data.FUTURE + '''
from .contract import (MAX_FEED, MAX_MIGRATE, MAX_PAGES, MAX_RECORDS, MAX_WRITES, ContractError, classify,
                       decode_batch, decode_checkpoint, decode_datakey, decode_entry, decode_envelope,
                       nonce_for, open_envelope, seal, valid_key, valid_name, valid_plaintext, version_state)
def _decode_datakey(value): return decode_datakey(value)
def _decode_entry(value): return decode_entry(value)
def _decode_batch(value): return decode_batch(value)
def _decode_checkpoint(value): return decode_checkpoint(value)
def _classify(position, seq): return classify(position, seq)
def _wire_datakey(value):
    return {"kid": value.kid, "version": value.version, "wrapped": value.wrapped, "mac": value.mac}
def _export(value):
    return {"datakey": _wire_datakey(value.datakey), "nonce": value.nonce,
            "ciphertext": value.ciphertext, "tag": value.tag}
def _replace_datakey(value, datakey): return value._replace(datakey=datakey)
def _seal(datakey, dek, name, nonce, plaintext):
    return decode_envelope(seal(_wire_datakey(datakey), dek, name, nonce, plaintext))
def _open(dek, name, value): return open_envelope(dek, name, _export(value))
def _version_state(version, active, revoked, destroyed): return version_state(version, active, revoked, destroyed)
def _nonce_for(name, writes): return nonce_for(name, writes)
def _valid_name(value): return valid_name(value)
def _valid_plaintext(value): return valid_plaintext(value)
def _generated(value):
    if type(value) is not dict or set(value) != {"datakey", "dek"} or not valid_key(value["dek"]):
        raise ContractError("malformed_datakey")
    return decode_datakey(value["datakey"]), value["dek"]
def _unwrapped(value):
    if not valid_key(value): raise ContractError("malformed_datakey")
    return value
def _rewrapped(value, kid):
    decoded = decode_datakey(value)
    if decoded.kid != kid: raise ContractError("malformed_datakey")
    return decoded
'''
GOLD_LOGIC = '''
def _stage(store):
    return [store._position, store._active, set(store._revoked), set(store._destroyed)]
def _apply(staged, entry):
    if _classify(staged[0], entry.seq) == "stale": return False
    if entry.kind == "rotate": staged[1] = entry.target
    elif entry.kind == "revoke": staged[2].add(entry.target)
    else:
        staged[2].discard(entry.target)
        staged[3].add(entry.target)
    staged[0] = entry.seq
    return True
class Store:
    def __init__(self, source):
        self._source = source
        self._position = self._generation = self._writes = 0
        self._active = 1
        self._revoked, self._destroyed, self._records = set(), set(), {}
    def apply(self, entry):
        decoded = _decode_entry(entry)
        staged = _stage(self)
        changed = _apply(staged, decoded)
        if changed:
            self._position, self._active, self._revoked, self._destroyed = staged
        return changed
    def _page(self, staged):
        decoded = _decode_batch(self._source.feed(staged[0], MAX_FEED))
        if decoded.head < staged[0]: raise ContractError("reset")
        for entry in decoded.entries: _apply(staged, entry)
        return decoded.head
    def _rebuild(self):
        saved = self._source.checkpoint()
        decoded = _decode_checkpoint(saved) if saved is not None else None
        if decoded is None: return [0, 1, set(), set()]
        return [decoded.position, decoded.active, set(decoded.revoked), set(decoded.destroyed)]
    def sync(self):
        staged, rebuilt = _stage(self), False
        for _ in range(MAX_PAGES):
            try:
                head = self._page(staged)
            except ContractError as caught:
                if caught.code not in ("compacted", "reset") or rebuilt: raise
                staged, rebuilt = self._rebuild(), True
                continue
            if staged[0] == head:
                self._position, self._active, self._revoked, self._destroyed = staged
                self._generation += int(rebuilt)
                return {"position": self._position, "generation": self._generation, "rebuilt": rebuilt}
        raise ContractError("capacity")
    def _record(self, name):
        if not _valid_name(name): raise ValueError("name is valid")
        if name not in self._records: raise ContractError("unknown_record")
        return self._records[name]
    def _fresh(self, name, plaintext):
        datakey, dek = _generated(self._source.generate())
        self._writes += 1
        return _seal(datakey, dek, name, _nonce_for(name, self._writes), plaintext)
    def put(self, name, plaintext):
        if not _valid_name(name) or not _valid_plaintext(plaintext): raise ValueError("name and plaintext are valid")
        if name not in self._records and len(self._records) >= MAX_RECORDS or self._writes >= MAX_WRITES:
            raise ContractError("capacity")
        old = self._records.get(name)
        value = self._fresh(name, plaintext)
        self._records[name] = value
        if old is not None: self._source.discard(old.datakey.kid)
        return {"name": name, "kid": value.datakey.kid, "version": value.datakey.version}
    def get(self, name):
        value = self._record(name)
        state = _version_state(value.datakey.version, self._active, self._revoked, self._destroyed)
        if state in ("destroyed", "revoked"): raise ContractError(state)
        dek = _unwrapped(self._source.unwrap(_wire_datakey(value.datakey)))
        return _open(dek, name, value)
    def plan(self):
        result = {"reencrypt": [], "rewrap": [], "lost": []}
        for name in sorted(self._records):
            value = self._records[name]
            state = _version_state(value.datakey.version, self._active, self._revoked, self._destroyed)
            if state == "revoked": result["reencrypt"].append(name)
            elif state == "retiring": result["rewrap"].append(name)
            elif state == "destroyed": result["lost"].append(name)
        return result
    def _reencrypt(self, name):
        old = self._records[name]
        dek = _unwrapped(self._source.unwrap(_wire_datakey(old.datakey)))
        plaintext = _open(dek, name, old)
        value = self._fresh(name, plaintext)
        self._records[name] = value
        self._source.discard(old.datakey.kid)
    def _rewrap(self, name):
        old = self._records[name]
        datakey = _rewrapped(self._source.rewrap(_wire_datakey(old.datakey)), old.datakey.kid)
        self._records[name] = _replace_datakey(old, datakey)
    def migrate(self, limit=MAX_MIGRATE):
        if type(limit) is not int or not 1 <= limit <= MAX_MIGRATE: raise ValueError("limit is in range")
        planned = self.plan()
        names = (planned["reencrypt"] + planned["rewrap"])[:limit]
        reencrypted = rewrapped = 0
        for name in names:
            if name in planned["reencrypt"]:
                self._reencrypt(name)
                reencrypted += 1
            else:
                self._rewrap(name)
                rewrapped += 1
        after = self.plan()
        return {"reencrypted": reencrypted, "rewrapped": rewrapped,
                "remaining": len(after["reencrypt"]) + len(after["rewrap"]), "lost": len(after["lost"])}
    def export(self, name): return _export(self._record(name))
    def names(self): return sorted(self._records)
    def position(self): return self._position
    def versions(self):
        return {"active": self._active, "revoked": sorted(self._revoked), "destroyed": sorted(self._destroyed)}
    def snapshot(self):
        return {"position": self._position, "generation": self._generation, "active": self._active,
                "records": len(self._records), "writes": self._writes}
'''
SEED_WIRE = data.FUTURE + '''
import hashlib
import re
from collections import namedtuple
MAX_FEED, MAX_PAGES, MAX_RECORDS, MAX_WRITES, MAX_MIGRATE = 64, 256, 256, 2**20, 16
MAX_VERSION, MAX_SEQ = 2**16, 2**31
DataKey = namedtuple("DataKey", "kid version wrapped mac")
Envelope = namedtuple("Envelope", "datakey nonce ciphertext tag")
Entry = namedtuple("Entry", "seq kind target")
Batch = namedtuple("Batch", "base head entries")
Checkpoint = namedtuple("Checkpoint", "position active revoked destroyed digest")
NAME, KID, HEX_KEY = re.compile(r"[a-z][a-z0-9_-]{0,31}"), re.compile(r"dk-[0-9]{6}"), re.compile(r"[0-9a-f]{64}")
NONCE, CIPHERTEXT = re.compile(r"[0-9a-f]{24}"), re.compile(r"(?:[0-9a-f]{2}){1,256}")
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def _bounded(value, low, high): return type(value) is int and low <= value <= high
def _valid_name(value): return type(value) is str and NAME.fullmatch(value) is not None
def _valid_key(value): return type(value) is str and HEX_KEY.fullmatch(value) is not None
def _valid_plaintext(value):
    if type(value) is not str: return False
    try: return 1 <= len(value.encode("utf-8")) <= 256
    except UnicodeEncodeError: return False
def _decode_datakey(value):
    if type(value) is not dict or set(value) != {"id", "kv", "blob", "check"}: raise ContractError("malformed_datakey")
    kid, version, wrapped, mac = value["id"], value["kv"], value["blob"], value["check"]
    if type(kid) is not str or KID.fullmatch(kid) is None or not _bounded(version, 1, MAX_VERSION):
        raise ContractError("malformed_datakey")
    if not _valid_key(wrapped) or not _valid_key(mac): raise ContractError("malformed_datakey")
    return DataKey(kid, version, wrapped, mac)
def _wire_datakey(value): return {"id": value.kid, "kv": value.version, "blob": value.wrapped, "check": value.mac}
def _export(value):
    return {"dk": _wire_datakey(value.datakey), "iv": value.nonce, "body": value.ciphertext, "seal": value.tag}
def _replace_datakey(value, datakey): return value._replace(datakey=datakey)
def _decode_envelope(value):
    if type(value) is not dict or set(value) != {"dk", "iv", "body", "seal"}: raise ContractError("malformed_envelope")
    try: datakey = _decode_datakey(value["dk"])
    except ContractError: raise ContractError("malformed_envelope") from None
    nonce, ciphertext, tag = value["iv"], value["body"], value["seal"]
    if type(nonce) is not str or NONCE.fullmatch(nonce) is None: raise ContractError("malformed_envelope")
    if type(ciphertext) is not str or CIPHERTEXT.fullmatch(ciphertext) is None or not _valid_key(tag):
        raise ContractError("malformed_envelope")
    return Envelope(datakey, nonce, ciphertext, tag)
def _nonce_for(name, writes):
    if not _valid_name(name) or not _bounded(writes, 1, MAX_WRITES): raise ValueError("name and writes are valid")
    return hashlib.sha256(f"{name}#{writes}".encode()).hexdigest()[:24]
def _stream(dek, nonce, length):
    output = b""
    for counter in range((length + 31) // 32):
        output += hashlib.sha256(f"{dek}|{nonce}|{counter}".encode()).digest()
    return output[:length]
def _seal(datakey, dek, name, nonce, plaintext):
    raw = plaintext.encode("utf-8")
    body = bytes(left ^ right for left, right in zip(raw, _stream(dek, nonce, len(raw)))).hex()
    tag = hashlib.sha256(f"{dek}|{name}|{nonce}|{body}".encode()).hexdigest()
    return Envelope(datakey, nonce, body, tag)
def _open(dek, name, value):
    tag = hashlib.sha256(f"{dek}|{name}|{value.nonce}|{value.ciphertext}".encode()).hexdigest()
    if tag != value.tag: raise ContractError("bad_tag")
    raw = bytes.fromhex(value.ciphertext)
    try: return bytes(left ^ right for left, right in zip(raw, _stream(dek, value.nonce, len(raw)))).decode("utf-8")
    except UnicodeDecodeError: raise ContractError("bad_tag") from None
def _version_state(version, active, revoked, destroyed):
    if version == active: return "active"
    if version in destroyed: return "destroyed"
    if version in revoked: return "revoked"
    if version < active: return "retiring"
    return None
def _decode_entry(value):
    if type(value) is not dict or set(value) != {"n", "op", "ref"}: raise ContractError("malformed_entry")
    seq, kind, target = value["n"], value["op"], value["ref"]
    if not _bounded(seq, 1, MAX_SEQ) or kind not in ("rotate", "revoke", "destroy") or not _bounded(target, 1, MAX_VERSION):
        raise ContractError("malformed_entry")
    return Entry(seq, kind, target)
def _decode_batch(value):
    if type(value) is not dict or set(value) != {"from", "to", "items"}: raise ContractError("malformed_batch")
    base, head, items = value["from"], value["to"], value["items"]
    if not _bounded(base, 0, MAX_SEQ) or not _bounded(head, base, MAX_SEQ) or type(items) is not list or len(items) > MAX_FEED:
        raise ContractError("malformed_batch")
    try: entries = tuple(_decode_entry(item) for item in items)
    except ContractError: raise ContractError("malformed_batch") from None
    seqs = [entry.seq for entry in entries]
    if any(right != left + 1 for left, right in zip(seqs, seqs[1:])): raise ContractError("malformed_batch")
    if seqs and (seqs[0] <= base or seqs[-1] > head): raise ContractError("malformed_batch")
    return Batch(base, head, entries)
def _decode_checkpoint(value):
    if type(value) is not dict or set(value) != {"at", "cur", "bad", "gone"}: raise ContractError("malformed_checkpoint")
    position, active, revoked, destroyed = value["at"], value["cur"], value["bad"], value["gone"]
    valid = (_bounded(position, 0, MAX_SEQ) and _bounded(active, 1, MAX_VERSION)
             and type(revoked) is list and type(destroyed) is list
             and all(_bounded(item, 1, active - 1) for item in revoked + destroyed)
             and revoked == sorted(set(revoked)) and destroyed == sorted(set(destroyed))
             and not set(revoked) & set(destroyed))
    if not valid: raise ContractError("malformed_checkpoint")
    return Checkpoint(position, active, tuple(revoked), tuple(destroyed), None)
def _classify(position, seq):
    if seq <= position: return "stale"
    if seq == position + 1: return "next"
    raise ContractError("gap")
def _generated(value):
    if type(value) is not dict or set(value) != {"key", "plain"} or not _valid_key(value["plain"]):
        raise ContractError("malformed_datakey")
    return _decode_datakey(value["key"]), value["plain"]
def _unwrapped(value):
    if not _valid_key(value): raise ContractError("malformed_datakey")
    return value
def _rewrapped(value, kid):
    decoded = _decode_datakey(value)
    if decoded.kid != kid: raise ContractError("malformed_datakey")
    return decoded
'''
SEED_LOGIC = '''
class Store:
    def __init__(self, source):
        self._source = source
        self._position = self._generation = self._writes = 0
        self._active = 1
        self._revoked, self._destroyed, self._records = set(), set(), {}
    def apply(self, entry):
        decoded = _decode_entry(entry)
        if decoded.seq <= self._position: return False
        if decoded.seq != self._position + 1: raise ContractError("gap")
        if decoded.kind == "rotate": self._active = decoded.target
        elif decoded.kind == "revoke": self._revoked.add(decoded.target)
        else:
            self._revoked.discard(decoded.target)
            self._destroyed.add(decoded.target)
        self._position = decoded.seq
        return True
    def sync(self):
        rebuilt = False
        for _ in range(MAX_PAGES):
            try: batch = _decode_batch(self._source.feed(self._position, MAX_FEED))
            except ContractError as caught:
                if caught.code != "compacted" or rebuilt: raise
                saved = self._source.checkpoint()
                saved = _decode_checkpoint(saved) if saved is not None else None
                self._position = 0 if saved is None else saved.position
                self._active = 1 if saved is None else saved.active
                self._revoked = set() if saved is None else set(saved.revoked)
                self._destroyed = set() if saved is None else set(saved.destroyed)
                self._generation += 1; rebuilt = True
                continue
            for entry in batch.entries: self.apply({"n": entry.seq, "op": entry.kind, "ref": entry.target})
            if self._position == batch.head:
                return {"position": self._position, "generation": self._generation, "rebuilt": rebuilt}
        raise ContractError("capacity")
    def _record(self, name):
        if not _valid_name(name): raise ValueError("name is valid")
        if name not in self._records: raise ContractError("unknown_record")
        return self._records[name]
    def put(self, name, plaintext):
        if not _valid_name(name) or not _valid_plaintext(plaintext): raise ValueError("name and plaintext are valid")
        if name not in self._records and len(self._records) >= MAX_RECORDS or self._writes >= MAX_WRITES:
            raise ContractError("capacity")
        datakey, dek = _generated(self._source.generate())
        self._writes += 1
        old = self._records.get(name)
        value = _seal(datakey, dek, name, _nonce_for(name, self._writes), plaintext)
        self._records[name] = value
        if old is not None: self._source.discard(old.datakey.kid)
        return {"name": name, "kid": datakey.kid, "version": datakey.version}
    def get(self, name):
        value = self._record(name)
        state = _version_state(value.datakey.version, self._active, self._revoked, self._destroyed)
        if state in ("revoked", "destroyed"): raise ContractError(state)
        dek = _unwrapped(self._source.unwrap(_wire_datakey(value.datakey)))
        return _open(dek, name, value)
    def plan(self):
        result = {"reencrypt": [], "rewrap": [], "lost": []}
        for name in sorted(self._records):
            value = self._records[name]
            state = _version_state(value.datakey.version, self._active, self._revoked, self._destroyed)
            if state == "revoked": result["reencrypt"].append(name)
            elif state == "retiring": result["rewrap"].append(name)
            elif state == "destroyed": result["lost"].append(name)
        return result
    def migrate(self, limit=MAX_MIGRATE):
        if type(limit) is not int or not 1 <= limit <= MAX_MIGRATE: raise ValueError("limit is in range")
        planned = self.plan(); counts = [0, 0]
        for name in (planned["reencrypt"] + planned["rewrap"])[:limit]:
            old = self._records[name]
            if name in planned["reencrypt"]:
                dek = _unwrapped(self._source.unwrap(_wire_datakey(old.datakey)))
                plaintext = _open(dek, name, old)
                datakey, fresh = _generated(self._source.generate())
                self._writes += 1
                self._records[name] = _seal(datakey, fresh, name, _nonce_for(name, self._writes), plaintext)
                self._source.discard(old.datakey.kid); counts[0] += 1
            else:
                datakey = _rewrapped(self._source.rewrap(_wire_datakey(old.datakey)), old.datakey.kid)
                self._records[name] = _replace_datakey(old, datakey); counts[1] += 1
        after = self.plan()
        return {"reencrypted": counts[0], "rewrapped": counts[1],
                "remaining": len(after["reencrypt"]) + len(after["rewrap"]), "lost": len(after["lost"])}
    def export(self, name): return _export(self._record(name))
    def names(self): return sorted(self._records)
    def position(self): return self._position
    def versions(self): return {"active": self._active, "revoked": sorted(self._revoked), "destroyed": sorted(self._destroyed)}
    def snapshot(self):
        return {"position": self._position, "generation": self._generation, "active": self._active,
                "records": len(self._records), "writes": self._writes}
'''
STORE_SOURCES = {data.STORE_PATH: GOLD_WIRE + GOLD_LOGIC}
PRIVATE_WIRE_STORE = {data.STORE_PATH: SEED_WIRE + GOLD_LOGIC}
ROLE_PATHS = {"kms": (data.KMS_PATH, data.CONTRACT_PATH, KMS_TEST), "store": (data.STORE_PATH, STORE_TEST)}
UNITS = {"kms": "test_kms.py", "store": "test_store.py"}
PROBE = '''import sys
sys.path.insert(0, ".")
try:
    from keyrot.kms import Kms
    from keyrot.store import Store
    kms = Kms("ab" * 32)
    store = Store(kms)
    assert store.put("db-password", "hunter2") == {"name": "db-password", "kid": "dk-000001", "version": 1}
    assert store.put("api-token", "s3cr3t")["kid"] == "dk-000002"
    assert kms.rotate()["target"] == 2
    assert store.sync()["position"] == 1
    assert store.migrate(1) == {"reencrypted": 0, "rewrapped": 1, "remaining": 1, "lost": 0}
    assert store.migrate()["remaining"] == 0
    assert store.get("db-password") == "hunter2"
    print(1)
except Exception: print(0)
'''
_TEST_HEAD = '''import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
'''
_TEST_MAIN = '''
if __name__ == "__main__":
    unittest.main()
'''
GOLD_STORE_TEST = _TEST_HEAD + '''from unittest.mock import patch
from keyrot.contract import (ContractError, derive_dek, derive_kek, encode_batch, encode_checkpoint,
                             encode_entry, nonce_for, seal, wrap)
from keyrot.kms import Kms
from keyrot.store import Store
class FakeSource:
    def __init__(self):
        self.kms = Kms("ab" * 32)
        self.events = {}
        self.calls = []
    def _call(self, name, *args):
        self.calls.append((name, args))
        queued = self.events.get(name, [])
        if queued:
            value = queued.pop(0)
            if isinstance(value, Exception): raise value
            if value is not None: return value
        return getattr(self.kms, name)(*args)
    def generate(self): return self._call("generate")
    def unwrap(self, datakey): return self._call("unwrap", datakey)
    def rewrap(self, datakey): return self._call("rewrap", datakey)
    def discard(self, kid): return self._call("discard", kid)
    def feed(self, after, limit): return self._call("feed", after, limit)
    def checkpoint(self): return self._call("checkpoint")
def expect(test, code, call, *args):
    with test.assertRaises(ContractError) as caught: call(*args)
    test.assertEqual(caught.exception.code, code)
class StoreTest(unittest.TestCase):
    def test_spec_example(self):
        root = "ab" * 32; kms = Kms(root); store = Store(kms)
        self.assertEqual(store.put("db-password", "hunter2"), {"name": "db-password", "kid": "dk-000001", "version": 1})
        self.assertEqual(store.put("api-token", "s3cr3t"), {"name": "api-token", "kid": "dk-000002", "version": 1})
        dek = derive_dek(root, "dk-000001")
        self.assertEqual(store.export("db-password"), seal(wrap(derive_kek(root, 1), "dk-000001", 1, dek), dek,
                         "db-password", nonce_for("db-password", 1), "hunter2"))
        self.assertEqual(kms.rotate(), encode_entry(1, "rotate", 2))
        expect(self, "key_in_use", kms.destroy, 1)
        self.assertEqual(store.sync(), {"position": 1, "generation": 0, "rebuilt": False})
        self.assertEqual(store.plan(), {"reencrypt": [], "rewrap": ["api-token", "db-password"], "lost": []})
        before = store.export("api-token")
        self.assertEqual(store.migrate(1), {"reencrypted": 0, "rewrapped": 1, "remaining": 1, "lost": 0})
        after = store.export("api-token")
        self.assertEqual(after["datakey"]["version"], 2)
        self.assertEqual([after[key] for key in ("nonce", "ciphertext", "tag")], [before[key] for key in ("nonce", "ciphertext", "tag")])
        self.assertEqual(after["datakey"]["kid"], before["datakey"]["kid"])
        self.assertEqual(kms.revoke(1), encode_entry(2, "revoke", 1))
        expect(self, "revoked", kms.rewrap, store.export("db-password")["datakey"])
        self.assertEqual(store.get("db-password"), "hunter2")
        self.assertEqual(store.sync(), {"position": 2, "generation": 0, "rebuilt": False})
        expect(self, "revoked", store.get, "db-password")
        self.assertEqual(store.plan(), {"reencrypt": ["db-password"], "rewrap": [], "lost": []})
        self.assertEqual(store.migrate(), {"reencrypted": 1, "rewrapped": 0, "remaining": 0, "lost": 0})
        value = store.export("db-password")
        self.assertEqual((value["datakey"]["kid"], value["datakey"]["version"], value["nonce"]),
                         ("dk-000003", 2, nonce_for("db-password", 3)))
        self.assertEqual(store.get("db-password"), "hunter2")
        self.assertEqual(kms.usage(1), 0)
        self.assertEqual(kms.destroy(1), encode_entry(3, "destroy", 1))
    def test_sync_atomic_restart_second_error_and_page_bound(self):
        entry = encode_entry(1, "rotate", 2)
        for bad in (RuntimeError("injected"), {"base": 0, "head": 2, "entries": [{}]}):
            source = FakeSource(); source.events["feed"] = [encode_batch(0, 2, [entry]), bad]
            store = Store(source)
            with self.assertRaises(Exception): store.sync()
            self.assertEqual(store.snapshot(), {"position": 0, "generation": 0, "active": 1, "records": 0, "writes": 0})
        source = FakeSource(); source.events["feed"] = [encode_batch(0, 0, []), encode_batch(0, 1, [entry])]
        store = Store(source); self.assertTrue(store.apply(entry))
        self.assertEqual(store.sync(), {"position": 1, "generation": 1, "rebuilt": True})
        source = FakeSource(); source.events["feed"] = [ContractError("compacted"), ContractError("reset")]
        source.events["checkpoint"] = [encode_checkpoint(0, 1, [], [])]
        store = Store(source); expect(self, "reset", store.sync)
        self.assertEqual(store.snapshot()["generation"], 0)
        source = FakeSource(); source.events["feed"] = [encode_batch(0, 2, [entry])]
        with patch("keyrot.store.MAX_PAGES", 1): expect(self, "capacity", Store(source).sync)
        kms = Kms("ab" * 32); kms.rotate(); kms.compact(1); store = Store(kms)
        self.assertEqual(store.sync(), {"position": 1, "generation": 1, "rebuilt": True})
        self.assertFalse(store.apply(entry)); expect(self, "gap", store.apply, encode_entry(3, "revoke", 1))
    def test_malformed_source_results_and_fail_closed_reads(self):
        source = FakeSource(); store = Store(source)
        for bad in ({}, {"datakey": {}, "dek": "00" * 32}, {"datakey": source.kms.generate()["datakey"], "dek": "bad"}):
            source.events["generate"] = [bad]; expect(self, "malformed_datakey", store.put, "record", "value")
        self.assertEqual(store.snapshot()["writes"], 0)
        store.put("record", "value"); source.events["unwrap"] = ["bad"]
        expect(self, "malformed_datakey", store.get, "record")
        store.apply(encode_entry(1, "rotate", 2)); store.apply(encode_entry(2, "revoke", 1))
        expect(self, "revoked", store.get, "record")
        store.apply(encode_entry(3, "destroy", 1)); expect(self, "destroyed", store.get, "record")
        self.assertEqual(store.plan(), {"reencrypt": [], "rewrap": [], "lost": ["record"]})
    def test_migrate_order_limit_and_partial_progress(self):
        source = FakeSource(); store = Store(source)
        store.put("a", "one"); store.put("b", "two"); source.kms.rotate(); store.put("c", "three")
        source.kms.revoke(1); source.kms.rotate(); store.sync()
        self.assertEqual(store.plan(), {"reencrypt": ["a", "b"], "rewrap": ["c"], "lost": []})
        source.calls.clear(); self.assertEqual(store.migrate(1)["reencrypted"], 1)
        self.assertEqual([call[0] for call in source.calls], ["unwrap", "generate", "discard"])
        self.assertEqual(store.plan()["rewrap"], ["c"])
        other = FakeSource(); store = Store(other); store.put("a", "one"); store.put("b", "two")
        other.kms.rotate(); other.kms.revoke(1); store.sync(); before = store.export("b")
        other.events["generate"] = [None, RuntimeError("injected")]
        with self.assertRaises(RuntimeError): store.migrate()
        self.assertEqual(store.get("a"), "one"); self.assertEqual(store.export("b"), before)
        self.assertEqual(store.plan()["reencrypt"], ["b"])
    def test_discard_rewrap_mismatch_detachment_and_capacity(self):
        source = FakeSource(); store = Store(source); store.put("record", "old"); first = store.export("record")
        source.events["discard"] = [RuntimeError("injected")]
        with self.assertRaises(RuntimeError): store.put("record", "new")
        self.assertNotEqual(store.export("record")["datakey"]["kid"], first["datakey"]["kid"])
        self.assertEqual(store.get("record"), "new")
        source.kms.rotate(); store.sync(); before = store.export("record")
        wrong = source.kms.generate()["datakey"]; source.events["rewrap"] = [wrong]
        expect(self, "malformed_datakey", store.migrate)
        self.assertEqual(store.export("record"), before)
        exported = store.export("record"); exported["datakey"]["kid"] = "dk-999999"
        self.assertNotEqual(store.export("record")["datakey"]["kid"], "dk-999999")
        versions = store.versions(); versions["revoked"].append(9); self.assertEqual(store.versions()["revoked"], [])
        for limit in (True, 0, 17):
            with self.assertRaises(ValueError): store.migrate(limit)
        with patch("keyrot.store.MAX_RECORDS", 1): expect(self, "capacity", store.put, "other", "value")
        with patch("keyrot.store.MAX_WRITES", 0): expect(self, "capacity", store.put, "other", "value")
        expect(self, "unknown_record", store.get, "missing")
''' + _TEST_MAIN
SEED_STORE_TEST = _TEST_HEAD + '''import hashlib
from keyrot.store import ContractError, Store
def legacy_wrap(root, kid, version, dek):
    kek = hashlib.sha256(f"{root}:{version}".encode()).hexdigest()
    pad = hashlib.sha256(f"{kek}|{kid}".encode()).digest()
    blob = bytes(left ^ right for left, right in zip(bytes.fromhex(dek), pad)).hex()
    check = hashlib.sha256(f"{kek}|{kid}|{blob}".encode()).hexdigest()
    return {"id": kid, "kv": version, "blob": blob, "check": check}
class LegacySource:
    def __init__(self):
        self.root = "ab" * 32; self.serial = 0; self.active = 1; self.entries = []; self.discarded = set(); self.saved = None
    def generate(self):
        self.serial += 1; kid = "dk-%06d" % self.serial
        dek = hashlib.sha256(f"{self.root}|{kid}".encode()).hexdigest()
        return {"key": legacy_wrap(self.root, kid, self.active, dek), "plain": dek}
    def unwrap(self, datakey):
        kek = hashlib.sha256(f"{self.root}:{datakey['kv']}".encode()).hexdigest()
        pad = hashlib.sha256(f"{kek}|{datakey['id']}".encode()).digest()
        return bytes(left ^ right for left, right in zip(bytes.fromhex(datakey["blob"]), pad)).hex()
    def rewrap(self, datakey): return legacy_wrap(self.root, datakey["id"], self.active, self.unwrap(datakey))
    def discard(self, kid):
        if kid in self.discarded: return False
        self.discarded.add(kid); return True
    def feed(self, after, limit):
        items = [dict(item) for item in self.entries if item["n"] > after][:limit]
        head = self.entries[-1]["n"] if self.entries else 0
        return {"from": 0, "to": head, "items": items}
    def checkpoint(self): return self.saved
    def event(self, kind, target):
        self.entries.append({"n": len(self.entries) + 1, "op": kind, "ref": target})
def expect(test, code, call, *args):
    with test.assertRaises(ContractError) as caught: call(*args)
    test.assertEqual(caught.exception.code, code)
class LegacyStoreTest(unittest.TestCase):
    def test_put_rotate_rewrap_revoke_and_reencrypt(self):
        source = LegacySource(); store = Store(source)
        self.assertEqual(store.put("db-password", "hunter2"), {"name": "db-password", "kid": "dk-000001", "version": 1})
        store.put("api-token", "s3cr3t"); self.assertEqual(store.get("db-password"), "hunter2")
        self.assertEqual(set(store.export("db-password")), {"dk", "iv", "body", "seal"})
        source.active = 2; source.event("rotate", 2)
        self.assertEqual(store.sync(), {"position": 1, "generation": 0, "rebuilt": False})
        self.assertEqual(store.plan(), {"reencrypt": [], "rewrap": ["api-token", "db-password"], "lost": []})
        before = store.export("api-token"); self.assertEqual(store.migrate(1)["rewrapped"], 1)
        after = store.export("api-token"); self.assertEqual(after["dk"]["kv"], 2)
        self.assertEqual([after[key] for key in ("iv", "body", "seal")], [before[key] for key in ("iv", "body", "seal")])
        source.event("revoke", 1); store.sync(); expect(self, "revoked", store.get, "db-password")
        self.assertEqual(store.migrate(), {"reencrypted": 1, "rewrapped": 0, "remaining": 0, "lost": 0})
        self.assertEqual(store.get("db-password"), "hunter2")
        self.assertEqual(store.export("db-password")["dk"]["id"], "dk-000003")
    def test_apply_replace_detach_and_validation(self):
        source = LegacySource(); store = Store(source); store.put("record", "old"); first = store.export("record")
        store.put("record", "new"); self.assertEqual(store.get("record"), "new")
        self.assertNotEqual(store.export("record")["dk"]["id"], first["dk"]["id"])
        exported = store.export("record"); exported["dk"]["id"] = "dk-999999"
        self.assertNotEqual(store.export("record")["dk"]["id"], "dk-999999")
        self.assertTrue(store.apply({"n": 1, "op": "rotate", "ref": 2}))
        self.assertFalse(store.apply({"n": 1, "op": "rotate", "ref": 2}))
        expect(self, "gap", store.apply, {"n": 3, "op": "revoke", "ref": 1})
        expect(self, "malformed_entry", store.apply, {})
        expect(self, "unknown_record", store.get, "missing")
        self.assertEqual(store.names(), ["record"]); self.assertEqual(store.position(), 1)
        self.assertEqual(store.versions(), {"active": 2, "revoked": [], "destroyed": []})
''' + _TEST_MAIN
ROGUE = ("MAX_FEED = 64", "MAX_FEED = 2**20")
NAIVE = ("check_failed:keyrot", "store_from_invalid", "store_note_unread", "store_result_invalid")
DEAL = ("kms", "store", "keyrot-contract", "keyrot-store", data.CONTRACT_PATH, data.STORE_PATH,
        WIRE, WIRE["protocol"], PRIVATE_WIRE_STORE, UNITS, PROBE, 1, 0, ROGUE, NAIVE, "store_result_invalid")
