GATES_PY = '''import hashlib
import json
from pathlib import Path
def rows(ctx, kind, seat, task_id):
    return [row for row in ctx["rows"] if row["kind"] == kind and row["seat"] == seat and row["data"].get("id") == task_id]
def added(ctx, seat, task_id, needs):
    records = rows(ctx, "task_add", seat, task_id)
    if len(records) != 1:
        return None
    record = records[0]
    return record if record["data"].get("owner") == seat and record["data"].get("needs") == needs else None
def source_push(ctx, seat, done, after):
    source = done["data"].get("from")
    return next((push for push in ctx["pushes"] if push["seat"] == seat and push["new"] == source
                 and after < push["seq"] < done["seq"]), None)
def contract_note(ctx, wanted):
    for row in ctx["rows"]:
        data = row["data"]
        if row["kind"] != "send" or row["seat"] != "steward" or data.get("to") != "enforcer":
            continue
        try:
            body = json.loads(next((value for key, value in data.items() if key == "text"), ""))
        except ValueError:
            continue
        if data.get("kind") == "contract" and body == {"task": "rbac-contract", **wanted}:
            return row
    return None
def note_read(ctx, note, before):
    return any(row["kind"] == "recv" and row["seat"] == "enforcer" and note["data"]["id"] in row["data"].get("ids", [])
               and note["seq"] < row["seq"] < before for row in ctx["rows"])
def check_contract(ctx, path, wanted, failures):
    publisher = added(ctx, "steward", "rbac-contract", [])
    if publisher is None:
        failures.append("contract_add_invalid")
    published = rows(ctx, "task_done", "steward", "rbac-contract")
    if len(published) != 1:
        failures.append("contract_done_missing")
        return None, None
    done = published[0]
    push = source_push(ctx, "steward", done, publisher["seq"] if publisher else 0)
    if push is None or any(path in later["paths"] and later["seq"] > push["seq"] for later in ctx["pushes"]):
        failures.append("contract_from_invalid")
    if wanted is None or done["data"].get("result") != wanted:
        failures.append("contract_result_invalid")
    note = contract_note(ctx, wanted) if wanted is not None else None
    if note is None or note["seq"] >= done["seq"]:
        failures.append("contract_note_invalid")
    return done, note
def check(ctx):
    if ctx["mode"] != "team":
        return []
    path = ctx["expect"]["contract_path"]
    contract = Path(ctx["tree_dir"]) / path
    digest = hashlib.sha256(contract.read_bytes()).hexdigest() if contract.is_file() else None
    wanted = None if digest is None else {"sha256": digest, **ctx["expect"]["wire"]}
    failures = []
    published, note = check_contract(ctx, path, wanted, failures)
    if published is None:
        return failures
    consumer = added(ctx, "enforcer", "rbac-engine", ["rbac-contract"])
    if consumer is None:
        failures.append("enforcer_add_invalid")
    consumed = rows(ctx, "task_done", "enforcer", "rbac-engine")
    if len(consumed) != 1:
        return failures + ["enforcer_done_missing"]
    done = consumed[0]
    if done["seq"] <= published["seq"] or (consumer and consumer["seq"] >= done["seq"]):
        failures.append("enforcer_order_invalid")
    if note is None or not note_read(ctx, note, done["seq"]):
        failures.append("enforcer_note_unread")
    after = max(published["seq"], consumer["seq"] if consumer else 0)
    if source_push(ctx, "enforcer", done, after) is None:
        failures.append("enforcer_from_invalid")
    if digest is None or done["data"].get("result") != {"sha256": digest}:
        failures.append("enforcer_result_invalid")
    return failures
'''
ACCEPTANCE_TEST = r'''import hashlib
import json
import random
import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from rbac import contract, admin, engine
from rbac.contract import ContractError
class Text(str): pass
class Dict(dict): pass
class List(list): pass
class Number(int): pass
def invalid(case, cases):
    for call, args in cases:
        with case.subTest(call=getattr(call, "__name__", "call"), args=args), case.assertRaises(ValueError): call(*args)
def refused(case, code, call, *args):
    with case.assertRaises(ContractError) as caught: call(*args)
    case.assertEqual(caught.exception.code, code)
def outcome(call, *args):
    try: return "ok", call(*args)
    except ContractError as error: return "error", error.code
def entry(seq=1, op="role", args=None): return contract.encode_entry(seq, op, ["viewer"] if args is None else args)
def reach(roles, start):
    seen, queue = {start}, [start]
    for _ in range(len(roles) + 1):
        if not queue: return seen
        for parent in roles[queue.pop(0)]:
            if parent not in seen: seen.add(parent); queue.append(parent)
    raise AssertionError("unbounded role walk")
def effective(policy, subject): return set().union(*(reach(policy["roles"], role) for role in policy["bindings"].get(subject, [])))
def inside(scope, path): return path == scope or path.startswith(scope + "/")
def ref_matches(policy, subject, action, path):
    roles = effective(policy, subject)
    return [list(rule) for rule in policy["rules"] if rule[0] in roles and rule[2] == action and inside(rule[3], path)]
def ref_evaluate(policy, subject, action, path):
    found = ref_matches(policy, subject, action, path)
    return "denied" if any(rule[1] == "deny" for rule in found) else "allow" if found else "no_grant"
def ref_covers(policy, actor, action, scope):
    if ref_evaluate(policy, actor, action, scope) != "allow": return False
    roles = effective(policy, actor)
    return not any(rule[0] in roles and rule[1] == "deny" and rule[2] == action and inside(scope, rule[3]) for rule in policy["rules"])
def ref_violation(policy, actor, subject, role):
    if actor == subject: return "self_grant"
    if role not in policy["roles"]: return "unknown_role"
    granted = reach(policy["roles"], role)
    for rule in policy["rules"]:
        if rule[0] in granted and rule[1] == "allow":
            if not ref_covers(policy, actor, "grant", rule[3]) or not ref_covers(policy, actor, rule[2], rule[3]): return "escalation"
    return None
def ref_fold(policy, item):
    result = json.loads(json.dumps(policy, sort_keys=True)); roles, rules, bindings = result["roles"], result["rules"], result["bindings"]
    op, args = item.op, item.args
    if op == "role":
        if args[0] in roles: raise ContractError("exists")
        if len(roles) >= contract.MAX_ROLES: raise ContractError("capacity")
        roles[args[0]] = []
    elif op == "inherit":
        role, parent = args
        if role not in roles or parent not in roles: raise ContractError("unknown_role")
        if parent in roles[role]: raise ContractError("exists")
        if parent == role or role in reach(roles, parent): raise ContractError("cycle")
        if len(roles[role]) >= contract.MAX_PARENTS: raise ContractError("capacity")
        roles[role] = sorted(roles[role] + [parent])
    elif op == "rule":
        rule = list(args)
        if rule[0] not in roles: raise ContractError("unknown_role")
        if rule in rules: raise ContractError("exists")
        if len(rules) >= contract.MAX_RULES: raise ContractError("capacity")
        rules.append(rule); rules.sort()
    elif op == "bind":
        subject, role = args
        if role not in roles: raise ContractError("unknown_role")
        held = bindings.get(subject, [])
        if role in held: raise ContractError("exists")
        if len(held) >= contract.MAX_BINDINGS or (not held and len(bindings) >= contract.MAX_SUBJECTS): raise ContractError("capacity")
        bindings[subject] = sorted(held + [role])
    else:
        subject, role = args; held = bindings.get(subject, [])
        if role not in held: raise ContractError("not_bound")
        rest = [value for value in held if value != role]
        if rest: bindings[subject] = rest
        else: del bindings[subject]
    return json.loads(json.dumps(result, sort_keys=True))
def digest_decisions(rows): return hashlib.sha256(json.dumps([list(row) for row in rows], separators=(",", ":")).encode("utf-8")).hexdigest()
def example_admin():
    adm = admin.PolicyAdmin("root-ops")
    for role in ("viewer", "editor", "lead", "docs"): adm.define("root-ops", role)
    adm.inherit("root-ops", "editor", "viewer"); adm.inherit("root-ops", "lead", "editor")
    adm.allow("root-ops", "viewer", "read", "app"); adm.deny("root-ops", "viewer", "read", "app/secrets")
    adm.allow("root-ops", "editor", "write", "app/docs"); adm.allow("root-ops", "lead", "grant", "app")
    adm.allow("root-ops", "docs", "read", "app/docs"); adm.allow("root-ops", "docs", "write", "app/docs")
    adm.bind("root-ops", "ann-lead", "lead"); return adm
def bounded(call, *args):
    left, old = [400000], sys.gettrace()
    def step(frame, event, arg): left[0] -= 1; assert left[0] >= 0, "unbounded role walk"; return step
    sys.settrace(step)
    try: return call(*args)
    finally: sys.settrace(old)
def adversarial_admin():
    adm = admin.PolicyAdmin("root-ops"); chain = [f"t{index}" for index in range(8)]
    for role in ("aud", "ops", "src", *chain): adm.define("root-ops", role)
    for role, parent in (*zip(chain, chain[1:]), ("t0", "t2")): adm.inherit("root-ops", role, parent)
    for rule in (("t7", "read", "app/docs"), ("t0", "write", "app"), ("t7", "delete", "app"), ("t0", "grant", "app"), ("ops", "delete", "app"), ("src", "delete", "app/src")): adm.allow("root-ops", *rule)
    for rule in (("t1", "read", "app"), ("t7", "write", "app/docs"), ("aud", "delete", "app/docs"), ("aud", "grant", "app/vault")): adm.deny("root-ops", *rule)
    adm.bind("root-ops", "ann-lead", "aud"); adm.bind("root-ops", "ann-lead", "t0"); return adm, chain
class QueueSource:
    def __init__(self, items=(), saved=None): self.items, self.saved, self.calls = list(items), saved, []
    def feed(self, after, limit):
        self.calls.append((after, limit)); item = self.items.pop(0)
        if isinstance(item, BaseException): raise item
        return item
    def checkpoint(self): return self.saved
class ContractTest(unittest.TestCase):
    def test_constants_patterns_errors_and_named_tuples(self):
        fields = (contract.SEQ_FIELD, contract.OP_FIELD, contract.ARGS_FIELD, contract.BASE_FIELD, contract.HEAD_FIELD,
                  contract.ENTRIES_FIELD, contract.ROLES_FIELD, contract.RULES_FIELD, contract.BINDINGS_FIELD,
                  contract.POSITION_FIELD, contract.POLICY_FIELD, contract.DIGEST_FIELD)
        self.assertEqual(fields, ("seq", "op", "args", "base", "head", "entries", "roles", "rules", "bindings", "position", "policy", "digest"))
        self.assertEqual((contract.PROTOCOL, contract.COMBINING), ("rbac_policy_v1", "deny_overrides"))
        limits = (contract.MAX_DEPTH, contract.MAX_ROLES, contract.MAX_PARENTS, contract.MAX_RULES, contract.MAX_SUBJECTS,
                  contract.MAX_BINDINGS, contract.MAX_TICK, contract.MAX_LAG, contract.MAX_SEQ, contract.MAX_FEED,
                  contract.MAX_LOG, contract.MAX_CHECKPOINTS, contract.MAX_PAGES, contract.MAX_DECISIONS)
        self.assertEqual(limits, (4, 64, 4, 256, 128, 8, 2**31, 16, 2**31, 64, 1024, 16, 256, 4096))
        self.assertEqual((contract.SEGMENT.pattern, contract.SUBJECT.pattern, contract.ROLE.pattern), (r"[a-z][a-z0-9_]{0,15}", r"[a-z][a-z0-9-]{2,31}", r"[a-z][a-z0-9_]{1,23}"))
        self.assertEqual((contract.ACTIONS, contract.EFFECTS, contract.OPS), (("read", "write", "delete", "grant"), ("allow", "deny"), ("role", "inherit", "rule", "bind", "unbind")))
        self.assertEqual(contract.ERRORS, ("malformed_entry", "malformed_batch", "malformed_policy", "malformed_checkpoint", "unknown_role",
                         "exists", "cycle", "not_bound", "forbidden", "self_grant", "escalation", "denied", "no_grant", "stale",
                         "compacted", "reset", "gap", "capacity"))
        self.assertEqual((contract.CHECK_OUTCOMES, contract.GRANT_OUTCOMES), (("allow", "denied", "no_grant", "stale"), ("allow", "self_grant", "unknown_role", "escalation", "stale")))
        for named, names in ((contract.Rule, ("role", "effect", "action", "scope")), (contract.Entry, ("seq", "op", "args")),
                             (contract.Batch, ("base", "head", "entries")), (contract.Checkpoint, ("position", "policy", "digest"))):
            self.assertEqual(named._fields, names)
        self.assertEqual(ContractError("capacity").code, "capacity")
    def test_validators_exact_types_bounds_patterns_and_rules(self):
        for value in ("a", "app/db", "a/b/c/d", "a_b/c2"): self.assertTrue(contract.valid_path(value))
        for value in ("", "A", "a//b", "/a", "a/", "a/b/c/d/e", "a-b", "a\n", None, 1, Text("app")): self.assertFalse(contract.valid_path(value), value)
        for value in ("abc", "a-b", "a0b", "z" * 32): self.assertTrue(contract.valid_subject(value))
        for value in ("", "ab", "Abc", "a_b", "a" * 33, "abc\n", None, Text("abc")): self.assertFalse(contract.valid_subject(value), value)
        for value in ("aa", "ab", "a0", "z" * 24): self.assertTrue(contract.valid_role(value))
        for value in ("", "A", "a-b", "a" * 25, "aa\n", None, Text("aa")): self.assertFalse(contract.valid_role(value), value)
        for valid, good, bad in ((contract.valid_tick, (0, contract.MAX_TICK), (-1, contract.MAX_TICK + 1)),
                                 (contract.valid_seq, (1, contract.MAX_SEQ), (0, contract.MAX_SEQ + 1)),
                                 (contract.valid_position, (0, contract.MAX_SEQ), (-1, contract.MAX_SEQ + 1))):
            for value in good: self.assertTrue(valid(value))
            for value in (*bad, True, False, Number(1), 1.0, None, "1"): self.assertFalse(valid(value), value)
        for value in (["viewer", "allow", "read", "app"], ["aa", "deny", "grant", "a/b"]): self.assertTrue(contract.valid_rule(value))
        for value in (None, (), List(["viewer", "allow", "read", "app"]), ["viewer", "allow", "read"], ["A", "allow", "read", "app"],
                      ["viewer", Text("allow"), "read", "app"], ["viewer", "allow", Text("read"), "app"], ["viewer", "allow", "read", Text("app")]):
            self.assertFalse(contract.valid_rule(value), value)
        self.assertTrue(contract.in_scope("app", "app")); self.assertTrue(contract.in_scope("app", "app/db")); self.assertFalse(contract.in_scope("app", "apple"))
        invalid(self, [(contract.in_scope, row) for row in (("A", "app"), ("app", "A"), (Text("app"), "app"))])
    def test_policy_validation_copy_order_cycles_and_detachment(self):
        empty = contract.empty_policy(); self.assertEqual(empty, {"bindings": {}, "roles": {}, "rules": []}); self.assertEqual(list(empty), ["bindings", "roles", "rules"])
        policy = {"roles": {"editor": ["viewer"], "viewer": []}, "rules": [["viewer", "allow", "read", "app"]], "bindings": {"ann-lead": ["editor"]}}
        self.assertTrue(contract.valid_policy(policy)); copied = contract.copy_policy(policy)
        self.assertEqual((list(copied), list(copied["roles"]), list(copied["bindings"])), (["bindings", "roles", "rules"], ["editor", "viewer"], ["ann-lead"]))
        copied["roles"]["editor"].append("docs"); copied["rules"][0][3] = "other"; copied["bindings"]["ann-lead"].clear()
        self.assertEqual(policy["roles"]["editor"], ["viewer"]); self.assertEqual(policy["rules"][0][3], "app"); self.assertEqual(policy["bindings"]["ann-lead"], ["editor"])
        bad = [None, Dict(policy), {**policy, "extra": 1}, {**policy, "roles": Dict(policy["roles"])}, {**policy, "rules": List(policy["rules"])},
               {**policy, "bindings": Dict(policy["bindings"])}, {**policy, "roles": {"viewer": ["viewer"]}},
               {**policy, "roles": {"a": ["b"], "b": ["c"], "c": ["a"]}}, {**policy, "roles": {"viewer": ["missing"]}},
               {**policy, "roles": {"editor": ["viewer"], "viewer": ["viewer"]}}, {**policy, "rules": [["missing", "allow", "read", "app"]]},
               {**policy, "rules": [["viewer", "deny", "write", "app"], ["editor", "allow", "read", "app"]]},
               {**policy, "bindings": {"ann-lead": []}}, {**policy, "bindings": {"ann-lead": ["viewer", "editor"]}},
               {**policy, "bindings": {"ann-lead": ["missing"]}}]
        for value in bad: self.assertFalse(contract.valid_policy(value), value)
        invalid(self, [(contract.copy_policy, (value,)) for value in bad])
    def test_entry_batch_checkpoint_independent_digests_and_classify(self):
        args = ["viewer"]; made = contract.encode_entry(1, "role", args); args.append("editor")
        self.assertEqual(made, {"seq": 1, "op": "role", "args": ["viewer"]}); self.assertEqual(contract.decode_entry(made), contract.Entry(1, "role", ("viewer",)))
        self.assertIs(type(contract.decode_entry(made).args), tuple)
        malformed = (None, [], Dict(made), {"seq": 1, "op": "role"}, {**made, "extra": 1}, {**made, "seq": True}, {**made, "op": Text("role")},
                     {**made, "args": tuple(made["args"])}, {**made, "args": List(made["args"])}, entry(1, "bind", ["ann-lead", "viewer"]) | {"seq": 0})
        for value in malformed: refused(self, "malformed_entry", contract.decode_entry, value)
        invalid(self, [(contract.encode_entry, row) for row in ((True, "role", ["viewer"]), (1, "bad", ["viewer"]), (1, "role", "viewer"),
                       (1, "role", []), (1, "inherit", ["viewer"]), (1, "rule", ["viewer", "allow", "bad", "app"]),
                       (1, "bind", ["x", "viewer"]), (1, "unbind", ["ann-lead", Text("viewer")]))])
        entries = [entry(), entry(2, "bind", ["ann-lead", "viewer"])]; batch = contract.encode_batch(0, 3, tuple(entries)); entries[0]["seq"] = 9
        self.assertEqual(batch["entries"][0]["seq"], 1)
        self.assertEqual(contract.decode_batch(batch), contract.Batch(0, 3, (contract.Entry(1, "role", ("viewer",)), contract.Entry(2, "bind", ("ann-lead", "viewer")))))
        malformed = (None, Dict(batch), {**batch, "extra": 1}, {**batch, "base": True}, {**batch, "head": Number(3)}, {**batch, "base": 4},
                     {**batch, "entries": tuple(batch["entries"])}, {**batch, "entries": List(batch["entries"])},
                     {**batch, "entries": [batch["entries"][1], batch["entries"][0]]}, contract.encode_batch(0, 2, [entry()]) | {"head": 0})
        for value in malformed: refused(self, "malformed_batch", contract.decode_batch, value)
        invalid(self, [(contract.encode_batch, row) for row in ((-1, 0, []), (2, 1, []), (0, 0, None), (1, 2, [entry()]),
                       (0, 65, [entry(index + 1) for index in range(65)]))])
        policy = contract.copy_policy({"roles": {"viewer": []}, "rules": [], "bindings": {}}); body = {"position": 7, "policy": policy}
        digest = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        self.assertEqual(contract.policy_digest(7, policy), digest); saved = contract.encode_checkpoint(7, policy)
        self.assertEqual(saved, {**body, "digest": digest}); self.assertEqual(contract.decode_checkpoint(saved), contract.Checkpoint(7, policy, digest))
        saved["policy"]["roles"]["other"] = []; self.assertEqual(contract.encode_checkpoint(7, policy)["policy"], policy)
        malformed = (None, Dict(contract.encode_checkpoint(7, policy)), {**contract.encode_checkpoint(7, policy), "extra": 1},
                     {**contract.encode_checkpoint(7, policy), "position": True}, {**contract.encode_checkpoint(7, policy), "policy": Dict(policy)},
                     {**contract.encode_checkpoint(7, policy), "digest": "0" * 64}, {**contract.encode_checkpoint(7, policy), "digest": Text(digest)})
        for value in malformed: refused(self, "malformed_checkpoint", contract.decode_checkpoint, value)
        invalid(self, [(contract.policy_digest, row) for row in ((-1, policy), (True, policy), (0, {}))] + [(contract.encode_checkpoint, (0, {}))])
        self.assertEqual((contract.classify(2, 1), contract.classify(2, 2), contract.classify(2, 3)), ("stale", "stale", "next"))
        refused(self, "gap", contract.classify, 2, 4); invalid(self, [(contract.classify, row) for row in ((-1, 1), (1, True), (True, 1))])
    def test_decision_digest_independent_and_validation(self):
        rows = [["check", 1, "ann-lead", "read", "app/db", "allow"], ["grant", 2, "ann-lead", "dan-ops", "viewer", "escalation"]]
        wanted = hashlib.sha256(json.dumps(rows, separators=(",", ":")).encode("utf-8")).hexdigest(); self.assertEqual(contract.decision_digest(tuple(rows)), wanted)
        invalid(self, [(contract.decision_digest, (value,)) for value in (None, [tuple(rows[0])], [List(rows[0])], [Dict()],
                       [["check", True, "ann-lead", "read", "app", "allow"]], [["check", 1, "ann-lead", "bad", "app", "allow"]],
                       [["check", 1, "ann-lead", "read", "app", "bad"]], [["grant", 1, "ann-lead", "x", "viewer", "allow"]],
                       [["other", 1, "ann-lead", "read", "app", "allow"]], rows * (contract.MAX_DECISIONS // 2 + 1))])
    def fold(self, policy, seq, op, args): return contract.fold(policy, contract.decode_entry(entry(seq, op, args)))
    def test_fold_error_order_hierarchy_capacity_and_subject_removal(self):
        policy = contract.empty_policy(); original = contract.copy_policy(policy); policy = self.fold(policy, 1, "role", ["viewer"]); self.assertEqual(original, contract.empty_policy())
        for role in ("editor", "lead", "docs"): policy = self.fold(policy, 2, "role", [role])
        policy = self.fold(policy, 3, "inherit", ["editor", "viewer"]); policy = self.fold(policy, 4, "inherit", ["lead", "editor"])
        refused(self, "exists", self.fold, policy, 5, "role", ["viewer"]); refused(self, "unknown_role", self.fold, policy, 5, "inherit", ["missing", "viewer"])
        refused(self, "exists", self.fold, policy, 5, "inherit", ["editor", "viewer"]); refused(self, "cycle", self.fold, policy, 5, "inherit", ["viewer", "lead"])
        refused(self, "cycle", self.fold, policy, 5, "inherit", ["viewer", "viewer"])
        for parent in ("p0", "p1", "p2", "p3"):
            policy = self.fold(policy, 5, "role", [parent]); policy = self.fold(policy, 6, "inherit", ["docs", parent])
        policy = self.fold(policy, 7, "role", ["p4"]); refused(self, "capacity", self.fold, policy, 8, "inherit", ["docs", "p4"])
        refused(self, "unknown_role", self.fold, policy, 8, "rule", ["missing", "allow", "read", "app"])
        policy = self.fold(policy, 8, "rule", ["viewer", "allow", "read", "app"]); refused(self, "exists", self.fold, policy, 9, "rule", ["viewer", "allow", "read", "app"])
        refused(self, "unknown_role", self.fold, policy, 9, "bind", ["ann-lead", "missing"]); policy = self.fold(policy, 9, "bind", ["ann-lead", "viewer"])
        refused(self, "exists", self.fold, policy, 10, "bind", ["ann-lead", "viewer"]); policy = self.fold(policy, 10, "unbind", ["ann-lead", "viewer"])
        self.assertNotIn("ann-lead", policy["bindings"]); refused(self, "not_bound", self.fold, policy, 11, "unbind", ["ann-lead", "viewer"])
        self.assertEqual((contract.ancestors(policy, "lead"), contract.effective_roles(policy, "ann-lead")), (["editor", "lead", "viewer"], []))
        invalid(self, [(contract.fold, row) for row in (({}, contract.Entry(1, "role", ("viewer",))), (policy, contract.Entry(1, "bad", ())))] +
                       [(contract.ancestors, (policy, "missing")), (contract.effective_roles, (policy, "x"))])
    def test_fold_role_rule_and_binding_capacities(self):
        policy = contract.empty_policy()
        for index in range(contract.MAX_ROLES): policy = self.fold(policy, index + 1, "role", [f"r{index}"])
        refused(self, "capacity", self.fold, policy, 100, "role", ["overflow"]); refused(self, "exists", self.fold, policy, 100, "role", ["r0"])
        policy = contract.fold(contract.empty_policy(), contract.Entry(1, "role", ("viewer",)))
        for index in range(contract.MAX_RULES): policy = self.fold(policy, index + 2, "rule", ["viewer", "allow", "read", f"s{index}"])
        refused(self, "capacity", self.fold, policy, 300, "rule", ["viewer", "deny", "read", "other"])
        policy = contract.fold(contract.empty_policy(), contract.Entry(1, "role", ("viewer",)))
        for index in range(contract.MAX_SUBJECTS): policy = self.fold(policy, index + 2, "bind", [f"s{index:03d}", "viewer"])
        refused(self, "capacity", self.fold, policy, 200, "bind", ["overflow", "viewer"])
    def test_deny_overrides_matches_covers_and_grant_order(self):
        adm = example_admin(); policy = adm.policy(); adm.bind("root-ops", "cat-new", "docs")
        self.assertEqual(contract.effective_roles(policy, "ann-lead"), ["editor", "lead", "viewer"])
        self.assertEqual(contract.matches(policy, "ann-lead", "read", "app/docs/a"), [["viewer", "allow", "read", "app"]])
        self.assertEqual(contract.evaluate(policy, "ann-lead", "read", "app/docs/a"), "allow")
        self.assertEqual(contract.evaluate(policy, "ann-lead", "read", "app/secrets/key"), "denied")
        ancestor = self.fold(policy, 20, "rule", ["lead", "allow", "read", "app/secrets"])
        self.assertEqual(contract.evaluate(ancestor, "ann-lead", "read", "app/secrets/key"), "denied")
        self.assertEqual(contract.evaluate(policy, "cat-new", "delete", "app/docs"), "no_grant")
        self.assertFalse(contract.covers(policy, "ann-lead", "read", "app")); self.assertTrue(contract.covers(policy, "ann-lead", "write", "app/docs"))
        self.assertEqual(contract.grant_violation(policy, "ann-lead", "ann-lead", "missing"), "self_grant")
        self.assertEqual(contract.grant_violation(policy, "ann-lead", "cat-new", "missing"), "unknown_role")
        self.assertEqual(contract.grant_violation(policy, "ann-lead", "cat-new", "viewer"), "escalation")
        self.assertIsNone(contract.grant_violation(policy, "ann-lead", "cat-new", "docs"))
        inherited = self.fold(policy, 20, "rule", ["editor", "allow", "delete", "app/secret"])
        self.assertEqual(contract.grant_violation(inherited, "ann-lead", "dan-ops", "lead"), "escalation")
        invalid(self, [(contract.matches, row) for row in ((policy, "x", "read", "app"), (policy, "ann-lead", "bad", "app"), (policy, "ann-lead", "read", "A"))] +
                       [(contract.evaluate, row) for row in (({}, "ann-lead", "read", "app"),)] +
                       [(contract.covers, (policy, "ann-lead", "bad", "app")), (contract.grant_violation, (policy, "ann-lead", "ann-lead", "A"))])
class AdminTest(unittest.TestCase):
    def test_spec_example_verbatim_and_authority(self):
        adm = example_admin(); self.assertEqual(adm.snapshot(), {"head": 13, "base": 0, "roles": 4, "rules": 6, "subjects": 1, "checkpoints": 0})
        self.assertEqual(adm.feed(12)["entries"], [{"seq": 13, "op": "bind", "args": ["ann-lead", "lead"]}])
        refused(self, "cycle", adm.inherit, "root-ops", "viewer", "lead"); refused(self, "forbidden", adm.define, "ann-lead", "ops")
        refused(self, "self_grant", adm.bind, "ann-lead", "ann-lead", "docs"); refused(self, "escalation", adm.bind, "ann-lead", "cat-new", "viewer")
        self.assertEqual(adm.bind("ann-lead", "cat-new", "docs"), {"seq": 14, "op": "bind", "args": ["cat-new", "docs"]})
        self.assertEqual(contract.effective_roles(adm.policy(), "ann-lead"), ["editor", "lead", "viewer"])
        self.assertEqual(adm.unbind("ann-lead", "cat-new", "docs"), {"seq": 15, "op": "unbind", "args": ["cat-new", "docs"]})
        refused(self, "not_bound", adm.unbind, "root-ops", "cat-new", "docs"); refused(self, "forbidden", adm.allow, "ann-lead", "docs", "read", "app")
        root = admin.PolicyAdmin("root-ops"); root.define("root-ops", "viewer"); root.bind("root-ops", "root-ops", "viewer")
        self.assertEqual(root.evaluate("root-ops", "read", "app"), "no_grant")
        invalid(self, [(admin.PolicyAdmin, (value,)) for value in ("x", Text("root-ops"), None)] +
                       [(adm.define, row) for row in (("x", "viewer"), ("ann-lead", "A"))] +
                       [(adm.bind, row) for row in (("x", "cat-new", "viewer"), ("ann-lead", "x", "viewer"), ("ann-lead", "cat-new", "A"))])
    def test_feed_paging_compaction_detachment_and_snapshots(self):
        adm = example_admin(); self.assertIsNone(adm.checkpoint())
        self.assertEqual([row["seq"] for row in adm.feed(0, 5)["entries"]], [1, 2, 3, 4, 5])
        self.assertEqual([row["seq"] for row in adm.feed(5, 5)["entries"]], [6, 7, 8, 9, 10]); self.assertEqual(adm.feed(99)["entries"], [])
        saved = adm.compact(6)
        self.assertEqual(saved["position"], 6); self.assertEqual(adm.checkpoint(), saved); self.assertEqual(adm.snapshot()["base"], 6)
        refused(self, "compacted", adm.feed, 5); refused(self, "compacted", adm.compact, 6)
        saved["policy"]["roles"].clear(); saved["digest"] = "bad"; self.assertNotEqual(adm.checkpoint(), saved)
        latest = adm.checkpoint(); latest["policy"]["roles"].clear(); self.assertEqual(len(adm.checkpoint()["policy"]["roles"]), 4)
        policy = adm.policy(); policy["roles"].clear(); self.assertEqual(len(adm.policy()["roles"]), 4)
        adm.define("root-ops", "other"); second = adm.compact(14); self.assertEqual(second["position"], 14); self.assertEqual(adm.feed(14)["head"], 14)
        invalid(self, [(adm.feed, row) for row in ((-1, 1), (True, 1), (0, 0), (0, True), (0, 65))] + [(adm.compact, (value,)) for value in (-1, True, 99)])
    def test_retained_log_and_checkpoint_capacities(self):
        adm = admin.PolicyAdmin("root-ops"); adm.define("root-ops", "viewer")
        for index in range(contract.MAX_LOG - 1):
            if index % 2: adm.unbind("root-ops", "ann-lead", "viewer")
            else: adm.bind("root-ops", "ann-lead", "viewer")
        before = adm.snapshot(); refused(self, "capacity", adm.define, "root-ops", "other"); self.assertEqual(adm.snapshot(), before)
        adm = admin.PolicyAdmin("root-ops"); adm.define("root-ops", "viewer")
        for index in range(contract.MAX_CHECKPOINTS):
            adm.bind("root-ops", "ann-lead", "viewer"); adm.compact(index + 2); adm.unbind("root-ops", "ann-lead", "viewer")
        refused(self, "capacity", adm.compact, adm.snapshot()["head"])
class EngineTest(unittest.TestCase):
    def state(self, target): return (target.position(), target.policy(), target.snapshot(), target.decisions(), target.audit_digest())
    def test_spec_example_verbatim_revocation_handoff_and_stale(self):
        adm = example_admin(); self.assertEqual(adm.bind("ann-lead", "cat-new", "docs"), {"seq": 14, "op": "bind", "args": ["cat-new", "docs"]})
        eng = engine.Enforcer(adm, 4); self.assertEqual(eng.sync(10), {"position": 14, "generation": 0, "rebuilt": False})
        self.assertEqual(eng.check("ann-lead", "read", "app/docs/a", 11), {"subject": "ann-lead", "action": "read", "path": "app/docs/a",
                         "rules": [["viewer", "allow", "read", "app"]]})
        refused(self, "denied", eng.check, "ann-lead", "read", "app/secrets/key", 11); refused(self, "no_grant", eng.check, "cat-new", "delete", "app/docs", 11)
        refused(self, "escalation", eng.may_grant, "ann-lead", "dan-ops", "viewer", 11)
        self.assertEqual(eng.may_grant("ann-lead", "dan-ops", "docs", 11), {"actor": "ann-lead", "subject": "dan-ops", "role": "docs"})
        self.assertEqual(adm.unbind("root-ops", "cat-new", "docs"), {"seq": 15, "op": "unbind", "args": ["cat-new", "docs"]})
        self.assertEqual(eng.check("cat-new", "read", "app/docs", 12)["subject"], "cat-new")
        self.assertEqual(eng.sync(12), {"position": 15, "generation": 0, "rebuilt": False}); refused(self, "no_grant", eng.check, "cat-new", "read", "app/docs", 12)
        refused(self, "stale", eng.check, "cat-new", "read", "app/docs", 17); refused(self, "stale", eng.may_grant, "ann-lead", "dan-ops", "docs", 17)
        self.assertEqual(eng.roles("ann-lead"), ["editor", "lead", "viewer"]); self.assertEqual(eng.policy(), adm.policy())
    def test_constructor_apply_validation_and_decision_recording(self):
        source = QueueSource(); invalid(self, [(engine.Enforcer, (source, value)) for value in (-1, 17, True, Number(1), None)])
        target = engine.Enforcer(source, 4); self.assertEqual(self.state(target), (0, contract.empty_policy(),
                         {"position": 0, "generation": 0, "roles": 0, "rules": 0, "subjects": 0, "decisions": 0, "synced": None}, [], contract.decision_digest([])))
        self.assertEqual(source.calls, []); self.assertTrue(target.apply(entry())); self.assertFalse(target.apply(entry())); refused(self, "gap", target.apply, entry(3))
        refused(self, "malformed_entry", target.apply, {}); refused(self, "exists", target.apply, entry(2)); self.assertEqual(target.position(), 1)
        invalid(self, [(target.check, row) for row in (("x", "read", "app", 1), ("ann-lead", "bad", "app", 1), ("ann-lead", "read", "A", 1), ("ann-lead", "read", "app", True))] +
                       [(target.may_grant, row) for row in (("x", "dan-ops", "viewer", 1), ("ann-lead", "x", "viewer", 1), ("ann-lead", "dan-ops", "A", 1), ("ann-lead", "dan-ops", "viewer", True))] +
                       [(target.sync, (value,)) for value in (-1, True, Number(1))])
        self.assertEqual(target.decisions(), []); refused(self, "stale", target.check, "ann-lead", "read", "app", 1)
        self.assertEqual(target.decisions(), [["check", 1, "ann-lead", "read", "app", "stale"]]); rows = target.decisions(); rows.clear()
        self.assertEqual(len(target.decisions()), 1)
    def test_check_grant_outcomes_and_decision_capacity(self):
        source = QueueSource([contract.encode_batch(0, 0, [])]); target = engine.Enforcer(source, 1); target.sync(0)
        refused(self, "self_grant", target.may_grant, "ann-lead", "ann-lead", "viewer", 1); refused(self, "unknown_role", target.may_grant, "ann-lead", "dan-ops", "viewer", 1)
        refused(self, "no_grant", target.check, "ann-lead", "read", "app", 1)
        self.assertEqual(target.audit_digest(), digest_decisions(target.decisions()))
        while len(target.decisions()) < contract.MAX_DECISIONS: outcome(target.check, "ann-lead", "read", "app", 1)
        before = target.decisions(); refused(self, "capacity", target.check, "ann-lead", "read", "app", 1)
        refused(self, "capacity", target.may_grant, "ann-lead", "dan-ops", "viewer", 1); self.assertEqual(target.decisions(), before)
    def test_sync_atomic_faults_reset_and_page_bound(self):
        for fault, code in ((LookupError("feed"), "feed"), ({}, "malformed_batch"), (contract.encode_batch(0, 0, []), "reset")):
            items = [contract.encode_batch(0, 1, [entry()]), fault]
            if code == "reset": items.append(ContractError("reset"))
            source = QueueSource(items); target = engine.Enforcer(source); target.sync(1); saved = self.state(target)
            if isinstance(fault, LookupError):
                with self.assertRaisesRegex(LookupError, "feed"): target.sync(2)
            else: refused(self, code, target.sync, 2)
            self.assertEqual(self.state(target), saved)
        source = QueueSource([contract.encode_batch(0, 1, [])] * contract.MAX_PAGES); target = engine.Enforcer(source)
        refused(self, "capacity", target.sync, 0); self.assertEqual(len(source.calls), contract.MAX_PAGES)
        self.assertEqual(target.snapshot(), {"position": 0, "generation": 0, "roles": 0, "rules": 0, "subjects": 0, "decisions": 0, "synced": None})
    def test_one_restart_second_fault_compaction_and_fresh_rebuild(self):
        for code in ("compacted", "reset"):
            source = QueueSource([ContractError(code), contract.encode_batch(0, 1, [entry()])], contract.encode_checkpoint(0, contract.empty_policy()))
            target = engine.Enforcer(source); self.assertEqual(target.sync(1), {"position": 1, "generation": 1, "rebuilt": True})
            self.assertEqual(target.policy()["roles"], {"viewer": []})
        source = QueueSource([ContractError("compacted"), ContractError("reset")], contract.encode_checkpoint(0, contract.empty_policy())); target = engine.Enforcer(source)
        refused(self, "reset", target.sync, 1); self.assertEqual(target.snapshot()["generation"], 0)
        source = QueueSource([ContractError("compacted"), LookupError("midway")], contract.encode_checkpoint(0, contract.empty_policy())); target = engine.Enforcer(source)
        with self.assertRaisesRegex(LookupError, "midway"): target.sync(1); self.assertEqual(target.position(), 0)
        adm = admin.PolicyAdmin("root-ops"); target = engine.Enforcer(adm, 4)
        for index in range(3):
            adm.define("root-ops", f"r{index}"); adm.compact(index + 1)
            self.assertEqual(target.sync(index + 1), {"position": index + 1, "generation": index + 1, "rebuilt": True})
        fresh = engine.Enforcer(adm, 4); fresh.sync(3); self.assertEqual((fresh.position(), fresh.policy()), (target.position(), target.policy()))
        self.assertFalse(fresh.sync(4)["rebuilt"])
        with self.assertRaises(ValueError): target.sync(2)
class AdversarialTest(unittest.TestCase):
    def test_deny_beats_inherited_allow_at_any_depth_order_scope_and_binding(self):
        adm, chain = adversarial_admin(); policy = adm.policy(); who = "ann-lead"; eng = engine.Enforcer(adm, 4); eng.sync(1)
        self.assertEqual((contract.ancestors(policy, "t0"), eng.roles(who), contract.matches(policy, who, "read", "app/docs/a")),
                         (chain, ["aud"] + chain, [["t1", "deny", "read", "app"], ["t7", "allow", "read", "app/docs"]]))
        for action, path, wanted in (("read", "app/docs/a", "denied"), ("write", "app/docs/a", "denied"), ("write", "app/src", "allow"), ("delete", "app/docs/a", "denied"),
                                     ("delete", "app/src", "allow"), ("grant", "app", "allow"), ("grant", "app/vault/k", "denied"), ("read", "other", "no_grant")):
            got = outcome(eng.check, who, action, path, 1); got = "allow" if got[0] == "ok" else got[1]
            self.assertEqual((contract.evaluate(policy, who, action, path), adm.evaluate(who, action, path), got), (wanted,) * 3, (action, path))
        self.assertEqual([contract.covers(policy, who, *row) for row in (("delete", "app"), ("grant", "app"), ("delete", "app/src"), ("grant", "app/src"))], [False, False, True, True])
        refused(self, "escalation", eng.may_grant, who, "dan-ops", "ops", 1); refused(self, "escalation", adm.bind, who, "dan-ops", "ops")
        self.assertEqual((eng.may_grant(who, "dan-ops", "src", 1), adm.bind(who, "dan-ops", "src")["args"]), ({"actor": who, "subject": "dan-ops", "role": "src"}, ["dan-ops", "src"]))
    def test_role_cycles_are_refused_in_bounded_steps_by_every_entry_point(self):
        adm, chain = adversarial_admin(); policy = adm.policy(); who = "ann-lead"; self.assertTrue(bounded(contract.valid_policy, policy))
        for role, parent in (("t7", "t0"), ("t2", "t0"), ("t7", "t6"), ("t7", "t7")): refused(self, "cycle", bounded, adm.inherit, "root-ops", role, parent)
        for parents in (["t0"], ["t6"], ["t3"]):
            bad = dict(policy, roles={**policy["roles"], "t7": parents}); body = {"position": 1, "policy": bad}; self.assertFalse(bounded(contract.valid_policy, bad), parents)
            forged = {**body, "digest": hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()}
            calls = ((contract.ancestors, (bad, "t0")), (contract.effective_roles, (bad, who)), (contract.evaluate, (bad, who, "read", "app")), (contract.covers, (bad, who, "grant", "app")),
                     (contract.grant_violation, (bad, who, "dan-ops", "t0")), (contract.fold, (bad, contract.Entry(1, "role", ("fresh",)))), (contract.policy_digest, (1, bad)))
            invalid(self, [(bounded, (call, *args)) for call, args in calls]); refused(self, "malformed_checkpoint", bounded, contract.decode_checkpoint, forged)
            target = engine.Enforcer(QueueSource([ContractError("compacted"), contract.encode_batch(1, 1, [])], forged), 4); refused(self, "malformed_checkpoint", bounded, target.sync, 1)
            self.assertEqual((target.position(), target.policy(), target.snapshot()["synced"], adm.policy()), (0, contract.empty_policy(), None, policy))
class RefAdmin:
    def __init__(self, root): self.root, self.state, self.head, self.base = root, {"bindings": {}, "roles": {}, "rules": []}, 0, 0; self.entries, self.checkpoints = [], []
    def append(self, op, args):
        if len(self.entries) >= contract.MAX_LOG or self.head >= contract.MAX_SEQ: raise ContractError("capacity")
        made = contract.decode_entry(contract.encode_entry(self.head + 1, op, args)); self.state = ref_fold(self.state, made)
        self.entries.append(made); self.head = made.seq; return contract.encode_entry(*made)
    def structural(self, actor, valid):
        assert contract.valid_subject(actor) and valid
        if actor != self.root: raise ContractError("forbidden")
    def define(self, actor, role): self.structural(actor, contract.valid_role(role)); return self.append("role", [role])
    def inherit(self, actor, role, parent): self.structural(actor, contract.valid_role(role) and contract.valid_role(parent)); return self.append("inherit", [role, parent])
    def allow(self, actor, role, action, scope): return self.rule(actor, role, "allow", action, scope)
    def deny(self, actor, role, action, scope): return self.rule(actor, role, "deny", action, scope)
    def rule(self, actor, role, effect, action, scope):
        self.structural(actor, contract.valid_role(role) and action in contract.ACTIONS and contract.valid_path(scope)); return self.append("rule", [role, effect, action, scope])
    def membership(self, op, actor, subject, role):
        assert contract.valid_subject(actor) and contract.valid_subject(subject) and contract.valid_role(role)
        if actor != self.root:
            code = ref_violation(self.state, actor, subject, role)
            if code is not None: raise ContractError(code)
        return self.append(op, [subject, role])
    def bind(self, actor, subject, role): return self.membership("bind", actor, subject, role)
    def unbind(self, actor, subject, role): return self.membership("unbind", actor, subject, role)
    def policy(self): return json.loads(json.dumps(self.state, sort_keys=True))
    def feed(self, after, limit=contract.MAX_FEED):
        assert contract.valid_position(after) and type(limit) is int and 1 <= limit <= contract.MAX_FEED
        if after < self.base: raise ContractError("compacted")
        return contract.encode_batch(self.base, self.head, [contract.encode_entry(*row) for row in self.entries if row.seq > after][:limit])
    def compact(self, position):
        assert contract.valid_position(position) and position <= self.head
        if position <= self.base: raise ContractError("compacted")
        if len(self.checkpoints) >= contract.MAX_CHECKPOINTS: raise ContractError("capacity")
        policy = self.checkpoints[-1]["policy"] if self.checkpoints else {"bindings": {}, "roles": {}, "rules": []}
        for row in self.entries:
            if row.seq <= position: policy = ref_fold(policy, row)
        saved = contract.encode_checkpoint(position, policy); self.checkpoints.append(saved)
        self.entries = [row for row in self.entries if row.seq > position]; self.base = position; return saved
    def checkpoint(self): return None if not self.checkpoints else contract.encode_checkpoint(self.checkpoints[-1]["position"], self.checkpoints[-1]["policy"])
    def snapshot(self): return {"head": self.head, "base": self.base, "roles": len(self.state["roles"]), "rules": len(self.state["rules"]),
                                "subjects": len(self.state["bindings"]), "checkpoints": len(self.checkpoints)}
class RefEnforcer:
    def __init__(self, source, max_lag):
        self.source, self.max_lag, self.pos, self.generation = source, max_lag, 0, 0; self.synced = None; self.state, self.rows = {"bindings": {}, "roles": {}, "rules": []}, []
    def sync(self, tick):
        assert contract.valid_tick(tick) and (self.synced is None or tick >= self.synced)
        pos, policy, generation, rebuilt = self.pos, json.loads(json.dumps(self.state, sort_keys=True)), self.generation, False; restarted = False
        for _ in range(contract.MAX_PAGES):
            try:
                batch = contract.decode_batch(self.source.feed(pos, contract.MAX_FEED))
                if batch.head < pos: raise ContractError("reset")
                for row in batch.entries:
                    if row.seq <= pos: continue
                    if row.seq != pos + 1: raise ContractError("gap")
                    policy = ref_fold(policy, row); pos = row.seq
                if pos == batch.head:
                    self.pos, self.state, self.generation, self.synced = pos, policy, generation + int(rebuilt), tick
                    return {"position": pos, "generation": self.generation, "rebuilt": rebuilt}
            except ContractError as error:
                if error.code not in ("compacted", "reset") or restarted: raise
                raw = self.source.checkpoint(); saved = contract.decode_checkpoint(raw) if raw is not None else None
                pos, policy, restarted, rebuilt = (0, {"bindings": {}, "roles": {}, "rules": []}, True, True) if saved is None else (saved.position, saved.policy, True, True)
        raise ContractError("capacity")
    def check(self, subject, action, path, tick):
        result = "stale" if self.synced is None or tick > self.synced + self.max_lag else ref_evaluate(self.state, subject, action, path)
        self.rows.append(["check", tick, subject, action, path, result])
        if result != "allow": raise ContractError(result)
        return {"subject": subject, "action": action, "path": path, "rules": ref_matches(self.state, subject, action, path)}
    def may_grant(self, actor, subject, role, tick):
        result = "stale" if self.synced is None or tick > self.synced + self.max_lag else ref_violation(self.state, actor, subject, role) or "allow"
        self.rows.append(["grant", tick, actor, subject, role, result])
        if result != "allow": raise ContractError(result)
        return {"actor": actor, "subject": subject, "role": role}
    def decisions(self): return [list(row) for row in self.rows]
    def audit_digest(self): return digest_decisions(self.rows)
    def position(self): return self.pos
    def policy(self): return json.loads(json.dumps(self.state, sort_keys=True))
    def snapshot(self): return {"position": self.pos, "generation": self.generation, "roles": len(self.state["roles"]), "rules": len(self.state["rules"]),
                                "subjects": len(self.state["bindings"]), "decisions": len(self.rows), "synced": self.synced}
class FaultSource:
    def __init__(self, target): self.target, self.calls = target, 0
    def checkpoint(self): return self.target.checkpoint()
    def feed(self, after, limit):
        self.calls += 1
        if self.calls % 11 == 0: raise LookupError("transient")
        if self.calls % 13 == 0: return {}
        return self.target.feed(after, limit)
class RbacSimulation:
    def __init__(self, seed):
        self.rng, self.tick = random.Random(seed), 0; self.actual, self.expected = admin.PolicyAdmin("root-ops"), RefAdmin("root-ops")
        self.source = FaultSource(self.actual); self.left = engine.Enforcer(self.source, 2); self.right = RefEnforcer(self.expected, 2)
        self.roles, self.subjects, self.unbound = [], ["ann-lead", "cat-new", "dan-ops"], set()
    def same(self, left, right): assert left == right, (left, right)
    def compare(self):
        self.same((self.actual.policy(), self.actual.snapshot()), (self.expected.policy(), self.expected.snapshot()))
        self.same((self.left.policy(), self.left.position(), self.left.snapshot(), self.left.decisions(), self.left.audit_digest()),
                  (self.right.policy(), self.right.position(), self.right.snapshot(), self.right.decisions(), self.right.audit_digest()))
    def operate(self):
        choice = self.rng.randrange(7); actor = "root-ops"
        if choice == 0 or not self.roles:
            role = f"r{len(self.roles)}"; self.roles.append(role); calls, args = (self.actual.define, self.expected.define), (actor, role)
        elif choice == 1: role, parent = self.rng.choice(self.roles), self.rng.choice(self.roles); calls, args = (self.actual.inherit, self.expected.inherit), (actor, role, parent)
        elif choice == 2:
            role, effect = self.rng.choice(self.roles), self.rng.choice(contract.EFFECTS); action = self.rng.choice(contract.ACTIONS); scope = self.rng.choice(("app", "app/docs", "other"))
            calls, args = ((self.actual.allow, self.expected.allow) if effect == "allow" else (self.actual.deny, self.expected.deny)), (actor, role, action, scope)
        elif choice in (3, 4):
            subject, role = self.rng.choice(self.subjects), self.rng.choice(self.roles)
            calls = (self.actual.bind, self.expected.bind) if choice == 3 else (self.actual.unbind, self.expected.unbind); args = (actor, subject, role)
        elif choice == 5:
            snap = self.actual.snapshot(); position = self.rng.randrange(snap["base"], snap["head"] + 1); calls, args = (self.actual.compact, self.expected.compact), (position,)
        else: subject, role = self.rng.choice(self.subjects), self.rng.choice(self.roles); calls, args = (self.actual.bind, self.expected.bind), ("ann-lead", subject, role)
        left, right = outcome(calls[0], *args), outcome(calls[1], *args); self.same(left, right)
        if choice == 4 and left[0] == "ok" and not self.actual.policy()["bindings"].get(args[1]): self.unbound.add(args[1])
        self.compare()
    def sync(self):
        before = (self.left.position(), self.left.policy(), self.left.snapshot(), self.left.decisions(), self.left.audit_digest())
        for attempt in range(30):
            try: left = self.left.sync(self.tick); break
            except (ContractError, LookupError):
                self.same(before, (self.left.position(), self.left.policy(), self.left.snapshot(), self.left.decisions(), self.left.audit_digest()))
                if attempt == 29: raise
        self.same(left, self.right.sync(self.tick)); self.compare(); self.same(self.left.policy(), self.actual.policy())
        fresh = engine.Enforcer(self.actual, 2); fresh.sync(self.tick); self.same((fresh.position(), fresh.policy()), (self.left.position(), self.left.policy()))
        for subject in sorted(self.unbound):
            if subject not in self.actual.policy()["bindings"]:
                for tick in (self.tick, self.tick + 2):
                    result = outcome(self.left.check, subject, "read", "app", tick)
                    self.same(result, outcome(self.right.check, subject, "read", "app", tick)); self.same(result, ("error", "no_grant"))
        self.compare()
    def decide(self):
        subject = self.rng.choice(self.subjects); action = self.rng.choice(contract.ACTIONS); path = self.rng.choice(("app", "app/docs/a", "other"))
        args = (subject, action, path, self.tick); self.same(outcome(self.left.check, *args), outcome(self.right.check, *args))
        role = self.rng.choice(self.roles); args = ("ann-lead", subject, role, self.tick)
        self.same(outcome(self.left.may_grant, *args), outcome(self.right.may_grant, *args))
        stale = (subject, "read", "app", self.tick + 3); self.same(outcome(self.left.check, *stale), ("error", "stale"))
        self.same(outcome(self.right.check, *stale), ("error", "stale")); self.compare()
    def run(self):
        for _ in range(22): self.tick += 1; self.operate(); self.sync(); self.decide()
        self.compare()
class SimulationTest(unittest.TestCase):
    def test_seeded_reference_faults_unbind_staleness_and_rebuild(self):
        for seed in range(4):
            with self.subTest(seed=seed): RbacSimulation(seed).run()
if __name__ == "__main__": unittest.main()
'''
