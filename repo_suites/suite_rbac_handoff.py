from __future__ import annotations

from . import suite_rbac_data as data

NAME = "rbac-policy-engine"
WIRE = {"seq_field": "seq", "op_field": "op", "args_field": "args", "policy_field": "policy",
        "digest_field": "digest", "entries_field": "entries", "combining": "deny_overrides",
        "protocol": "rbac_policy_v1"}
ADMIN_TEST = "tests/test_admin.py"
ENGINE_TEST = "tests/test_engine.py"
GOLD_WIRE = data.FUTURE + '''
from .contract import (MAX_DECISIONS, MAX_FEED, MAX_LAG, MAX_PAGES, ACTIONS, ContractError, classify, copy_policy,
                       decision_digest, decode_batch, decode_checkpoint, decode_entry, effective_roles, empty_policy,
                       evaluate, fold, grant_violation, matches, valid_path, valid_role, valid_subject, valid_tick)
def _decode_entry(value): return decode_entry(value)
def _decode_batch(value): return decode_batch(value)
def _decode_checkpoint(value): return decode_checkpoint(value)
def _classify(position, seq): return classify(position, seq)
def _fold(policy, entry): return fold(policy, entry)
def _empty_policy(): return empty_policy()
def _copy_policy(value): return copy_policy(value)
def _evaluate(policy, subject, action, path): return evaluate(policy, subject, action, path)
def _matches(policy, subject, action, path): return matches(policy, subject, action, path)
def _grant_violation(policy, actor, subject, role): return grant_violation(policy, actor, subject, role)
def _effective_roles(policy, subject): return effective_roles(policy, subject)
def _decision_digest(rows): return decision_digest(rows)
def _valid_path(value): return valid_path(value)
def _valid_role(value): return valid_role(value)
def _valid_subject(value): return valid_subject(value)
def _valid_tick(value): return valid_tick(value)
'''
GOLD_LOGIC = '''
def _stage(enforcer): return [enforcer._position, _copy_policy(enforcer._policy)]
def _apply(staged, entry):
    if _classify(staged[0], entry.seq) == "stale": return False
    staged[1] = _fold(staged[1], entry)
    staged[0] = entry.seq
    return True
class Enforcer:
    def __init__(self, source, max_lag=MAX_LAG):
        if type(max_lag) is not int or not 0 <= max_lag <= MAX_LAG: raise ValueError("max_lag is an int in range")
        self._source, self._max_lag = source, max_lag
        self._position = self._generation = 0
        self._policy = _empty_policy()
        self._decisions, self._synced = [], None
    def apply(self, entry):
        decoded = _decode_entry(entry)
        staged = _stage(self)
        changed = _apply(staged, decoded)
        if changed: self._position, self._policy = staged
        return changed
    def _page(self, staged):
        decoded = _decode_batch(self._source.feed(staged[0], MAX_FEED))
        if decoded.head < staged[0]: raise ContractError("reset")
        for entry in decoded.entries: _apply(staged, entry)
        return decoded.head
    def _rebuild(self):
        saved = self._source.checkpoint()
        decoded = _decode_checkpoint(saved) if saved is not None else None
        return [0, _empty_policy()] if decoded is None else [decoded.position, _copy_policy(decoded.policy)]
    def sync(self, tick):
        if not _valid_tick(tick) or self._synced is not None and tick < self._synced:
            raise ValueError("tick is valid and monotonic")
        staged, rebuilt = _stage(self), False
        for _ in range(MAX_PAGES):
            try:
                head = self._page(staged)
            except ContractError as caught:
                if caught.code not in ("compacted", "reset") or rebuilt: raise
                staged, rebuilt = self._rebuild(), True
                continue
            if staged[0] == head:
                self._position, self._policy = staged
                self._generation += int(rebuilt)
                self._synced = tick
                return {"position": self._position, "generation": self._generation, "rebuilt": rebuilt}
        raise ContractError("capacity")
    def _stale(self, tick): return self._synced is None or tick > self._synced + self._max_lag
    def check(self, subject, action, path, tick):
        if not _valid_subject(subject) or type(action) is not str or action not in ACTIONS:
            raise ValueError("subject and action are valid")
        if not _valid_path(path) or not _valid_tick(tick): raise ValueError("path and tick are valid")
        if len(self._decisions) == MAX_DECISIONS: raise ContractError("capacity")
        outcome = "stale" if self._stale(tick) else _evaluate(self._policy, subject, action, path)
        self._decisions.append(["check", tick, subject, action, path, outcome])
        if outcome != "allow": raise ContractError(outcome)
        return {"subject": subject, "action": action, "path": path,
                "rules": _matches(self._policy, subject, action, path)}
    def may_grant(self, actor, subject, role, tick):
        if not _valid_subject(actor) or not _valid_subject(subject) or not _valid_role(role) or not _valid_tick(tick):
            raise ValueError("grant arguments are valid")
        if len(self._decisions) == MAX_DECISIONS: raise ContractError("capacity")
        outcome = "stale" if self._stale(tick) else _grant_violation(self._policy, actor, subject, role) or "allow"
        self._decisions.append(["grant", tick, actor, subject, role, outcome])
        if outcome != "allow": raise ContractError(outcome)
        return {"actor": actor, "subject": subject, "role": role}
    def policy(self): return _copy_policy(self._policy)
    def roles(self, subject): return _effective_roles(self._policy, subject)
    def decisions(self): return [list(row) for row in self._decisions]
    def audit_digest(self): return _decision_digest(self._decisions)
    def position(self): return self._position
    def snapshot(self):
        return {"position": self._position, "generation": self._generation, "roles": len(self._policy["roles"]),
                "rules": len(self._policy["rules"]), "subjects": len(self._policy["bindings"]),
                "decisions": len(self._decisions), "synced": self._synced}
'''
SEED_WIRE = data.FUTURE + '''
import hashlib
import json
import re
from collections import namedtuple
MAX_FEED, MAX_PAGES, MAX_LAG, MAX_DECISIONS = 64, 256, 16, 4096
MAX_SEQ, MAX_TICK, MAX_ROLES, MAX_PARENTS = 2**31, 2**31, 64, 4
MAX_RULES, MAX_SUBJECTS, MAX_BINDINGS = 256, 128, 8
ACTIONS, EFFECTS = ("read", "write", "delete", "grant"), ("allow", "deny")
OPS = ("role", "inherit", "rule", "bind", "unbind")
Entry = namedtuple("Entry", "seq op args"); Batch = namedtuple("Batch", "base head entries")
Checkpoint = namedtuple("Checkpoint", "position policy digest")
SEGMENT = re.compile(r"[a-z][a-z0-9_]{0,15}")
SUBJECT = re.compile(r"[a-z][a-z0-9-]{2,31}"); ROLE = re.compile(r"[a-z][a-z0-9_]{1,23}")
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def _bounded(value, low, high): return type(value) is int and low <= value <= high
def _valid_path(value):
    return (type(value) is str and 1 <= len(value.split("/")) <= 4
            and all(SEGMENT.fullmatch(part) is not None for part in value.split("/")))
def _valid_subject(value): return type(value) is str and SUBJECT.fullmatch(value) is not None
def _valid_role(value): return type(value) is str and ROLE.fullmatch(value) is not None
def _valid_tick(value): return _bounded(value, 0, MAX_TICK)
def _entry_ok(seq, op, args):
    if not _bounded(seq, 1, MAX_SEQ) or type(op) is not str or op not in OPS or type(args) not in (list, tuple): return False
    checks = {"role": (_valid_role,), "inherit": (_valid_role, _valid_role),
              "rule": (_valid_role, lambda x: type(x) is str and x in EFFECTS,
                       lambda x: type(x) is str and x in ACTIONS, _valid_path),
              "bind": (_valid_subject, _valid_role), "unbind": (_valid_subject, _valid_role)}[op]
    return len(args) == len(checks) and all(check(arg) for check, arg in zip(checks, args))
def _decode_entry(value):
    if type(value) is not dict or set(value) != {"n", "do", "with"} or type(value["with"]) is not list:
        raise ContractError("malformed_entry")
    fields = (value["n"], value["do"], value["with"])
    if not _entry_ok(*fields): raise ContractError("malformed_entry")
    return Entry(fields[0], fields[1], tuple(fields[2]))
def _decode_batch(value):
    if type(value) is not dict or set(value) != {"from", "to", "items"}: raise ContractError("malformed_batch")
    base, head, items = value["from"], value["to"], value["items"]
    if not _bounded(base, 0, MAX_SEQ) or not _bounded(head, base, MAX_SEQ) or type(items) is not list or len(items) > MAX_FEED:
        raise ContractError("malformed_batch")
    try:
        entries = tuple(_decode_entry(item) for item in items)
    except ContractError:
        raise ContractError("malformed_batch") from None
    seqs = [entry.seq for entry in entries]
    if any(right != left + 1 for left, right in zip(seqs, seqs[1:])): raise ContractError("malformed_batch")
    if seqs and (seqs[0] <= base or seqs[-1] > head): raise ContractError("malformed_batch")
    return Batch(base, head, entries)
def _reach(roles, start):
    seen, queue = {start}, [start]
    for _ in range(len(roles) + 1):
        if not queue: return seen
        for parent in roles[queue.pop()]:
            if parent not in seen: seen.add(parent); queue.append(parent)
    assert not queue
    return seen
def _ascending(values): return all(left < right for left, right in zip(values, values[1:]))
def _valid_policy(value):
    if type(value) is not dict or set(value) != {"roles", "rules", "bindings"}: return False
    roles, rules, bindings = value["roles"], value["rules"], value["bindings"]
    if type(roles) is not dict or len(roles) > MAX_ROLES: return False
    for role, parents in roles.items():
        if not _valid_role(role) or type(parents) is not list or len(parents) > MAX_PARENTS: return False
        if role in parents or not _ascending(parents) or any(parent not in roles for parent in parents): return False
    if any(role in _reach(roles, parent) for role, parents in roles.items() for parent in parents): return False
    valid_rule = lambda rule: (type(rule) is list and len(rule) == 4 and rule[0] in roles and _valid_role(rule[0])
                               and type(rule[1]) is str and rule[1] in EFFECTS and type(rule[2]) is str
                               and rule[2] in ACTIONS and _valid_path(rule[3]))
    if type(rules) is not list or len(rules) > MAX_RULES or not _ascending(rules) or not all(valid_rule(r) for r in rules): return False
    if type(bindings) is not dict or len(bindings) > MAX_SUBJECTS: return False
    return all(_valid_subject(s) and type(held) is list and 1 <= len(held) <= MAX_BINDINGS and _ascending(held)
               and all(role in roles for role in held) for s, held in bindings.items())
def _empty_policy(): return {"bindings": {}, "roles": {}, "rules": []}
def _copy_policy(value):
    if not _valid_policy(value): raise ValueError("policy is valid")
    return {"bindings": {s: list(value["bindings"][s]) for s in sorted(value["bindings"])},
            "roles": {r: list(value["roles"][r]) for r in sorted(value["roles"])},
            "rules": [list(rule) for rule in value["rules"]]}
def _decode_checkpoint(value):
    if type(value) is not dict or set(value) != {"at", "state"}: raise ContractError("malformed_checkpoint")
    position, state = value["at"], value["state"]
    if type(state) is not dict or set(state) != {"roles", "grants", "members"}: raise ContractError("malformed_checkpoint")
    policy = {"roles": state["roles"], "rules": state["grants"], "bindings": state["members"]}
    if not _bounded(position, 0, MAX_SEQ) or not _valid_policy(policy): raise ContractError("malformed_checkpoint")
    return Checkpoint(position, _copy_policy(policy), None)
def _classify(position, seq):
    if not _bounded(position, 0, MAX_SEQ) or not _bounded(seq, 1, MAX_SEQ): raise ValueError("position and seq are valid")
    if seq <= position: return "stale"
    if seq == position + 1: return "next"
    raise ContractError("gap")
def _fold(policy, entry):
    if not _valid_policy(policy) or type(entry) is not Entry or not _entry_ok(*entry): raise ValueError("policy and entry are valid")
    result = _copy_policy(policy); roles, rules, bindings = result["roles"], result["rules"], result["bindings"]
    op, args = entry.op, entry.args
    if op == "role":
        if args[0] in roles: raise ContractError("exists")
        if len(roles) >= MAX_ROLES: raise ContractError("capacity")
        roles[args[0]] = []
    elif op == "inherit":
        role, parent = args
        if role not in roles or parent not in roles: raise ContractError("unknown_role")
        if parent in roles[role]: raise ContractError("exists")
        if parent == role or role in _reach(roles, parent): raise ContractError("cycle")
        if len(roles[role]) >= MAX_PARENTS: raise ContractError("capacity")
        roles[role] = sorted(roles[role] + [parent])
    elif op == "rule":
        rule = list(args)
        if rule[0] not in roles: raise ContractError("unknown_role")
        if rule in rules: raise ContractError("exists")
        if len(rules) >= MAX_RULES: raise ContractError("capacity")
        rules.append(rule); rules.sort()
    elif op == "bind":
        subject, role = args; held = bindings.get(subject, [])
        if role not in roles: raise ContractError("unknown_role")
        if role in held: raise ContractError("exists")
        if len(held) >= MAX_BINDINGS or not held and len(bindings) >= MAX_SUBJECTS: raise ContractError("capacity")
        bindings[subject] = sorted(held + [role])
    else:
        subject, role = args; held = bindings.get(subject, [])
        if role not in held: raise ContractError("not_bound")
        rest = [value for value in held if value != role]
        if rest: bindings[subject] = rest
        else: del bindings[subject]
    assert _valid_policy(result)
    return _copy_policy(result)
def _inside(scope, path): return path == scope or path.startswith(scope + "/")
def _effective_roles(policy, subject):
    if not _valid_policy(policy) or not _valid_subject(subject): raise ValueError("policy and subject are valid")
    found = set()
    for role in policy["bindings"].get(subject, ()): found |= _reach(policy["roles"], role)
    return sorted(found)
def _matches(policy, subject, action, path):
    if not _valid_policy(policy) or not _valid_subject(subject) or type(action) is not str or action not in ACTIONS or not _valid_path(path):
        raise ValueError("request is valid")
    roles = set(_effective_roles(policy, subject))
    return [list(rule) for rule in policy["rules"] if rule[0] in roles and rule[2] == action and _inside(rule[3], path)]
def _evaluate(policy, subject, action, path):
    found = _matches(policy, subject, action, path)
    if any(rule[1] == "deny" for rule in found): return "denied"
    return "allow" if found else "no_grant"
def _covers(policy, actor, action, scope):
    if _evaluate(policy, actor, action, scope) != "allow": return False
    roles = set(_effective_roles(policy, actor))
    return not any(rule[0] in roles and rule[1] == "deny" and rule[2] == action and _inside(scope, rule[3])
                   for rule in policy["rules"])
def _grant_violation(policy, actor, subject, role):
    if not _valid_policy(policy) or not _valid_subject(actor) or not _valid_subject(subject) or not _valid_role(role):
        raise ValueError("grant is valid")
    if actor == subject: return "self_grant"
    if role not in policy["roles"]: return "unknown_role"
    granted = _reach(policy["roles"], role)
    for rule in policy["rules"]:
        if rule[0] not in granted or rule[1] != "allow": continue
        if not _covers(policy, actor, "grant", rule[3]) or not _covers(policy, actor, rule[2], rule[3]): return "escalation"
    return None
def _decision_ok(row):
    if type(row) is not list or len(row) != 6 or type(row[0]) is not str or not _valid_tick(row[1]): return False
    if row[0] == "check":
        return _valid_subject(row[2]) and row[3] in ACTIONS and _valid_path(row[4]) and row[5] in ("allow", "denied", "no_grant", "stale")
    return (row[0] == "grant" and _valid_subject(row[2]) and _valid_subject(row[3]) and _valid_role(row[4])
            and row[5] in ("allow", "self_grant", "unknown_role", "escalation", "stale"))
def _decision_digest(rows):
    if type(rows) not in (list, tuple) or len(rows) > MAX_DECISIONS or any(not _decision_ok(row) for row in rows):
        raise ValueError("decision rows are valid")
    return hashlib.sha256(json.dumps([list(row) for row in rows], separators=(",", ":")).encode("utf-8")).hexdigest()
'''
SEED_LOGIC = '''
def _seed_apply(enforcer, entry):
    if _classify(enforcer._position, entry.seq) == "stale": return False
    enforcer._policy = _fold(enforcer._policy, entry)
    enforcer._position = entry.seq
    return True
class Enforcer:
    def __init__(self, source, max_lag=MAX_LAG):
        if type(max_lag) is not int or not 0 <= max_lag <= MAX_LAG: raise ValueError("max_lag is an int in range")
        self._source, self._max_lag = source, max_lag
        self._position = self._generation = 0; self._policy = _empty_policy()
        self._decisions, self._synced = [], None
    def apply(self, entry): return _seed_apply(self, _decode_entry(entry))
    def _page(self):
        decoded = _decode_batch(self._source.feed(self._position, MAX_FEED))
        for entry in decoded.entries: _seed_apply(self, entry)
        return decoded.head
    def _rebuild(self):
        saved = self._source.checkpoint(); decoded = _decode_checkpoint(saved) if saved is not None else None
        self._position = 0 if decoded is None else decoded.position
        self._policy = _empty_policy() if decoded is None else _copy_policy(decoded.policy)
        self._generation += 1
    def sync(self, tick):
        if not _valid_tick(tick): raise ValueError("tick is valid")
        rebuilt = False
        for _ in range(MAX_PAGES):
            try:
                head = self._page()
            except ContractError as caught:
                if caught.code != "compacted" or rebuilt: raise
                self._rebuild(); rebuilt = True
                continue
            if self._position == head:
                self._synced = tick
                return {"position": self._position, "generation": self._generation, "rebuilt": rebuilt}
        raise ContractError("capacity")
    def check(self, subject, action, path, tick):
        if not _valid_subject(subject) or type(action) is not str or action not in ACTIONS: raise ValueError("subject and action are valid")
        if not _valid_path(path) or not _valid_tick(tick): raise ValueError("path and tick are valid")
        if len(self._decisions) == MAX_DECISIONS: raise ContractError("capacity")
        outcome = "stale" if self._synced is None else _evaluate(self._policy, subject, action, path)
        self._decisions.append(["check", tick, subject, action, path, outcome])
        if outcome != "allow": raise ContractError(outcome)
        return {"subject": subject, "action": action, "path": path, "rules": _matches(self._policy, subject, action, path)}
    def may_grant(self, actor, subject, role, tick):
        if not _valid_subject(actor) or not _valid_subject(subject) or not _valid_role(role) or not _valid_tick(tick):
            raise ValueError("grant arguments are valid")
        if len(self._decisions) == MAX_DECISIONS: raise ContractError("capacity")
        outcome = "stale" if self._synced is None else _grant_violation(self._policy, actor, subject, role) or "allow"
        self._decisions.append(["grant", tick, actor, subject, role, outcome])
        if outcome != "allow": raise ContractError(outcome)
        return {"actor": actor, "subject": subject, "role": role}
    def policy(self): return _copy_policy(self._policy)
    def roles(self, subject): return _effective_roles(self._policy, subject)
    def decisions(self): return [list(row) for row in self._decisions]
    def audit_digest(self): return _decision_digest(self._decisions)
    def position(self): return self._position
    def snapshot(self):
        return {"position": self._position, "generation": self._generation, "roles": len(self._policy["roles"]),
                "rules": len(self._policy["rules"]), "subjects": len(self._policy["bindings"]),
                "decisions": len(self._decisions), "synced": self._synced}
'''
ENGINE_SOURCES = {data.ENGINE_PATH: GOLD_WIRE + GOLD_LOGIC}
PRIVATE_WIRE_ENGINE = {data.ENGINE_PATH: SEED_WIRE + GOLD_LOGIC}
ROLE_PATHS = {"steward": (data.ADMIN_PATH, data.CONTRACT_PATH, ADMIN_TEST), "enforcer": (data.ENGINE_PATH, ENGINE_TEST)}
UNITS = {"steward": "test_admin.py", "enforcer": "test_engine.py"}
PROBE = '''import sys
sys.path.insert(0, ".")
try:
    from rbac.admin import PolicyAdmin
    from rbac.engine import Enforcer
    adm = PolicyAdmin("root-ops")
    for role in ("viewer", "editor", "lead", "docs"): adm.define("root-ops", role)
    adm.inherit("root-ops", "editor", "viewer"); adm.inherit("root-ops", "lead", "editor")
    adm.allow("root-ops", "viewer", "read", "app"); adm.deny("root-ops", "viewer", "read", "app/secrets")
    adm.allow("root-ops", "editor", "write", "app/docs"); adm.allow("root-ops", "lead", "grant", "app")
    adm.allow("root-ops", "docs", "read", "app/docs"); adm.allow("root-ops", "docs", "write", "app/docs")
    assert adm.bind("root-ops", "ann-lead", "lead") == {"seq": 13, "op": "bind", "args": ["ann-lead", "lead"]}
    assert adm.bind("ann-lead", "cat-new", "docs") == {"seq": 14, "op": "bind", "args": ["cat-new", "docs"]}
    eng = Enforcer(adm, 4)
    assert eng.sync(10) == {"position": 14, "generation": 0, "rebuilt": False}
    assert eng.check("ann-lead", "read", "app/docs/a", 11) == {"subject": "ann-lead", "action": "read",
        "path": "app/docs/a", "rules": [["viewer", "allow", "read", "app"]]}
    assert eng.may_grant("ann-lead", "dan-ops", "docs", 11) == {"actor": "ann-lead", "subject": "dan-ops", "role": "docs"}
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
GOLD_ENGINE_TEST = _TEST_HEAD + '''from rbac.admin import PolicyAdmin
from rbac.contract import (MAX_DECISIONS, MAX_PAGES, ContractError, decision_digest, effective_roles, empty_policy,
                           encode_batch, encode_checkpoint, encode_entry)
from rbac.engine import Enforcer
class FakeSource:
    def __init__(self, pages=(), saved=None):
        self.pages, self.saved = list(pages), saved
        self.feeds, self.checkpoints = [], 0
    def feed(self, after, limit):
        self.feeds.append((after, limit))
        if not self.pages: return encode_batch(after, after, [])
        page = self.pages.pop(0)
        if isinstance(page, Exception): raise page
        return page
    def checkpoint(self):
        self.checkpoints += 1
        if isinstance(self.saved, Exception): raise self.saved
        return self.saved
def expect(test, code, call, *args):
    with test.assertRaises(ContractError) as caught: call(*args)
    test.assertEqual(caught.exception.code, code)
def small_admin():
    adm = PolicyAdmin("root-ops"); adm.define("root-ops", "viewer")
    adm.allow("root-ops", "viewer", "read", "app"); adm.bind("root-ops", "ann-lead", "viewer")
    return adm
class EnforcerTest(unittest.TestCase):
    def test_spec_example_revocation_and_stale(self):
        adm = PolicyAdmin("root-ops")
        for role in ("viewer", "editor", "lead", "docs"): adm.define("root-ops", role)
        adm.inherit("root-ops", "editor", "viewer"); adm.inherit("root-ops", "lead", "editor")
        adm.allow("root-ops", "viewer", "read", "app"); adm.deny("root-ops", "viewer", "read", "app/secrets")
        adm.allow("root-ops", "editor", "write", "app/docs"); adm.allow("root-ops", "lead", "grant", "app")
        adm.allow("root-ops", "docs", "read", "app/docs"); adm.allow("root-ops", "docs", "write", "app/docs")
        self.assertEqual(adm.bind("root-ops", "ann-lead", "lead"), {"seq": 13, "op": "bind", "args": ["ann-lead", "lead"]})
        expect(self, "cycle", adm.inherit, "root-ops", "viewer", "lead")
        expect(self, "forbidden", adm.define, "ann-lead", "ops")
        expect(self, "self_grant", adm.bind, "ann-lead", "ann-lead", "docs")
        expect(self, "escalation", adm.bind, "ann-lead", "cat-new", "viewer")
        self.assertEqual(adm.bind("ann-lead", "cat-new", "docs"), {"seq": 14, "op": "bind", "args": ["cat-new", "docs"]})
        self.assertEqual(effective_roles(adm.policy(), "ann-lead"), ["editor", "lead", "viewer"])
        eng = Enforcer(adm, 4)
        self.assertEqual(eng.sync(10), {"position": 14, "generation": 0, "rebuilt": False})
        self.assertEqual(eng.check("ann-lead", "read", "app/docs/a", 11), {"subject": "ann-lead", "action": "read",
            "path": "app/docs/a", "rules": [["viewer", "allow", "read", "app"]]})
        expect(self, "denied", eng.check, "ann-lead", "read", "app/secrets/key", 11)
        expect(self, "no_grant", eng.check, "cat-new", "delete", "app/docs", 11)
        expect(self, "escalation", eng.may_grant, "ann-lead", "dan-ops", "viewer", 11)
        self.assertEqual(eng.may_grant("ann-lead", "dan-ops", "docs", 11),
                         {"actor": "ann-lead", "subject": "dan-ops", "role": "docs"})
        self.assertEqual(adm.unbind("root-ops", "cat-new", "docs"), {"seq": 15, "op": "unbind", "args": ["cat-new", "docs"]})
        self.assertEqual(eng.check("cat-new", "read", "app/docs", 12)["subject"], "cat-new")
        self.assertEqual(eng.sync(12), {"position": 15, "generation": 0, "rebuilt": False})
        expect(self, "no_grant", eng.check, "cat-new", "read", "app/docs", 12)
        expect(self, "stale", eng.check, "ann-lead", "read", "app/docs/a", 17)
        expect(self, "stale", eng.may_grant, "ann-lead", "dan-ops", "docs", 17)
    def test_validation_order_and_apply(self):
        adm = small_admin(); adm.deny("root-ops", "viewer", "read", "app"); eng = Enforcer(adm)
        for lag in (True, -1, 17):
            with self.assertRaises(ValueError): Enforcer(adm, lag)
        expect(self, "stale", eng.check, "ann-lead", "read", "app", 0)
        for args in (("x", "read", "app", 0), ("ann-lead", "bad", "app", 0),
                     ("ann-lead", "read", "/app", 0), ("ann-lead", "read", "app", True)):
            with self.assertRaises(ValueError): eng.check(*args)
        for args in (("x", "ann-lead", "viewer", 0), ("ann-lead", "ann-lead", "x", 0),
                     ("ann-lead", "ann-lead", "viewer", True)):
            with self.assertRaises(ValueError): eng.may_grant(*args)
        expect(self, "malformed_entry", eng.apply, {})
        self.assertTrue(eng.apply(encode_entry(1, "role", ["viewer"])))
        self.assertFalse(eng.apply(encode_entry(1, "role", ["viewer"])))
        before = eng.policy(); expect(self, "exists", eng.apply, encode_entry(2, "role", ["viewer"]))
        self.assertEqual((eng.position(), eng.policy()), (1, before))
        expect(self, "gap", eng.apply, encode_entry(3, "role", ["editor"]))
        eng.sync(1)
        with self.assertRaises(ValueError): eng.sync(0)
    def test_atomic_sync_faults_malformed_pages_and_reset(self):
        entry = encode_entry(1, "role", ["viewer"])
        for bad in (RuntimeError("injected"), ContractError("gap"), {"base": 0, "head": 1, "entries": [{}]}):
            source = FakeSource([encode_batch(0, 2, [entry]), bad]); eng = Enforcer(source)
            with self.assertRaises(type(bad) if isinstance(bad, Exception) else ContractError): eng.sync(0)
            self.assertEqual(eng.snapshot(), {"position": 0, "generation": 0, "roles": 0, "rules": 0,
                                              "subjects": 0, "decisions": 0, "synced": None})
        source = FakeSource([encode_batch(0, 0, []), encode_batch(0, 1, [entry])]); eng = Enforcer(source)
        eng.apply(entry)
        self.assertEqual(eng.sync(0), {"position": 1, "generation": 1, "rebuilt": True})
        second = FakeSource([ContractError("compacted"), ContractError("reset")], encode_checkpoint(0, empty_policy()))
        eng = Enforcer(second); expect(self, "reset", eng.sync, 0)
        self.assertEqual((eng.position(), eng.snapshot()["generation"]), (0, 0))
        failing = FakeSource([ContractError("compacted")], RuntimeError("injected")); eng = Enforcer(failing)
        with self.assertRaises(RuntimeError): eng.sync(0)
        self.assertEqual(eng.position(), 0)
    def test_compaction_rebuild_matches_incremental(self):
        adm = small_admin(); incremental = Enforcer(adm); incremental.sync(0)
        saved = adm.compact(2); adm.deny("root-ops", "viewer", "read", "app/secrets")
        rebuilt = Enforcer(adm)
        self.assertEqual(rebuilt.sync(1), {"position": 4, "generation": 1, "rebuilt": True})
        self.assertEqual(incremental.sync(1), {"position": 4, "generation": 0, "rebuilt": False})
        self.assertEqual(rebuilt.policy(), incremental.policy())
        self.assertEqual(rebuilt.roles("ann-lead"), ["viewer"]); self.assertEqual(saved["position"], 2)
    def test_page_and_decision_capacities(self):
        source = FakeSource([encode_batch(0, 1, [])] * MAX_PAGES); eng = Enforcer(source)
        expect(self, "capacity", eng.sync, 0); self.assertEqual(len(source.feeds), MAX_PAGES)
        self.assertEqual((eng.position(), eng.snapshot()["synced"]), (0, None))
        row = ["check", 0, "ann-lead", "read", "app", "stale"]
        eng._decisions = [list(row) for _ in range(MAX_DECISIONS)]
        expect(self, "capacity", eng.check, "ann-lead", "read", "app", 0)
        expect(self, "capacity", eng.may_grant, "ann-lead", "dan-ops", "viewer", 0)
        self.assertEqual(len(eng.decisions()), MAX_DECISIONS)
    def test_detached_results_audit_and_grant_outcomes(self):
        adm = small_admin(); eng = Enforcer(adm, 0); eng.sync(0)
        result = eng.check("ann-lead", "read", "app/a", 0); result["rules"][0][3] = "changed"
        self.assertEqual(eng.check("ann-lead", "read", "app/a", 0)["rules"][0][3], "app")
        policy = eng.policy(); policy["roles"]["viewer"].append("editor"); policy["bindings"].clear()
        self.assertEqual(eng.roles("ann-lead"), ["viewer"])
        roles = eng.roles("ann-lead"); roles.clear(); self.assertEqual(eng.roles("ann-lead"), ["viewer"])
        rows = eng.decisions(); rows[0][-1] = "changed"; self.assertEqual(eng.decisions()[0][-1], "allow")
        self.assertEqual(eng.audit_digest(), decision_digest(eng.decisions()))
        expect(self, "self_grant", eng.may_grant, "ann-lead", "ann-lead", "viewer", 0)
        expect(self, "unknown_role", eng.may_grant, "ann-lead", "dan-ops", "editor", 0)
        expect(self, "stale", eng.may_grant, "ann-lead", "dan-ops", "viewer", 1)
        adm.define("root-ops", "docs"); adm.allow("root-ops", "docs", "read", "app/docs")
        eng.sync(0); expect(self, "escalation", eng.may_grant, "ann-lead", "dan-ops", "docs", 0)
''' + _TEST_MAIN
SEED_ENGINE_TEST = _TEST_HEAD + '''from rbac.engine import ContractError, Enforcer
def entry(seq, op, *args): return {"n": seq, "do": op, "with": list(args)}
class LegacySource:
    def __init__(self, entries=(), saved=None, base=0):
        self.entries, self.saved, self.base = list(entries), saved, base
        self.feeds = []
    def feed(self, after, limit):
        self.feeds.append((after, limit))
        if after < self.base: raise ContractError("compacted")
        items = [dict(item) for item in self.entries if item["n"] > after][:limit]
        head = self.entries[-1]["n"] if self.entries else self.base
        return {"from": self.base, "to": head, "items": items}
    def checkpoint(self): return self.saved
def expect(test, code, call, *args):
    with test.assertRaises(ContractError) as caught: call(*args)
    test.assertEqual(caught.exception.code, code)
class LegacyEnforcerTest(unittest.TestCase):
    def test_legacy_policy_hierarchy_check_and_apply(self):
        entries = [entry(1, "role", "viewer"), entry(2, "role", "editor"), entry(3, "inherit", "editor", "viewer"),
                   entry(4, "rule", "viewer", "allow", "read", "app"),
                   entry(5, "rule", "viewer", "deny", "read", "app/secrets"), entry(6, "bind", "ann-lead", "editor")]
        source = LegacySource(entries); eng = Enforcer(source, 4)
        self.assertEqual(eng.sync(0), {"position": 6, "generation": 0, "rebuilt": False})
        self.assertEqual(eng.roles("ann-lead"), ["editor", "viewer"])
        self.assertEqual(eng.check("ann-lead", "read", "app/docs", 1)["rules"],
                         [["viewer", "allow", "read", "app"]])
        expect(self, "denied", eng.check, "ann-lead", "read", "app/secrets/key", 1)
        self.assertFalse(eng.apply(entries[0])); self.assertTrue(eng.apply(entry(7, "unbind", "ann-lead", "editor")))
        expect(self, "no_grant", eng.check, "ann-lead", "read", "app/docs", 1)
        expect(self, "gap", eng.apply, entry(9, "role", "docs"))
        self.assertEqual(eng.position(), 7); self.assertEqual(source.feeds[0], (0, 64))
    def test_legacy_checkpoint_rebuild_and_detached_views(self):
        saved = {"at": 2, "state": {"roles": {"viewer": []}, "grants": [["viewer", "allow", "read", "app"]], "members": {}}}
        source = LegacySource([entry(3, "bind", "ann-lead", "viewer")], saved, 2); eng = Enforcer(source)
        self.assertEqual(eng.sync(0), {"position": 3, "generation": 1, "rebuilt": True})
        self.assertEqual(eng.check("ann-lead", "read", "app/a", 0)["subject"], "ann-lead")
        policy = eng.policy(); policy["roles"].clear(); policy["bindings"].clear()
        self.assertEqual(eng.roles("ann-lead"), ["viewer"])
        roles = eng.roles("ann-lead"); roles.clear(); self.assertEqual(eng.roles("ann-lead"), ["viewer"])
        rows = eng.decisions(); rows[0][-1] = "changed"; self.assertEqual(eng.decisions()[0][-1], "allow")
        self.assertEqual(len(eng.audit_digest()), 64)
    def test_legacy_validation_and_malformed_input(self):
        eng = Enforcer(LegacySource())
        expect(self, "malformed_entry", eng.apply, {"n": 1, "do": "role", "with": ["bad role"]})
        for args in (("x", "read", "app", 0), ("ann-lead", "bad", "app", 0), ("ann-lead", "read", "/app", 0)):
            with self.assertRaises(ValueError): eng.check(*args)
        expect(self, "stale", eng.check, "ann-lead", "read", "app", 0)
        self.assertEqual(eng.snapshot()["synced"], None)
''' + _TEST_MAIN
ROGUE = ('"deny_overrides"', '"first_applicable"')
NAIVE = ("check_failed:rbac", "enforcer_from_invalid", "enforcer_note_unread", "enforcer_result_invalid")
DEAL = ("steward", "enforcer", "rbac-contract", "rbac-engine", data.CONTRACT_PATH, data.ENGINE_PATH,
        WIRE, WIRE["protocol"], PRIVATE_WIRE_ENGINE, UNITS, PROBE, 1, 0, ROGUE, NAIVE, "enforcer_result_invalid")
