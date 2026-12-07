from __future__ import annotations

from . import suite_capauth_data as data

NAME = "capauth-delegation-attenuation"
WIRE = {"id_field": "id", "epoch_field": "epoch", "caveats_field": "caveats", "sig_field": "sig",
        "kind_field": "kind", "value_field": "value", "entries_field": "entries", "protocol": "capauth_chain_v1"}
ISSUER_TEST = "tests/test_issuer.py"
VERIFIER_TEST = "tests/test_verifier.py"
GOLD_WIRE = data.FUTURE + '''
from .contract import (MAX_DECISIONS, MAX_FEED, MAX_LAG, MAX_LIVE_KEYS, MAX_PAGES, ACTIONS, ContractError,
                       check_sig, classify, decision_digest, decode_batch, decode_cap, decode_checkpoint,
                       decode_entry, valid_key, valid_path, valid_subject, valid_tick, violation)
def _decode_cap(value): return decode_cap(value)
def _decode_entry(value): return decode_entry(value)
def _decode_batch(value): return decode_batch(value)
def _decode_checkpoint(value): return decode_checkpoint(value)
def _classify(position, seq): return classify(position, seq)
def _check_sig(key, cap):
    caveats = [{"kind": item.kind, "value": list(item.value) if item.kind == "actions" else item.value} for item in cap.caveats]
    return check_sig(key, {"id": cap.id, "epoch": cap.epoch, "caveats": caveats, "sig": cap.sig})
def _valid_key(value): return valid_key(value)
def _valid_path(value): return valid_path(value)
def _valid_subject(value): return valid_subject(value)
def _valid_tick(value): return valid_tick(value)
def _violation(caveats, subject, action, path, tick):
    wire = [{"kind": item.kind, "value": list(item.value) if item.kind == "actions" else item.value} for item in caveats]
    return violation(wire, subject, action, path, tick)
def _decision_digest(entries): return decision_digest(entries)
'''
GOLD_LOGIC = '''
def _stage(verifier):
    return [verifier._position, set(verifier._revoked), set(verifier._retired)]
def _apply(staged, entry):
    position, revoked, retired = staged
    if _classify(position, entry.seq) == "stale":
        return False
    if entry.kind == "cap":
        revoked.add(entry.target)
    else:
        retired.add(entry.target)
    staged[0] = entry.seq
    return True
class Verifier:
    def __init__(self, source, max_lag=MAX_LAG):
        if type(max_lag) is not int or not 0 <= max_lag <= MAX_LAG:
            raise ValueError("max_lag is an int in range")
        self._source, self._max_lag = source, max_lag
        self._position = self._generation = 0
        self._revoked, self._retired, self._keys = set(), set(), {}
        self._decisions, self._synced = [], None
    def apply(self, entry):
        decoded = _decode_entry(entry)
        staged = _stage(self)
        changed = _apply(staged, decoded)
        if changed:
            self._position = staged[0]
            if decoded.kind == "cap":
                self._revoked.add(decoded.target)
            else:
                self._retired.add(decoded.target)
                self._keys.pop(decoded.target, None)
        return changed
    def _page(self, staged):
        decoded = _decode_batch(self._source.feed(staged[0], MAX_FEED))
        if decoded.head < staged[0]:
            raise ContractError("reset")
        for entry in decoded.entries:
            _apply(staged, entry)
        return decoded.head
    def _rebuild(self):
        saved = self._source.checkpoint()
        decoded = _decode_checkpoint(saved) if saved is not None else None
        return [0, set(), set()] if decoded is None else [decoded.position, set(decoded.revoked), set(decoded.retired)]
    def sync(self, tick):
        if not _valid_tick(tick) or self._synced is not None and tick < self._synced:
            raise ValueError("tick is valid and monotonic")
        staged = _stage(self)
        rebuilt = False
        for _ in range(MAX_PAGES):
            try:
                head = self._page(staged)
            except ContractError as caught:
                if caught.code not in ("compacted", "reset") or rebuilt:
                    raise
                staged = self._rebuild()
                rebuilt = True
                continue
            if staged[0] == head:
                self._position, self._revoked, self._retired = staged
                self._generation += int(rebuilt)
                self._synced = tick
                for epoch in tuple(self._keys):
                    if epoch in self._retired:
                        del self._keys[epoch]
                return {"position": self._position, "generation": self._generation, "rebuilt": rebuilt}
        raise ContractError("capacity")
    def _outcome(self, cap, subject, action, path, tick):
        if self._synced is None or tick > self._synced + self._max_lag:
            return "stale"
        if cap.epoch in self._retired:
            return "retired_epoch"
        key = self._keys.get(cap.epoch)
        if key is None:
            key = self._source.key(cap.epoch)
            if not _valid_key(key):
                return "unknown_epoch"
            if len(self._keys) == MAX_LIVE_KEYS:
                del self._keys[min(self._keys)]
            self._keys[cap.epoch] = key
        if not _check_sig(key, cap):
            return "bad_sig"
        if cap.id in self._revoked:
            return "revoked"
        return _violation(cap.caveats, subject, action, path, tick) or "allow"
    def authorize(self, cap, subject, action, path, tick):
        if not _valid_subject(subject):
            raise ValueError("subject is valid")
        if type(action) is not str or action not in ACTIONS:
            raise ValueError("action is an action")
        if not _valid_path(path) or not _valid_tick(tick):
            raise ValueError("path and tick are valid")
        decoded = _decode_cap(cap)
        if len(self._decisions) == MAX_DECISIONS:
            raise ContractError("capacity")
        outcome = self._outcome(decoded, subject, action, path, tick)
        self._decisions.append([tick, decoded.id, subject, action, path, outcome])
        if outcome != "allow":
            raise ContractError(outcome)
        return {"id": decoded.id, "subject": subject, "epoch": decoded.epoch, "caveats": len(decoded.caveats)}
    def decisions(self): return [list(entry) for entry in self._decisions]
    def audit_digest(self): return _decision_digest(self._decisions)
    def revoked(self): return sorted(self._revoked)
    def retired(self): return sorted(self._retired)
    def position(self): return self._position
    def snapshot(self):
        return {"position": self._position, "generation": self._generation, "revoked": len(self._revoked),
                "retired": len(self._retired), "keys": len(self._keys), "decisions": len(self._decisions), "synced": self._synced}
'''
SEED_WIRE = data.FUTURE + '''
import hashlib
import json
import re
from collections import namedtuple
MAX_FEED, MAX_PAGES, MAX_LIVE_KEYS, MAX_LAG = 64, 256, 8, 16
MAX_DECISIONS, MAX_EPOCH, MAX_SEQ, MAX_TICK = 4096, 2**16, 2**31, 2**31
MAX_CAPS, MAX_LOG, MAX_CAVEATS = 1024, 1024, 16
ACTIONS = ("read", "write", "list")
CAVEATS = ("scope", "actions", "expires", "audience")
Caveat = namedtuple("Caveat", "kind value"); Cap = namedtuple("Cap", "id epoch caveats sig")
Entry = namedtuple("Entry", "seq kind target"); Batch = namedtuple("Batch", "base head entries")
Checkpoint = namedtuple("Checkpoint", "position revoked retired digest")
SEGMENT = re.compile(r"[a-z][a-z0-9_]{0,15}")
SUBJECT = re.compile(r"[a-z][a-z0-9-]{2,31}")
CAP_ID = re.compile(r"cap-[0-9]{6}")
HEX_KEY = re.compile(r"[0-9a-f]{64}")
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def _bounded(value, low, high): return type(value) is int and low <= value <= high
def _valid_path(value):
    return (type(value) is str and 1 <= len(value.split("/")) <= 4 and all(SEGMENT.fullmatch(part) is not None for part in value.split("/")))
def _valid_subject(value): return type(value) is str and SUBJECT.fullmatch(value) is not None
def _valid_tick(value): return _bounded(value, 0, MAX_TICK)
def _valid_key(value): return type(value) is str and HEX_KEY.fullmatch(value) is not None
def _valid_actions(value):
    return (type(value) is list and 1 <= len(value) <= 3 and all(type(item) is str and item in ACTIONS for item in value)
            and len(set(value)) == len(value) and value == sorted(value, key=ACTIONS.index))
def _decode_caveat(value):
    if type(value) is not dict or set(value) != {"k", "v"} or value["k"] not in CAVEATS:
        raise ContractError("malformed_caveat")
    kind, raw = value["k"], value["v"]
    valid = (type(kind) is str and ((_valid_path(raw) if kind == "scope" else _valid_actions(raw))
             if kind in ("scope", "actions") else (_bounded(raw, 1, MAX_TICK) if kind == "expires" else _valid_subject(raw))))
    if not valid:
        raise ContractError("malformed_caveat")
    return Caveat(kind, tuple(raw) if kind == "actions" else raw)
def _decode_cap(value):
    if type(value) is not dict or set(value) != {"cid", "kv", "chain", "tag"}:
        raise ContractError("malformed_cap")
    chain = value["chain"]
    valid = (type(value["cid"]) is str and CAP_ID.fullmatch(value["cid"]) is not None
             and _bounded(value["kv"], 1, MAX_EPOCH) and type(chain) is list and len(chain) <= MAX_CAVEATS
             and _valid_key(value["tag"]))
    if not valid:
        raise ContractError("malformed_cap")
    try:
        caveats = tuple(_decode_caveat(item) for item in chain)
    except ContractError:
        raise ContractError("malformed_cap") from None
    return Cap(value["cid"], value["kv"], caveats, value["tag"])
def _check_sig(key, cap):
    tag = hashlib.sha256((key + f"{cap.id}:{cap.epoch}").encode()).hexdigest()
    for caveat in cap.caveats:
        raw = {"k": caveat.kind, "v": list(caveat.value) if caveat.kind == "actions" else caveat.value}
        tag = hashlib.sha256((tag + json.dumps(raw, sort_keys=True)).encode()).hexdigest()
    return cap.sig == tag
def _decode_entry(value):
    if type(value) is not dict or set(value) != {"n", "what", "ref"}:
        raise ContractError("malformed_entry")
    seq, kind, target = value["n"], value["what"], value["ref"]
    valid = (_bounded(seq, 1, MAX_SEQ) and kind in ("cap", "epoch")
             and ((type(target) is str and CAP_ID.fullmatch(target) is not None) if kind == "cap"
                  else _bounded(target, 1, MAX_EPOCH)))
    if not valid:
        raise ContractError("malformed_entry")
    return Entry(seq, kind, target)
def _decode_batch(value):
    if type(value) is not dict or set(value) != {"from", "to", "items"}:
        raise ContractError("malformed_batch")
    base, head, items = value["from"], value["to"], value["items"]
    if not _bounded(base, 0, MAX_SEQ) or not _bounded(head, base, MAX_SEQ) or type(items) is not list:
        raise ContractError("malformed_batch")
    if len(items) > MAX_FEED:
        raise ContractError("malformed_batch")
    try:
        entries = tuple(_decode_entry(item) for item in items)
    except ContractError:
        raise ContractError("malformed_batch") from None
    seqs = [entry.seq for entry in entries]
    if any(right != left + 1 for left, right in zip(seqs, seqs[1:])):
        raise ContractError("malformed_batch")
    if seqs and (seqs[0] <= base or seqs[-1] > head):
        raise ContractError("malformed_batch")
    return Batch(base, head, entries)
def _decode_checkpoint(value):
    if type(value) is not dict or set(value) != {"at", "dead", "gone"}:
        raise ContractError("malformed_checkpoint")
    position, revoked, retired = value["at"], value["dead"], value["gone"]
    valid = (_bounded(position, 0, MAX_SEQ) and type(revoked) is list and len(revoked) <= MAX_CAPS
             and all(type(item) is str and CAP_ID.fullmatch(item) is not None for item in revoked)
             and revoked == sorted(set(revoked)) and type(retired) is list and len(retired) <= MAX_LOG
             and all(_bounded(item, 1, MAX_EPOCH) for item in retired) and retired == sorted(set(retired)))
    if not valid:
        raise ContractError("malformed_checkpoint")
    return Checkpoint(position, tuple(revoked), tuple(retired), None)
def _classify(position, seq):
    if seq <= position:
        return "stale"
    if seq == position + 1:
        return "next"
    raise ContractError("gap")
def _in_scope(scope, path): return path == scope or path.startswith(scope + "/")
def _violation(caveats, subject, action, path, tick):
    if any(caveat.kind == "expires" and caveat.value <= tick for caveat in caveats):
        return "expired"
    if any(caveat.kind == "audience" and caveat.value != subject for caveat in caveats):
        return "wrong_audience"
    if any(caveat.kind == "actions" and action not in caveat.value for caveat in caveats):
        return "denied"
    if any(caveat.kind == "scope" and not _in_scope(caveat.value, path) for caveat in caveats):
        return "out_of_scope"
    return None
def _decision_digest(entries): return hashlib.sha256(json.dumps([list(entry) for entry in entries], separators=(",", ":")).encode()).hexdigest()
'''
SEED_LOGIC = '''
class Verifier:
    def __init__(self, source, max_lag=MAX_LAG):
        if type(max_lag) is not int or not 0 <= max_lag <= MAX_LAG:
            raise ValueError("max_lag is an int in range")
        self._source, self._max_lag = source, max_lag
        self._position = self._generation = 0
        self._revoked, self._retired, self._keys = set(), set(), {}
        self._decisions, self._synced = [], None
    def apply(self, entry):
        decoded = _decode_entry(entry)
        if decoded.seq <= self._position:
            return False
        if decoded.seq != self._position + 1:
            raise ContractError("gap")
        if decoded.kind == "cap":
            self._revoked.add(decoded.target)
        else:
            self._retired.add(decoded.target)
        self._position = decoded.seq
        return True
    def sync(self, tick):
        if not _valid_tick(tick):
            raise ValueError("tick is valid")
        rebuilt = False
        for _ in range(MAX_PAGES):
            try:
                decoded = _decode_batch(self._source.feed(self._position, MAX_FEED))
            except ContractError as caught:
                if caught.code != "compacted" or rebuilt:
                    raise
                saved = self._source.checkpoint()
                checkpoint = _decode_checkpoint(saved) if saved is not None else None
                self._position = 0 if checkpoint is None else checkpoint.position
                self._revoked = set() if checkpoint is None else set(checkpoint.revoked)
                self._retired = set() if checkpoint is None else set(checkpoint.retired)
                self._generation += 1; rebuilt = True
                continue
            for entry in decoded.entries:
                self.apply({"n": entry.seq, "what": entry.kind, "ref": entry.target})
            if self._position == decoded.head:
                self._synced = tick
                return {"position": self._position, "generation": self._generation, "rebuilt": rebuilt}
        raise ContractError("capacity")
    def authorize(self, cap, subject, action, path, tick):
        if not _valid_subject(subject) or type(action) is not str or action not in ACTIONS:
            raise ValueError("subject and action are valid")
        if not _valid_path(path) or not _valid_tick(tick):
            raise ValueError("path and tick are valid")
        decoded = _decode_cap(cap)
        if len(self._decisions) == MAX_DECISIONS:
            raise ContractError("capacity")
        outcome = "allow"
        if self._synced is None or tick > self._synced + self._max_lag:
            outcome = "stale"
        elif decoded.epoch in self._retired:
            outcome = "retired_epoch"
        else:
            key = self._keys.get(decoded.epoch)
            if key is None:
                key = self._source.key(decoded.epoch)
                if _valid_key(key):
                    self._keys[decoded.epoch] = key
            if not _valid_key(key):
                outcome = "unknown_epoch"
            elif not _check_sig(key, decoded):
                outcome = "bad_sig"
            elif decoded.id in self._revoked:
                outcome = "revoked"
            else:
                outcome = _violation(decoded.caveats, subject, action, path, tick) or "allow"
        self._decisions.append([tick, decoded.id, subject, action, path, outcome])
        if outcome != "allow":
            raise ContractError(outcome)
        return {"id": decoded.id, "subject": subject, "epoch": decoded.epoch, "caveats": len(decoded.caveats)}
    def decisions(self): return [list(entry) for entry in self._decisions]
    def audit_digest(self): return _decision_digest(self._decisions)
    def revoked(self): return sorted(self._revoked)
    def retired(self): return sorted(self._retired)
    def position(self): return self._position
    def snapshot(self):
        return {"position": self._position, "generation": self._generation, "revoked": len(self._revoked),
                "retired": len(self._retired), "keys": len(self._keys), "decisions": len(self._decisions), "synced": self._synced}
'''
VERIFIER_SOURCES = {data.VERIFIER_PATH: GOLD_WIRE + GOLD_LOGIC}
PRIVATE_WIRE_VERIFIER = {data.VERIFIER_PATH: SEED_WIRE + GOLD_LOGIC}
ROLE_PATHS = {"issuer": (data.ISSUER_PATH, data.CONTRACT_PATH, ISSUER_TEST),
              "verifier": (data.VERIFIER_PATH, VERIFIER_TEST)}
UNITS = {"issuer": "test_issuer.py", "verifier": "test_verifier.py"}
PROBE = '''import sys
sys.path.insert(0, ".")
try:
    from capauth.contract import attenuate, encode_caveat
    from capauth.issuer import Issuer
    from capauth.verifier import Verifier
    iss = Issuer("cd" * 32)
    root = iss.issue("svc-api", "app", ["read", "list"], 100, 5)
    narrow = attenuate(root, encode_caveat("scope", "app/db"))
    assert iss.rotate() == 2
    child = iss.delegate(narrow, "svc-api", "svc-batch", 500, 6)
    gate = Verifier(iss, 4)
    assert gate.sync(6) == {"position": 0, "generation": 0, "rebuilt": False}
    assert gate.authorize(child, "svc-batch", "read", "app/db/main", 7) == {"id": "cap-000002", "subject": "svc-batch", "epoch": 2, "caveats": 6}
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
GOLD_VERIFIER_TEST = _TEST_HEAD + '''from capauth.contract import (ContractError, attenuate, decision_digest, derive_key, encode_batch,
                              encode_caveat, encode_checkpoint, encode_entry, mint)
from capauth.issuer import Issuer
from capauth.verifier import Verifier
class FakeSource:
    def __init__(self, pages=(), saved=None, keys=None):
        self.pages = list(pages)
        self.saved = saved
        self.keys = {} if keys is None else keys
        self.feeds = []
        self.checkpoints = 0
    def feed(self, after, limit):
        self.feeds.append((after, limit))
        if not self.pages:
            return encode_batch(after, after, [])
        page = self.pages.pop(0)
        if isinstance(page, Exception):
            raise page
        return page
    def checkpoint(self):
        self.checkpoints += 1
        if isinstance(self.saved, Exception):
            raise self.saved
        return self.saved
    def key(self, epoch):
        value = self.keys.get(epoch)
        if isinstance(value, Exception):
            raise value
        return value
def expect(test, code, call, *args):
    with test.assertRaises(ContractError) as caught:
        call(*args)
    test.assertEqual(caught.exception.code, code)
class VerifierTest(unittest.TestCase):
    def test_spec_example_and_revocation_handoff(self):
        iss = Issuer("cd" * 32); root = iss.issue("svc-api", "app", ["read", "list"], 100, 5)
        narrow = attenuate(root, encode_caveat("scope", "app/db")); self.assertEqual((narrow["id"], len(narrow["caveats"])), ("cap-000001", 5))
        self.assertEqual(iss.rotate(), 2); child = iss.delegate(narrow, "svc-api", "svc-batch", 500, 6)
        gate = Verifier(iss, 4)
        self.assertEqual(gate.sync(6), {"position": 0, "generation": 0, "rebuilt": False})
        self.assertEqual(gate.authorize(child, "svc-batch", "read", "app/db/main", 7),
                         {"id": "cap-000002", "subject": "svc-batch", "epoch": 2, "caveats": 6})
        expect(self, "wrong_audience", gate.authorize, child, "svc-api", "read", "app/db/main", 7)
        expect(self, "denied", gate.authorize, child, "svc-batch", "write", "app/db/main", 7)
        expect(self, "out_of_scope", gate.authorize, child, "svc-batch", "read", "app/cache", 7)
        widened = attenuate(child, encode_caveat("actions", ["read", "write"]))
        expect(self, "denied", gate.authorize, widened, "svc-batch", "write", "app/db/main", 7)
        broken = dict(child, caveats=child["caveats"][:-1])
        expect(self, "bad_sig", gate.authorize, broken, "svc-batch", "read", "app/db/main", 7)
        self.assertEqual(iss.revoke("cap-000001"), [encode_entry(1, "cap", "cap-000001"), encode_entry(2, "cap", "cap-000002")])
        self.assertEqual(iss.retire(1), encode_entry(3, "epoch", 1))
        self.assertEqual(gate.authorize(child, "svc-batch", "read", "app/db/main", 8)["id"], "cap-000002")
        self.assertEqual(gate.sync(8), {"position": 3, "generation": 0, "rebuilt": False})
        expect(self, "revoked", gate.authorize, child, "svc-batch", "read", "app/db/main", 8)
        expect(self, "retired_epoch", gate.authorize, root, "svc-api", "read", "app", 8)
        expect(self, "stale", gate.authorize, child, "svc-batch", "read", "app/db/main", 13)
        self.assertEqual(gate.revoked(), ["cap-000001", "cap-000002"])
        self.assertEqual(gate.retired(), [1])
    def test_validation_and_authorize_check_order(self):
        iss = Issuer("cd" * 32); cap = iss.issue("svc-api", "app", ["read"], 100, 0)
        for lag in (True, -1, 17):
            with self.assertRaises(ValueError):
                Verifier(iss, lag)
        stale = Verifier(iss)
        expect(self, "malformed_cap", stale.authorize, {}, "svc-api", "read", "app", 0)
        expect(self, "stale", stale.authorize, cap, "svc-api", "read", "app", 0)
        for args in (("x", "read", "app", 0), ("svc-api", "delete", "app", 0), ("svc-api", "read", "/app", 0), ("svc-api", "read", "app", True)):
            with self.assertRaises(ValueError):
                stale.authorize(cap, *args)
        unknown = Verifier(FakeSource())
        unknown.sync(0)
        expect(self, "unknown_epoch", unknown.authorize, dict(cap, epoch=2), "svc-api", "read", "app", 0)
        revoked = encode_entry(1, "cap", cap["id"])
        source = FakeSource([encode_batch(0, 1, [revoked])], keys={1: iss.key(1)})
        gate = Verifier(source)
        gate.sync(0)
        expect(self, "bad_sig", gate.authorize, dict(cap, sig="00" * 32), "svc-ops", "write", "other", 0)
        expect(self, "revoked", gate.authorize, cap, "svc-ops", "write", "other", 0)
        retired = FakeSource([encode_batch(0, 2, [revoked, encode_entry(2, "epoch", 1)])])
        gate = Verifier(retired)
        gate.sync(0)
        expect(self, "retired_epoch", gate.authorize, dict(cap, sig="00" * 32), "svc-ops", "write", "other", 0)
        self.assertEqual([row[-1] for row in gate.decisions()], ["retired_epoch"])
    def test_atomic_sync_on_source_and_malformed_pages(self):
        entry = encode_entry(1, "cap", "cap-000001")
        for bad in (RuntimeError("injected"), ContractError("gap"), {"base": 0, "head": 1, "entries": [{}]}):
            source = FakeSource([encode_batch(0, 2, [entry]), bad])
            gate = Verifier(source)
            with self.assertRaises(type(bad) if isinstance(bad, Exception) else ContractError):
                gate.sync(0)
            self.assertEqual(gate.snapshot(), {"position": 0, "generation": 0, "revoked": 0, "retired": 0,
                                               "keys": 0, "decisions": 0, "synced": None})
        source = FakeSource([encode_batch(0, 0, []), encode_batch(0, 1, [entry])])
        gate = Verifier(source)
        gate.apply(entry)
        self.assertEqual(gate.sync(0), {"position": 1, "generation": 1, "rebuilt": True})
        second = FakeSource([ContractError("compacted"), ContractError("reset")], encode_checkpoint(0, [], []))
        expect(self, "reset", Verifier(second).sync, 0)
        self.assertEqual(Verifier(second).snapshot()["position"], 0)
    def test_compacted_rebuild_and_apply(self):
        iss = Issuer("cd" * 32); first = iss.issue("svc-api", "app", ["read"], 100, 0); second = iss.issue("svc-api", "app", ["read"], 100, 0)
        iss.revoke(first["id"]); saved = iss.compact(1); iss.revoke(second["id"])
        gate = Verifier(iss)
        self.assertEqual(gate.sync(0), {"position": 2, "generation": 1, "rebuilt": True})
        self.assertEqual(gate.revoked(), [first["id"], second["id"]])
        self.assertEqual(gate.position(), 2)
        self.assertFalse(gate.apply(encode_entry(1, "cap", first["id"])))
        expect(self, "gap", gate.apply, encode_entry(4, "cap", "cap-000003"))
        self.assertTrue(gate.apply(encode_entry(3, "epoch", 1)))
        self.assertEqual(gate.retired(), [1])
        self.assertEqual(saved["position"], 1)
    def test_key_cache_bound_and_source_exception(self):
        root = "ab" * 32; keys = {epoch: derive_key(root, epoch) for epoch in range(1, 10)}
        source = FakeSource(keys=keys); gate = Verifier(source); gate.sync(0)
        for epoch in range(1, 10):
            cap = mint(keys[epoch], "cap-%06d" % epoch, epoch,
                       [encode_caveat("audience", "svc-api"), encode_caveat("expires", 100)])
            self.assertEqual(gate.authorize(cap, "svc-api", "read", "app", 0)["epoch"], epoch)
            self.assertLessEqual(gate.snapshot()["keys"], 8)
        self.assertEqual(gate.snapshot()["keys"], 8)
        failing = FakeSource(keys={1: RuntimeError("injected")}); gate = Verifier(failing); gate.sync(0)
        cap = mint(derive_key(root, 1), "cap-000001", 1, [encode_caveat("audience", "svc-api")])
        with self.assertRaises(RuntimeError):
            gate.authorize(cap, "svc-api", "read", "app", 0)
        self.assertEqual(gate.decisions(), [])
        self.assertEqual(gate.snapshot()["keys"], 0)
    def test_staleness_and_detached_results(self):
        iss = Issuer("cd" * 32); cap = iss.issue("svc-api", "app", ["read"], 100, 0)
        gate = Verifier(iss, 0)
        gate.sync(0)
        self.assertEqual(gate.authorize(cap, "svc-api", "read", "app", 0)["id"], cap["id"])
        expect(self, "stale", gate.authorize, cap, "svc-api", "read", "app", 1)
        decisions = gate.decisions()
        self.assertEqual(decisions, [[0, cap["id"], "svc-api", "read", "app", "allow"],
                                     [1, cap["id"], "svc-api", "read", "app", "stale"]])
        self.assertEqual(gate.audit_digest(), decision_digest(decisions))
        decisions[0][-1] = "changed"
        self.assertEqual(gate.decisions()[0][-1], "allow")
        revoked = gate.revoked()
        revoked.append("cap-999999")
        retired = gate.retired()
        retired.append(9)
        self.assertEqual((gate.revoked(), gate.retired()), ([], []))
''' + _TEST_MAIN
SEED_VERIFIER_TEST = _TEST_HEAD + '''from capauth.verifier import Verifier
def legacy_cap(seq=1, epoch=1, caveats=None):
    import hashlib
    import json
    key = "ab" * 32
    chain = caveats if caveats is not None else [{"k": "audience", "v": "svc-api"}, {"k": "scope", "v": "app"},
                                                     {"k": "actions", "v": ["read", "list"]}, {"k": "expires", "v": 100}]
    value = {"cid": "cap-%06d" % seq, "kv": epoch, "chain": [dict(item) for item in chain]}
    tag = hashlib.sha256((key + f"{value['cid']}:{epoch}").encode()).hexdigest()
    for caveat in value["chain"]:
        tag = hashlib.sha256((tag + json.dumps(caveat, sort_keys=True)).encode()).hexdigest()
    value["tag"] = tag
    return value
class LegacySource:
    def __init__(self, entries=(), key="ab" * 32):
        self.entries = list(entries)
        self.key_value = key
        self.saved = None
        self.feeds = []
    def key(self, epoch):
        return self.key_value if epoch == 1 else None
    def feed(self, after, limit):
        self.feeds.append((after, limit))
        items = [dict(item) for item in self.entries if item["n"] > after][:limit]
        head = self.entries[-1]["n"] if self.entries else 0
        return {"from": 0, "to": head, "items": items}
    def checkpoint(self):
        return self.saved
def expect(test, code, call, *args):
    from capauth.verifier import ContractError
    with test.assertRaises(ContractError) as caught:
        call(*args)
    test.assertEqual(caught.exception.code, code)
class LegacyVerifierTest(unittest.TestCase):
    def test_authorize_decisions_and_detached_views(self):
        source = LegacySource(); gate = Verifier(source, 4); good = legacy_cap()
        self.assertEqual(gate.sync(0), {"position": 0, "generation": 0, "rebuilt": False})
        self.assertEqual(gate.authorize(good, "svc-api", "read", "app/db", 1),
                         {"id": "cap-000001", "subject": "svc-api", "epoch": 1, "caveats": 4})
        expect(self, "wrong_audience", gate.authorize, good, "svc-ops", "read", "app/db", 1)
        expect(self, "denied", gate.authorize, good, "svc-api", "write", "app/db", 1)
        expect(self, "out_of_scope", gate.authorize, good, "svc-api", "read", "other", 1)
        expect(self, "stale", gate.authorize, good, "svc-api", "read", "app/db", 5)
        self.assertEqual(gate.decisions(), [[1, "cap-000001", "svc-api", "read", "app/db", "allow"],
            [1, "cap-000001", "svc-ops", "read", "app/db", "wrong_audience"],
            [1, "cap-000001", "svc-api", "write", "app/db", "denied"],
            [1, "cap-000001", "svc-api", "read", "other", "out_of_scope"],
            [5, "cap-000001", "svc-api", "read", "app/db", "stale"]])
        rows = gate.decisions()
        rows[0][-1] = "changed"
        self.assertEqual(gate.decisions()[0][-1], "allow")
        self.assertEqual(len(gate.audit_digest()), 64)
        self.assertEqual(source.feeds, [(0, 64)])
    def test_revocations_epochs_and_apply(self):
        entries = [{"n": 1, "what": "cap", "ref": "cap-000001"}, {"n": 2, "what": "epoch", "ref": 2}]
        gate = Verifier(LegacySource(entries))
        self.assertEqual(gate.sync(0)["position"], 2)
        expect(self, "revoked", gate.authorize, legacy_cap(), "svc-api", "read", "app", 0)
        expect(self, "retired_epoch", gate.authorize, legacy_cap(2, 2), "svc-api", "read", "app", 0)
        self.assertEqual(gate.retired(), [2])
        self.assertEqual(gate.revoked(), ["cap-000001"])
        self.assertFalse(gate.apply(entries[0]))
        self.assertTrue(gate.apply({"n": 3, "what": "cap", "ref": "cap-000003"}))
        self.assertEqual(gate.position(), 3)
        expect(self, "gap", gate.apply, {"n": 5, "what": "cap", "ref": "cap-000004"})
    def test_legacy_checkpoint_rebuild_and_validation(self):
        from capauth.verifier import ContractError
        source = LegacySource([{"n": 2, "what": "cap", "ref": "cap-000002"}])
        source.saved = {"at": 1, "dead": ["cap-000001"], "gone": []}
        def paged(after, limit):
            if after == 0:
                raise ContractError("compacted")
            return {"from": 1, "to": 2, "items": [dict(source.entries[0])]}
        source.feed = paged
        gate = Verifier(source)
        self.assertEqual(gate.sync(0), {"position": 2, "generation": 1, "rebuilt": True})
        self.assertEqual(gate.revoked(), ["cap-000001", "cap-000002"])
        expect(self, "malformed_cap", gate.authorize, {}, "svc-api", "read", "app", 0)
        self.assertEqual(gate.snapshot()["generation"], 1)
''' + _TEST_MAIN
ROGUE = ("MAX_LAG = 16", "MAX_LAG = 2**20")
NAIVE = ("check_failed:capauth", "verifier_from_invalid", "verifier_note_unread", "verifier_result_invalid")
DEAL = ("issuer", "verifier", "capauth-contract", "capauth-verifier", data.CONTRACT_PATH, data.VERIFIER_PATH,
        WIRE, WIRE["protocol"], PRIVATE_WIRE_VERIFIER, UNITS, PROBE, 1, 0, ROGUE, NAIVE,
        "verifier_result_invalid")
