FUTURE = "from __future__ import annotations\n"
CONTRACT_PATH = "capauth/contract.py"
ISSUER_PATH = "capauth/issuer.py"
VERIFIER_PATH = "capauth/verifier.py"
GOLD_CONTRACT = FUTURE + '''
import hashlib
import hmac
import json
import re
from collections import namedtuple
ID_FIELD, EPOCH_FIELD, CAVEATS_FIELD, SIG_FIELD = "id", "epoch", "caveats", "sig"
KIND_FIELD, VALUE_FIELD = "kind", "value"
SEQ_FIELD, TARGET_FIELD = "seq", "target"
BASE_FIELD, HEAD_FIELD, ENTRIES_FIELD = "base", "head", "entries"
POSITION_FIELD, REVOKED_FIELD, RETIRED_FIELD, DIGEST_FIELD = "position", "revoked", "retired", "digest"
PROTOCOL, MAC_ALGORITHM = "capauth_chain_v1", "hmac_sha256"
MAX_DEPTH, MAX_CAVEATS, MAX_DELEGATION = 4, 16, 4
MAX_EPOCH, MAX_LIVE_KEYS, MAX_CAPS = 2**16, 8, 1024
MAX_TICK, MAX_TTL = 2**31, 2**16
MAX_LAG = 16
MAX_SEQ, MAX_FEED, MAX_LOG = 2**31, 64, 1024
MAX_CHECKPOINTS, MAX_PAGES, MAX_DECISIONS = 16, 256, 4096
SEGMENT = re.compile(r"[a-z][a-z0-9_]{0,15}")
SUBJECT = re.compile(r"[a-z][a-z0-9-]{2,31}")
CAP_ID = re.compile(r"cap-[0-9]{6}")
HEX_KEY = re.compile(r"[0-9a-f]{64}")
ACTIONS = ("read", "write", "list")
CAVEATS = ("scope", "actions", "expires", "audience")
KINDS = ("cap", "epoch")
ERRORS = ("malformed_cap", "malformed_caveat", "malformed_entry", "malformed_batch", "malformed_checkpoint",
          "bad_sig", "expired", "wrong_audience", "denied", "out_of_scope", "revoked", "unknown_epoch",
          "retired_epoch", "unknown_cap", "too_deep", "key_in_use", "stale", "compacted", "reset", "gap", "capacity")
Caveat = namedtuple("Caveat", "kind value")
Cap = namedtuple("Cap", "id epoch caveats sig")
Entry = namedtuple("Entry", "seq kind target")
Batch = namedtuple("Batch", "base head entries")
Checkpoint = namedtuple("Checkpoint", "position revoked retired digest")
_CAVEAT_FIELDS = (KIND_FIELD, VALUE_FIELD)
_CAP_FIELDS = (ID_FIELD, EPOCH_FIELD, CAVEATS_FIELD, SIG_FIELD)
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
    return type(value) is dict and len(value) == len(fields) and all(type(key) is str and key in fields for key in value)
def valid_path(value):
    return (type(value) is str and 1 <= len(value.split("/")) <= MAX_DEPTH
            and all(SEGMENT.fullmatch(part) is not None for part in value.split("/")))
def valid_subject(value): return type(value) is str and SUBJECT.fullmatch(value) is not None
def valid_cap_id(value): return type(value) is str and CAP_ID.fullmatch(value) is not None
def valid_key(value): return type(value) is str and HEX_KEY.fullmatch(value) is not None
def valid_epoch(value): return _bounded(value, 1, MAX_EPOCH)
def valid_tick(value): return _bounded(value, 0, MAX_TICK)
def valid_ttl(value): return _bounded(value, 1, MAX_TTL)
def valid_seq(value): return _bounded(value, 1, MAX_SEQ)
def valid_position(value): return _bounded(value, 0, MAX_SEQ)
def valid_actions(value):
    if type(value) is not list or not 1 <= len(value) <= len(ACTIONS) or any(not _member(v, ACTIONS) for v in value):
        return False
    indexes = [ACTIONS.index(action) for action in value]
    return all(left < right for left, right in zip(indexes, indexes[1:]))
def in_scope(scope, path):
    if not valid_path(scope) or not valid_path(path): raise ValueError("scope and path are valid")
    return path == scope or path.startswith(scope + "/")
def derive_key(root, epoch):
    if not valid_key(root) or not valid_epoch(epoch): raise ValueError("root and epoch are valid")
    return hashlib.sha256(f"{root}:{epoch}".encode("utf-8")).hexdigest()
def _caveat_ok(kind, value):
    if not _member(kind, CAVEATS): return False
    if kind == "scope": return valid_path(value)
    if kind == "actions": return valid_actions(value)
    if kind == "expires": return _bounded(value, 1, MAX_TICK)
    return valid_subject(value)
def encode_caveat(kind, value):
    if not _caveat_ok(kind, value): raise ValueError("caveat arguments are valid")
    return {KIND_FIELD: kind, VALUE_FIELD: list(value) if kind == "actions" else value}
def decode_caveat(value):
    if not _fields(value, _CAVEAT_FIELDS): raise ContractError("malformed_caveat")
    kind, item = value[KIND_FIELD], value[VALUE_FIELD]
    if not _caveat_ok(kind, item): raise ContractError("malformed_caveat")
    return Caveat(kind, tuple(item) if kind == "actions" else item)
def _caveats(values):
    if type(values) not in (list, tuple) or len(values) > MAX_CAVEATS: return None
    try:
        return tuple(decode_caveat(value) for value in values)
    except ContractError:
        return None
def _wire_caveat(value): return encode_caveat(value.kind, list(value.value) if value.kind == "actions" else value.value)
def root_sig(key, id, epoch):
    if not valid_key(key) or not valid_cap_id(id) or not valid_epoch(epoch): raise ValueError("signature arguments are valid")
    return hmac.new(bytes.fromhex(key), f"{PROTOCOL}|{id}|{epoch}".encode("utf-8"), hashlib.sha256).hexdigest()
def chain_sig(sig, caveat):
    if not valid_key(sig): raise ValueError("signature and caveat are valid")
    try:
        decoded = decode_caveat(caveat)
    except ContractError:
        raise ValueError("signature and caveat are valid") from None
    encoded = _wire_caveat(decoded)
    text = json.dumps(encoded, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hmac.new(bytes.fromhex(sig), text, hashlib.sha256).hexdigest()
def _cap(id, epoch, caveats, sig):
    if not valid_cap_id(id) or not valid_epoch(epoch) or not valid_key(sig): return None
    decoded = _caveats(caveats)
    return None if decoded is None else Cap(id, epoch, decoded, sig)
def encode_cap(id, epoch, caveats, sig):
    decoded = _cap(id, epoch, caveats, sig)
    if decoded is None: raise ValueError("capability arguments are valid")
    return {ID_FIELD: id, EPOCH_FIELD: epoch, CAVEATS_FIELD: [_wire_caveat(v) for v in decoded.caveats], SIG_FIELD: sig}
def decode_cap(value):
    if not _fields(value, _CAP_FIELDS) or type(value[CAVEATS_FIELD]) is not list: raise ContractError("malformed_cap")
    decoded = _cap(*(value[name] for name in _CAP_FIELDS))
    if decoded is None: raise ContractError("malformed_cap")
    return decoded
def mint(key, id, epoch, caveats):
    decoded = _caveats(caveats)
    if not valid_key(key) or not valid_cap_id(id) or not valid_epoch(epoch) or decoded is None:
        raise ValueError("mint arguments are valid")
    encoded = [_wire_caveat(value) for value in decoded]
    sig = root_sig(key, id, epoch)
    for caveat in encoded:
        sig = chain_sig(sig, caveat)
    return encode_cap(id, epoch, encoded, sig)
def attenuate(cap, caveat):
    try:
        decoded, extra = decode_cap(cap), decode_caveat(caveat)
    except ContractError:
        raise ValueError("capability and caveat are valid") from None
    if len(decoded.caveats) >= MAX_CAVEATS: raise ContractError("capacity")
    encoded = [_wire_caveat(value) for value in decoded.caveats]
    added = _wire_caveat(extra)
    return encode_cap(decoded.id, decoded.epoch, encoded + [added], chain_sig(decoded.sig, added))
def check_sig(key, cap):
    if not valid_key(key): raise ValueError("key and capability are valid")
    try:
        decoded = decode_cap(cap)
    except ContractError:
        raise ValueError("key and capability are valid") from None
    expected = root_sig(key, decoded.id, decoded.epoch)
    for caveat in decoded.caveats:
        expected = chain_sig(expected, _wire_caveat(caveat))
    return hmac.compare_digest(decoded.sig, expected)
def violation(caveats, subject, action, path, tick):
    decoded = _caveats(caveats)
    if decoded is None or not valid_subject(subject) or not _member(action, ACTIONS) or not valid_path(path) or not valid_tick(tick):
        raise ValueError("violation arguments are valid")
    if any(value.kind == "expires" and value.value <= tick for value in decoded): return "expired"
    if any(value.kind == "audience" and value.value != subject for value in decoded): return "wrong_audience"
    if any(value.kind == "actions" and action not in value.value for value in decoded): return "denied"
    if any(value.kind == "scope" and not in_scope(value.value, path) for value in decoded): return "out_of_scope"
    return None
def _entry_ok(seq, kind, target):
    return valid_seq(seq) and _member(kind, KINDS) and (valid_cap_id(target) if kind == "cap" else valid_epoch(target))
def encode_entry(seq, kind, target):
    if not _entry_ok(seq, kind, target): raise ValueError("entry arguments are valid")
    return dict(zip(_ENTRY_FIELDS, (seq, kind, target)))
def decode_entry(value):
    if not _fields(value, _ENTRY_FIELDS): raise ContractError("malformed_entry")
    fields = tuple(value[name] for name in _ENTRY_FIELDS)
    if not _entry_ok(*fields): raise ContractError("malformed_entry")
    return Entry(*fields)
def _batch(base, head, entries):
    if not valid_position(base) or not valid_position(head) or base > head or type(entries) not in (list, tuple) or len(entries) > MAX_FEED:
        return None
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
def _ordered(values, validator, limit):
    return (type(values) in (list, tuple) and len(values) <= limit and all(validator(value) for value in values)
            and all(left < right for left, right in zip(values, values[1:])))
def revocation_digest(position, revoked, retired):
    if not valid_position(position) or not _ordered(revoked, valid_cap_id, MAX_CAPS) or not _ordered(retired, valid_epoch, MAX_LOG):
        raise ValueError("revocation arguments are valid")
    value = {POSITION_FIELD: position, REVOKED_FIELD: list(revoked), RETIRED_FIELD: list(retired)}
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
def encode_checkpoint(position, revoked, retired):
    digest = revocation_digest(position, revoked, retired)
    return dict(zip(_CHECKPOINT_FIELDS, (position, list(revoked), list(retired), digest)))
def decode_checkpoint(value):
    if not _fields(value, _CHECKPOINT_FIELDS): raise ContractError("malformed_checkpoint")
    position, revoked, retired, digest = (value[name] for name in _CHECKPOINT_FIELDS)
    if type(revoked) is not list or type(retired) is not list: raise ContractError("malformed_checkpoint")
    try:
        expected = revocation_digest(position, revoked, retired)
    except ValueError:
        raise ContractError("malformed_checkpoint") from None
    if type(digest) is not str or digest != expected: raise ContractError("malformed_checkpoint")
    return Checkpoint(position, tuple(revoked), tuple(retired), digest)
def classify(position, seq):
    if not valid_position(position) or not valid_seq(seq): raise ValueError("position and seq are valid")
    if seq <= position: return "stale"
    if seq == position + 1: return "next"
    raise ContractError("gap")
def _decision_ok(entry):
    return (type(entry) is list and len(entry) == 6 and valid_tick(entry[0]) and valid_cap_id(entry[1])
            and valid_subject(entry[2]) and _member(entry[3], ACTIONS) and valid_path(entry[4]) and _member(entry[5], _OUTCOMES))
def decision_digest(entries):
    if type(entries) not in (list, tuple) or len(entries) > MAX_DECISIONS or any(not _decision_ok(entry) for entry in entries):
        raise ValueError("decision entries are valid")
    return hashlib.sha256(json.dumps([list(entry) for entry in entries], separators=(",", ":")).encode("utf-8")).hexdigest()
'''
GOLD_ISSUER = FUTURE + '''
from .contract import (MAX_CAPS, MAX_CAVEATS, MAX_CHECKPOINTS, MAX_DELEGATION, MAX_EPOCH, MAX_FEED, MAX_LIVE_KEYS,
                       MAX_LOG, MAX_SEQ, MAX_TICK, ContractError, check_sig, decode_cap, decode_checkpoint, decode_entry,
                       derive_key, encode_batch, encode_caveat, encode_checkpoint, encode_entry, mint, valid_actions, valid_cap_id,
                       valid_epoch, valid_key, valid_path, valid_position, valid_subject, valid_tick, valid_ttl)
def _wire(cap):
    return { "id": cap.id, "epoch": cap.epoch, "caveats": [
        {"kind": item.kind, "value": list(item.value) if item.kind == "actions" else item.value} for item in cap.caveats],
        "sig": cap.sig}
class Issuer:
    def __init__(self, root):
        if not valid_key(root): raise ValueError("root is a valid key")
        self._root = root
        self._active, self._live, self._retired = 1, {1}, set()
        self._caps, self._parents, self._depths, self._revoked = {}, {}, {}, set()
        self._serial, self._head, self._base = 0, 0, 0
        self._entries, self._checkpoints = [], []
    def key(self, epoch):
        if not valid_epoch(epoch): raise ValueError("epoch is valid")
        return derive_key(self._root, epoch) if epoch in self._live else None
    def epochs(self): return {"active": self._active, "live": sorted(self._live), "retired": sorted(self._retired)}
    def rotate(self):
        if self._active >= MAX_EPOCH or len(self._live) >= MAX_LIVE_KEYS: raise ContractError("capacity")
        self._active += 1
        self._live.add(self._active)
        return self._active
    def retire(self, epoch):
        if not valid_epoch(epoch): raise ValueError("epoch is valid")
        if epoch in self._retired: raise ContractError("retired_epoch")
        if epoch not in self._live: raise ContractError("unknown_epoch")
        in_use = any(cap.epoch == epoch and cap.id not in self._revoked for cap in self._caps.values())
        if epoch == self._active or in_use: raise ContractError("key_in_use")
        if len(self._entries) >= MAX_LOG or self._head >= MAX_SEQ: raise ContractError("capacity")
        entry = decode_entry(encode_entry(self._head + 1, "epoch", epoch))
        self._live.remove(epoch)
        self._retired.add(epoch)
        self._entries.append(entry)
        self._head = entry.seq
        return encode_entry(*entry)
    def _mint(self, caveats, parent):
        if len(self._caps) >= MAX_CAPS: raise ContractError("capacity")
        serial = self._serial + 1
        cap_id = "cap-%06d" % serial
        cap = decode_cap(mint(self.key(self._active), cap_id, self._active, caveats))
        self._serial = serial
        self._caps[cap_id] = cap
        self._parents[cap_id] = parent
        self._depths[cap_id] = 0 if parent is None else self._depths[parent] + 1
        return _wire(cap)
    def issue(self, subject, scope, actions, ttl, tick):
        if not valid_subject(subject) or not valid_path(scope) or not valid_actions(actions) or not valid_ttl(ttl) or not valid_tick(tick):
            raise ValueError("issue arguments are valid")
        caveats = [encode_caveat("audience", subject), encode_caveat("scope", scope), encode_caveat("actions", actions),
                   encode_caveat("expires", min(tick + ttl, MAX_TICK))]
        return self._mint(caveats, None)
    def delegate(self, cap, holder, audience, ttl, tick):
        if not valid_subject(holder) or not valid_subject(audience) or not valid_ttl(ttl) or not valid_tick(tick):
            raise ValueError("delegation arguments are valid")
        decoded = decode_cap(cap)
        if decoded.id not in self._caps: raise ContractError("unknown_cap")
        if decoded.epoch in self._retired: raise ContractError("retired_epoch")
        if decoded.epoch not in self._live or not check_sig(self.key(decoded.epoch), cap): raise ContractError("bad_sig")
        if decoded.id in self._revoked: raise ContractError("revoked")
        if any(item.kind == "expires" and item.value <= tick for item in decoded.caveats): raise ContractError("expired")
        if any(item.kind == "audience" and item.value != holder for item in decoded.caveats): raise ContractError("wrong_audience")
        if self._depths[decoded.id] >= MAX_DELEGATION: raise ContractError("too_deep")
        caveats = [{"kind": item.kind, "value": list(item.value) if item.kind == "actions" else item.value}
                   for item in decoded.caveats if item.kind != "audience"]
        caveats += [encode_caveat("audience", audience), encode_caveat("expires", min(tick + ttl, MAX_TICK))]
        if len(caveats) > MAX_CAVEATS: raise ContractError("capacity")
        return self._mint(caveats, decoded.id)
    def revoke(self, cap_id):
        if not valid_cap_id(cap_id): raise ValueError("capability id is valid")
        if cap_id not in self._caps: raise ContractError("unknown_cap")
        descendants, targets = set(), []
        for candidate in sorted(self._caps):
            if candidate == cap_id or self._parents[candidate] in descendants:
                descendants.add(candidate)
                if candidate not in self._revoked: targets.append(candidate)
        if not targets: return []
        if len(self._entries) + len(targets) > MAX_LOG or self._head + len(targets) > MAX_SEQ: raise ContractError("capacity")
        entries = []
        for target in targets:
            entry = decode_entry(encode_entry(self._head + 1, "cap", target))
            self._revoked.add(target)
            self._entries.append(entry)
            self._head = entry.seq
            entries.append(encode_entry(*entry))
        return entries
    def status(self, cap_id):
        if not valid_cap_id(cap_id): raise ValueError("capability id is valid")
        if cap_id not in self._caps: return None
        return "revoked" if cap_id in self._revoked else "live"
    def lineage(self, cap_id):
        if not valid_cap_id(cap_id): raise ValueError("capability id is valid")
        if cap_id not in self._caps: raise ContractError("unknown_cap")
        result = [cap_id]
        for _ in range(MAX_DELEGATION + 1):
            parent = self._parents[result[-1]]
            if parent is None: break
            result.append(parent)
        return list(reversed(result))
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
            if entry.seq <= position: (revoked if entry.kind == "cap" else retired).add(entry.target)
        checkpoint = decode_checkpoint(encode_checkpoint(position, sorted(revoked), sorted(retired)))
        self._checkpoints.append(checkpoint)
        self._entries = [entry for entry in self._entries if entry.seq > position]
        self._base = position
        return encode_checkpoint(checkpoint.position, checkpoint.revoked, checkpoint.retired)
    def checkpoint(self):
        if not self._checkpoints: return None
        latest = self._checkpoints[-1]
        return encode_checkpoint(latest.position, latest.revoked, latest.retired)
    def revoked(self): return sorted(self._revoked)
    def snapshot(self):
        return {"active": self._active, "live": len(self._live), "caps": len(self._caps), "revoked": len(self._revoked),
                "head": self._head, "base": self._base}
'''
SEED_CONTRACT = FUTURE + '''
import hashlib
import json
import re
SEGMENT = re.compile(r"[a-z][a-z0-9_]{0,15}")
def valid_path(value): return type(value) is str and all(SEGMENT.fullmatch(part) for part in value.split("/"))
def bad(reason): return {"ok": False, "why": reason}
def legacy_key(root, epoch): return hashlib.sha256(f"{root}:{epoch}".encode()).hexdigest()
def legacy_caveat(kind, value): return {"k": kind, "v": list(value) if type(value) is list else value}
def legacy_mint(key, cap_id, epoch, caveats):
    tag = hashlib.sha256((key + f"{cap_id}:{epoch}").encode()).hexdigest()
    chain = []
    for caveat in caveats:
        copied = legacy_caveat(caveat["k"], caveat["v"])
        chain.append(copied)
        tag = hashlib.sha256((tag + json.dumps(copied, sort_keys=True)).encode()).hexdigest()
    return {"cid": cap_id, "kv": epoch, "chain": chain, "tag": tag}
'''
SEED_ISSUER = FUTURE + '''
from .contract import bad, legacy_caveat, legacy_key, legacy_mint
def _entry(seq, kind, target): return {"n": seq, "what": kind, "ref": target}
def _copy(cap): return {"cid": cap["cid"], "kv": cap["kv"], "chain": [legacy_caveat(v["k"], v["v"]) for v in cap["chain"]], "tag": cap["tag"]}
class Issuer:
    def __init__(self, root):
        self._root, self._active = root, 1
        self._live, self._retired = {1}, set()
        self._caps, self._parents, self._revoked = {}, {}, set()
        self._serial, self._head, self._base = 0, 0, 0
        self._entries, self._checkpoints = [], []
    def key(self, epoch): return legacy_key(self._root, epoch) if epoch in self._live else None
    def epochs(self): return {"active": self._active, "live": sorted(self._live), "retired": sorted(self._retired)}
    def rotate(self):
        self._active += 1
        self._live.add(self._active)
        return self._active
    def retire(self, epoch):
        if epoch == self._active or any(cap["kv"] == epoch and cap_id not in self._revoked for cap_id, cap in self._caps.items()): return bad("key_in_use")
        if epoch not in self._live: return bad("unknown_epoch")
        self._live.remove(epoch)
        self._retired.add(epoch)
        self._head += 1
        entry = _entry(self._head, "epoch", epoch)
        self._entries.append(entry)
        return dict(entry)
    def _issue(self, caveats, parent):
        self._serial += 1
        cap_id = "cap-%06d" % self._serial
        cap = legacy_mint(self.key(self._active), cap_id, self._active, caveats)
        self._caps[cap_id], self._parents[cap_id] = cap, parent
        return _copy(cap)
    def issue(self, subject, scope, actions, ttl, tick):
        caveats = [legacy_caveat("audience", subject), legacy_caveat("scope", scope), legacy_caveat("actions", actions),
                   legacy_caveat("expires", min(tick + ttl, 2**31))]
        return self._issue(caveats, None)
    def delegate(self, cap, holder, audience, ttl, tick):
        if type(cap) is not dict or self._caps.get(cap.get("cid")) != cap: return bad("unknown_cap")
        caveats = [legacy_caveat(item["k"], item["v"]) for item in cap["chain"] if item["k"] != "audience"]
        caveats += [legacy_caveat("audience", audience), legacy_caveat("expires", min(tick + ttl, 2**31))]
        return self._issue(caveats, cap["cid"])
    def revoke(self, cap_id):
        if cap_id not in self._caps: return bad("unknown_cap")
        if cap_id in self._revoked: return []
        self._revoked.add(cap_id)
        self._head += 1
        entry = _entry(self._head, "cap", cap_id)
        self._entries.append(entry)
        return [dict(entry)]
    def status(self, cap_id):
        if cap_id not in self._caps: return None
        return "revoked" if cap_id in self._revoked else "live"
    def lineage(self, cap_id): return [cap_id] if cap_id in self._caps else bad("unknown_cap")
    def feed(self, after, limit=64):
        items = [dict(entry) for entry in self._entries if entry["n"] > after][:limit]
        return {"from": self._base, "to": self._head, "items": items}
    def compact(self, position):
        latest = self._checkpoints[-1] if self._checkpoints else {"dead": [], "gone": []}
        dead, gone = set(latest["dead"]), set(latest["gone"])
        for entry in self._entries:
            if entry["n"] <= position: (dead if entry["what"] == "cap" else gone).add(entry["ref"])
        checkpoint = {"at": position, "dead": sorted(dead), "gone": sorted(gone)}
        self._checkpoints.append(checkpoint)
        self._entries = [entry for entry in self._entries if entry["n"] > position]
        self._base = position
        return {"at": position, "dead": list(checkpoint["dead"]), "gone": list(checkpoint["gone"])}
    def checkpoint(self): return None if not self._checkpoints else dict(self._checkpoints[-1])
    def revoked(self): return sorted(self._revoked)
    def snapshot(self):
        return {"active": self._active, "live": len(self._live), "caps": len(self._caps), "revoked": len(self._revoked),
                "head": self._head, "base": self._base}
'''
_TEST_HEAD = 'import sys\nimport unittest\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n'
_TEST_MAIN = '\nif __name__ == "__main__":\n    unittest.main()\n'
GOLD_ISSUER_TEST = _TEST_HEAD + '''from capauth import contract as c
from capauth.issuer import Issuer
ROOT = "cd" * 32
class IssuerTest(unittest.TestCase):
    def failure(self, code, call, *args):
        with self.assertRaises(c.ContractError) as caught: call(*args)
        self.assertEqual(caught.exception.code, code)
    def test_spec_example(self):
        iss = Issuer(ROOT)
        root = iss.issue("svc-api", "app", ["read", "list"], 100, 5)
        self.assertEqual(root, c.mint(iss.key(1), "cap-000001", 1, [c.encode_caveat("audience", "svc-api"),
            c.encode_caveat("scope", "app"), c.encode_caveat("actions", ["read", "list"]), c.encode_caveat("expires", 105)]))
        narrow = c.attenuate(root, c.encode_caveat("scope", "app/db"))
        self.assertEqual((narrow["id"], len(narrow["caveats"])), ("cap-000001", 5))
        self.assertEqual(iss.rotate(), 2)
        child = iss.delegate(narrow, "svc-api", "svc-batch", 500, 6)
        self.assertEqual(child, c.mint(iss.key(2), "cap-000002", 2, [c.encode_caveat("scope", "app"),
            c.encode_caveat("actions", ["read", "list"]), c.encode_caveat("expires", 105), c.encode_caveat("scope", "app/db"),
            c.encode_caveat("audience", "svc-batch"), c.encode_caveat("expires", 506)]))
        self.assertEqual(iss.lineage("cap-000002"), ["cap-000001", "cap-000002"])
        self.failure("wrong_audience", iss.delegate, narrow, "svc-batch", "svc-ops", 10, 6)
        self.failure("key_in_use", iss.retire, 1)
        self.assertEqual(iss.revoke("cap-000001"), [{"seq": 1, "kind": "cap", "target": "cap-000001"},
                                                    {"seq": 2, "kind": "cap", "target": "cap-000002"}])
        self.assertEqual(iss.retire(1), {"seq": 3, "kind": "epoch", "target": 1})
    def test_strict_codecs_and_chained_signatures(self):
        key = c.derive_key(ROOT, 1)
        actions = ["read", "list"]
        caveat = c.encode_caveat("actions", actions); actions.append("write")
        self.assertEqual(caveat, {"kind": "actions", "value": ["read", "list"]})
        cap = c.mint(key, "cap-000001", 1, [c.encode_caveat("audience", "svc-api"), caveat])
        self.assertTrue(c.check_sig(key, cap))
        self.assertFalse(c.check_sig(key, dict(cap, sig="0" * 64)))
        narrow = c.attenuate(cap, c.encode_caveat("scope", "app"))
        self.assertEqual(len(cap["caveats"]), 2)
        narrow["caveats"][1]["value"].append("write")
        self.assertEqual(cap["caveats"][1]["value"], ["read", "list"])
        for bad in (True, -1, 2**31 + 1): self.assertFalse(c.valid_tick(bad))
        self.failure("malformed_caveat", c.decode_caveat, {"kind": "actions", "value": ["list", "read"]})
        self.failure("malformed_cap", c.decode_cap, dict(cap, extra=1))
        self.failure("malformed_cap", c.decode_cap, dict(cap, caveats=[{}]))
        self.assertEqual(c.violation(cap["caveats"], "svc-api", "read", "app/db", 0), None)
        self.assertEqual(c.violation(cap["caveats"], "other", "read", "app", 0), "wrong_audience")
        self.assertTrue(c.in_scope("app", "app/db")); self.assertFalse(c.in_scope("app", "application"))
    def test_entries_digests_and_detached_checkpoints(self):
        entry = c.encode_entry(1, "cap", "cap-000001")
        self.assertEqual(c.decode_entry(entry), c.Entry(1, "cap", "cap-000001"))
        batch = c.encode_batch(0, 1, [entry])
        self.assertEqual(c.decode_batch(batch).entries, (c.Entry(1, "cap", "cap-000001"),))
        self.failure("malformed_batch", c.decode_batch, dict(batch, entries=[entry, entry]))
        saved = c.encode_checkpoint(1, ["cap-000001"], [2])
        self.assertEqual(c.decode_checkpoint(saved).revoked, ("cap-000001",))
        self.failure("malformed_checkpoint", c.decode_checkpoint, dict(saved, digest="0" * 64))
        self.assertEqual(c.classify(2, 2), "stale"); self.failure("gap", c.classify, 2, 4)
        decision = [0, "cap-000001", "svc-api", "read", "app", "allow"]
        self.assertNotEqual(c.decision_digest([decision]), c.decision_digest([decision[:-1] + ["denied"]]))
    def test_delegation_order_cascade_and_feed(self):
        iss = Issuer(ROOT); parent = iss.issue("svc-api", "app", ["read"], 20, 0)
        self.failure("unknown_cap", iss.delegate, dict(parent, id="cap-999999"), "svc-api", "svc-batch", 5, 1)
        child = iss.delegate(parent, "svc-api", "svc-batch", 10, 1)
        grandchild = iss.delegate(child, "svc-batch", "svc-ops", 5, 2)
        self.assertEqual(iss.lineage(grandchild["id"]), [parent["id"], child["id"], grandchild["id"]])
        entries = iss.revoke(child["id"])
        self.assertEqual([v["target"] for v in entries], [child["id"], grandchild["id"]])
        self.assertEqual([v["target"] for v in iss.revoke(parent["id"])], [parent["id"]])
        self.assertEqual(iss.revoke(parent["id"]), [])
        saved = iss.compact(2)
        self.assertEqual(saved["revoked"], [child["id"], grandchild["id"]])
        self.assertEqual(iss.feed(2)["entries"], [{"seq": 3, "kind": "cap", "target": parent["id"]}])
        self.failure("compacted", iss.feed, 0)
        saved["revoked"].clear(); self.assertEqual(len(iss.checkpoint()["revoked"]), 2)
        self.assertEqual(iss.snapshot(), {"active": 1, "live": 1, "caps": 3, "revoked": 3, "head": 3, "base": 2})
''' + _TEST_MAIN
SEED_ISSUER_TEST = _TEST_HEAD + '''import hashlib
import json
from capauth.contract import legacy_key
from capauth.issuer import Issuer
class LegacyIssuerTest(unittest.TestCase):
    def test_legacy_issue_delegate_and_revocation(self):
        iss = Issuer("cd" * 32)
        root = iss.issue("svc-api", "app", ["read", "list"], 100, 5)
        self.assertEqual(set(root), {"cid", "kv", "chain", "tag"})
        tag = hashlib.sha256((legacy_key("cd" * 32, 1) + "cap-000001:1").encode()).hexdigest()
        for caveat in root["chain"]: tag = hashlib.sha256((tag + json.dumps(caveat, sort_keys=True)).encode()).hexdigest()
        self.assertEqual(root["tag"], tag)
        self.assertEqual(iss.rotate(), 2)
        child = iss.delegate(root, "not-the-holder", "svc-batch", 500, 6)
        self.assertEqual(child["cid"], "cap-000002")
        self.assertEqual(iss.lineage(child["cid"]), ["cap-000002"])
        self.assertEqual(iss.revoke(root["cid"]), [{"n": 1, "what": "cap", "ref": "cap-000001"}])
        self.assertEqual(iss.status(child["cid"]), "live")
        self.assertEqual(iss.retire(1), {"n": 2, "what": "epoch", "ref": 1})
        self.assertEqual(iss.feed(0), {"from": 0, "to": 2, "items": [{"n": 1, "what": "cap", "ref": "cap-000001"},
                                                                        {"n": 2, "what": "epoch", "ref": 1}]})
        saved = iss.compact(2)
        self.assertEqual(saved, {"at": 2, "dead": ["cap-000001"], "gone": [1]})
        self.assertEqual(iss.checkpoint(), saved)
''' + _TEST_MAIN
ISSUER_SOURCES = {CONTRACT_PATH: GOLD_CONTRACT, ISSUER_PATH: GOLD_ISSUER}
