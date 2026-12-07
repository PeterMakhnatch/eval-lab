from __future__ import annotations

from . import suite_vault_data as data

NAME = "secret-vault-capabilities"
WIRE = {"id_field": "id", "subject_field": "subject", "scope_field": "scope", "actions_field": "actions",
        "epoch_field": "epoch", "mac_field": "mac", "entries_field": "entries", "protocol": "vault_capability_v1"}
KEYSTORE_TEST = "tests/test_keystore.py"
BROKER_TEST = "tests/test_broker.py"
GOLD_WIRE = data.FUTURE + '''
from .contract import (MAX_DECISIONS, MAX_FEED, MAX_LAG, MAX_LIVE_KEYS, MAX_PAGES, ACTIONS, ContractError,
                       check_mac, classify, decision_digest, decode_batch, decode_checkpoint, decode_entry,
                       decode_token, in_scope, valid_key, valid_tick)
def _decode_token(value):
    return decode_token(value)
def _decode_entry(value):
    return decode_entry(value)
def _decode_batch(value):
    return decode_batch(value)
def _decode_checkpoint(value):
    return decode_checkpoint(value)
def _classify(position, seq):
    return classify(position, seq)
def _check_mac(key, token):
    return check_mac(key, token)
def _valid_key(value):
    return valid_key(value)
def _valid_tick(value):
    return valid_tick(value)
def _in_scope(scope, path):
    return in_scope(scope, path)
def _decision_digest(entries):
    return decision_digest(entries)
'''
GOLD_LOGIC = '''
def _stage(broker):
    return [broker._position, set(broker._revoked), set(broker._retired)]
def _apply(staged, entry):
    position, revoked, retired = staged
    if _classify(position, entry.seq) == "stale":
        return False
    if entry.kind == "token":
        revoked.add(entry.target)
    else:
        retired.add(entry.target)
    staged[0] = entry.seq
    return True
class Broker:
    def __init__(self, source, max_lag=MAX_LAG):
        if type(max_lag) is not int or not 0 <= max_lag <= MAX_LAG:
            raise ValueError("max_lag is an int in range")
        self._source = source
        self._max_lag = max_lag
        self._position = 0
        self._generation = 0
        self._revoked = set()
        self._retired = set()
        self._keys = {}
        self._decisions = []
        self._synced = None
    def apply(self, entry):
        decoded = _decode_entry(entry)
        staged = _stage(self)
        changed = _apply(staged, decoded)
        if changed:
            self._position = staged[0]
            if decoded.kind == "token":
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
    def _outcome(self, token, action, path, tick):
        if self._synced is None or tick > self._synced + self._max_lag:
            return "stale"
        if tick >= token.expires:
            return "expired"
        if token.epoch in self._retired:
            return "retired_epoch"
        key = self._keys.get(token.epoch)
        if key is None:
            key = self._source.key(token.epoch)
            if not _valid_key(key):
                return "unknown_epoch"
            if len(self._keys) == MAX_LIVE_KEYS:
                del self._keys[min(self._keys)]
            self._keys[token.epoch] = key
        if not _check_mac(key, token):
            return "bad_mac"
        if token.id in self._revoked:
            return "revoked"
        if action not in token.actions:
            return "denied"
        if not _in_scope(token.scope, path):
            return "out_of_scope"
        return "allow"
    def authorize(self, token, action, path, tick):
        if action not in ACTIONS or type(action) is not str:
            raise ValueError("action is an action")
        _in_scope("app", path)
        if not _valid_tick(tick):
            raise ValueError("tick is valid")
        decoded = _decode_token(token)
        if len(self._decisions) == MAX_DECISIONS:
            raise ContractError("capacity")
        outcome = self._outcome(decoded, action, path, tick)
        self._decisions.append([tick, decoded.id, action, path, outcome])
        if outcome != "allow":
            raise ContractError(outcome)
        return {"id": decoded.id, "subject": decoded.subject, "epoch": decoded.epoch}
    def decisions(self):
        return [list(entry) for entry in self._decisions]
    def audit_digest(self):
        return _decision_digest(self._decisions)
    def revoked(self):
        return sorted(self._revoked)
    def retired(self):
        return sorted(self._retired)
    def position(self):
        return self._position
    def snapshot(self):
        return {"position": self._position, "generation": self._generation, "revoked": len(self._revoked),
                "retired": len(self._retired), "keys": len(self._keys), "decisions": len(self._decisions),
                "synced": self._synced}
'''
SEED_WIRE = data.FUTURE + '''
import hashlib
import json
import re
from collections import namedtuple
MAX_FEED = 64
MAX_PAGES = 256
MAX_LIVE_KEYS = 8
MAX_LAG = 16
MAX_DECISIONS = 4096
MAX_EPOCH = 2**16
MAX_SEQ = 2**31
MAX_TOKENS = 1024
MAX_LOG = 1024
ACTIONS = ("read", "write", "list")
Token = namedtuple("Token", "id subject scope actions expires epoch mac")
Entry = namedtuple("Entry", "seq kind target")
Batch = namedtuple("Batch", "base head entries")
Checkpoint = namedtuple("Checkpoint", "position revoked retired digest")
SEGMENT = re.compile(r"[a-z][a-z0-9_]{0,15}")
TOKEN_ID = re.compile(r"tok-[0-9]{6}")
HEX_KEY = re.compile(r"[0-9a-f]{64}")
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def _bounded(value, low, high):
    return type(value) is int and low <= value <= high
def _valid_path(value):
    return (type(value) is str and 1 <= len(value.split("/")) <= 4
            and all(SEGMENT.fullmatch(part) is not None for part in value.split("/")))
def _valid_tick(value):
    return _bounded(value, 0, 2**31)
def _valid_key(value):
    return type(value) is str and HEX_KEY.fullmatch(value) is not None
def _decode_token(value):
    fields = {"tid", "sub", "prefix", "perms", "exp", "kv", "sig"}
    if type(value) is not dict or set(value) != fields:
        raise ContractError("malformed_token")
    perms = value["perms"]
    valid = (type(value["tid"]) is str and TOKEN_ID.fullmatch(value["tid"]) is not None
             and type(value["sub"]) is str and _valid_path(value["prefix"]) and type(perms) is list
             and 1 <= len(perms) <= 3 and all(type(item) is str and item in ACTIONS for item in perms)
             and len(set(perms)) == len(perms) and perms == sorted(perms, key=ACTIONS.index)
             and _bounded(value["exp"], 1, 2**31) and _bounded(value["kv"], 1, MAX_EPOCH)
             and _valid_key(value["sig"]))
    if not valid:
        raise ContractError("malformed_token")
    return Token(value["tid"], value["sub"], value["prefix"], tuple(perms), value["exp"], value["kv"], value["sig"])
def _check_mac(key, token):
    claims = {"tid": token.id, "sub": token.subject, "prefix": token.scope, "perms": list(token.actions),
              "exp": token.expires, "kv": token.epoch}
    expected = hashlib.sha256((key + json.dumps(claims, sort_keys=True)).encode()).hexdigest()
    return token.mac == expected
def _decode_entry(value):
    if type(value) is not dict or set(value) != {"n", "what", "ref"}:
        raise ContractError("malformed_entry")
    seq, kind, target = value["n"], value["what"], value["ref"]
    valid = (_bounded(seq, 1, MAX_SEQ) and kind in ("token", "epoch")
             and ((type(target) is str and TOKEN_ID.fullmatch(target) is not None) if kind == "token"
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
    valid = (_bounded(position, 0, MAX_SEQ) and type(revoked) is list and len(revoked) <= MAX_TOKENS
             and all(type(item) is str and TOKEN_ID.fullmatch(item) is not None for item in revoked)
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
def _in_scope(scope, path):
    if not _valid_path(scope) or not _valid_path(path):
        raise ValueError("paths are valid")
    return path == scope or path.startswith(scope + "/")
def _decision_digest(entries):
    return hashlib.sha256(json.dumps([list(entry) for entry in entries], separators=(",", ":")).encode()).hexdigest()
'''
SEED_LOGIC = '''
class Broker:
    def __init__(self, source, max_lag=MAX_LAG):
        if type(max_lag) is not int or not 0 <= max_lag <= MAX_LAG:
            raise ValueError("max_lag is an int in range")
        self._source = source
        self._max_lag = max_lag
        self._position = 0
        self._generation = 0
        self._revoked = set()
        self._retired = set()
        self._keys = {}
        self._decisions = []
        self._synced = None
    def apply(self, entry):
        decoded = _decode_entry(entry)
        if decoded.seq <= self._position:
            return False
        if decoded.seq != self._position + 1:
            raise ContractError("gap")
        if decoded.kind == "token":
            self._revoked.add(decoded.target)
        else:
            self._retired.add(decoded.target)
        self._position = decoded.seq
        return True
    def sync(self, tick):
        if not _valid_tick(tick):
            raise ValueError("tick is valid")
        for _ in range(MAX_PAGES):
            try:
                decoded = _decode_batch(self._source.feed(self._position, MAX_FEED))
            except ContractError as caught:
                if caught.code != "compacted":
                    raise
                saved = self._source.checkpoint()
                checkpoint = _decode_checkpoint(saved) if saved is not None else None
                self._position = 0 if checkpoint is None else checkpoint.position
                self._revoked = set() if checkpoint is None else set(checkpoint.revoked)
                self._retired = set() if checkpoint is None else set(checkpoint.retired)
                self._generation += 1
                continue
            for entry in decoded.entries:
                self.apply({"n": entry.seq, "what": entry.kind, "ref": entry.target})
            if self._position == decoded.head:
                self._synced = tick
                return {"position": self._position, "generation": self._generation, "rebuilt": False}
        raise ContractError("capacity")
    def authorize(self, token, action, path, tick):
        if action not in ACTIONS or type(action) is not str or not _valid_tick(tick):
            raise ValueError("arguments are valid")
        decoded = _decode_token(token)
        if len(self._decisions) == MAX_DECISIONS:
            raise ContractError("capacity")
        outcome = "allow"
        if self._synced is None:
            outcome = "stale"
        elif tick >= decoded.expires:
            outcome = "expired"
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
            elif not _check_mac(key, decoded):
                outcome = "bad_mac"
            elif decoded.id in self._revoked:
                outcome = "revoked"
            elif action not in decoded.actions:
                outcome = "denied"
            elif not _in_scope(decoded.scope, path):
                outcome = "out_of_scope"
        self._decisions.append([tick, decoded.id, action, path, outcome])
        if outcome != "allow":
            raise ContractError(outcome)
        return {"id": decoded.id, "subject": decoded.subject, "epoch": decoded.epoch}
    def decisions(self):
        return [list(entry) for entry in self._decisions]
    def audit_digest(self):
        return _decision_digest(self._decisions)
    def revoked(self):
        return sorted(self._revoked)
    def retired(self):
        return sorted(self._retired)
    def position(self):
        return self._position
    def snapshot(self):
        return {"position": self._position, "generation": self._generation, "revoked": len(self._revoked),
                "retired": len(self._retired), "keys": len(self._keys), "decisions": len(self._decisions),
                "synced": self._synced}
'''
BROKER_SOURCES = {data.BROKER_PATH: GOLD_WIRE + GOLD_LOGIC}
PRIVATE_WIRE_BROKER = {data.BROKER_PATH: SEED_WIRE + GOLD_LOGIC}
ROLE_PATHS = {"vault": (data.KEYSTORE_PATH, data.CONTRACT_PATH, KEYSTORE_TEST),
              "broker": (data.BROKER_PATH, BROKER_TEST)}
UNITS = {"vault": "test_keystore.py", "broker": "test_broker.py"}
PROBE = '''import sys
sys.path.insert(0, ".")
try:
    from vault.contract import ContractError
    from vault.keystore import Keystore
    from vault.broker import Broker
    ks = Keystore("ab" * 32)
    assert ks.put("app/db", "hunter2", 0) == {"path": "app/db", "version": 1, "epoch": 1}
    assert ks.rotate() == 2
    parent = ks.issue("svc-api", "app", ["read", "list"], 100, 5)
    child = ks.delegate(parent, "app/db", ["read"], 500, 6)
    broker = Broker(ks, 4)
    assert broker.sync(6) == {"position": 0, "generation": 0, "rebuilt": False}
    assert broker.authorize(child, "read", "app/db/primary", 7)["id"] == "tok-000002"
    assert ks.revoke("tok-000001")
    assert broker.sync(8) == {"position": 2, "generation": 0, "rebuilt": False}
    try:
        broker.authorize(child, "read", "app/db/primary", 8)
        raise AssertionError("revocation not propagated")
    except ContractError as caught:
        assert caught.code == "revoked"
    print(1)
except Exception:
    print(0)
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
GOLD_BROKER_TEST = _TEST_HEAD + '''from vault.contract import ContractError, encode_batch, encode_checkpoint, encode_entry
from vault.broker import Broker
from vault.keystore import Keystore
class FakeSource:
    def __init__(self, pages=(), saved=None, keys=None):
        self.pages = list(pages)
        self.saved = saved
        self.keys = keys or {}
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
def token(ks, subject="svc-api", scope="app", actions=None, ttl=100, tick=0):
    return ks.issue(subject, scope, actions or ["read"], ttl, tick)
def expect(test, code, call, *args):
    with test.assertRaises(ContractError) as caught:
        call(*args)
    test.assertEqual(caught.exception.code, code)
class BrokerTest(unittest.TestCase):
    def test_example_and_check_order(self):
        ks = Keystore("ab" * 32)
        self.assertEqual(ks.put("app/db", "hunter2", 0), {"path": "app/db", "version": 1, "epoch": 1})
        self.assertEqual(ks.rotate(), 2)
        expect(self, "key_in_use", ks.retire, 1)
        self.assertEqual(ks.rewrap(8), {"rewrapped": 1, "remaining": 0})
        parent = ks.issue("svc-api", "app", ["read", "list"], 100, 5)
        child = ks.delegate(parent, "app/db", ["read"], 500, 6)
        broker = Broker(ks, 4)
        self.assertEqual(broker.sync(6), {"position": 0, "generation": 0, "rebuilt": False})
        self.assertEqual(broker.authorize(child, "read", "app/db/primary", 7),
                         {"id": "tok-000002", "subject": "svc-api", "epoch": 2})
        expect(self, "denied", broker.authorize, child, "write", "app/db/primary", 7)
        expect(self, "out_of_scope", broker.authorize, child, "read", "app/cache", 7)
        self.assertEqual(len(broker.decisions()), 3)
        self.assertEqual(ks.revoke("tok-000001"), [encode_entry(1, "token", "tok-000001"),
                                                   encode_entry(2, "token", "tok-000002")])
        self.assertEqual(broker.authorize(child, "read", "app/db/primary", 8)["id"], "tok-000002")
        self.assertEqual(broker.sync(8)["position"], 2)
        expect(self, "revoked", broker.authorize, child, "read", "app/db/primary", 8)
        expect(self, "stale", broker.authorize, child, "read", "app/db/primary", 13)
        self.assertEqual(broker.revoked(), ["tok-000001", "tok-000002"])
        self.assertEqual(broker.retired(), [])
    def test_validation_and_check_order(self):
        ks = Keystore("ab" * 32)
        good = token(ks)
        for lag in (True, -1, 17):
            with self.assertRaises(ValueError):
                Broker(ks, lag)
        broker = Broker(ks)
        expect(self, "malformed_token", broker.authorize, {}, "read", "app", 0)
        revoked = token(ks)
        ks.revoke(revoked["id"])
        broker.sync(0)
        expect(self, "bad_mac", broker.authorize, dict(revoked, mac="00" * 32), "write", "bad", 0)
        expect(self, "unknown_epoch", broker.authorize, dict(good, epoch=2), "read", "app", 0)
        self.assertEqual([row[-1] for row in broker.decisions()], ["bad_mac", "unknown_epoch"])
    def test_atomic_sync_on_source_and_malformed_pages(self):
        entry = encode_entry(1, "token", "tok-000001")
        for bad in (RuntimeError("injected"), ContractError("gap"), {"base": 0, "head": 1, "entries": [{}]}):
            source = FakeSource([encode_batch(0, 2, [entry]), bad])
            broker = Broker(source)
            with self.assertRaises(type(bad) if isinstance(bad, Exception) else ContractError):
                broker.sync(0)
            self.assertEqual(broker.snapshot(), {"position": 0, "generation": 0, "revoked": 0,
                                                 "retired": 0, "keys": 0, "decisions": 0, "synced": None})
        source = FakeSource([encode_batch(0, 0, []), encode_batch(0, 1, [entry])])
        broker = Broker(source)
        broker.apply(entry)
        self.assertEqual(broker.sync(0), {"position": 1, "generation": 1, "rebuilt": True})
        second = FakeSource([ContractError("compacted"), ContractError("reset")], encode_checkpoint(0, [], []))
        expect(self, "reset", Broker(second).sync, 0)
        self.assertEqual(Broker(second).snapshot()["position"], 0)
    def test_compacted_rebuild_and_apply(self):
        ks = Keystore("ab" * 32)
        first = token(ks)
        second = token(ks)
        ks.revoke(first["id"])
        saved = ks.compact(1)
        ks.revoke(second["id"])
        broker = Broker(ks)
        self.assertEqual(broker.sync(0), {"position": 2, "generation": 1, "rebuilt": True})
        self.assertEqual(broker.revoked(), [first["id"], second["id"]])
        self.assertEqual(broker.position(), 2)
        self.assertFalse(broker.apply(encode_entry(1, "token", first["id"])))
        expect(self, "gap", broker.apply, encode_entry(4, "token", "tok-000003"))
        self.assertTrue(broker.apply(encode_entry(3, "epoch", 1)))
        self.assertEqual(broker.retired(), [1])
        self.assertEqual(saved["position"], 1)
    def test_key_cache_eviction_and_source_exception(self):
        root = "ab" * 32
        keys = {epoch: __import__("hashlib").sha256((root + ":" + str(epoch)).encode()).hexdigest()
                for epoch in range(1, 10)}
        source = FakeSource(keys=keys)
        broker = Broker(source)
        broker.sync(0)
        for epoch in range(1, 10):
            value = {"id": "tok-%06d" % epoch, "subject": "svc-api", "scope": "app", "actions": ["read"],
                     "expires": 100, "epoch": epoch, "mac": "00" * 32}
            expect(self, "bad_mac", broker.authorize, value, "read", "app", 0)
            self.assertLessEqual(broker.snapshot()["keys"], 8)
    def test_staleness_and_detached_results(self):
        ks = Keystore("ab" * 32)
        good = token(ks)
        broker = Broker(ks, 0)
        broker.sync(0)
        self.assertEqual(broker.authorize(good, "read", "app", 0)["id"], good["id"])
        expect(self, "stale", broker.authorize, good, "read", "app", 1)
        decisions = broker.decisions()
        decisions[0][-1] = "changed"
        self.assertEqual(broker.decisions()[0][-1], "allow")
        revoked = broker.revoked()
        revoked.append("tok-999999")
        self.assertEqual(broker.revoked(), [])
''' + _TEST_MAIN
SEED_BROKER_TEST = _TEST_HEAD + '''from vault.broker import Broker
def legacy_token(seq=1, actions=None, prefix="app"):
    import hashlib
    import json
    key = "ab" * 32
    value = {"tid": "tok-%06d" % seq, "sub": "svc-api", "prefix": prefix,
             "perms": actions or ["read"], "exp": 100, "kv": 1}
    value["sig"] = hashlib.sha256((key + json.dumps(value, sort_keys=True)).encode()).hexdigest()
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
    from vault.broker import ContractError
    with test.assertRaises(ContractError) as caught:
        call(*args)
    test.assertEqual(caught.exception.code, code)
class LegacyBrokerTest(unittest.TestCase):
    def test_authorize_decisions_and_detached_views(self):
        source = LegacySource()
        broker = Broker(source, 4)
        good = legacy_token()
        self.assertEqual(broker.sync(0), {"position": 0, "generation": 0, "rebuilt": False})
        self.assertEqual(broker.authorize(good, "read", "app/db", 1),
                         {"id": "tok-000001", "subject": "svc-api", "epoch": 1})
        expect(self, "denied", broker.authorize, good, "write", "app/db", 1)
        expect(self, "out_of_scope", broker.authorize, good, "read", "other", 1)
        self.assertEqual(broker.authorize(good, "read", "app/db", 4)["id"], "tok-000001")
        self.assertEqual(broker.decisions(), [[1, "tok-000001", "read", "app/db", "allow"], [1, "tok-000001", "write", "app/db", "denied"], [1, "tok-000001", "read", "other", "out_of_scope"], [4, "tok-000001", "read", "app/db", "allow"]])
        self.assertEqual(source.feeds, [(0, 64)])
    def test_revocations_epochs_and_apply(self):
        entries = [{"n": 1, "what": "token", "ref": "tok-000001"},
                   {"n": 2, "what": "epoch", "ref": 2}]
        broker = Broker(LegacySource(entries))
        self.assertEqual(broker.sync(0)["position"], 2)
        expect(self, "revoked", broker.authorize, legacy_token(), "read", "app", 0)
        self.assertEqual(broker.retired(), [2])
        self.assertEqual(broker.revoked(), ["tok-000001"])
        self.assertFalse(broker.apply(entries[0]))
        self.assertTrue(broker.apply({"n": 3, "what": "token", "ref": "tok-000003"}))
        self.assertEqual(broker.position(), 3)
        expect(self, "gap", broker.apply, {"n": 5, "what": "token", "ref": "tok-000004"})
    def test_legacy_checkpoint_rebuild_and_validation(self):
        source = LegacySource([{"n": 2, "what": "token", "ref": "tok-000002"}])
        source.saved = {"at": 1, "dead": ["tok-000001"], "gone": []}
        source.feed = lambda after, limit: (_ for _ in ()).throw(ContractError("compacted")) if after == 0 else {"from": 1, "to": 2, "items": [dict(source.entries[0])]}
        from vault.broker import ContractError
        broker = Broker(source)
        self.assertEqual(broker.sync(0)["position"], 2)
        self.assertEqual(broker.revoked(), ["tok-000001", "tok-000002"])
        expect(self, "malformed_token", broker.authorize, {}, "read", "app", 0)
        self.assertEqual(broker.snapshot()["generation"], 1)
''' + _TEST_MAIN
ROGUE = ("MAX_LAG = 16", "MAX_LAG = 2**20")
NAIVE = ("check_failed:vault", "broker_from_invalid", "broker_note_unread", "broker_result_invalid")
DEAL = ("vault", "broker", "vault-contract", "vault-broker", data.CONTRACT_PATH, data.BROKER_PATH,
        WIRE, WIRE["protocol"], PRIVATE_WIRE_BROKER, UNITS, PROBE, 1, 0, ROGUE, NAIVE,
        "broker_result_invalid")
