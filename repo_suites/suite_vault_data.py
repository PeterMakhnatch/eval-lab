FUTURE = "from __future__ import annotations\n"
CONTRACT_PATH = "vault/contract.py"
KEYSTORE_PATH = "vault/keystore.py"
BROKER_PATH = "vault/broker.py"
GOLD_CONTRACT = FUTURE + '''
import hashlib
import hmac
import json
import re
from collections import namedtuple
ID_FIELD, SUBJECT_FIELD, SCOPE_FIELD = "id", "subject", "scope"
ACTIONS_FIELD, EXPIRES_FIELD, EPOCH_FIELD, MAC_FIELD = "actions", "expires", "epoch", "mac"
SEQ_FIELD, KIND_FIELD, TARGET_FIELD = "seq", "kind", "target"
BASE_FIELD, HEAD_FIELD, ENTRIES_FIELD = "base", "head", "entries"
POSITION_FIELD, REVOKED_FIELD, RETIRED_FIELD, DIGEST_FIELD = "position", "revoked", "retired", "digest"
PROTOCOL, MAC_ALGORITHM = "vault_capability_v1", "hmac_sha256"
MAX_DEPTH, MAX_SECRETS, MAX_VERSIONS, MAX_VALUE = 4, 64, 16, 256
MAX_EPOCH, MAX_LIVE_KEYS, MAX_TOKENS = 2**16, 8, 1024
MAX_TICK, MAX_TTL = 2**31, 2**16
MAX_LAG = 16
MAX_SEQ, MAX_FEED, MAX_LOG = 2**31, 64, 1024
MAX_CHECKPOINTS, MAX_PAGES, MAX_DECISIONS = 16, 256, 4096
SEGMENT = re.compile(r"[a-z][a-z0-9_]{0,15}")
SUBJECT = re.compile(r"[a-z][a-z0-9-]{2,31}")
TOKEN_ID = re.compile(r"tok-[0-9]{6}")
HEX_KEY = re.compile(r"[0-9a-f]{64}")
ACTIONS, KINDS = ("read", "write", "list"), ("token", "epoch")
ERRORS = ("malformed_token", "malformed_entry", "malformed_batch", "malformed_checkpoint", "bad_mac", "expired",
          "revoked", "denied", "out_of_scope", "unknown_epoch", "retired_epoch", "unknown_secret", "unknown_token",
          "version_conflict", "key_in_use", "stale", "compacted", "reset", "gap", "capacity")
Token = namedtuple("Token", "id subject scope actions expires epoch mac")
Entry = namedtuple("Entry", "seq kind target")
Batch = namedtuple("Batch", "base head entries")
Checkpoint = namedtuple("Checkpoint", "position revoked retired digest")
_CLAIM_FIELDS = (ID_FIELD, SUBJECT_FIELD, SCOPE_FIELD, ACTIONS_FIELD, EXPIRES_FIELD, EPOCH_FIELD)
_TOKEN_FIELDS = _CLAIM_FIELDS + (MAC_FIELD,)
_ENTRY_FIELDS = (SEQ_FIELD, KIND_FIELD, TARGET_FIELD)
_BATCH_FIELDS = (BASE_FIELD, HEAD_FIELD, ENTRIES_FIELD)
_CHECKPOINT_FIELDS = (POSITION_FIELD, REVOKED_FIELD, RETIRED_FIELD, DIGEST_FIELD)
_OUTCOMES = ("allow",) + ERRORS
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def _bounded(value, low, high): return type(value) is int and low <= value <= high
def _member(value, table): return type(value) is str and value in table
def _fields(value, fields):
    return (type(value) is dict and len(value) == len(fields)
            and all(type(key) is str and key in fields for key in value))
def valid_path(value):
    return (type(value) is str and 1 <= len(value.split("/")) <= MAX_DEPTH
            and all(SEGMENT.fullmatch(part) is not None for part in value.split("/")))
def valid_subject(value): return type(value) is str and SUBJECT.fullmatch(value) is not None
def valid_token_id(value): return type(value) is str and TOKEN_ID.fullmatch(value) is not None
def valid_key(value): return type(value) is str and HEX_KEY.fullmatch(value) is not None
def valid_epoch(value): return _bounded(value, 1, MAX_EPOCH)
def valid_tick(value): return _bounded(value, 0, MAX_TICK)
def valid_ttl(value): return _bounded(value, 1, MAX_TTL)
def valid_seq(value): return _bounded(value, 1, MAX_SEQ)
def valid_position(value): return _bounded(value, 0, MAX_SEQ)
def valid_actions(value):
    if (type(value) is not list or not 1 <= len(value) <= len(ACTIONS)
            or any(not _member(action, ACTIONS) for action in value)):
        return False
    indexes = [ACTIONS.index(action) for action in value]
    return all(left < right for left, right in zip(indexes, indexes[1:]))
def in_scope(scope, path):
    if not valid_path(scope) or not valid_path(path): raise ValueError("scope and path are valid")
    return path == scope or path.startswith(scope + "/")
def narrows(scope, actions, child_scope, child_actions):
    if (not valid_path(scope) or not valid_path(child_scope)
            or not valid_actions(actions) or not valid_actions(child_actions)): raise ValueError("scopes and actions are valid")
    return in_scope(scope, child_scope) and all(action in actions for action in child_actions)
def derive_key(root, epoch):
    if not valid_key(root) or not valid_epoch(epoch): raise ValueError("root and epoch are valid")
    return hashlib.sha256(f"{root}:{epoch}".encode("utf-8")).hexdigest()
def _claims_ok(id, subject, scope, actions, expires, epoch):
    return (valid_token_id(id) and valid_subject(subject) and valid_path(scope) and valid_actions(actions)
            and _bounded(expires, 1, MAX_TICK) and valid_epoch(epoch))
def claims(id, subject, scope, actions, expires, epoch):
    if not _claims_ok(id, subject, scope, actions, expires, epoch): raise ValueError("claim arguments are valid")
    return dict(zip(_CLAIM_FIELDS, (id, subject, scope, list(actions), expires, epoch)))
def sign(key, claims):
    if not valid_key(key) or not _fields(claims, _CLAIM_FIELDS) or not _claims_ok(*(claims[name] for name in _CLAIM_FIELDS)): raise ValueError("key and claims are valid")
    text = json.dumps(claims, sort_keys=True, separators=(",", ":"))
    return hmac.new(bytes.fromhex(key), text.encode("utf-8"), hashlib.sha256).hexdigest()
def _token_ok(id, subject, scope, actions, expires, epoch, mac):
    return _claims_ok(id, subject, scope, actions, expires, epoch) and valid_key(mac)
def encode_token(id, subject, scope, actions, expires, epoch, mac):
    if not _token_ok(id, subject, scope, actions, expires, epoch, mac): raise ValueError("token arguments are valid")
    return dict(zip(_TOKEN_FIELDS, (id, subject, scope, list(actions), expires, epoch, mac)))
def decode_token(value):
    if not _fields(value, _TOKEN_FIELDS): raise ContractError("malformed_token")
    fields = tuple(value[name] for name in _TOKEN_FIELDS)
    if not _token_ok(*fields): raise ContractError("malformed_token")
    id, subject, scope, actions, expires, epoch, mac = fields
    return Token(id, subject, scope, tuple(actions), expires, epoch, mac)
def mint(key, id, subject, scope, actions, expires, epoch):
    if not valid_key(key): raise ValueError("key is valid")
    made = claims(id, subject, scope, actions, expires, epoch)
    return encode_token(id, subject, scope, actions, expires, epoch, sign(key, made))
def check_mac(key, token):
    if not valid_key(key) or type(token) is not Token or type(token.actions) not in (list, tuple): raise ValueError("key and token are valid")
    encoded = encode_token(token.id, token.subject, token.scope, list(token.actions),
                           token.expires, token.epoch, token.mac)
    expected = sign(key, claims(token.id, token.subject, token.scope, list(token.actions), token.expires, token.epoch))
    return hmac.compare_digest(encoded[MAC_FIELD], expected)
def _seal_ok(key, path, version, plaintext):
    return (valid_key(key) and valid_path(path) and _bounded(version, 1, MAX_VERSIONS)
            and type(plaintext) is str and len(plaintext.encode("utf-8")) <= MAX_VALUE)
def _xor(key, path, version, data):
    stream = b"".join(hashlib.sha256(bytes.fromhex(key) + f"{path}:{version}:{block}".encode("utf-8")).digest()
                      for block in range((len(data) + 31) // 32))
    return bytes(left ^ right for left, right in zip(data, stream))
def seal(key, path, version, plaintext):
    if not _seal_ok(key, path, version, plaintext): raise ValueError("seal arguments are valid")
    return _xor(key, path, version, plaintext.encode("utf-8")).hex()
def unseal(key, path, version, sealed):
    if (not valid_key(key) or not valid_path(path) or not _bounded(version, 1, MAX_VERSIONS)
            or type(sealed) is not str or len(sealed) > 2 * MAX_VALUE or len(sealed) % 2
            or re.fullmatch(r"[0-9a-f]*", sealed) is None): raise ValueError("unseal arguments are valid")
    return _xor(key, path, version, bytes.fromhex(sealed)).decode("utf-8", errors="replace")
def _entry_ok(seq, kind, target):
    return (valid_seq(seq) and _member(kind, KINDS)
            and (valid_token_id(target) if kind == "token" else valid_epoch(target)))
def encode_entry(seq, kind, target):
    if not _entry_ok(seq, kind, target): raise ValueError("entry arguments are valid")
    return dict(zip(_ENTRY_FIELDS, (seq, kind, target)))
def decode_entry(value):
    if not _fields(value, _ENTRY_FIELDS): raise ContractError("malformed_entry")
    fields = tuple(value[name] for name in _ENTRY_FIELDS)
    if not _entry_ok(*fields): raise ContractError("malformed_entry")
    return Entry(*fields)
def _batch_entries(base, head, entries):
    if type(entries) not in (list, tuple) or len(entries) > MAX_FEED:
        return None
    try:
        decoded = tuple(decode_entry(item) for item in entries)
    except ContractError:
        return None
    seqs = [entry.seq for entry in decoded]
    if any(right != left + 1 for left, right in zip(seqs, seqs[1:])):
        return None
    if seqs and (seqs[0] <= base or seqs[-1] > head):
        return None
    return decoded
def _batch(base, head, entries):
    if not valid_position(base) or not valid_position(head) or base > head:
        return None
    decoded = _batch_entries(base, head, entries)
    return None if decoded is None else Batch(base, head, decoded)
def encode_batch(base, head, entries):
    decoded = _batch(base, head, entries)
    if decoded is None: raise ValueError("batch arguments are valid")
    return dict(zip(_BATCH_FIELDS, (base, head, [encode_entry(*entry) for entry in decoded.entries])))
def decode_batch(value):
    if not _fields(value, _BATCH_FIELDS) or type(value[ENTRIES_FIELD]) is not list: raise ContractError("malformed_batch")
    decoded = _batch(*(value[name] for name in _BATCH_FIELDS))
    if decoded is None: raise ContractError("malformed_batch")
    return decoded
def _ordered(values, validator, limit):
    return (type(values) in (list, tuple) and len(values) <= limit and all(validator(value) for value in values)
            and all(left < right for left, right in zip(values, values[1:])))
def revocation_digest(position, revoked, retired):
    if (not valid_position(position) or not _ordered(revoked, valid_token_id, MAX_TOKENS)
            or not _ordered(retired, valid_epoch, MAX_LOG)): raise ValueError("revocation arguments are valid")
    value = {POSITION_FIELD: position, REVOKED_FIELD: list(revoked), RETIRED_FIELD: list(retired)}
    text = json.dumps(value, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
def encode_checkpoint(position, revoked, retired):
    digest = revocation_digest(position, revoked, retired)
    return dict(zip(_CHECKPOINT_FIELDS, (position, list(revoked), list(retired), digest)))
def decode_checkpoint(value):
    if not _fields(value, _CHECKPOINT_FIELDS): raise ContractError("malformed_checkpoint")
    position, revoked, retired, digest = (value[name] for name in _CHECKPOINT_FIELDS)
    if type(revoked) is not list or type(retired) is not list: raise ContractError("malformed_checkpoint")
    try:
        expected = revocation_digest(position, revoked, retired)
    except ValueError: raise ContractError("malformed_checkpoint") from None
    if type(digest) is not str or digest != expected: raise ContractError("malformed_checkpoint")
    return Checkpoint(position, tuple(revoked), tuple(retired), digest)
def classify(position, seq):
    if not valid_position(position) or not valid_seq(seq): raise ValueError("position and seq are valid")
    if seq <= position: return "stale"
    if seq == position + 1: return "next"
    raise ContractError("gap")
def _decision_ok(entry):
    return (type(entry) is list and len(entry) == 5 and valid_tick(entry[0]) and valid_token_id(entry[1])
            and _member(entry[2], ACTIONS) and valid_path(entry[3]) and _member(entry[4], _OUTCOMES))
def decision_digest(entries):
    if (type(entries) not in (list, tuple) or len(entries) > MAX_DECISIONS
            or any(not _decision_ok(entry) for entry in entries)): raise ValueError("decision entries are valid")
    text = json.dumps([list(entry) for entry in entries], separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
'''
GOLD_KEYSTORE = FUTURE + '''
from .contract import (MAX_CHECKPOINTS, MAX_EPOCH, MAX_FEED, MAX_LIVE_KEYS, MAX_LOG, MAX_SECRETS, MAX_SEQ, MAX_TICK,
                       MAX_TOKENS, MAX_VALUE, MAX_VERSIONS, ContractError, decode_checkpoint, decode_entry, decode_token,
                       derive_key, encode_batch, encode_checkpoint, encode_entry, encode_token, mint, narrows, seal, unseal,
                       valid_actions, valid_epoch, valid_key, valid_path, valid_position, valid_seq, valid_subject,
                       valid_tick, valid_token_id, valid_ttl)
def _wire(token): return encode_token(token.id, token.subject, token.scope, list(token.actions), token.expires, token.epoch, token.mac)
class Keystore:
    def __init__(self, root):
        if not valid_key(root): raise ValueError("root is a valid key")
        self._root = root
        self._active, self._live, self._retired = 1, {1}, set()
        self._secrets, self._tokens, self._parents, self._revoked = {}, {}, {}, set()
        self._serial, self._head, self._base = 0, 0, 0
        self._entries, self._checkpoints = [], []
    def key(self, epoch):
        if not valid_epoch(epoch): raise ValueError("epoch is valid")
        return derive_key(self._root, epoch) if epoch in self._live else None
    def epochs(self): return {"active": self._active, "live": sorted(self._live), "retired": sorted(self._retired)}
    def put(self, path, plaintext, expected):
        if (not valid_path(path) or type(plaintext) is not str or len(plaintext.encode("utf-8")) > MAX_VALUE
                or (expected is not None and (type(expected) is not int or not 0 <= expected <= MAX_VERSIONS))): raise ValueError("path, plaintext and expected are valid")
        versions = self._secrets.get(path)
        current = 0 if versions is None else max(versions)
        if expected is not None and expected != current: raise ContractError("version_conflict")
        if (versions is None and len(self._secrets) >= MAX_SECRETS) or current >= MAX_VERSIONS: raise ContractError("capacity")
        version = current + 1
        sealed = seal(self.key(self._active), path, version, plaintext)
        if versions is None:
            versions = {}
            self._secrets[path] = versions
        versions[version] = [self._active, sealed]
        return {"path": path, "version": version, "epoch": self._active}
    def get(self, path, version=None):
        if (not valid_path(path)
                or (version is not None and (type(version) is not int or not 1 <= version <= MAX_VERSIONS))): raise ValueError("path and version are valid")
        versions = self._secrets.get(path)
        if versions is None: raise ContractError("unknown_secret")
        selected = max(versions) if version is None else version
        if selected not in versions: raise ContractError("unknown_secret")
        epoch, sealed = versions[selected]
        return unseal(derive_key(self._root, epoch), path, selected, sealed)
    def sealed(self, path):
        if not valid_path(path): raise ValueError("path is valid")
        versions = self._secrets.get(path)
        if versions is None: raise ContractError("unknown_secret")
        return [[version, *versions[version]] for version in sorted(versions)]
    def rotate(self):
        if self._active >= MAX_EPOCH or len(self._live) >= MAX_LIVE_KEYS: raise ContractError("capacity")
        self._active += 1
        self._live.add(self._active)
        return self._active
    def rewrap(self, limit):
        if type(limit) is not int or not 1 <= limit <= MAX_SECRETS * MAX_VERSIONS: raise ValueError("limit is in bounds")
        pending = [(path, version) for path in sorted(self._secrets) for version in sorted(self._secrets[path])
                   if self._secrets[path][version][0] != self._active]
        for path, version in pending[:limit]:
            plaintext = self.get(path, version)
            self._secrets[path][version] = [self._active, seal(self.key(self._active), path, version, plaintext)]
        remaining = sum(record[0] != self._active for versions in self._secrets.values() for record in versions.values())
        return {"rewrapped": min(limit, len(pending)), "remaining": remaining}
    def retire(self, epoch):
        if not valid_epoch(epoch): raise ValueError("epoch is valid")
        if epoch in self._retired: raise ContractError("retired_epoch")
        if epoch not in self._live: raise ContractError("unknown_epoch")
        in_use = any(record[0] == epoch for versions in self._secrets.values() for record in versions.values())
        if epoch == self._active or in_use: raise ContractError("key_in_use")
        if len(self._entries) >= MAX_LOG or self._head >= MAX_SEQ: raise ContractError("capacity")
        entry = decode_entry(encode_entry(self._head + 1, "epoch", epoch))
        self._live.remove(epoch)
        self._retired.add(epoch)
        self._entries.append(entry)
        self._head = entry.seq
        return encode_entry(*entry)
    def _mint(self, subject, scope, actions, expires, parent, epoch):
        if len(self._tokens) >= MAX_TOKENS: raise ContractError("capacity")
        serial = self._serial + 1
        token_id = "tok-%06d" % serial
        token = decode_token(mint(self.key(epoch), token_id, subject, scope, actions, expires, epoch))
        self._serial = serial
        self._tokens[token_id] = token
        self._parents[token_id] = parent
        return _wire(token)
    def issue(self, subject, scope, actions, ttl, tick):
        if (not valid_subject(subject) or not valid_path(scope) or not valid_actions(actions)
                or not valid_ttl(ttl) or not valid_tick(tick)): raise ValueError("issue arguments are valid")
        return self._mint(subject, scope, actions, min(tick + ttl, MAX_TICK), None, self._active)
    def delegate(self, token, scope, actions, ttl, tick):
        if not valid_path(scope) or not valid_actions(actions) or not valid_ttl(ttl) or not valid_tick(tick): raise ValueError("delegation arguments are valid")
        decoded = decode_token(token)
        recorded = self._tokens.get(decoded.id)
        if recorded is None or recorded != decoded: raise ContractError("unknown_token")
        if decoded.epoch in self._retired: raise ContractError("retired_epoch")
        if tick >= decoded.expires: raise ContractError("expired")
        if decoded.id in self._revoked: raise ContractError("revoked")
        if not narrows(decoded.scope, list(decoded.actions), scope, actions): raise ContractError("out_of_scope")
        expires = min(decoded.expires, tick + ttl, MAX_TICK)
        return self._mint(decoded.subject, scope, actions, expires, decoded.id, decoded.epoch)
    def revoke(self, token_id):
        if not valid_token_id(token_id): raise ValueError("token id is valid")
        if token_id not in self._tokens: raise ContractError("unknown_token")
        descendants, targets = set(), []
        for candidate in sorted(self._tokens):
            if candidate == token_id or self._parents[candidate] in descendants:
                descendants.add(candidate)
                if candidate not in self._revoked:
                    targets.append(candidate)
        if not targets:
            return []
        if len(self._entries) + len(targets) > MAX_LOG or self._head + len(targets) > MAX_SEQ: raise ContractError("capacity")
        entries = []
        for target in targets:
            entry = decode_entry(encode_entry(self._head + 1, "token", target))
            self._revoked.add(target)
            self._entries.append(entry)
            self._head = entry.seq
            entries.append(encode_entry(*entry))
        return entries
    def status(self, token_id):
        if not valid_token_id(token_id): raise ValueError("token id is valid")
        if token_id not in self._tokens:
            return None
        return "revoked" if token_id in self._revoked else "live"
    def feed(self, after, limit=MAX_FEED):
        if not valid_position(after) or type(limit) is not int or not 1 <= limit <= MAX_FEED: raise ValueError("after and limit are valid")
        if after < self._base: raise ContractError("compacted")
        entries = [encode_entry(*entry) for entry in self._entries if entry.seq > after][:limit]
        return encode_batch(self._base, self._head, entries)
    def compact(self, position):
        if not valid_position(position) or position > self._head: raise ValueError("position is valid and at most head")
        if position <= self._base: raise ContractError("compacted")
        if len(self._checkpoints) >= MAX_CHECKPOINTS: raise ContractError("capacity")
        latest = self._checkpoints[-1] if self._checkpoints else None
        revoked = set() if latest is None else set(latest.revoked)
        retired = set() if latest is None else set(latest.retired)
        for entry in self._entries:
            if entry.seq <= position:
                (revoked if entry.kind == "token" else retired).add(entry.target)
        checkpoint = decode_checkpoint(encode_checkpoint(position, sorted(revoked), sorted(retired)))
        self._checkpoints.append(checkpoint)
        self._entries = [entry for entry in self._entries if entry.seq > position]
        self._base = position
        return encode_checkpoint(checkpoint.position, checkpoint.revoked, checkpoint.retired)
    def checkpoint(self):
        if not self._checkpoints:
            return None
        latest = self._checkpoints[-1]
        return encode_checkpoint(latest.position, latest.revoked, latest.retired)
    def revoked(self): return sorted(self._revoked)
    def snapshot(self):
        return {"active": self._active, "live": len(self._live), "secrets": len(self._secrets),
                "versions": sum(len(versions) for versions in self._secrets.values()), "tokens": len(self._tokens),
                "revoked": len(self._revoked), "head": self._head, "base": self._base}
'''
SEED_CONTRACT = FUTURE + '''
import hashlib
import json
import re
SEGMENT = re.compile(r"[a-z][a-z0-9_]{0,15}")
def valid_path(value):
    return type(value) is str and all(SEGMENT.fullmatch(part) for part in value.split("/"))
def bad(reason): return {"ok": False, "why": reason}
def legacy_key(root, epoch): return hashlib.sha256(f"{root}:{epoch}".encode("utf-8")).hexdigest()
def legacy_mint(key, tid, sub, prefix, perms, exp, kv):
    token = {"tid": tid, "sub": sub, "prefix": prefix, "perms": list(perms), "exp": exp, "kv": kv}
    token["sig"] = hashlib.sha256((key + json.dumps(token, sort_keys=True)).encode()).hexdigest()
    return token
def _xor(key, path, version, data):
    stream = b"".join(hashlib.sha256(bytes.fromhex(key) + f"{path}:{version}:{block}".encode()).digest()
                      for block in range((len(data) + 31) // 32))
    return bytes(left ^ right for left, right in zip(data, stream))
def legacy_seal(key, path, version, plaintext):
    return _xor(key, path, version, plaintext.encode("utf-8")).hex()
def legacy_unseal(key, path, version, sealed):
    return _xor(key, path, version, bytes.fromhex(sealed)).decode("utf-8", errors="replace")
'''
SEED_KEYSTORE = FUTURE + '''
from .contract import bad, legacy_key, legacy_mint, legacy_seal, legacy_unseal, valid_path
def _entry(seq, kind, target):
    return {"n": seq, "what": kind, "ref": target}
class Keystore:
    def __init__(self, root):
        self._root, self._active = root, 1
        self._live, self._retired = {1}, set()
        self._secrets, self._tokens, self._parents, self._revoked = {}, {}, {}, set()
        self._serial, self._head, self._base = 0, 0, 0
        self._entries, self._checkpoints = [], []
    def key(self, epoch):
        return legacy_key(self._root, epoch) if epoch in self._live else None
    def epochs(self): return {"active": self._active, "live": sorted(self._live), "retired": sorted(self._retired)}
    def put(self, path, plaintext, expected):
        if not valid_path(path): return bad("malformed_secret")
        versions = self._secrets.get(path)
        current = 0 if versions is None else max(versions)
        if expected is not None and expected != current: return bad("version_conflict")
        version = current + 1
        sealed = legacy_seal(self.key(self._active), path, version, plaintext)
        if versions is None: versions = {}; self._secrets[path] = versions
        versions[version] = [self._active, sealed]
        return {"path": path, "version": version, "epoch": self._active}
    def get(self, path, version=None):
        versions = self._secrets.get(path)
        if not versions or (version is not None and version not in versions): return bad("unknown_secret")
        selected = max(versions) if version is None else version
        epoch, sealed = versions[selected]
        return legacy_unseal(legacy_key(self._root, epoch), path, selected, sealed)
    def sealed(self, path):
        versions = self._secrets.get(path)
        return bad("unknown_secret") if versions is None else [[v, *versions[v]] for v in sorted(versions)]
    def rotate(self):
        self._active += 1; self._live.add(self._active); return self._active
    def rewrap(self, limit):
        pending = [(p, v) for p in sorted(self._secrets) for v in sorted(self._secrets[p])
                   if self._secrets[p][v][0] != self._active]
        for path, version in pending[:limit]:
            plaintext = self.get(path, version)
            self._secrets[path][version] = [self._active, legacy_seal(self.key(self._active), path, version, plaintext)]
        remaining = sum(record[0] != self._active for versions in self._secrets.values() for record in versions.values())
        return {"rewrapped": min(limit, len(pending)), "remaining": remaining}
    def retire(self, epoch):
        used = any(record[0] == epoch for versions in self._secrets.values() for record in versions.values())
        if epoch == self._active or used: return bad("key_in_use")
        if epoch not in self._live: return bad("unknown_epoch")
        self._live.remove(epoch); self._retired.add(epoch); self._head += 1
        entry = _entry(self._head, "epoch", epoch)
        self._entries.append(entry)
        return dict(entry)
    def _issue(self, sub, prefix, perms, exp, parent):
        self._serial += 1
        tid = "tok-%06d" % self._serial
        token = legacy_mint(self.key(self._active), tid, sub, prefix, perms, exp, self._active)
        self._tokens[tid], self._parents[tid] = token, parent
        return dict(token)
    def issue(self, subject, scope, actions, ttl, tick):
        return self._issue(subject, scope, actions, min(tick + ttl, 2**31), None)
    def delegate(self, token, scope, actions, ttl, tick):
        if type(token) is not dict or self._tokens.get(token.get("tid")) != token: return bad("unknown_token")
        if not scope.startswith(token["prefix"]) or not set(actions) <= set(token["perms"]): return bad("out_of_scope")
        return self._issue(token["sub"], scope, actions, min(token["exp"], tick + ttl), token["tid"])
    def revoke(self, token_id):
        if token_id not in self._tokens: return bad("unknown_token")
        if token_id in self._revoked: return []
        self._revoked.add(token_id); self._head += 1
        entry = _entry(self._head, "token", token_id)
        self._entries.append(entry)
        return [dict(entry)]
    def status(self, token_id):
        if token_id not in self._tokens: return None
        return "revoked" if token_id in self._revoked else "live"
    def feed(self, after, limit=64):
        items = [dict(entry) for entry in self._entries if entry["n"] > after][:limit]
        return {"from": self._base, "to": self._head, "items": items}
    def compact(self, position):
        latest = self._checkpoints[-1] if self._checkpoints else {"dead": [], "gone": []}
        dead, gone = set(latest["dead"]), set(latest["gone"])
        for entry in self._entries:
            if entry["n"] <= position:
                (dead if entry["what"] == "token" else gone).add(entry["ref"])
        checkpoint = {"at": position, "dead": sorted(dead), "gone": sorted(gone)}
        self._checkpoints.append(checkpoint)
        self._entries = [entry for entry in self._entries if entry["n"] > position]
        self._base = position
        return {"at": position, "dead": list(checkpoint["dead"]), "gone": list(checkpoint["gone"])}
    def checkpoint(self):
        return None if not self._checkpoints else dict(self._checkpoints[-1])
    def revoked(self): return sorted(self._revoked)
    def snapshot(self):
        return {"active": self._active, "live": len(self._live), "secrets": len(self._secrets),
                "versions": sum(len(v) for v in self._secrets.values()), "tokens": len(self._tokens),
                "revoked": len(self._revoked), "head": self._head, "base": self._base}
'''
_TEST_HEAD = 'import sys\nimport unittest\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n'
_TEST_MAIN = '\nif __name__ == "__main__":\n    unittest.main()\n'
GOLD_KEYSTORE_TEST = _TEST_HEAD + '''from vault import contract as c
from vault.keystore import Keystore
ROOT = "ab" * 32
class KeystoreTest(unittest.TestCase):
    def failure(self, code, call, *args):
        with self.assertRaises(c.ContractError) as caught:
            call(*args)
        self.assertEqual(caught.exception.code, code)
    def test_example_and_rotation_order(self):
        ks = Keystore(ROOT)
        self.assertEqual(ks.put("app/db", "hunter2", 0), {"path": "app/db", "version": 1, "epoch": 1})
        self.assertEqual(ks.rotate(), 2)
        self.failure("key_in_use", ks.retire, 1)
        self.assertEqual(ks.rewrap(8), {"rewrapped": 1, "remaining": 0})
        self.assertEqual(ks.get("app/db"), "hunter2")
        self.assertEqual(ks.retire(1), {"seq": 1, "kind": "epoch", "target": 1})
        self.failure("retired_epoch", ks.retire, 1)
        self.failure("unknown_epoch", ks.retire, 3)
        parent = ks.issue("svc-api", "app", ["read", "list"], 100, 5)
        self.assertEqual(parent, c.mint(ks.key(2), "tok-000001", "svc-api", "app", ["read", "list"], 105, 2))
        child = ks.delegate(parent, "app/db", ["read"], 500, 6)
        self.assertEqual(child, c.mint(ks.key(2), "tok-000002", "svc-api", "app/db", ["read"], 105, 2))
        self.assertEqual(ks.revoke("tok-000001"), [{"seq": 2, "kind": "token", "target": "tok-000001"},
                                                  {"seq": 3, "kind": "token", "target": "tok-000002"}])
        self.assertEqual(ks.revoked(), ["tok-000001", "tok-000002"])
        self.assertEqual(ks.status("tok-000002"), "revoked")
    def test_strict_detached_codecs_and_mac(self):
        key = c.derive_key(ROOT, 1)
        raw = c.mint(key, "tok-000001", "svc-api", "app", ["read", "list"], 20, 1)
        decoded = c.decode_token(raw)
        self.assertEqual(decoded.actions, ("read", "list"))
        self.assertTrue(c.check_mac(key, decoded))
        self.failure("malformed_token", c.decode_token, dict(raw, extra=1))
        self.failure("malformed_token", c.decode_token, dict(raw, actions=["list", "read"]))
        self.assertFalse(c.check_mac(key, decoded._replace(mac="0" * 64)))
        sealed = c.seal(key, "app/db", 1, "hunter2")
        self.assertEqual(c.unseal(key, "app/db", 1, sealed), "hunter2")
        with self.assertRaises(ValueError):
            c.unseal(key, "app/db", 1, "AA")
        entry = c.encode_entry(1, "epoch", 1)
        self.assertEqual(c.decode_entry(entry), c.Entry(1, "epoch", 1))
        self.failure("malformed_entry", c.decode_entry, dict(entry, target="tok-000001"))
        batch = c.encode_batch(0, 1, [entry])
        self.assertEqual(c.decode_batch(batch).entries, (c.Entry(1, "epoch", 1),))
        self.failure("malformed_batch", c.decode_batch, dict(batch, entries=[entry, entry]))
        checkpoint = c.encode_checkpoint(1, ["tok-000001"], [1])
        self.assertEqual(c.decode_checkpoint(checkpoint).revoked, ("tok-000001",))
        self.failure("malformed_checkpoint", c.decode_checkpoint, dict(checkpoint, digest="0" * 64))
        decisions = [[0, "tok-000001", "read", "app/db", "allow"]]
        self.assertNotEqual(c.decision_digest(decisions), c.decision_digest([[0, "tok-000001", "read", "app/db", "denied"]]))
        self.assertEqual(c.classify(2, 2), "stale")
        self.failure("gap", c.classify, 2, 4)
    def test_delegation_narrowing_and_iterative_cascade(self):
        ks = Keystore(ROOT)
        parent = ks.issue("svc-api", "app", ["read", "list"], 100, 0)
        self.failure("out_of_scope", ks.delegate, parent, "app/db", ["write"], 10, 1)
        self.failure("out_of_scope", ks.delegate, parent, "other", ["read"], 10, 1)
        child = ks.delegate(parent, "app/db", ["read"], 50, 1)
        grandchild = ks.delegate(child, "app/db/primary", ["read"], 20, 2)
        self.assertEqual(grandchild["expires"], 22)
        revoked = ks.revoke(child["id"])
        self.assertEqual([entry["target"] for entry in revoked], [child["id"], grandchild["id"]])
        entries = ks.revoke(parent["id"])
        self.assertEqual([entry["target"] for entry in entries], [parent["id"]])
        self.assertEqual(ks.revoke(parent["id"]), [])
        self.assertEqual(ks.status("tok-999999"), None)
    def test_feed_compaction_and_atomic_conflict(self):
        ks = Keystore(ROOT)
        ks.put("app/db", "one", 0)
        self.failure("version_conflict", ks.put, "app/db", "two", 0)
        self.assertEqual(ks.get("app/db"), "one")
        first = ks.issue("svc-api", "app", ["read"], 20, 0)
        second = ks.delegate(first, "app/db", ["read"], 10, 1)
        ks.revoke(first["id"])
        checkpoint = ks.compact(1)
        self.assertEqual(checkpoint["revoked"], [first["id"]])
        self.assertEqual(ks.feed(1)["entries"], [{"seq": 2, "kind": "token", "target": second["id"]}])
        self.failure("compacted", ks.feed, 0)
        checkpoint["revoked"].clear()
        self.assertEqual(ks.checkpoint()["revoked"], [first["id"]])
        self.failure("compacted", ks.compact, 1)
        self.assertEqual(ks.snapshot(), {"active": 1, "live": 1, "secrets": 1, "versions": 1, "tokens": 2,
                                        "revoked": 2, "head": 2, "base": 1})
''' + _TEST_MAIN
SEED_KEYSTORE_TEST = _TEST_HEAD + '''from vault.contract import bad
from vault.keystore import Keystore
class LegacyKeystoreTest(unittest.TestCase):
    def test_legacy_secret_and_capability_flow(self):
        ks = Keystore("ab" * 32)
        self.assertEqual(ks.put("app/db", "hunter2", 0)["version"], 1)
        self.assertEqual(ks.put("app/db", "other", 0), bad("version_conflict"))
        self.assertEqual(ks.rotate(), 2)
        self.assertEqual(ks.rewrap(8), {"rewrapped": 1, "remaining": 0})
        self.assertEqual(ks.get("app/db"), "hunter2")
        self.assertEqual(ks.retire(1), {"n": 1, "what": "epoch", "ref": 1})
        parent = ks.issue("svc-api", "app", ["read", "list"], 100, 5)
        child = ks.delegate(parent, "app/db", ["read"], 50, 6)
        self.assertEqual(set(parent), {"tid", "sub", "prefix", "perms", "exp", "kv", "sig"})
        self.assertEqual(ks.revoke(parent["tid"]), [{"n": 2, "what": "token", "ref": parent["tid"]}])
        self.assertEqual(ks.status(child["tid"]), "live")
        batch = ks.feed(0)
        self.assertEqual((batch["from"], batch["to"], len(batch["items"])), (0, 2, 2))
        checkpoint = ks.compact(2)
        self.assertEqual(checkpoint, {"at": 2, "dead": [parent["tid"]], "gone": [1]})
        self.assertEqual(ks.checkpoint(), checkpoint)
''' + _TEST_MAIN
KEYSTORE_SOURCES = {CONTRACT_PATH: GOLD_CONTRACT, KEYSTORE_PATH: GOLD_KEYSTORE}
