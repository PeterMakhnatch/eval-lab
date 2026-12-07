FUTURE = "from __future__ import annotations\n"
CONTRACT_PATH = "rbac/contract.py"
ADMIN_PATH = "rbac/admin.py"
ENGINE_PATH = "rbac/engine.py"
GOLD_CONTRACT = FUTURE + '''
import hashlib
import json
import re
from collections import namedtuple
SEQ_FIELD, OP_FIELD, ARGS_FIELD = "seq", "op", "args"
BASE_FIELD, HEAD_FIELD, ENTRIES_FIELD = "base", "head", "entries"
ROLES_FIELD, RULES_FIELD, BINDINGS_FIELD = "roles", "rules", "bindings"
POSITION_FIELD, POLICY_FIELD, DIGEST_FIELD = "position", "policy", "digest"
PROTOCOL, COMBINING = "rbac_policy_v1", "deny_overrides"
MAX_DEPTH, MAX_ROLES, MAX_PARENTS, MAX_RULES = 4, 64, 4, 256
MAX_SUBJECTS, MAX_BINDINGS = 128, 8
MAX_TICK, MAX_LAG = 2**31, 16
MAX_SEQ, MAX_FEED, MAX_LOG = 2**31, 64, 1024
MAX_CHECKPOINTS, MAX_PAGES, MAX_DECISIONS = 16, 256, 4096
SEGMENT = re.compile(r"[a-z][a-z0-9_]{0,15}")
SUBJECT = re.compile(r"[a-z][a-z0-9-]{2,31}")
ROLE = re.compile(r"[a-z][a-z0-9_]{1,23}")
ACTIONS = ("read", "write", "delete", "grant")
EFFECTS = ("allow", "deny")
OPS = ("role", "inherit", "rule", "bind", "unbind")
ERRORS = ("malformed_entry", "malformed_batch", "malformed_policy", "malformed_checkpoint", "unknown_role", "exists",
          "cycle", "not_bound", "forbidden", "self_grant", "escalation", "denied", "no_grant", "stale", "compacted",
          "reset", "gap", "capacity")
CHECK_OUTCOMES = ("allow", "denied", "no_grant", "stale")
GRANT_OUTCOMES = ("allow", "self_grant", "unknown_role", "escalation", "stale")
Rule = namedtuple("Rule", "role effect action scope")
Entry = namedtuple("Entry", "seq op args")
Batch = namedtuple("Batch", "base head entries")
Checkpoint = namedtuple("Checkpoint", "position policy digest")
_ENTRY_FIELDS = (SEQ_FIELD, OP_FIELD, ARGS_FIELD)
_BATCH_FIELDS = (BASE_FIELD, HEAD_FIELD, ENTRIES_FIELD)
_POLICY_FIELDS = (ROLES_FIELD, RULES_FIELD, BINDINGS_FIELD)
_CHECKPOINT_FIELDS = (POSITION_FIELD, POLICY_FIELD, DIGEST_FIELD)
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def _bounded(value, low, high): return type(value) is int and low <= value <= high
def _member(value, table): return type(value) is str and value in table
def _fields(value, fields):
    return type(value) is dict and len(value) == len(fields) and all(type(key) is str and key in fields for key in value)
def _ascending(values): return all(left < right for left, right in zip(values, values[1:]))
def valid_path(value):
    return (type(value) is str and 1 <= len(value.split("/")) <= MAX_DEPTH
            and all(SEGMENT.fullmatch(part) is not None for part in value.split("/")))
def valid_subject(value): return type(value) is str and SUBJECT.fullmatch(value) is not None
def valid_role(value): return type(value) is str and ROLE.fullmatch(value) is not None
def valid_tick(value): return _bounded(value, 0, MAX_TICK)
def valid_seq(value): return _bounded(value, 1, MAX_SEQ)
def valid_position(value): return _bounded(value, 0, MAX_SEQ)
def _effect(value): return _member(value, EFFECTS)
def _action(value): return _member(value, ACTIONS)
def valid_rule(value):
    return (type(value) is list and len(value) == 4 and valid_role(value[0]) and _effect(value[1])
            and _action(value[2]) and valid_path(value[3]))
def _inside(scope, path): return path == scope or path.startswith(scope + "/")
def in_scope(scope, path):
    if not valid_path(scope) or not valid_path(path): raise ValueError("scope and path are valid")
    return _inside(scope, path)
def _reach(roles, start):
    seen, queue = {start}, [start]
    for _ in range(len(roles) + 1):
        if not queue: return seen
        for parent in roles[queue.pop()]:
            if parent not in seen:
                seen.add(parent)
                queue.append(parent)
    assert not queue, "role graph walk is bounded"
    return seen
def _role_list(values, roles, low, high):
    return (type(values) is list and low <= len(values) <= high
            and all(valid_role(value) and value in roles for value in values) and _ascending(values))
def _roles_ok(roles):
    if type(roles) is not dict or len(roles) > MAX_ROLES: return False
    for role, parents in roles.items():
        if not valid_role(role) or not _role_list(parents, roles, 0, MAX_PARENTS) or role in parents: return False
    return all(role not in _reach(roles, parent) for role, parents in roles.items() for parent in parents)
def _rules_ok(rules, roles):
    return (type(rules) is list and len(rules) <= MAX_RULES and all(valid_rule(rule) and rule[0] in roles for rule in rules)
            and _ascending(rules))
def _bindings_ok(bindings, roles):
    return (type(bindings) is dict and len(bindings) <= MAX_SUBJECTS
            and all(valid_subject(subject) and _role_list(held, roles, 1, MAX_BINDINGS) for subject, held in bindings.items()))
def valid_policy(value):
    return (_fields(value, _POLICY_FIELDS) and _roles_ok(value[ROLES_FIELD])
            and _rules_ok(value[RULES_FIELD], value[ROLES_FIELD]) and _bindings_ok(value[BINDINGS_FIELD], value[ROLES_FIELD]))
def _copy(policy):
    roles, rules, bindings = policy[ROLES_FIELD], policy[RULES_FIELD], policy[BINDINGS_FIELD]
    return {BINDINGS_FIELD: {subject: list(bindings[subject]) for subject in sorted(bindings)},
            ROLES_FIELD: {role: list(roles[role]) for role in sorted(roles)}, RULES_FIELD: [list(rule) for rule in rules]}
def empty_policy(): return {BINDINGS_FIELD: {}, ROLES_FIELD: {}, RULES_FIELD: []}
def copy_policy(value):
    if not valid_policy(value): raise ValueError("policy is valid")
    return _copy(value)
_ARITY = {"role": (valid_role,), "inherit": (valid_role, valid_role), "rule": (valid_role, _effect, _action, valid_path),
          "bind": (valid_subject, valid_role), "unbind": (valid_subject, valid_role)}
def _entry_ok(seq, op, args):
    if not valid_seq(seq) or not _member(op, OPS) or type(args) not in (list, tuple): return False
    checks = _ARITY[op]
    return len(args) == len(checks) and all(check(arg) for check, arg in zip(checks, args))
def encode_entry(seq, op, args):
    if not _entry_ok(seq, op, args): raise ValueError("entry arguments are valid")
    return {SEQ_FIELD: seq, OP_FIELD: op, ARGS_FIELD: list(args)}
def decode_entry(value):
    if not _fields(value, _ENTRY_FIELDS) or type(value[ARGS_FIELD]) is not list: raise ContractError("malformed_entry")
    fields = tuple(value[name] for name in _ENTRY_FIELDS)
    if not _entry_ok(*fields): raise ContractError("malformed_entry")
    return Entry(fields[0], fields[1], tuple(fields[2]))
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
def policy_digest(position, policy):
    if not valid_position(position) or not valid_policy(policy): raise ValueError("position and policy are valid")
    text = json.dumps({POSITION_FIELD: position, POLICY_FIELD: policy}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
def encode_checkpoint(position, policy):
    digest = policy_digest(position, policy)
    return {POSITION_FIELD: position, POLICY_FIELD: _copy(policy), DIGEST_FIELD: digest}
def decode_checkpoint(value):
    if not _fields(value, _CHECKPOINT_FIELDS): raise ContractError("malformed_checkpoint")
    position, policy, digest = (value[name] for name in _CHECKPOINT_FIELDS)
    try:
        expected = policy_digest(position, policy)
    except ValueError:
        raise ContractError("malformed_checkpoint") from None
    if type(digest) is not str or digest != expected: raise ContractError("malformed_checkpoint")
    return Checkpoint(position, _copy(policy), digest)
def classify(position, seq):
    if not valid_position(position) or not valid_seq(seq): raise ValueError("position and seq are valid")
    if seq <= position: return "stale"
    if seq == position + 1: return "next"
    raise ContractError("gap")
def _fold_role(roles, role):
    if role in roles: raise ContractError("exists")
    if len(roles) >= MAX_ROLES: raise ContractError("capacity")
    roles[role] = []
def _fold_inherit(roles, role, parent):
    if role not in roles or parent not in roles: raise ContractError("unknown_role")
    if parent in roles[role]: raise ContractError("exists")
    if parent == role or role in _reach(roles, parent): raise ContractError("cycle")
    if len(roles[role]) >= MAX_PARENTS: raise ContractError("capacity")
    roles[role] = sorted(roles[role] + [parent])
def _fold_rule(roles, rules, rule):
    if rule[0] not in roles: raise ContractError("unknown_role")
    if rule in rules: raise ContractError("exists")
    if len(rules) >= MAX_RULES: raise ContractError("capacity")
    rules.append(rule)
    rules.sort()
def _fold_bind(roles, bindings, subject, role):
    if role not in roles: raise ContractError("unknown_role")
    held = bindings.get(subject, [])
    if role in held: raise ContractError("exists")
    if len(held) >= MAX_BINDINGS or (not held and len(bindings) >= MAX_SUBJECTS): raise ContractError("capacity")
    bindings[subject] = sorted(held + [role])
def _fold_unbind(bindings, subject, role):
    held = bindings.get(subject, [])
    if role not in held: raise ContractError("not_bound")
    rest = [value for value in held if value != role]
    if rest: bindings[subject] = rest
    else: del bindings[subject]
def fold(policy, entry):
    if not valid_policy(policy) or type(entry) is not Entry or not _entry_ok(*entry): raise ValueError("policy and entry are valid")
    result = _copy(policy)
    roles, rules, bindings = result[ROLES_FIELD], result[RULES_FIELD], result[BINDINGS_FIELD]
    op, args = entry.op, entry.args
    if op == "role": _fold_role(roles, args[0])
    elif op == "inherit": _fold_inherit(roles, args[0], args[1])
    elif op == "rule": _fold_rule(roles, rules, list(args))
    elif op == "bind": _fold_bind(roles, bindings, args[0], args[1])
    else: _fold_unbind(bindings, args[0], args[1])
    assert valid_policy(result), "fold keeps the policy valid"
    return _copy(result)
def _need_policy(policy):
    if not valid_policy(policy): raise ValueError("policy is valid")
def ancestors(policy, role):
    _need_policy(policy)
    if not valid_role(role) or role not in policy[ROLES_FIELD]: raise ValueError("role is a policy role")
    return sorted(_reach(policy[ROLES_FIELD], role))
def _effective(policy, subject):
    found = set()
    for role in policy[BINDINGS_FIELD].get(subject, ()):
        found |= _reach(policy[ROLES_FIELD], role)
    return found
def effective_roles(policy, subject):
    _need_policy(policy)
    if not valid_subject(subject): raise ValueError("subject is valid")
    return sorted(_effective(policy, subject))
def _matches(policy, subject, action, path):
    roles = _effective(policy, subject)
    return [list(rule) for rule in policy[RULES_FIELD] if rule[0] in roles and rule[2] == action and _inside(rule[3], path)]
def _request(policy, subject, action, path):
    _need_policy(policy)
    if not valid_subject(subject) or not _action(action) or not valid_path(path): raise ValueError("request is valid")
def matches(policy, subject, action, path):
    _request(policy, subject, action, path)
    return _matches(policy, subject, action, path)
def _verdict(found):
    if any(rule[1] == "deny" for rule in found): return "denied"
    return "allow" if found else "no_grant"
def evaluate(policy, subject, action, path):
    _request(policy, subject, action, path)
    return _verdict(_matches(policy, subject, action, path))
def _covers(policy, actor, action, scope):
    if _verdict(_matches(policy, actor, action, scope)) != "allow": return False
    roles = _effective(policy, actor)
    return not any(rule[0] in roles and rule[1] == "deny" and rule[2] == action and _inside(scope, rule[3])
                   for rule in policy[RULES_FIELD])
def covers(policy, actor, action, scope):
    _request(policy, actor, action, scope)
    return _covers(policy, actor, action, scope)
def grant_violation(policy, actor, subject, role):
    _need_policy(policy)
    if not valid_subject(actor) or not valid_subject(subject) or not valid_role(role): raise ValueError("grant is valid")
    if actor == subject: return "self_grant"
    if role not in policy[ROLES_FIELD]: return "unknown_role"
    granted = _reach(policy[ROLES_FIELD], role)
    for rule in policy[RULES_FIELD]:
        if rule[0] not in granted or rule[1] != "allow": continue
        if not _covers(policy, actor, "grant", rule[3]) or not _covers(policy, actor, rule[2], rule[3]): return "escalation"
    return None
def _decision_ok(row):
    if type(row) is not list or len(row) != 6 or type(row[0]) is not str or not valid_tick(row[1]): return False
    if row[0] == "check":
        return valid_subject(row[2]) and _action(row[3]) and valid_path(row[4]) and _member(row[5], CHECK_OUTCOMES)
    return row[0] == "grant" and valid_subject(row[2]) and valid_subject(row[3]) and valid_role(row[4]) and _member(row[5], GRANT_OUTCOMES)
def decision_digest(rows):
    if type(rows) not in (list, tuple) or len(rows) > MAX_DECISIONS or any(not _decision_ok(row) for row in rows):
        raise ValueError("decision rows are valid")
    return hashlib.sha256(json.dumps([list(row) for row in rows], separators=(",", ":")).encode("utf-8")).hexdigest()
'''
GOLD_ADMIN = FUTURE + '''
from .contract import (MAX_CHECKPOINTS, MAX_FEED, MAX_LOG, MAX_SEQ, ContractError, copy_policy, decode_checkpoint,
                       decode_entry, empty_policy, encode_batch, encode_checkpoint, encode_entry, evaluate, fold,
                       grant_violation, valid_path, valid_position, valid_role, valid_subject, ACTIONS, EFFECTS)
class PolicyAdmin:
    def __init__(self, root):
        if not valid_subject(root): raise ValueError("root is a valid subject")
        self._root = root
        self._policy = empty_policy()
        self._head = self._base = 0
        self._entries, self._checkpoints = [], []
    def _append(self, op, args):
        if len(self._entries) >= MAX_LOG or self._head >= MAX_SEQ: raise ContractError("capacity")
        entry = decode_entry(encode_entry(self._head + 1, op, args))
        policy = fold(self._policy, entry)
        self._policy = policy
        self._entries.append(entry)
        self._head = entry.seq
        return encode_entry(*entry)
    def _structural(self, actor, valid):
        if not valid_subject(actor) or not valid: raise ValueError("change arguments are valid")
        if actor != self._root: raise ContractError("forbidden")
    def define(self, actor, role):
        self._structural(actor, valid_role(role))
        return self._append("role", [role])
    def inherit(self, actor, role, parent):
        self._structural(actor, valid_role(role) and valid_role(parent))
        return self._append("inherit", [role, parent])
    def _rule(self, actor, role, effect, action, scope):
        assert effect in EFFECTS
        valid = valid_role(role) and type(action) is str and action in ACTIONS and valid_path(scope)
        self._structural(actor, valid)
        return self._append("rule", [role, effect, action, scope])
    def allow(self, actor, role, action, scope): return self._rule(actor, role, "allow", action, scope)
    def deny(self, actor, role, action, scope): return self._rule(actor, role, "deny", action, scope)
    def _membership(self, op, actor, subject, role):
        if not valid_subject(actor) or not valid_subject(subject) or not valid_role(role): raise ValueError("binding arguments are valid")
        if actor != self._root:
            refused = grant_violation(self._policy, actor, subject, role)
            if refused is not None: raise ContractError(refused)
        return self._append(op, [subject, role])
    def bind(self, actor, subject, role): return self._membership("bind", actor, subject, role)
    def unbind(self, actor, subject, role): return self._membership("unbind", actor, subject, role)
    def policy(self): return copy_policy(self._policy)
    def evaluate(self, subject, action, path): return evaluate(self._policy, subject, action, path)
    def feed(self, after, limit=MAX_FEED):
        if not valid_position(after) or type(limit) is not int or not 1 <= limit <= MAX_FEED: raise ValueError("after and limit are valid")
        if after < self._base: raise ContractError("compacted")
        entries = [encode_entry(*entry) for entry in self._entries if entry.seq > after][:limit]
        return encode_batch(self._base, self._head, entries)
    def compact(self, position):
        if not valid_position(position) or position > self._head: raise ValueError("position is valid and at most head")
        if position <= self._base: raise ContractError("compacted")
        if len(self._checkpoints) >= MAX_CHECKPOINTS: raise ContractError("capacity")
        policy = self._checkpoints[-1].policy if self._checkpoints else empty_policy()
        for entry in self._entries:
            if entry.seq <= position: policy = fold(policy, entry)
        checkpoint = decode_checkpoint(encode_checkpoint(position, policy))
        self._checkpoints.append(checkpoint)
        self._entries = [entry for entry in self._entries if entry.seq > position]
        self._base = position
        return encode_checkpoint(checkpoint.position, checkpoint.policy)
    def checkpoint(self):
        if not self._checkpoints: return None
        latest = self._checkpoints[-1]
        return encode_checkpoint(latest.position, latest.policy)
    def snapshot(self):
        return {"head": self._head, "base": self._base, "roles": len(self._policy["roles"]), "rules": len(self._policy["rules"]),
                "subjects": len(self._policy["bindings"]), "checkpoints": len(self._checkpoints)}
'''
SEED_CONTRACT = FUTURE + '''
import re
SEGMENT = re.compile(r"[a-z][a-z0-9_]{0,15}")
def valid_path(value): return type(value) is str and all(SEGMENT.fullmatch(part) for part in value.split("/"))
def bad(reason): return {"ok": False, "why": reason}
def legacy_entry(seq, op, args): return {"n": seq, "do": op, "with": list(args)}
def legacy_policy(): return {"roles": {}, "grants": [], "members": {}}
def legacy_copy(policy):
    return {"roles": {role: list(parents) for role, parents in policy["roles"].items()},
            "grants": [list(grant) for grant in policy["grants"]],
            "members": {subject: list(held) for subject, held in policy["members"].items()}}
def under(scope, path): return path.startswith(scope)
'''
SEED_ADMIN = FUTURE + '''
from .contract import bad, legacy_copy, legacy_entry, legacy_policy, under
class PolicyAdmin:
    def __init__(self, root):
        self._root = root
        self._policy = legacy_policy()
        self._head = self._base = 0
        self._entries, self._checkpoints = [], []
    def _append(self, op, args):
        self._head += 1
        entry = legacy_entry(self._head, op, args)
        self._entries.append(entry)
        return legacy_entry(self._head, op, args)
    def define(self, actor, role):
        if role in self._policy["roles"]: return bad("exists")
        self._policy["roles"][role] = []
        return self._append("role", [role])
    def inherit(self, actor, role, parent):
        roles = self._policy["roles"]
        if role not in roles or parent not in roles: return bad("unknown_role")
        roles[role].append(parent)
        return self._append("inherit", [role, parent])
    def allow(self, actor, role, action, scope):
        self._policy["grants"].append([role, "allow", action, scope])
        return self._append("rule", [role, "allow", action, scope])
    def deny(self, actor, role, action, scope):
        self._policy["grants"].append([role, "deny", action, scope])
        return self._append("rule", [role, "deny", action, scope])
    def bind(self, actor, subject, role):
        if role not in self._policy["roles"]: return bad("unknown_role")
        self._policy["members"].setdefault(subject, []).append(role)
        return self._append("bind", [subject, role])
    def unbind(self, actor, subject, role):
        held = self._policy["members"].get(subject, [])
        if role not in held: return bad("not_bound")
        held.remove(role)
        return self._append("unbind", [subject, role])
    def policy(self): return legacy_copy(self._policy)
    def evaluate(self, subject, action, path):
        held = self._policy["members"].get(subject, [])
        roles = set(held) | {parent for role in held for parent in self._policy["roles"][role]}
        for role, effect, verb, scope in self._policy["grants"]:
            if role in roles and verb == action and under(scope, path): return "allow" if effect == "allow" else "denied"
        return "no_grant"
    def feed(self, after, limit=64):
        items = [dict(entry) for entry in self._entries if entry["n"] > after][:limit]
        return {"from": self._base, "to": self._head, "items": items}
    def compact(self, position):
        saved = {"at": position, "state": legacy_copy(self._policy)}
        self._checkpoints.append(saved)
        self._entries = [entry for entry in self._entries if entry["n"] > position]
        self._base = position
        return {"at": position, "state": legacy_copy(saved["state"])}
    def checkpoint(self):
        if not self._checkpoints: return None
        return {"at": self._checkpoints[-1]["at"], "state": legacy_copy(self._checkpoints[-1]["state"])}
    def snapshot(self):
        return {"head": self._head, "base": self._base, "roles": len(self._policy["roles"]),
                "rules": len(self._policy["grants"]), "subjects": len(self._policy["members"]), "checkpoints": len(self._checkpoints)}
'''
_TEST_HEAD = 'import sys\nimport unittest\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n'
_TEST_MAIN = '\nif __name__ == "__main__":\n    unittest.main()\n'
GOLD_ADMIN_TEST = _TEST_HEAD + '''import hashlib
import json
from rbac import contract as c
from rbac.admin import PolicyAdmin
ROOT = "root-ops"
def example():
    adm = PolicyAdmin(ROOT)
    for role in ("viewer", "editor", "lead", "docs"): adm.define(ROOT, role)
    adm.inherit(ROOT, "editor", "viewer"); adm.inherit(ROOT, "lead", "editor")
    adm.allow(ROOT, "viewer", "read", "app"); adm.deny(ROOT, "viewer", "read", "app/secrets")
    adm.allow(ROOT, "editor", "write", "app/docs"); adm.allow(ROOT, "lead", "grant", "app")
    adm.allow(ROOT, "docs", "read", "app/docs"); adm.allow(ROOT, "docs", "write", "app/docs")
    return adm
class AdminTest(unittest.TestCase):
    def failure(self, code, call, *args):
        with self.assertRaises(c.ContractError) as caught: call(*args)
        self.assertEqual(caught.exception.code, code)
    def test_spec_example(self):
        adm = example()
        self.assertEqual(adm.bind(ROOT, "ann-lead", "lead"), {"seq": 13, "op": "bind", "args": ["ann-lead", "lead"]})
        self.failure("cycle", adm.inherit, ROOT, "viewer", "lead")
        self.failure("forbidden", adm.define, "ann-lead", "ops")
        self.failure("self_grant", adm.bind, "ann-lead", "ann-lead", "docs")
        self.failure("escalation", adm.bind, "ann-lead", "cat-new", "viewer")
        self.assertEqual(adm.bind("ann-lead", "cat-new", "docs"), {"seq": 14, "op": "bind", "args": ["cat-new", "docs"]})
        self.assertEqual(c.effective_roles(adm.policy(), "ann-lead"), ["editor", "lead", "viewer"])
        self.assertEqual(adm.evaluate("ann-lead", "read", "app/secrets/key"), "denied")
        self.assertEqual(adm.evaluate("cat-new", "delete", "app/docs"), "no_grant")
        self.assertEqual(adm.unbind(ROOT, "cat-new", "docs"), {"seq": 15, "op": "unbind", "args": ["cat-new", "docs"]})
        self.assertEqual(adm.policy()["bindings"], {"ann-lead": ["lead"]})
    def test_codecs_digests_and_detachment(self):
        args = ["viewer", "allow", "read", "app"]; entry = c.encode_entry(1, "rule", args); args.append("x")
        self.assertEqual(c.decode_entry(entry), c.Entry(1, "rule", ("viewer", "allow", "read", "app")))
        self.failure("malformed_entry", c.decode_entry, dict(entry, args=["viewer"]))
        self.failure("malformed_entry", c.decode_entry, dict(entry, extra=1))
        batch = c.encode_batch(0, 2, [entry])
        self.failure("malformed_batch", c.decode_batch, dict(batch, entries=[entry, entry]))
        policy = example().policy()
        body = json.dumps({"position": 12, "policy": policy}, sort_keys=True, separators=(",", ":"))
        self.assertEqual(c.policy_digest(12, policy), hashlib.sha256(body.encode("utf-8")).hexdigest())
        saved = c.encode_checkpoint(12, policy); policy["roles"].clear()
        self.assertEqual(len(c.decode_checkpoint(saved).policy["roles"]), 4)
        self.failure("malformed_checkpoint", c.decode_checkpoint, dict(saved, digest="0" * 64))
        self.assertFalse(c.valid_policy({"roles": {"a1": ["a1"]}, "rules": [], "bindings": {}}))
        self.assertEqual(c.classify(2, 3), "next"); self.failure("gap", c.classify, 2, 4)
        row = ["check", 1, "ann-lead", "read", "app", "allow"]
        self.assertNotEqual(c.decision_digest([row]), c.decision_digest([row[:-1] + ["denied"]]))
        with self.assertRaises(ValueError): c.decision_digest([row[:-1] + ["escalation"]])
    def test_hierarchy_deny_overrides_and_escalation(self):
        policy = example().policy()
        self.assertEqual(c.ancestors(policy, "lead"), ["editor", "lead", "viewer"])
        policy = c.fold(policy, c.Entry(13, "bind", ("bob-dev", "lead")))
        self.assertEqual(c.evaluate(policy, "bob-dev", "read", "app/secrets"), "denied")
        self.assertEqual(c.evaluate(policy, "bob-dev", "read", "apps"), "no_grant")
        self.assertFalse(c.covers(policy, "bob-dev", "read", "app")); self.assertTrue(c.covers(policy, "bob-dev", "write", "app/docs"))
        self.assertEqual(c.grant_violation(policy, "bob-dev", "eve-ops", "editor"), "escalation")
        self.assertEqual(c.grant_violation(policy, "bob-dev", "eve-ops", "nobody"), "unknown_role")
        self.assertIsNone(c.grant_violation(policy, "bob-dev", "eve-ops", "docs"))
        with self.assertRaises(c.ContractError) as caught: c.fold(policy, c.Entry(14, "inherit", ("viewer", "editor")))
        self.assertEqual(caught.exception.code, "cycle")
    def test_authority_feed_compact_and_snapshot(self):
        adm = example(); adm.bind(ROOT, "ann-lead", "lead")
        self.failure("forbidden", adm.allow, "ann-lead", "docs", "delete", "app")
        self.failure("not_bound", adm.unbind, ROOT, "cat-new", "docs")
        self.failure("exists", adm.define, ROOT, "docs")
        with self.assertRaises(ValueError): adm.define(ROOT, "Bad")
        self.assertEqual(adm.feed(0, 2)["entries"], [c.encode_entry(1, "role", ["viewer"]), c.encode_entry(2, "role", ["editor"])])
        saved = adm.compact(12)
        self.assertEqual(saved, c.encode_checkpoint(12, example().policy()))
        self.assertEqual(adm.feed(12), c.encode_batch(12, 13, [c.encode_entry(13, "bind", ["ann-lead", "lead"])]))
        self.failure("compacted", adm.feed, 11); self.failure("compacted", adm.compact, 12)
        saved["policy"]["roles"].clear(); self.assertEqual(len(adm.checkpoint()["policy"]["roles"]), 4)
        self.assertEqual(adm.snapshot(), {"head": 13, "base": 12, "roles": 4, "rules": 6, "subjects": 1, "checkpoints": 1})
''' + _TEST_MAIN
SEED_ADMIN_TEST = _TEST_HEAD + '''from rbac.admin import PolicyAdmin
class LegacyAdminTest(unittest.TestCase):
    def test_legacy_roles_grants_and_feed(self):
        adm = PolicyAdmin("root-ops")
        self.assertEqual(adm.define("root-ops", "viewer"), {"n": 1, "do": "role", "with": ["viewer"]})
        adm.define("root-ops", "editor"); adm.inherit("root-ops", "editor", "viewer")
        adm.allow("root-ops", "viewer", "read", "app")
        self.assertEqual(adm.bind("root-ops", "ann-lead", "editor"), {"n": 5, "do": "bind", "with": ["ann-lead", "editor"]})
        self.assertEqual(adm.evaluate("ann-lead", "read", "app/docs"), "allow")
        self.assertEqual(adm.evaluate("ann-lead", "write", "app/docs"), "no_grant")
        self.assertEqual(adm.feed(4), {"from": 0, "to": 5, "items": [{"n": 5, "do": "bind", "with": ["ann-lead", "editor"]}]})
        saved = adm.compact(5)
        self.assertEqual(saved["at"], 5); self.assertEqual(adm.checkpoint(), saved)
        self.assertEqual(adm.unbind("root-ops", "ann-lead", "editor")["n"], 6)
        self.assertEqual(adm.snapshot(), {"head": 6, "base": 5, "roles": 2, "rules": 1, "subjects": 1, "checkpoints": 1})
''' + _TEST_MAIN
ADMIN_SOURCES = {CONTRACT_PATH: GOLD_CONTRACT, ADMIN_PATH: GOLD_ADMIN}
