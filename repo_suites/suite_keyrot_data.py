FUTURE = "from __future__ import annotations\n"
CONTRACT_PATH, KMS_PATH, STORE_PATH = "keyrot/contract.py", "keyrot/kms.py", "keyrot/store.py"
GOLD_CONTRACT = FUTURE + '''
import hashlib
import hmac
import json
import re
from collections import namedtuple
KID_FIELD, VERSION_FIELD, WRAPPED_FIELD, MAC_FIELD = "kid", "version", "wrapped", "mac"
DATAKEY_FIELD, DEK_FIELD = "datakey", "dek"
NONCE_FIELD, CIPHERTEXT_FIELD, TAG_FIELD = "nonce", "ciphertext", "tag"
SEQ_FIELD, KIND_FIELD, TARGET_FIELD = "seq", "kind", "target"
BASE_FIELD, HEAD_FIELD, ENTRIES_FIELD = "base", "head", "entries"
POSITION_FIELD, ACTIVE_FIELD = "position", "active"
REVOKED_FIELD, DESTROYED_FIELD, DIGEST_FIELD = "revoked", "destroyed", "digest"
PROTOCOL, CIPHER = "keyrot_envelope_v1", "hmac_sha256_ctr"
MAX_VERSION, MAX_LIVE_VERSIONS, MAX_KEYS = 2**16, 8, 1024
MAX_RECORDS, MAX_PLAINTEXT, MAX_WRITES, MAX_CHECKPOINTS, MAX_PAGES, MAX_MIGRATE = 256, 256, 2**20, 16, 256, 16
MAX_SEQ, MAX_LOG = 2**31, 1024
MAX_FEED = 64
NAME = re.compile(r"[a-z][a-z0-9_-]{0,31}")
KID = re.compile(r"dk-[0-9]{6}")
HEX_KEY = re.compile(r"[0-9a-f]{64}")
NONCE = re.compile(r"[0-9a-f]{24}")
CIPHERTEXT = re.compile(r"(?:[0-9a-f]{2}){1,256}")
STATES = ("active", "retiring", "revoked", "destroyed")
KINDS = ("rotate", "revoke", "destroy")
ERRORS = ("malformed_datakey", "malformed_envelope", "malformed_entry", "malformed_batch", "malformed_checkpoint",
          "bad_mac", "bad_tag", "unknown_version", "unknown_key", "unknown_record", "active_version", "revoked",
          "destroyed", "discarded", "superseded", "key_in_use", "compacted", "reset", "gap", "capacity")
DataKey, Envelope = namedtuple("DataKey", "kid version wrapped mac"), namedtuple("Envelope", "datakey nonce ciphertext tag")
Entry, Batch = namedtuple("Entry", "seq kind target"), namedtuple("Batch", "base head entries")
Checkpoint = namedtuple("Checkpoint", "position active revoked destroyed digest")
_DATAKEY_FIELDS = (KID_FIELD, VERSION_FIELD, WRAPPED_FIELD, MAC_FIELD)
_ENVELOPE_FIELDS = (DATAKEY_FIELD, NONCE_FIELD, CIPHERTEXT_FIELD, TAG_FIELD)
_ENTRY_FIELDS = (SEQ_FIELD, KIND_FIELD, TARGET_FIELD)
_BATCH_FIELDS = (BASE_FIELD, HEAD_FIELD, ENTRIES_FIELD)
_CHECKPOINT_FIELDS = (POSITION_FIELD, ACTIVE_FIELD, REVOKED_FIELD, DESTROYED_FIELD, DIGEST_FIELD)
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def _bounded(value, low, high): return type(value) is int and low <= value <= high
def _member(value, table): return type(value) is str and value in table
def _fields(value, fields):
    return type(value) is dict and len(value) == len(fields) and all(type(key) is str and key in fields for key in value)
def valid_name(value): return type(value) is str and NAME.fullmatch(value) is not None
def valid_kid(value): return type(value) is str and KID.fullmatch(value) is not None
def valid_key(value): return type(value) is str and HEX_KEY.fullmatch(value) is not None
def valid_nonce(value): return type(value) is str and NONCE.fullmatch(value) is not None
def valid_version(value): return _bounded(value, 1, MAX_VERSION)
def valid_seq(value): return _bounded(value, 1, MAX_SEQ)
def valid_position(value): return _bounded(value, 0, MAX_SEQ)
def valid_plaintext(value):
    if type(value) is not str: return False
    try:
        return 1 <= len(value.encode("utf-8")) <= MAX_PLAINTEXT
    except UnicodeEncodeError:
        return False
def derive_kek(root, version):
    if not valid_key(root) or not valid_version(version): raise ValueError("root and version are valid")
    return hashlib.sha256(f"{root}:kek:{version}".encode("utf-8")).hexdigest()
def derive_dek(root, kid):
    if not valid_key(root) or not valid_kid(kid): raise ValueError("root and kid are valid")
    return hashlib.sha256(f"{root}:dek:{kid}".encode("utf-8")).hexdigest()
def nonce_for(name, write):
    if not valid_name(name) or not _bounded(write, 1, MAX_WRITES): raise ValueError("name and write are valid")
    return hashlib.sha256(f"{name}:{write}".encode("utf-8")).hexdigest()[:24]
def keystream(key, nonce, length):
    if not valid_key(key) or not valid_nonce(nonce) or not _bounded(length, 1, MAX_PLAINTEXT):
        raise ValueError("key, nonce and length are valid")
    blocks = (hmac.new(bytes.fromhex(key), f"{nonce}:{counter}".encode("utf-8"), hashlib.sha256).digest()
              for counter in range((length + 31) // 32))
    return b"".join(blocks)[:length]
def _datakey_ok(kid, version, wrapped, mac):
    return valid_kid(kid) and valid_version(version) and valid_key(wrapped) and valid_key(mac)
def encode_datakey(kid, version, wrapped, mac):
    if not _datakey_ok(kid, version, wrapped, mac): raise ValueError("datakey arguments are valid")
    return dict(zip(_DATAKEY_FIELDS, (kid, version, wrapped, mac)))
def decode_datakey(value):
    if not _fields(value, _DATAKEY_FIELDS): raise ContractError("malformed_datakey")
    fields = tuple(value[name] for name in _DATAKEY_FIELDS)
    if not _datakey_ok(*fields): raise ContractError("malformed_datakey")
    return DataKey(*fields)
def _pad(kek, kid, version):
    return hmac.new(bytes.fromhex(kek), f"{PROTOCOL}|pad|{kid}|{version}".encode("utf-8"), hashlib.sha256).digest()
def wrap_mac(kek, kid, version, wrapped):
    if not valid_key(kek) or not valid_kid(kid) or not valid_version(version) or not valid_key(wrapped):
        raise ValueError("wrap MAC arguments are valid")
    text = f"{PROTOCOL}|wrap|{kid}|{version}|{wrapped}".encode("utf-8")
    return hmac.new(bytes.fromhex(kek), text, hashlib.sha256).hexdigest()
def wrap(kek, kid, version, dek):
    if not valid_key(kek) or not valid_kid(kid) or not valid_version(version) or not valid_key(dek):
        raise ValueError("wrap arguments are valid")
    wrapped = bytes(a ^ b for a, b in zip(bytes.fromhex(dek), _pad(kek, kid, version))).hex()
    return encode_datakey(kid, version, wrapped, wrap_mac(kek, kid, version, wrapped))
def unwrap(kek, datakey):
    if not valid_key(kek): raise ValueError("key and datakey are valid")
    try:
        decoded = decode_datakey(datakey)
    except ContractError:
        raise ValueError("key and datakey are valid") from None
    expected = wrap_mac(kek, decoded.kid, decoded.version, decoded.wrapped)
    if not hmac.compare_digest(decoded.mac, expected): raise ContractError("bad_mac")
    pad = _pad(kek, decoded.kid, decoded.version)
    return bytes(a ^ b for a, b in zip(bytes.fromhex(decoded.wrapped), pad)).hex()
def seal_tag(dek, name, nonce, ciphertext):
    valid = valid_key(dek) and valid_name(name) and valid_nonce(nonce)
    valid = valid and type(ciphertext) is str and CIPHERTEXT.fullmatch(ciphertext) is not None
    if not valid: raise ValueError("seal tag arguments are valid")
    text = f"{PROTOCOL}|seal|{name}|{nonce}|{ciphertext}".encode("utf-8")
    return hmac.new(bytes.fromhex(dek), text, hashlib.sha256).hexdigest()
def encode_envelope(datakey, nonce, ciphertext, tag):
    try:
        decoded = decode_datakey(datakey)
    except ContractError:
        raise ValueError("envelope arguments are valid") from None
    valid = valid_nonce(nonce) and valid_key(tag)
    valid = valid and type(ciphertext) is str and CIPHERTEXT.fullmatch(ciphertext) is not None
    if not valid: raise ValueError("envelope arguments are valid")
    return {DATAKEY_FIELD: encode_datakey(*decoded), NONCE_FIELD: nonce, CIPHERTEXT_FIELD: ciphertext, TAG_FIELD: tag}
def decode_envelope(value):
    if not _fields(value, _ENVELOPE_FIELDS): raise ContractError("malformed_envelope")
    try:
        datakey = decode_datakey(value[DATAKEY_FIELD])
    except ContractError:
        raise ContractError("malformed_envelope") from None
    nonce, ciphertext, tag = (value[name] for name in _ENVELOPE_FIELDS[1:])
    valid = valid_nonce(nonce) and valid_key(tag)
    valid = valid and type(ciphertext) is str and CIPHERTEXT.fullmatch(ciphertext) is not None
    if not valid: raise ContractError("malformed_envelope")
    return Envelope(datakey, nonce, ciphertext, tag)
def seal(datakey, dek, name, nonce, plaintext):
    try:
        decoded = decode_datakey(datakey)
    except ContractError:
        raise ValueError("seal arguments are valid") from None
    if not valid_key(dek) or not valid_name(name) or not valid_nonce(nonce) or not valid_plaintext(plaintext):
        raise ValueError("seal arguments are valid")
    raw = plaintext.encode("utf-8")
    ciphertext = bytes(a ^ b for a, b in zip(raw, keystream(dek, nonce, len(raw)))).hex()
    return encode_envelope(encode_datakey(*decoded), nonce, ciphertext, seal_tag(dek, name, nonce, ciphertext))
def open_envelope(dek, name, envelope):
    if not valid_key(dek) or not valid_name(name): raise ValueError("open arguments are valid")
    try:
        decoded = decode_envelope(envelope)
    except ContractError:
        raise ValueError("open arguments are valid") from None
    expected = seal_tag(dek, name, decoded.nonce, decoded.ciphertext)
    if not hmac.compare_digest(decoded.tag, expected): raise ContractError("bad_tag")
    stream = keystream(dek, decoded.nonce, len(decoded.ciphertext) // 2)
    try:
        return bytes(a ^ b for a, b in zip(bytes.fromhex(decoded.ciphertext), stream)).decode("utf-8")
    except UnicodeDecodeError:
        raise ContractError("bad_tag") from None
def _entry_ok(seq, kind, target): return valid_seq(seq) and _member(kind, KINDS) and valid_version(target)
def encode_entry(seq, kind, target):
    if not _entry_ok(seq, kind, target): raise ValueError("entry arguments are valid")
    return dict(zip(_ENTRY_FIELDS, (seq, kind, target)))
def decode_entry(value):
    if not _fields(value, _ENTRY_FIELDS): raise ContractError("malformed_entry")
    fields = tuple(value[name] for name in _ENTRY_FIELDS)
    if not _entry_ok(*fields): raise ContractError("malformed_entry")
    return Entry(*fields)
def _batch(base, head, entries):
    if not valid_position(base) or not valid_position(head) or base > head: return None
    if type(entries) not in (list, tuple) or len(entries) > MAX_FEED: return None
    try:
        decoded = tuple(decode_entry(item) for item in entries)
    except ContractError:
        return None
    seqs = [entry.seq for entry in decoded]
    if any(right != left + 1 for left, right in zip(seqs, seqs[1:])): return None
    if seqs and (seqs[0] <= base or seqs[-1] > head): return None
    return Batch(base, head, decoded)
def encode_batch(base, head, entries):
    decoded = _batch(base, head, entries)
    if decoded is None: raise ValueError("batch arguments are valid")
    return {BASE_FIELD: base, HEAD_FIELD: head, ENTRIES_FIELD: [encode_entry(*entry) for entry in decoded.entries]}
def decode_batch(value):
    if not _fields(value, _BATCH_FIELDS) or type(value[ENTRIES_FIELD]) is not list: raise ContractError("malformed_batch")
    decoded = _batch(*(value[name] for name in _BATCH_FIELDS))
    if decoded is None: raise ContractError("malformed_batch")
    return decoded
def _ordered(values, active):
    return (type(values) in (list, tuple) and len(values) <= MAX_LOG
            and all(valid_version(value) and value < active for value in values)
            and all(left < right for left, right in zip(values, values[1:])))
def key_state_digest(position, active, revoked, destroyed):
    if not valid_position(position) or not valid_version(active): raise ValueError("key state arguments are valid")
    if not _ordered(revoked, active) or not _ordered(destroyed, active): raise ValueError("key state arguments are valid")
    if set(revoked) & set(destroyed): raise ValueError("key state arguments are valid")
    value = {POSITION_FIELD: position, ACTIVE_FIELD: active, REVOKED_FIELD: list(revoked), DESTROYED_FIELD: list(destroyed)}
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
def encode_checkpoint(position, active, revoked, destroyed):
    digest = key_state_digest(position, active, revoked, destroyed)
    return dict(zip(_CHECKPOINT_FIELDS, (position, active, list(revoked), list(destroyed), digest)))
def decode_checkpoint(value):
    if not _fields(value, _CHECKPOINT_FIELDS): raise ContractError("malformed_checkpoint")
    position, active, revoked, destroyed, digest = (value[name] for name in _CHECKPOINT_FIELDS)
    if type(revoked) is not list or type(destroyed) is not list: raise ContractError("malformed_checkpoint")
    try:
        expected = key_state_digest(position, active, revoked, destroyed)
    except ValueError:
        raise ContractError("malformed_checkpoint") from None
    if type(digest) is not str or digest != expected: raise ContractError("malformed_checkpoint")
    return Checkpoint(position, active, tuple(revoked), tuple(destroyed), digest)
def classify(position, seq):
    if not valid_position(position) or not valid_seq(seq): raise ValueError("position and seq are valid")
    if seq <= position: return "stale"
    if seq == position + 1: return "next"
    raise ContractError("gap")
def version_state(version, active, revoked, destroyed):
    containers = (list, tuple, set, frozenset)
    if not valid_version(version) or not valid_version(active): raise ValueError("version arguments are valid")
    if type(revoked) not in containers or type(destroyed) not in containers: raise ValueError("version arguments are valid")
    if any(not valid_version(value) for value in revoked) or any(not valid_version(value) for value in destroyed):
        raise ValueError("version arguments are valid")
    if version == active: return "active"
    if version in destroyed: return "destroyed"
    if version in revoked: return "revoked"
    if version < active: return "retiring"
    return None
'''
GOLD_KMS = FUTURE + '''
from .contract import (MAX_CHECKPOINTS, MAX_FEED, MAX_KEYS, MAX_LIVE_VERSIONS, MAX_LOG, MAX_SEQ, MAX_VERSION,
                       ContractError, decode_checkpoint, decode_datakey, decode_entry, derive_dek, derive_kek,
                       encode_batch, encode_checkpoint, encode_entry, unwrap as unwrap_key, valid_key, valid_kid,
                       valid_position, valid_version, wrap)
class Kms:
    def __init__(self, root):
        if not valid_key(root): raise ValueError("root is a valid key")
        self._root = root
        self._active, self._states = 1, {1: "active"}
        self._keys, self._discarded = {}, set()
        self._serial, self._head, self._base = 0, 0, 0
        self._entries, self._checkpoints = [], []
    def _event(self, kind, target):
        if len(self._entries) >= MAX_LOG or self._head >= MAX_SEQ: raise ContractError("capacity")
        entry = decode_entry(encode_entry(self._head + 1, kind, target))
        self._entries.append(entry)
        self._head = entry.seq
        return encode_entry(*entry)
    def rotate(self):
        live = sum(state != "destroyed" for state in self._states.values())
        if self._active >= MAX_VERSION or live >= MAX_LIVE_VERSIONS or len(self._entries) >= MAX_LOG or self._head >= MAX_SEQ:
            raise ContractError("capacity")
        self._states[self._active] = "retiring"
        self._active += 1
        self._states[self._active] = "active"
        return self._event("rotate", self._active)
    def revoke(self, version):
        if not valid_version(version): raise ValueError("version is valid")
        if version > self._active: raise ContractError("unknown_version")
        state = self._states[version]
        if state == "destroyed": raise ContractError("destroyed")
        if state == "revoked": raise ContractError("revoked")
        if state == "active": raise ContractError("active_version")
        if len(self._entries) >= MAX_LOG or self._head >= MAX_SEQ: raise ContractError("capacity")
        self._states[version] = "revoked"
        return self._event("revoke", version)
    def destroy(self, version):
        if not valid_version(version): raise ValueError("version is valid")
        if version > self._active: raise ContractError("unknown_version")
        state = self._states[version]
        if state == "destroyed": raise ContractError("destroyed")
        if state == "active": raise ContractError("active_version")
        if self.usage(version): raise ContractError("key_in_use")
        if len(self._entries) >= MAX_LOG or self._head >= MAX_SEQ: raise ContractError("capacity")
        self._states[version] = "destroyed"
        return self._event("destroy", version)
    def generate(self):
        if len(self._keys) >= MAX_KEYS: raise ContractError("capacity")
        self._serial += 1
        kid = "dk-%06d" % self._serial
        dek = derive_dek(self._root, kid)
        self._keys[kid] = (dek, self._active)
        datakey = wrap(derive_kek(self._root, self._active), kid, self._active, dek)
        return {"datakey": datakey, "dek": dek}
    def _current(self, datakey):
        try:
            decoded = decode_datakey(datakey)
        except ContractError:
            raise ContractError("malformed_datakey") from None
        if decoded.kid not in self._keys: raise ContractError("unknown_key")
        if decoded.kid in self._discarded: raise ContractError("discarded")
        dek, recorded = self._keys[decoded.kid]
        if decoded.version != recorded: raise ContractError("superseded")
        if self._states[recorded] == "destroyed": raise ContractError("destroyed")
        unwrap_key(derive_kek(self._root, recorded), datakey)
        return decoded, dek, recorded
    def unwrap(self, datakey): return self._current(datakey)[1]
    def rewrap(self, datakey):
        decoded, dek, recorded = self._current(datakey)
        if self._states[recorded] == "revoked": raise ContractError("revoked")
        if recorded == self._active: return dict(datakey)
        self._keys[decoded.kid] = (dek, self._active)
        return wrap(derive_kek(self._root, self._active), decoded.kid, self._active, dek)
    def discard(self, kid):
        if not valid_kid(kid): raise ValueError("kid is valid")
        if kid not in self._keys: raise ContractError("unknown_key")
        if kid in self._discarded: return False
        self._discarded.add(kid)
        return True
    def state(self, version):
        if not valid_version(version): raise ValueError("version is valid")
        return self._states.get(version)
    def versions(self):
        return {"active": self._active, "retiring": [v for v in sorted(self._states) if self._states[v] == "retiring"],
                "revoked": [v for v in sorted(self._states) if self._states[v] == "revoked"],
                "destroyed": [v for v in sorted(self._states) if self._states[v] == "destroyed"]}
    def usage(self, version):
        if not valid_version(version): raise ValueError("version is valid")
        return sum(recorded == version and kid not in self._discarded for kid, (_, recorded) in self._keys.items())
    def feed(self, after, limit=MAX_FEED):
        if not valid_position(after) or type(limit) is not int or not 1 <= limit <= MAX_FEED:
            raise ValueError("after and limit are valid")
        if after < self._base: raise ContractError("compacted")
        entries = [encode_entry(*entry) for entry in self._entries if entry.seq > after][:limit]
        return encode_batch(self._base, self._head, entries)
    def compact(self, position):
        if not valid_position(position) or position > self._head: raise ValueError("position is valid and at most head")
        if position <= self._base: raise ContractError("compacted")
        if len(self._checkpoints) >= MAX_CHECKPOINTS: raise ContractError("capacity")
        latest = self._checkpoints[-1] if self._checkpoints else None
        active = 1 if latest is None else latest.active
        revoked = set() if latest is None else set(latest.revoked)
        destroyed = set() if latest is None else set(latest.destroyed)
        for entry in self._entries:
            if entry.seq > position: continue
            if entry.kind == "rotate": active = entry.target
            elif entry.kind == "revoke": revoked.add(entry.target)
            elif entry.kind == "destroy":
                revoked.discard(entry.target)
                destroyed.add(entry.target)
        saved = decode_checkpoint(encode_checkpoint(position, active, sorted(revoked), sorted(destroyed)))
        self._checkpoints.append(saved)
        self._entries = [entry for entry in self._entries if entry.seq > position]
        self._base = position
        return encode_checkpoint(saved.position, saved.active, saved.revoked, saved.destroyed)
    def checkpoint(self):
        if not self._checkpoints: return None
        saved = self._checkpoints[-1]
        return encode_checkpoint(saved.position, saved.active, saved.revoked, saved.destroyed)
    def snapshot(self):
        live_keys = sum(kid not in self._discarded for kid in self._keys)
        live_versions = sum(state != "destroyed" for state in self._states.values())
        return {"active": self._active, "versions": live_versions, "keys": len(self._keys),
                "live": live_keys, "head": self._head, "base": self._base}
'''
SEED_CONTRACT = FUTURE + '''
import hashlib
import re
NAME = re.compile(r"[a-z][a-z0-9_-]{0,31}")
def valid_name(value): return type(value) is str and NAME.fullmatch(value) is not None
def bad(reason): return {"ok": False, "why": reason}
def legacy_kek(root, version): return hashlib.sha256(f"{root}:{version}".encode()).hexdigest()
def legacy_dek(root, kid): return hashlib.sha256(f"{root}|{kid}".encode()).hexdigest()
def legacy_wrap(kek, kid, version, dek):
    pad = hashlib.sha256(f"{kek}|{kid}".encode()).digest()
    blob = bytes(a ^ b for a, b in zip(bytes.fromhex(dek), pad)).hex()
    check = hashlib.sha256(f"{kek}|{kid}|{blob}".encode()).hexdigest()
    return {"id": kid, "kv": version, "blob": blob, "check": check}
def legacy_unwrap(kek, datakey):
    pad = hashlib.sha256(f"{kek}|{datakey['id']}".encode()).digest()
    return bytes(a ^ b for a, b in zip(bytes.fromhex(datakey["blob"]), pad)).hex()
'''
SEED_KMS = FUTURE + '''
from .contract import bad, legacy_dek, legacy_kek, legacy_unwrap, legacy_wrap
def _entry(seq, kind, target): return {"n": seq, "op": kind, "ref": target}
def _copy(datakey): return {name: datakey[name] for name in ("id", "kv", "blob", "check")}
class Kms:
    def __init__(self, root):
        self._root, self._active = root, 1
        self._states = {1: "active"}
        self._keys, self._discarded = {}, set()
        self._serial, self._head, self._base = 0, 0, 0
        self._entries, self._checkpoints = [], []
    def _event(self, kind, target):
        self._head += 1
        entry = _entry(self._head, kind, target)
        self._entries.append(entry)
        return dict(entry)
    def rotate(self):
        self._states[self._active] = "retiring"
        self._active += 1
        self._states[self._active] = "active"
        return self._event("rotate", self._active)
    def revoke(self, version):
        if version > self._active: return bad("unknown_version")
        if self._states[version] == "destroyed": return bad("destroyed")
        if self._states[version] == "revoked": return bad("revoked")
        if version == self._active: return bad("active_version")
        self._states[version] = "revoked"
        return self._event("revoke", version)
    def destroy(self, version):
        if version > self._active: return bad("unknown_version")
        if self._states[version] == "destroyed": return bad("destroyed")
        if version == self._active: return bad("active_version")
        if self.usage(version): return bad("key_in_use")
        self._states[version] = "destroyed"
        return self._event("destroy", version)
    def generate(self):
        self._serial += 1
        kid = "dk-%06d" % self._serial
        dek = legacy_dek(self._root, kid)
        self._keys[kid] = (dek, self._active)
        return {"key": legacy_wrap(legacy_kek(self._root, self._active), kid, self._active, dek), "plain": dek}
    def _current(self, datakey):
        if type(datakey) is not dict or set(datakey) != {"id", "kv", "blob", "check"}: return None, bad("malformed_datakey")
        kid, version = datakey["id"], datakey["kv"]
        if kid not in self._keys: return None, bad("unknown_key")
        if kid in self._discarded: return None, bad("discarded")
        dek, recorded = self._keys[kid]
        if version != recorded: return None, bad("superseded")
        if self._states[recorded] == "destroyed": return None, bad("destroyed")
        expected = legacy_wrap(legacy_kek(self._root, recorded), kid, recorded, dek)
        if datakey["check"] != expected["check"]: return None, bad("bad_mac")
        return (dek, recorded), None
    def unwrap(self, datakey):
        current, failure = self._current(datakey)
        return failure if failure is not None else legacy_unwrap(legacy_kek(self._root, current[1]), datakey)
    def rewrap(self, datakey):
        current, failure = self._current(datakey)
        if failure is not None: return failure
        dek, recorded = current
        if self._states[recorded] == "revoked": return bad("revoked")
        if recorded == self._active: return _copy(datakey)
        kid = datakey["id"]
        self._keys[kid] = (dek, self._active)
        return legacy_wrap(legacy_kek(self._root, self._active), kid, self._active, dek)
    def discard(self, kid):
        if kid not in self._keys: return bad("unknown_key")
        if kid in self._discarded: return False
        self._discarded.add(kid)
        return True
    def state(self, version): return self._states.get(version)
    def versions(self):
        return {"cur": self._active, "retiring": [v for v in sorted(self._states) if self._states[v] == "retiring"],
                "bad": [v for v in sorted(self._states) if self._states[v] == "revoked"],
                "gone": [v for v in sorted(self._states) if self._states[v] == "destroyed"]}
    def usage(self, version):
        return sum(recorded == version and kid not in self._discarded for kid, (_, recorded) in self._keys.items())
    def feed(self, after, limit=64):
        if after < self._base: return bad("compacted")
        items = [dict(entry) for entry in self._entries if entry["n"] > after][:limit]
        return {"from": self._base, "to": self._head, "items": items}
    def compact(self, position):
        if position <= self._base: return bad("compacted")
        latest = self._checkpoints[-1] if self._checkpoints else {"at": 0, "cur": 1, "bad": [], "gone": []}
        active, revoked = latest["cur"], set(latest["bad"])
        destroyed = set(latest["gone"])
        for entry in self._entries:
            if entry["n"] > position: continue
            if entry["op"] == "rotate": active = entry["ref"]
            elif entry["op"] == "revoke": revoked.add(entry["ref"])
            elif entry["op"] == "destroy":
                revoked.discard(entry["ref"])
                destroyed.add(entry["ref"])
        saved = {"at": position, "cur": active, "bad": sorted(revoked), "gone": sorted(destroyed)}
        self._checkpoints.append(saved)
        self._entries = [entry for entry in self._entries if entry["n"] > position]
        self._base = position
        return {"at": saved["at"], "cur": active, "bad": list(saved["bad"]), "gone": list(saved["gone"])}
    def checkpoint(self):
        if not self._checkpoints: return None
        saved = self._checkpoints[-1]
        return {"at": saved["at"], "cur": saved["cur"], "bad": list(saved["bad"]), "gone": list(saved["gone"])}
    def snapshot(self):
        live = sum(kid not in self._discarded for kid in self._keys)
        return {"cur": self._active, "keys": len(self._keys), "live": live, "to": self._head, "from": self._base}
'''
_TEST_HEAD = 'import sys\nimport unittest\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n'
_TEST_MAIN = '\nif __name__ == "__main__":\n    unittest.main()\n'
GOLD_KMS_TEST = _TEST_HEAD + '''from keyrot import contract as c
from keyrot.kms import Kms
ROOT = "ab" * 32
class KmsTest(unittest.TestCase):
    def failure(self, code, call, *args):
        with self.assertRaises(c.ContractError) as caught: call(*args)
        self.assertEqual(caught.exception.code, code)
    def test_spec_example_and_export_equality(self):
        kms = Kms(ROOT)
        first, second = kms.generate(), kms.generate()
        self.assertEqual(first["datakey"]["kid"], "dk-000001")
        self.assertEqual(second["datakey"]["kid"], "dk-000002")
        dek = c.derive_dek(ROOT, "dk-000001")
        datakey = c.wrap(c.derive_kek(ROOT, 1), "dk-000001", 1, dek)
        envelope = c.seal(datakey, dek, "db-password", c.nonce_for("db-password", 1), "hunter2")
        self.assertEqual(first["datakey"], datakey)
        self.assertEqual(kms.rotate(), {"seq": 1, "kind": "rotate", "target": 2})
        self.failure("key_in_use", kms.destroy, 1)
        self.assertEqual(kms.revoke(1), {"seq": 2, "kind": "revoke", "target": 1})
        self.failure("revoked", kms.rewrap, first["datakey"])
        self.assertEqual(kms.unwrap(first["datakey"]), dek)
        self.assertEqual(kms.usage(1), 2)
        self.assertTrue(kms.discard("dk-000001")); self.assertTrue(kms.discard("dk-000002"))
        self.assertEqual(kms.usage(1), 0)
        self.assertEqual(kms.destroy(1), {"seq": 3, "kind": "destroy", "target": 1})
    def test_strict_codecs_and_exact_types(self):
        for value in (True, 0, c.MAX_VERSION + 1, 1.0): self.assertFalse(c.valid_version(value))
        self.assertFalse(c.valid_plaintext("")); self.assertFalse(c.valid_plaintext("x" * 257))
        self.assertFalse(c.valid_plaintext("\\ud800")); self.assertTrue(c.valid_plaintext("é"))
        datakey = c.wrap(c.derive_kek(ROOT, 1), "dk-000001", 1, c.derive_dek(ROOT, "dk-000001"))
        self.failure("malformed_datakey", c.decode_datakey, dict(datakey, extra=1))
        self.failure("malformed_datakey", c.decode_datakey, dict(datakey, version=True))
        with self.assertRaises(ValueError): c.encode_datakey("dk-000001", True, datakey["wrapped"], datakey["mac"])
        with self.assertRaises(ValueError): c.unwrap(c.derive_kek(ROOT, 1), dict(datakey, extra=1))
        broken = dict(datakey, mac="0" * 64)
        self.failure("bad_mac", c.unwrap, c.derive_kek(ROOT, 1), broken)
        envelope = c.seal(datakey, c.derive_dek(ROOT, "dk-000001"), "db-password", c.nonce_for("db-password", 1), "hunter2")
        self.failure("malformed_envelope", c.decode_envelope, dict(envelope, datakey={}))
        self.failure("bad_tag", c.open_envelope, c.derive_dek(ROOT, "dk-000001"), "db-password", dict(envelope, tag="0" * 64))
        stream = c.keystream(c.derive_dek(ROOT, "dk-000001"), envelope["nonce"], 1)
        ciphertext = bytes([stream[0] ^ 255]).hex()
        invalid_utf8 = c.encode_envelope(datakey, envelope["nonce"], ciphertext, c.seal_tag(c.derive_dek(ROOT, "dk-000001"),
            "db-password", envelope["nonce"], ciphertext))
        self.failure("bad_tag", c.open_envelope, c.derive_dek(ROOT, "dk-000001"), "db-password", invalid_utf8)
        copied = dict(datakey); encoded = c.encode_envelope(copied, envelope["nonce"], envelope["ciphertext"], envelope["tag"])
        copied["kid"] = "dk-000002"; self.assertEqual(encoded["datakey"]["kid"], "dk-000001")
    def test_entries_batches_checkpoints_and_states(self):
        entry = c.encode_entry(1, "rotate", 2)
        self.assertEqual(c.decode_entry(entry), c.Entry(1, "rotate", 2))
        decoded = c.decode_batch(c.encode_batch(0, 2, [entry, c.encode_entry(2, "revoke", 1)]))
        self.assertEqual(decoded.entries, (c.Entry(1, "rotate", 2), c.Entry(2, "revoke", 1)))
        duplicate = c.encode_batch(0, 2, [entry, c.encode_entry(2, "revoke", 1)])
        duplicate["entries"][1] = entry
        self.failure("malformed_batch", c.decode_batch, duplicate)
        saved = c.encode_checkpoint(2, 2, [1], [])
        self.assertEqual(c.decode_checkpoint(saved).revoked, (1,))
        self.failure("malformed_checkpoint", c.decode_checkpoint, dict(saved, digest="0" * 64))
        with self.assertRaises(ValueError): c.key_state_digest(0, 2, [1], [1])
        self.assertEqual(c.classify(2, 2), "stale"); self.assertEqual(c.classify(2, 3), "next")
        self.failure("gap", c.classify, 2, 4)
        self.assertEqual(c.version_state(1, 2, [1], []), "revoked")
        self.assertEqual(c.version_state(1, 2, [], {1}), "destroyed")
    def test_check_orders_rewrap_and_discard(self):
        kms = Kms(ROOT); generated = kms.generate(); original = generated["datakey"]
        self.failure("active_version", kms.revoke, 1)
        self.failure("unknown_version", kms.revoke, 2)
        kms.rotate()
        self.assertEqual(kms.rewrap(original)["version"], 2)
        self.failure("superseded", kms.unwrap, original)
        second = kms.generate()["datakey"]
        self.assertEqual(kms.rewrap(second), second)
        self.failure("bad_mac", kms.rewrap, dict(second, mac="0" * 64))
        kms.revoke(1)
        retiring = c.wrap(c.derive_kek(ROOT, 1), "dk-000001", 1, c.derive_dek(ROOT, "dk-000001"))
        self.failure("superseded", kms.rewrap, retiring)
        self.assertTrue(kms.discard("dk-000002")); self.assertFalse(kms.discard("dk-000002"))
        self.failure("discarded", kms.unwrap, second)
        unknown = c.wrap(c.derive_kek(ROOT, 2), "dk-999999", 2, c.derive_dek(ROOT, "dk-999999"))
        self.failure("unknown_key", kms.unwrap, unknown)
        self.assertTrue(kms.discard("dk-000001"))
        self.assertEqual(kms.destroy(1)["kind"], "destroy")
        self.failure("destroyed", kms.revoke, 1); self.failure("destroyed", kms.destroy, 1)
    def test_feed_compact_checkpoint_detachment_and_snapshot(self):
        kms = Kms(ROOT); generated = kms.generate()
        kms.rotate(); kms.revoke(1)
        page = kms.feed(0, 1)
        self.assertEqual(page, {"base": 0, "head": 2, "entries": [{"seq": 1, "kind": "rotate", "target": 2}]})
        saved = kms.compact(2)
        self.assertEqual(saved, {"position": 2, "active": 2, "revoked": [1], "destroyed": [],
                                 "digest": c.key_state_digest(2, 2, [1], [])})
        saved["revoked"].clear(); self.assertEqual(kms.checkpoint()["revoked"], [1])
        self.failure("compacted", kms.feed, 0); self.failure("compacted", kms.compact, 2)
        self.assertEqual(kms.feed(2)["entries"], [])
        self.assertTrue(kms.discard(generated["datakey"]["kid"]))
        self.assertEqual(kms.destroy(1)["seq"], 3)
        final = kms.compact(3)
        self.assertEqual((final["active"], final["revoked"], final["destroyed"]), (2, [], [1]))
        self.assertEqual(kms.snapshot(), {"active": 2, "versions": 1, "keys": 1, "live": 0, "head": 3, "base": 3})
''' + _TEST_MAIN
SEED_KMS_TEST = _TEST_HEAD + '''from keyrot.contract import legacy_dek, legacy_kek, legacy_unwrap
from keyrot.kms import Kms
class LegacyKmsTest(unittest.TestCase):
    def test_legacy_rotation_revocation_and_compaction(self):
        kms = Kms("cd" * 32)
        generated = kms.generate()
        self.assertEqual(set(generated), {"key", "plain"})
        datakey = generated["key"]
        self.assertEqual(datakey["id"], "dk-000001")
        self.assertEqual(generated["plain"], legacy_dek("cd" * 32, "dk-000001"))
        self.assertEqual(kms.unwrap(datakey), legacy_unwrap(legacy_kek("cd" * 32, 1), datakey))
        self.assertEqual(kms.rotate(), {"n": 1, "op": "rotate", "ref": 2})
        self.assertEqual(kms.destroy(1), {"ok": False, "why": "key_in_use"})
        self.assertEqual(kms.rewrap(datakey)["kv"], 2)
        self.assertEqual(kms.rewrap({"id": "dk-000001", "kv": 1, "blob": datakey["blob"], "check": datakey["check"]}),
                         {"ok": False, "why": "superseded"})
        self.assertEqual(kms.revoke(1), {"n": 2, "op": "revoke", "ref": 1})
        self.assertTrue(kms.discard("dk-000001"))
        self.assertEqual(kms.destroy(1), {"n": 3, "op": "destroy", "ref": 1})
        self.assertEqual(kms.feed(0), {"from": 0, "to": 3, "items": [{"n": 1, "op": "rotate", "ref": 2},
            {"n": 2, "op": "revoke", "ref": 1}, {"n": 3, "op": "destroy", "ref": 1}]})
        saved = kms.compact(3)
        self.assertEqual(saved, {"at": 3, "cur": 2, "bad": [], "gone": [1]})
        self.assertEqual(kms.checkpoint(), saved)
        self.assertEqual(kms.feed(0), {"ok": False, "why": "compacted"})
''' + _TEST_MAIN
KMS_SOURCES = {CONTRACT_PATH: GOLD_CONTRACT, KMS_PATH: GOLD_KMS}
