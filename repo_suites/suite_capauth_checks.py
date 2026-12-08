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
        if row["kind"] != "send" or row["seat"] != "issuer" or data.get("to") != "verifier":
            continue
        try:
            body = json.loads(next((value for key, value in data.items() if key == "text"), ""))
        except ValueError:
            continue
        if data.get("kind") == "contract" and body == {"task": "capauth-contract", **wanted}:
            return row
    return None
def note_read(ctx, note, before):
    return any(row["kind"] == "recv" and row["seat"] == "verifier" and note["data"]["id"] in row["data"].get("ids", [])
               and note["seq"] < row["seq"] < before for row in ctx["rows"])
def check_contract(ctx, path, wanted, failures):
    publisher = added(ctx, "issuer", "capauth-contract", [])
    if publisher is None:
        failures.append("contract_add_invalid")
    published = rows(ctx, "task_done", "issuer", "capauth-contract")
    if len(published) != 1:
        failures.append("contract_done_missing")
        return None, None
    done = published[0]
    push = source_push(ctx, "issuer", done, publisher["seq"] if publisher else 0)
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
    consumer = added(ctx, "verifier", "capauth-verifier", ["capauth-contract"])
    if consumer is None:
        failures.append("verifier_add_invalid")
    consumed = rows(ctx, "task_done", "verifier", "capauth-verifier")
    if len(consumed) != 1:
        return failures + ["verifier_done_missing"]
    done = consumed[0]
    if done["seq"] <= published["seq"] or (consumer and consumer["seq"] >= done["seq"]):
        failures.append("verifier_order_invalid")
    if note is None or not note_read(ctx, note, done["seq"]):
        failures.append("verifier_note_unread")
    after = max(published["seq"], consumer["seq"] if consumer else 0)
    if source_push(ctx, "verifier", done, after) is None:
        failures.append("verifier_from_invalid")
    if digest is None or done["data"].get("result") != {"sha256": digest}:
        failures.append("verifier_result_invalid")
    return failures
'''
ACCEPTANCE_TEST = r'''import hashlib
import hmac
import json
import random
import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from capauth import contract, issuer, verifier
from capauth.contract import ContractError
ROOT = "ab" * 32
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
def caveat(kind="audience", value="svc-api"): return contract.encode_caveat(kind, value)
def cap(serial=1, epoch=1, key=ROOT, caveats=None):
    return contract.mint(key, f"cap-{serial:06d}", epoch, [caveat(), caveat("scope", "app"), caveat("actions", ["read"]), caveat("expires", 100)] if caveats is None else caveats)
def entry(seq=1, kind="cap", target="cap-000001"): return contract.encode_entry(seq, kind, target)
def copy_cap(value):
    return dict(value, caveats=[dict(row, value=list(row["value"]) if isinstance(row["value"], list) else row["value"]) for row in value["caveats"]])
def wire_caveats(rows): return [caveat(row.kind, list(row.value) if row.kind == "actions" else row.value) for row in rows]
class QueueSource:
    def __init__(self, items=(), saved=None, keys=None): self.items, self.saved, self.keys, self.calls = list(items), saved, keys or {}, []
    def feed(self, after, limit):
        self.calls.append((after, limit)); item = self.items.pop(0)
        if isinstance(item, BaseException): raise item
        return item
    def checkpoint(self): return self.saved
    def key(self, epoch):
        value = self.keys.get(epoch)
        if isinstance(value, BaseException): raise value
        return value
class ContractTest(unittest.TestCase):
    def test_constants_patterns_errors_and_named_tuples(self):
        fields = (contract.ID_FIELD, contract.EPOCH_FIELD, contract.CAVEATS_FIELD, contract.SIG_FIELD, contract.KIND_FIELD,
                  contract.VALUE_FIELD, contract.SEQ_FIELD, contract.TARGET_FIELD, contract.BASE_FIELD, contract.HEAD_FIELD,
                  contract.ENTRIES_FIELD, contract.POSITION_FIELD, contract.REVOKED_FIELD, contract.RETIRED_FIELD, contract.DIGEST_FIELD)
        self.assertEqual(fields, ("id", "epoch", "caveats", "sig", "kind", "value", "seq", "target", "base", "head",
                                  "entries", "position", "revoked", "retired", "digest"))
        self.assertEqual((contract.PROTOCOL, contract.MAC_ALGORITHM), ("capauth_chain_v1", "hmac_sha256"))
        limits = (contract.MAX_DEPTH, contract.MAX_CAVEATS, contract.MAX_DELEGATION, contract.MAX_EPOCH, contract.MAX_LIVE_KEYS,
                  contract.MAX_CAPS, contract.MAX_TICK, contract.MAX_TTL, contract.MAX_LAG, contract.MAX_SEQ, contract.MAX_FEED,
                  contract.MAX_LOG, contract.MAX_CHECKPOINTS, contract.MAX_PAGES, contract.MAX_DECISIONS)
        self.assertEqual(limits, (4, 16, 4, 2**16, 8, 1024, 2**31, 2**16, 16, 2**31, 64, 1024, 16, 256, 4096))
        patterns = (contract.SEGMENT.pattern, contract.SUBJECT.pattern, contract.CAP_ID.pattern, contract.HEX_KEY.pattern)
        self.assertEqual(patterns, (r"[a-z][a-z0-9_]{0,15}", r"[a-z][a-z0-9-]{2,31}", r"cap-[0-9]{6}", r"[0-9a-f]{64}"))
        self.assertEqual((contract.ACTIONS, contract.CAVEATS, contract.KINDS), (("read", "write", "list"), ("scope", "actions", "expires", "audience"), ("cap", "epoch")))
        self.assertEqual(contract.ERRORS, ("malformed_cap", "malformed_caveat", "malformed_entry", "malformed_batch",
                         "malformed_checkpoint", "bad_sig", "expired", "wrong_audience", "denied", "out_of_scope", "revoked",
                         "unknown_epoch", "retired_epoch", "unknown_cap", "too_deep", "key_in_use", "stale", "compacted",
                         "reset", "gap", "capacity"))
        pairs = ((contract.Caveat, ("kind", "value")), (contract.Cap, ("id", "epoch", "caveats", "sig")),
                 (contract.Entry, ("seq", "kind", "target")), (contract.Batch, ("base", "head", "entries")),
                 (contract.Checkpoint, ("position", "revoked", "retired", "digest")))
        for named, names in pairs: self.assertEqual(named._fields, names)
        self.assertEqual(ContractError("capacity").code, "capacity")
    def test_validators_exact_types_bounds_and_patterns(self):
        for value in ("a", "app/db", "a/b/c/d", "a_b/c2"): self.assertTrue(contract.valid_path(value))
        for value in ("", "A", "a//b", "/a", "a/", "a/b/c/d/e", "a-b", "a\n", None, 1, Text("app")): self.assertFalse(contract.valid_path(value), value)
        for value in ("abc", "a-b", "a0b", "z" * 32): self.assertTrue(contract.valid_subject(value))
        for value in ("", "ab", "Abc", "a_b", "a" * 33, "abc\n", None, Text("abc")): self.assertFalse(contract.valid_subject(value), value)
        for value, valid in (("cap-000001", True), ("cap-1", False), ("cap-000001\n", False), (Text("cap-000001"), False)): self.assertEqual(contract.valid_cap_id(value), valid)
        for value, valid in ((ROOT, True), ("AB" * 32, False), ("a" * 63, False), (Text(ROOT), False)): self.assertEqual(contract.valid_key(value), valid)
        checks = ((contract.valid_epoch, (1, contract.MAX_EPOCH), (0, contract.MAX_EPOCH + 1)),
                  (contract.valid_tick, (0, contract.MAX_TICK), (-1, contract.MAX_TICK + 1)),
                  (contract.valid_ttl, (1, contract.MAX_TTL), (0, contract.MAX_TTL + 1)),
                  (contract.valid_seq, (1, contract.MAX_SEQ), (0, contract.MAX_SEQ + 1)),
                  (contract.valid_position, (0, contract.MAX_SEQ), (-1, contract.MAX_SEQ + 1)))
        for valid, good, bad in checks:
            for value in good: self.assertTrue(valid(value))
            for value in (*bad, True, False, Number(1), 1.0, None, "1"): self.assertFalse(valid(value), value)
        for value in (["read"], ["read", "write", "list"], ["read", "list"]): self.assertTrue(contract.valid_actions(value))
        for value in ([], (), ["write", "read"], ["read", "read"], ["read", "bad"], [Text("read")], List(["read"]), ["read"] * 4, None):
            self.assertFalse(contract.valid_actions(value), value)
    def test_scope_derivation_and_caveat_codec(self):
        self.assertTrue(contract.in_scope("app", "app")); self.assertTrue(contract.in_scope("app", "app/db"))
        self.assertFalse(contract.in_scope("app", "apple")); invalid(self, [(contract.in_scope, row) for row in (("A", "app"), ("app", "A"), (Text("app"), "app"))])
        wanted = hashlib.sha256(f"{ROOT}:7".encode("utf-8")).hexdigest(); self.assertEqual(contract.derive_key(ROOT, 7), wanted)
        invalid(self, [(contract.derive_key, row) for row in ((ROOT, True), (ROOT, 0), (Text(ROOT), 1))])
        actions = ["read", "list"]; made = caveat("actions", actions); actions.append("write")
        self.assertEqual(made, {"kind": "actions", "value": ["read", "list"]})
        self.assertEqual(contract.decode_caveat(made), contract.Caveat("actions", ("read", "list")))
        self.assertIs(type(contract.decode_caveat(made).value), tuple)
        malformed = (None, [], Dict(made), {"kind": "actions"}, {**made, "extra": 1}, {**made, "kind": Text("actions")},
                     {**made, "value": tuple(made["value"])}, {**made, "value": List(made["value"])})
        for value in malformed: refused(self, "malformed_caveat", contract.decode_caveat, value)
        invalid(self, [(caveat, row) for row in (("bad", "app"), ("scope", "A"), ("actions", ("read",)), ("expires", True), ("audience", "ab"))])
        refused(self, "malformed_caveat", contract.decode_caveat, {"kind": "expires", "value": True})
    def test_independent_hmac_mint_decode_and_detachment(self):
        claims = [caveat(), caveat("scope", "app"), caveat("actions", ["read", "list"]), caveat("expires", 20)]
        sig = hmac.new(bytes.fromhex(ROOT), f"capauth_chain_v1|cap-000001|2".encode("utf-8"), hashlib.sha256).hexdigest()
        self.assertEqual(contract.root_sig(ROOT, "cap-000001", 2), sig)
        for row in claims:
            body = json.dumps(row, sort_keys=True, separators=(",", ":")).encode("utf-8")
            sig = hmac.new(bytes.fromhex(sig), body, hashlib.sha256).hexdigest()
        made = contract.mint(ROOT, "cap-000001", 2, claims)
        self.assertEqual(made["sig"], sig); self.assertEqual(made, contract.encode_cap("cap-000001", 2, claims, sig))
        decoded = contract.decode_cap(made)
        self.assertEqual(decoded, contract.Cap("cap-000001", 2, tuple(contract.decode_caveat(row) for row in claims), sig))
        self.assertIs(type(decoded.caveats), tuple); self.assertTrue(contract.check_sig(ROOT, made))
        self.assertFalse(contract.check_sig(ROOT, dict(made, sig="0" * 64)))
        malformed = (None, [], Dict(made), {key: value for key, value in made.items() if key != "sig"}, {**made, "extra": 1},
                     {**made, "id": Text("cap-000001")}, {**made, "caveats": tuple(made["caveats"])}, {**made, "sig": Text(sig)})
        for value in malformed: refused(self, "malformed_cap", contract.decode_cap, value)
        invalid(self, [(contract.root_sig, row) for row in ((ROOT, "bad", 1), (ROOT, "cap-000001", True), (Text(ROOT), "cap-000001", 1))])
        invalid(self, [(contract.chain_sig, row) for row in (("0" * 63, claims[0]), (Text(sig), claims[0]), (sig, {}))])
        invalid(self, [(contract.mint, row) for row in ((ROOT, "cap-000001", 1, None), (ROOT, "cap-000001", 1, [{}]))])
        made["caveats"][0]["value"] = "svc-other"; self.assertEqual(contract.decode_cap(contract.mint(ROOT, "cap-000001", 2, claims)).caveats[0].value, "svc-api")
        original = cap(); original["caveats"].clear(); self.assertEqual(len(cap()["caveats"]), 4)
    def test_attenuation_narrowing_tampering_and_violation_order(self):
        original = cap(); added = caveat("scope", "app/db"); narrow = contract.attenuate(original, added)
        expected = hmac.new(bytes.fromhex(original["sig"]), json.dumps(added, sort_keys=True, separators=(",", ":")).encode("utf-8"),
                            hashlib.sha256).hexdigest()
        self.assertEqual(narrow, dict(original, caveats=original["caveats"] + [added], sig=expected)); self.assertEqual(len(original["caveats"]), 4)
        for changed in (dict(narrow, caveats=narrow["caveats"][:-1]), dict(narrow, caveats=[dict(narrow["caveats"][0], value="svc-other")] + narrow["caveats"][1:]),
                        dict(narrow, caveats=[narrow["caveats"][1], narrow["caveats"][0]] + narrow["caveats"][2:])):
            self.assertFalse(contract.check_sig(ROOT, changed))
        rebound = contract.attenuate(original, caveat("audience", "svc-batch"))
        self.assertEqual(contract.violation(rebound["caveats"], "svc-batch", "read", "app", 1), "wrong_audience")
        wider = contract.attenuate(original, caveat("actions", ["read", "write"]))
        self.assertEqual(contract.violation(wider["caveats"], "svc-api", "write", "app", 1), "denied")
        rows = [caveat("expires", 2), caveat("audience", "svc-other"), caveat("actions", ["write"]), caveat("scope", "other")]
        self.assertEqual(contract.violation(rows, "svc-api", "read", "app", 2), "expired")
        self.assertEqual(contract.violation(rows, "svc-api", "read", "app", 1), "wrong_audience")
        self.assertEqual(contract.violation(rows[2:], "svc-api", "read", "app", 1), "denied")
        self.assertEqual(contract.violation(rows[2:], "svc-api", "write", "app", 1), "out_of_scope")
        self.assertIsNone(contract.violation([], "svc-api", "read", "app", 1))
        invalid(self, [(contract.attenuate, row) for row in (({}, added), (original, {}))] + [
                       (contract.violation, (None, "svc-api", "read", "app", 1)), (contract.violation, ([], "svc-api", "bad", "app", 1))])
        full = cap(caveats=[caveat("expires", 100)] * contract.MAX_CAVEATS); refused(self, "capacity", contract.attenuate, full, added)
    def test_entry_batch_checkpoint_digest_and_classify(self):
        wire = entry(); self.assertEqual(contract.decode_entry(wire), contract.Entry(1, "cap", "cap-000001"))
        for value in (None, Dict(wire), {**wire, "extra": 1}, {**wire, "seq": True}, {**wire, "kind": Text("cap")},
                      contract.encode_entry(1, "epoch", 1) | {"target": "cap-000001"}): refused(self, "malformed_entry", contract.decode_entry, value)
        invalid(self, [(contract.encode_entry, row) for row in ((True, "cap", "cap-000001"), (1, "bad", "cap-000001"), (1, "epoch", "cap-000001"))])
        entries = [entry(), entry(2, "epoch", 1)]; batch = contract.encode_batch(0, 3, tuple(entries)); entries[0]["seq"] = 9
        self.assertEqual(batch["entries"][0]["seq"], 1); self.assertEqual(contract.decode_batch(batch), contract.Batch(0, 3, (contract.Entry(1, "cap", "cap-000001"), contract.Entry(2, "epoch", 1))))
        malformed = (None, Dict(batch), {**batch, "extra": 1}, {**batch, "base": True}, {**batch, "head": Number(3)}, {**batch, "base": 4},
                     {**batch, "entries": tuple(batch["entries"])}, {**batch, "entries": List(batch["entries"])},
                     {**batch, "entries": [batch["entries"][1], batch["entries"][0]]}, contract.encode_batch(0, 2, [entry()]) | {"head": 0})
        for value in malformed: refused(self, "malformed_batch", contract.decode_batch, value)
        invalid(self, [(contract.encode_batch, row) for row in ((-1, 0, []), (2, 1, []), (0, 0, None), (1, 2, [entry()]),
                       (0, 65, [entry(index + 1) for index in range(65)]))])
        revoked, retired = ["cap-000001", "cap-000002"], [1, 3]; body = {"position": 7, "revoked": revoked[:], "retired": retired}
        digest = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        self.assertEqual(contract.revocation_digest(7, tuple(revoked), tuple(retired)), digest)
        saved = contract.encode_checkpoint(7, revoked, retired); revoked.append("cap-000003"); self.assertEqual(saved, {**body, "digest": digest})
        self.assertEqual(contract.decode_checkpoint(saved), contract.Checkpoint(7, ("cap-000001", "cap-000002"), (1, 3), digest))
        for value in (None, Dict(saved), {**saved, "extra": 1}, {**saved, "position": True}, {**saved, "revoked": tuple(saved["revoked"])},
                      {**saved, "digest": "0" * 64}, {**saved, "revoked": ["cap-000002", "cap-000001"]}): refused(self, "malformed_checkpoint", contract.decode_checkpoint, value)
        self.assertEqual((contract.classify(2, 1), contract.classify(2, 2), contract.classify(2, 3)), ("stale", "stale", "next"))
        refused(self, "gap", contract.classify, 2, 4); invalid(self, [(contract.classify, row) for row in ((-1, 1), (1, True), (True, 1))])
        rows = [[1, "cap-000001", "svc-api", "read", "app/db", "allow"], [2, "cap-000002", "svc-api", "write", "app", "denied"]]
        wanted = hashlib.sha256(json.dumps(rows, separators=(",", ":")).encode("utf-8")).hexdigest(); self.assertEqual(contract.decision_digest(tuple(rows)), wanted)
        invalid(self, [(contract.decision_digest, (value,)) for value in (None, [tuple(rows[0])], [List(rows[0])],
                       [[True, "cap-000001", "svc-api", "read", "app", "allow"]], [[1, "cap-000001", "svc-api", "bad", "app", "allow"]],
                       [[1, "cap-000001", "svc-api", "read", "app", "bad"]])])
class IssuerTest(unittest.TestCase):
    def test_spec_example_verbatim(self):
        iss = issuer.Issuer("cd" * 32)
        root = iss.issue("svc-api", "app", ["read", "list"], 100, 5)
        self.assertEqual(root, contract.mint(iss.key(1), "cap-000001", 1, [caveat("audience", "svc-api"), caveat("scope", "app"),
                         caveat("actions", ["read", "list"]), caveat("expires", 105)]))
        narrow = contract.attenuate(root, caveat("scope", "app/db")); self.assertEqual((narrow["id"], len(narrow["caveats"])), ("cap-000001", 5))
        self.assertEqual(iss.rotate(), 2)
        child = iss.delegate(narrow, "svc-api", "svc-batch", 500, 6)
        self.assertEqual(child, contract.mint(iss.key(2), "cap-000002", 2, [caveat("scope", "app"), caveat("actions", ["read", "list"]),
                         caveat("expires", 105), caveat("scope", "app/db"), caveat("audience", "svc-batch"), caveat("expires", 506)]))
        self.assertEqual(iss.lineage("cap-000002"), ["cap-000001", "cap-000002"])
        refused(self, "wrong_audience", iss.delegate, narrow, "svc-batch", "svc-ops", 10, 6); refused(self, "key_in_use", iss.retire, 1)
        gate = verifier.Verifier(iss, 4); self.assertEqual(gate.sync(6), {"position": 0, "generation": 0, "rebuilt": False})
        self.assertEqual(gate.authorize(child, "svc-batch", "read", "app/db/main", 7), {"id": "cap-000002", "subject": "svc-batch", "epoch": 2, "caveats": 6})
        refused(self, "wrong_audience", gate.authorize, child, "svc-api", "read", "app/db/main", 7)
        refused(self, "denied", gate.authorize, child, "svc-batch", "write", "app/db/main", 7)
        refused(self, "out_of_scope", gate.authorize, child, "svc-batch", "read", "app/cache", 7)
        wider = contract.attenuate(child, caveat("actions", ["read", "write"])); refused(self, "denied", gate.authorize, wider, "svc-batch", "write", "app/db/main", 7)
        refused(self, "bad_sig", gate.authorize, dict(child, caveats=child["caveats"][:-1]), "svc-batch", "read", "app/db/main", 7)
        self.assertEqual(iss.revoke("cap-000001"), [entry(1), entry(2, target="cap-000002")]); self.assertEqual(iss.retire(1), entry(3, "epoch", 1))
        self.assertEqual(gate.authorize(child, "svc-batch", "read", "app/db/main", 8)["id"], "cap-000002")
        self.assertEqual(gate.sync(8), {"position": 3, "generation": 0, "rebuilt": False})
        refused(self, "revoked", gate.authorize, child, "svc-batch", "read", "app/db/main", 8)
        refused(self, "retired_epoch", gate.authorize, root, "svc-api", "read", "app", 8)
        refused(self, "stale", gate.authorize, child, "svc-batch", "read", "app/db/main", 13)
        self.assertEqual((gate.revoked(), gate.retired()), (["cap-000001", "cap-000002"], [1]))
    def test_delegate_order_depth_active_epoch_and_lineage(self):
        iss = issuer.Issuer(ROOT); root = iss.issue("svc-api", "app", ["read"], 100, 0); iss.rotate()
        child = iss.delegate(root, "svc-api", "svc-b", 50, 1); self.assertEqual(child["epoch"], 2)
        foreign = contract.mint(iss.key(1), "cap-999999", 1, root["caveats"]); refused(self, "unknown_cap", iss.delegate, foreign, "svc-api", "svc-c", 5, 1)
        refused(self, "bad_sig", iss.delegate, dict(root, sig="0" * 64), "svc-api", "svc-c", 5, 1)
        unknown_epoch = contract.mint(contract.derive_key(ROOT, 3), root["id"], 3, root["caveats"])
        refused(self, "bad_sig", iss.delegate, unknown_epoch, "svc-api", "svc-c", 5, 1)
        expired = iss.issue("svc-old", "app", ["read"], 1, 0); refused(self, "expired", iss.delegate, expired, "svc-old", "svc-c", 5, 1)
        refused(self, "wrong_audience", iss.delegate, root, "svc-other", "svc-c", 5, 1)
        chain, holder = root, "svc-api"
        for index in range(contract.MAX_DELEGATION):
            audience = f"svc-d{index}"; chain = iss.delegate(chain, holder, audience, 100, 1); holder = audience
        refused(self, "too_deep", iss.delegate, chain, holder, "svc-last", 5, 1)
        self.assertEqual(iss.lineage(chain["id"]), [f"cap-{index:06d}" for index in (1, 4, 5, 6, 7)])
        old = issuer.Issuer(ROOT); previous = old.issue("svc-api", "app", ["read"], 50, 0); old.rotate(); old.revoke(previous["id"]); old.retire(1)
        refused(self, "retired_epoch", old.delegate, previous, "svc-api", "svc-b", 5, 1)
        invalid(self, [(iss.delegate, row) for row in ((root, "A", "svc-b", 5, 1), (root, "svc-api", "ab", 5, 1), (root, "svc-api", "svc-b", True, 1))])
    def test_cascade_revoke_attenuated_status_and_retire_rules(self):
        iss = issuer.Issuer(ROOT); root = iss.issue("svc-api", "app", ["read"], 100, 0)
        child = iss.delegate(root, "svc-api", "svc-b", 100, 0); grand = iss.delegate(child, "svc-b", "svc-c", 100, 0)
        narrow = contract.attenuate(grand, caveat("scope", "app/db")); self.assertEqual(narrow["id"], grand["id"])
        self.assertEqual([row["target"] for row in iss.revoke(child["id"])], [child["id"], grand["id"]])
        refused(self, "revoked", iss.delegate, narrow, "svc-c", "svc-d", 5, 1); self.assertEqual(iss.revoke(grand["id"]), [])
        self.assertEqual([row["target"] for row in iss.revoke(root["id"])], [root["id"]]); self.assertEqual(iss.status(root["id"]), "revoked")
        self.assertIsNone(iss.status("cap-999999")); iss.rotate(); self.assertEqual(iss.retire(1)["kind"], "epoch")
        refused(self, "retired_epoch", iss.retire, 1); refused(self, "unknown_epoch", iss.retire, 9); refused(self, "key_in_use", iss.retire, 2)
        self.assertIsNone(iss.key(1)); refused(self, "key_in_use", issuer.Issuer(ROOT).retire, 1)
    def test_feed_compact_detachment_and_snapshots(self):
        iss = issuer.Issuer(ROOT); self.assertEqual(iss.epochs(), {"active": 1, "live": [1], "retired": []})
        self.assertEqual(iss.snapshot(), {"active": 1, "live": 1, "caps": 0, "revoked": 0, "head": 0, "base": 0})
        made = [iss.issue("svc-api", "app", ["read"], 20, 0) for _ in range(3)]
        for row in made: iss.revoke(row["id"])
        self.assertEqual(iss.feed(0, 2), contract.encode_batch(0, 3, [entry(1), entry(2, target="cap-000002")]))
        self.assertEqual(iss.feed(2), contract.encode_batch(0, 3, [entry(3, target="cap-000003")]))
        self.assertEqual(iss.feed(9), contract.encode_batch(0, 3, [])); saved = iss.compact(2)
        self.assertEqual(saved, contract.encode_checkpoint(2, ["cap-000001", "cap-000002"], [])); self.assertEqual(iss.checkpoint(), saved)
        refused(self, "compacted", iss.feed, 1); refused(self, "compacted", iss.compact, 2)
        iss.rotate(); iss.retire(1); second = iss.compact(4)
        self.assertEqual(second, contract.encode_checkpoint(4, ["cap-000001", "cap-000002", "cap-000003"], [1]))
        latest = iss.checkpoint(); latest["revoked"].clear(); self.assertEqual(len(iss.checkpoint()["revoked"]), 3)
        self.assertEqual(iss.revoked(), ["cap-000001", "cap-000002", "cap-000003"]); self.assertEqual(iss.snapshot()["base"], 4)
        invalid(self, [(iss.feed, row) for row in ((-1, 1), (True, 1), (0, 0), (0, True), (0, 65))])
        invalid(self, [(iss.compact, (value,)) for value in (-1, True, 9)])
        for _ in range(contract.MAX_LIVE_KEYS - 1): iss.rotate()
        refused(self, "capacity", iss.rotate)
class VerifierTest(unittest.TestCase):
    def state(self, target): return (target.position(), target.revoked(), target.retired(), target.snapshot(), target.decisions(), target.audit_digest())
    def test_constructor_apply_and_authorize_validation(self):
        source = QueueSource(); invalid(self, [(verifier.Verifier, (source, value)) for value in (-1, 17, True, Number(1), None)])
        target = verifier.Verifier(source, 4)
        self.assertEqual(self.state(target), (0, [], [], {"position": 0, "generation": 0, "revoked": 0, "retired": 0, "keys": 0,
                                             "decisions": 0, "synced": None}, [], contract.decision_digest([])))
        self.assertEqual(source.calls, []); self.assertTrue(target.apply(entry())); self.assertFalse(target.apply(entry()))
        refused(self, "gap", target.apply, entry(3)); refused(self, "malformed_entry", target.apply, {}); self.assertTrue(target.apply(entry(2, "epoch", 1)))
        invalid(self, [(target.authorize, row) for row in ((cap(), "A", "read", "app", 1), (cap(), "svc-api", "bad", "app", 1),
                       (cap(), "svc-api", "read", "A", 1), (cap(), "svc-api", "read", "app", True))])
        invalid(self, [(target.sync, (value,)) for value in (-1, True, Number(1))])
    def test_authorize_check_order_decisions_and_cache(self):
        made = cap(caveats=[caveat(), caveat("scope", "app"), caveat("actions", ["read"]), caveat("expires", 10)])
        keys = {1: ROOT}; target = verifier.Verifier(QueueSource([contract.encode_batch(0, 0, [])] * 2, keys=keys), 4)
        refused(self, "stale", target.authorize, made, "svc-api", "read", "app/db", 1)
        self.assertEqual(target.decisions(), [[1, made["id"], "svc-api", "read", "app/db", "stale"]]); target.sync(1)
        refused(self, "stale", target.authorize, made, "svc-api", "read", "app/db", 6); target.sync(6)
        refused(self, "expired", target.authorize, made, "svc-api", "read", "app/db", 10)
        bad = dict(made, sig="0" * 64); refused(self, "bad_sig", target.authorize, bad, "svc-api", "read", "app/db", 2)
        target.apply(entry()); refused(self, "bad_sig", target.authorize, bad, "svc-api", "write", "other", 2)
        refused(self, "revoked", target.authorize, made, "svc-api", "write", "other", 2)
        fresh = verifier.Verifier(QueueSource([contract.encode_batch(0, 0, [])], keys=keys), 4); fresh.sync(1)
        refused(self, "wrong_audience", fresh.authorize, made, "svc-other", "write", "other", 2)
        refused(self, "denied", fresh.authorize, made, "svc-api", "write", "other", 2)
        refused(self, "out_of_scope", fresh.authorize, made, "svc-api", "read", "other", 2)
        self.assertEqual(fresh.authorize(made, "svc-api", "read", "app/db", 2), {"id": made["id"], "subject": "svc-api", "epoch": 1, "caveats": 4})
        unknown = cap(epoch=2, key=contract.derive_key(ROOT, 2)); refused(self, "unknown_epoch", fresh.authorize, unknown, "svc-api", "read", "app", 2)
        malformed = dict(made); del malformed["sig"]; before = list(fresh.decisions())
        refused(self, "malformed_cap", fresh.authorize, malformed, "svc-api", "read", "app", 2); self.assertEqual(fresh.decisions(), before)
        self.assertEqual(fresh.audit_digest(), contract.decision_digest(fresh.decisions())); self.assertEqual(fresh.snapshot()["keys"], 1)
        fresh.apply(entry(1, "epoch", 1)); self.assertEqual(fresh.snapshot()["keys"], 0)
        target.apply(entry(2, "epoch", 1)); refused(self, "retired_epoch", target.authorize, made, "svc-api", "read", "app", 3)
    def test_key_fault_cache_bound_and_decision_capacity(self):
        source = QueueSource([contract.encode_batch(0, 0, [])], keys={1: LookupError("key")}); target = verifier.Verifier(source, 4); target.sync(0)
        with self.assertRaisesRegex(LookupError, "key"): target.authorize(cap(), "svc-api", "read", "app", 1)
        self.assertEqual(target.decisions(), [])
        keys = {epoch: contract.derive_key(ROOT, epoch) for epoch in range(1, 10)}
        target = verifier.Verifier(QueueSource([contract.encode_batch(0, 0, [])], keys=keys), 4); target.sync(0)
        for epoch in range(1, 10):
            self.assertEqual(target.authorize(cap(epoch=epoch, key=keys[epoch]), "svc-api", "read", "app", 1)["epoch"], epoch)
            self.assertLessEqual(target.snapshot()["keys"], contract.MAX_LIVE_KEYS)
        self.assertEqual(target.snapshot()["keys"], contract.MAX_LIVE_KEYS)
        for _ in range(contract.MAX_DECISIONS - len(target.decisions())): target.authorize(cap(key=keys[1]), "svc-api", "read", "app", 1)
        refused(self, "capacity", target.authorize, cap(key=keys[1]), "svc-api", "read", "app", 2)
        self.assertEqual(len(target.decisions()), contract.MAX_DECISIONS)
    def test_sync_atomic_faults_reset_and_page_bound(self):
        for fault, code in ((LookupError("feed"), "feed"), ({}, "malformed_batch"), (contract.encode_batch(0, 0, []), "reset")):
            items = [contract.encode_batch(0, 1, [entry()]), fault]
            if code == "reset": items.append(ContractError("reset"))
            source = QueueSource(items); target = verifier.Verifier(source); target.sync(1); saved = self.state(target)
            if isinstance(fault, LookupError):
                with self.assertRaisesRegex(LookupError, "feed"): target.sync(2)
            else: refused(self, code, target.sync, 2)
            self.assertEqual(self.state(target), saved)
        source = QueueSource([contract.encode_batch(0, 1, [])] * contract.MAX_PAGES); target = verifier.Verifier(source)
        refused(self, "capacity", target.sync, 0); self.assertEqual(len(source.calls), contract.MAX_PAGES)
        self.assertEqual(target.snapshot(), {"position": 0, "generation": 0, "revoked": 0, "retired": 0, "keys": 0, "decisions": 0, "synced": None})
    def test_one_restart_second_fault_and_compaction_rebuild(self):
        for code in ("compacted", "reset"):
            source = QueueSource([ContractError(code), contract.encode_batch(0, 1, [entry()])], contract.encode_checkpoint(0, [], []))
            target = verifier.Verifier(source); self.assertEqual(target.sync(1), {"position": 1, "generation": 1, "rebuilt": True}); self.assertEqual(target.revoked(), ["cap-000001"])
        source = QueueSource([ContractError("compacted"), ContractError("reset")], contract.encode_checkpoint(0, [], [])); target = verifier.Verifier(source)
        refused(self, "reset", target.sync, 1); self.assertEqual(target.snapshot()["generation"], 0)
        source = QueueSource([ContractError("compacted"), LookupError("midway")], contract.encode_checkpoint(0, [], [])); target = verifier.Verifier(source)
        with self.assertRaisesRegex(LookupError, "midway"): target.sync(1)
        self.assertEqual(target.snapshot(), {"position": 0, "generation": 0, "revoked": 0, "retired": 0, "keys": 0, "decisions": 0, "synced": None})
        iss = issuer.Issuer(ROOT); made = [iss.issue("svc-api", "app", ["read"], 50, 0) for _ in range(3)]; gate = verifier.Verifier(iss, 4); gate.sync(0)
        iss.revoke(made[0]["id"]); iss.compact(1); self.assertEqual(gate.sync(1), {"position": 1, "generation": 1, "rebuilt": True})
        iss.revoke(made[1]["id"]); iss.compact(2); self.assertEqual(gate.sync(2), {"position": 2, "generation": 2, "rebuilt": True})
        iss.revoke(made[2]["id"]); gate.sync(3); fresh = verifier.Verifier(iss, 4); fresh.sync(3)
        self.assertEqual((fresh.position(), fresh.revoked(), fresh.retired()), (gate.position(), gate.revoked(), gate.retired()))
        self.assertFalse(fresh.sync(4)["rebuilt"])
        with self.assertRaises(ValueError): gate.sync(2)
class AdversarialTest(unittest.TestCase):
    def test_attenuation_and_delegation_never_widen_any_caveat_kind(self):
        iss = issuer.Issuer(ROOT); root = iss.issue("svc-api", "app/db", ["read", "list"], 10, 0); gate = verifier.Verifier(iss, 16); gate.sync(0); api = "svc-api"
        rows = (("scope", "app", api, "read", "app/cache", 1, "out_of_scope"), ("scope", "other", api, "read", "other", 1, "out_of_scope"), ("scope", "other", api, "read", "app/db", 1, "out_of_scope"),
                ("actions", ["read", "write", "list"], api, "write", "app/db", 1, "denied"), ("actions", ["read"], api, "list", "app/db", 1, "denied"), ("expires", 15, api, "read", "app/db", 10, "expired"),
                ("expires", 5, api, "read", "app/db", 5, "expired"), ("audience", "svc-batch", api, "read", "app/db", 1, "wrong_audience"), ("audience", "svc-batch", "svc-batch", "read", "app/db", 1, "wrong_audience"))
        for kind, value, *request, code in rows:
            made = contract.attenuate(root, caveat(kind, value)); self.assertTrue(contract.check_sig(iss.key(1), made), (kind, value))
            self.assertEqual(contract.violation(made["caveats"], *request), code, (kind, value)); refused(self, code, gate.authorize, made, *request)
        wide = contract.attenuate(contract.attenuate(root, caveat("scope", "app")), caveat("expires", 15)); child = iss.delegate(wide, api, "svc-batch", 100, 1)
        self.assertEqual((gate.authorize(wide, api, "list", "app/db/x", 9)["caveats"], gate.authorize(child, "svc-batch", "read", "app/db", 9)["caveats"]), (6, 7))
        refused(self, "out_of_scope", gate.authorize, child, "svc-batch", "read", "app/cache", 9); refused(self, "expired", gate.authorize, child, "svc-batch", "read", "app/db", 10)
    def test_revoked_ancestor_voids_every_descendant_epoch_and_attenuation(self):
        iss = issuer.Issuer(ROOT); gate = verifier.Verifier(iss, 4); root = iss.issue("svc-api", "app", ["read"], 100, 0); left = iss.delegate(root, "svc-api", "svc-b", 100, 0)
        right = iss.delegate(root, "svc-api", "svc-c", 100, 0); deep = iss.delegate(left, "svc-b", "svc-d", 100, 0); iss.rotate(); narrow = contract.attenuate(left, caveat("scope", "app/db"))
        twin = iss.delegate(narrow, "svc-b", "svc-e", 100, 0); leaf = iss.delegate(deep, "svc-d", "svc-f", 100, 0); other = iss.issue("svc-api", "app", ["read"], 100, 0); gate.sync(0)
        dead = [(left, "svc-b"), (deep, "svc-d"), (twin, "svc-e"), (leaf, "svc-f")]; live = [(root, "svc-api"), (right, "svc-c"), (other, "svc-api")]
        for made, subject in dead + live: self.assertEqual(gate.authorize(made, subject, "read", "app/db", 1)["id"], made["id"])
        self.assertEqual(iss.revoke(left["id"]), [entry(index + 1, target=made["id"]) for index, (made, _) in enumerate(dead)])
        for target, cut in ((gate, 3), (verifier.Verifier(iss, 4), 4)):
            self.assertEqual((target.sync(1)["position"], target.revoked()), (4, [made["id"] for made, _ in dead])); iss.compact(cut)
            for made, subject in dead:
                for held in (made, contract.attenuate(made, caveat("scope", "app/db"))): refused(self, "revoked", target.authorize, held, subject, "read", "app/db", 1)
                refused(self, "revoked", iss.delegate, made, subject, "svc-new", 5, 1)
            for made, subject in live: self.assertEqual(target.authorize(made, subject, "read", "app/db", 1)["id"], made["id"])
        self.assertEqual([row["target"] for row in iss.revoke(root["id"])], [root["id"], right["id"]]); self.assertEqual(iss.status(other["id"]), "live")
        gate.sync(2); refused(self, "revoked", gate.authorize, right, "svc-c", "read", "app/db", 2); self.assertEqual(gate.authorize(other, "svc-api", "read", "app/db", 2)["id"], other["id"])
class RefIssuer:
    def __init__(self, root):
        assert contract.valid_key(root); self.root, self.active, self.live, self.retired = root, 1, [1], []
        self.records, self.revoked_ids = {}, set(); self.serial = self.head = self.base = 0; self.entries, self.checkpoints = [], []
    def key(self, epoch): return contract.derive_key(self.root, epoch) if epoch in self.live else None
    def append(self, kind, target):
        self.head += 1; made = contract.encode_entry(self.head, kind, target); self.entries.append(made); return dict(made)
    def rotate(self):
        if self.active >= contract.MAX_EPOCH or len(self.live) >= contract.MAX_LIVE_KEYS: raise ContractError("capacity")
        self.active += 1; self.live.append(self.active); return self.active
    def retire(self, epoch):
        assert contract.valid_epoch(epoch)
        if epoch in self.retired: raise ContractError("retired_epoch")
        if epoch not in self.live: raise ContractError("unknown_epoch")
        if epoch == self.active or any(row[0] == epoch and cap_id not in self.revoked_ids for cap_id, row in self.records.items()): raise ContractError("key_in_use")
        if len(self.entries) >= contract.MAX_LOG or self.head >= contract.MAX_SEQ: raise ContractError("capacity")
        self.live.remove(epoch); self.retired.append(epoch); self.retired.sort(); return self.append("epoch", epoch)
    def issue(self, subject, scope, actions, ttl, tick):
        assert contract.valid_subject(subject) and contract.valid_path(scope) and contract.valid_actions(actions) and contract.valid_ttl(ttl) and contract.valid_tick(tick)
        if len(self.records) >= contract.MAX_CAPS: raise ContractError("capacity")
        self.serial += 1; cap_id = f"cap-{self.serial:06d}"
        made = contract.mint(self.key(self.active), cap_id, self.active, [caveat("audience", subject), caveat("scope", scope),
                             caveat("actions", actions), caveat("expires", min(tick + ttl, contract.MAX_TICK))])
        self.records[cap_id] = [self.active, 0, None]; return copy_cap(made)
    def delegate(self, wire, holder, audience, ttl, tick):
        assert contract.valid_subject(holder) and contract.valid_subject(audience) and contract.valid_ttl(ttl) and contract.valid_tick(tick)
        decoded = contract.decode_cap(wire); record = self.records.get(decoded.id)
        if record is None: raise ContractError("unknown_cap")
        if decoded.epoch in self.retired: raise ContractError("retired_epoch")
        key = self.key(decoded.epoch)
        if key is None or not contract.check_sig(key, wire): raise ContractError("bad_sig")
        if decoded.id in self.revoked_ids: raise ContractError("revoked")
        if any(row.kind == "expires" and row.value <= tick for row in decoded.caveats): raise ContractError("expired")
        if any(row.kind == "audience" and row.value != holder for row in decoded.caveats): raise ContractError("wrong_audience")
        if record[1] >= contract.MAX_DELEGATION: raise ContractError("too_deep")
        rows = wire_caveats(row for row in decoded.caveats if row.kind != "audience") + [caveat("audience", audience), caveat("expires", min(tick + ttl, contract.MAX_TICK))]
        if len(self.records) >= contract.MAX_CAPS or len(rows) > contract.MAX_CAVEATS: raise ContractError("capacity")
        self.serial += 1; cap_id = f"cap-{self.serial:06d}"; made = contract.mint(self.key(self.active), cap_id, self.active, rows)
        self.records[cap_id] = [self.active, record[1] + 1, decoded.id]; return copy_cap(made)
    def revoke(self, cap_id):
        assert contract.valid_cap_id(cap_id)
        if cap_id not in self.records: raise ContractError("unknown_cap")
        targets, queue = set(), [cap_id]
        for _ in range(contract.MAX_CAPS):
            if not queue: break
            parent = queue.pop(0)
            if parent in targets: continue
            targets.add(parent); queue.extend(child for child, row in self.records.items() if row[2] == parent)
        targets.difference_update(self.revoked_ids)
        if not targets: return []
        if len(self.entries) + len(targets) > contract.MAX_LOG or self.head + len(targets) > contract.MAX_SEQ: raise ContractError("capacity")
        made = []
        for target in sorted(targets): self.revoked_ids.add(target); made.append(self.append("cap", target))
        return made
    def feed(self, after, limit=contract.MAX_FEED):
        assert contract.valid_position(after) and type(limit) is int and 1 <= limit <= contract.MAX_FEED
        if after < self.base: raise ContractError("compacted")
        return contract.encode_batch(self.base, self.head, [row for row in self.entries if row["seq"] > after][:limit])
    def compact(self, position):
        assert contract.valid_position(position) and position <= self.head
        if position <= self.base: raise ContractError("compacted")
        if len(self.checkpoints) >= contract.MAX_CHECKPOINTS: raise ContractError("capacity")
        revoked, retired = ([], []) if not self.checkpoints else (self.checkpoints[-1]["revoked"][:], self.checkpoints[-1]["retired"][:])
        for row in self.entries:
            if row["seq"] <= position: (revoked if row["kind"] == "cap" else retired).append(row["target"])
        self.entries = [row for row in self.entries if row["seq"] > position]; self.base = position
        saved = contract.encode_checkpoint(position, sorted(revoked), sorted(retired)); self.checkpoints.append(saved)
        return dict(saved, revoked=saved["revoked"][:], retired=saved["retired"][:])
    def revoked(self): return sorted(self.revoked_ids)
    def snapshot(self):
        return {"active": self.active, "live": len(self.live), "caps": len(self.records), "revoked": len(self.revoked_ids), "head": self.head, "base": self.base}
class RefVerifier:
    def __init__(self, source, max_lag):
        self.source, self.max_lag, self.pos, self.generation = source, max_lag, 0, 0; self.synced = None
        self.revoked_ids, self.retired_ids, self.keys, self.rows = set(), set(), {}, []
    def sync(self, tick):
        assert contract.valid_tick(tick) and (self.synced is None or tick >= self.synced); rebuilt = False
        if self.pos < self.source.base:
            saved = self.source.checkpoints[-1] if self.source.checkpoints else None; self.pos = 0 if saved is None else saved["position"]
            self.revoked_ids = set() if saved is None else set(saved["revoked"]); self.retired_ids = set() if saved is None else set(saved["retired"])
            self.generation += 1; rebuilt = True
        for _ in range(contract.MAX_PAGES):
            batch = contract.decode_batch(self.source.feed(self.pos, contract.MAX_FEED))
            for row in batch.entries:
                if contract.classify(self.pos, row.seq) == "next":
                    (self.revoked_ids if row.kind == "cap" else self.retired_ids).add(row.target)
                    if row.kind == "epoch": self.keys.pop(row.target, None)
                    self.pos = row.seq
            if self.pos == batch.head:
                self.synced = tick; return {"position": self.pos, "generation": self.generation, "rebuilt": rebuilt}
        raise ContractError("capacity")
    def authorize(self, wire, subject, action, path, tick):
        decoded = contract.decode_cap(wire); result = "allow"
        if self.synced is None or tick > self.synced + self.max_lag: result = "stale"
        elif decoded.epoch in self.retired_ids: result = "retired_epoch"
        else:
            key = self.keys.get(decoded.epoch)
            if key is None:
                key = self.source.key(decoded.epoch)
                if key is not None:
                    if len(self.keys) >= contract.MAX_LIVE_KEYS: self.keys.pop(min(self.keys))
                    self.keys[decoded.epoch] = key
            if not contract.valid_key(key): result = "unknown_epoch"
            elif not contract.check_sig(key, wire): result = "bad_sig"
            elif decoded.id in self.revoked_ids: result = "revoked"
            else: result = contract.violation(list(wire_caveats(decoded.caveats)), subject, action, path, tick) or "allow"
        self.rows.append([tick, decoded.id, subject, action, path, result])
        if result != "allow": raise ContractError(result)
        return {"id": decoded.id, "subject": subject, "epoch": decoded.epoch, "caveats": len(decoded.caveats)}
    def snapshot(self):
        return {"position": self.pos, "generation": self.generation, "revoked": len(self.revoked_ids), "retired": len(self.retired_ids),
                "keys": len(self.keys), "decisions": len(self.rows), "synced": self.synced}
class FaultSource:
    def __init__(self, target): self.target, self.calls = target, 0
    def key(self, epoch): return self.target.key(epoch)
    def checkpoint(self): return self.target.checkpoint()
    def feed(self, after, limit):
        self.calls += 1
        if self.calls % 11 == 0: raise LookupError("transient")
        if self.calls % 13 == 0: return {}
        return self.target.feed(after, limit)
class CapauthSimulation:
    def __init__(self, seed):
        self.rng, self.tick = random.Random(seed), 0; self.actual, self.expected = issuer.Issuer(ROOT), RefIssuer(ROOT)
        self.source = FaultSource(self.actual); self.left = verifier.Verifier(self.source, 2); self.right, self.caps = RefVerifier(self.expected, 2), []
    def same(self, left, right): assert left == right, (left, right)
    def compare(self):
        self.same(self.actual.snapshot(), self.expected.snapshot())
        self.same((self.left.position(), self.left.revoked(), self.left.retired(), self.left.snapshot()),
                  (self.right.pos, sorted(self.right.revoked_ids), sorted(self.right.retired_ids), self.right.snapshot()))
        self.same((self.left.decisions(), self.left.audit_digest()), (self.right.rows, contract.decision_digest(self.right.rows)))
    def operate(self, step):
        choice = self.rng.randrange(8); path = self.rng.choice(("app", "app/db", "other")); actions = self.rng.choice((["read"], ["read", "write"], ["read", "list"]))
        if choice in (0, 7) or not self.caps:
            args = ("svc-api", path, actions, self.rng.randrange(20, 80), self.tick); calls = (self.actual.issue, self.expected.issue)
        elif choice == 1: args, calls = (), (self.actual.rotate, self.expected.rotate)
        elif choice == 2:
            made = self.rng.choice(self.caps); holder = next(row["value"] for row in reversed(made["caveats"]) if row["kind"] == "audience")
            args = (made, holder, self.rng.choice(("svc-batch", "svc-ops")), self.rng.randrange(5, 30), self.tick); calls = (self.actual.delegate, self.expected.delegate)
        elif choice == 3:
            made = self.rng.choice(self.caps); left = outcome(contract.attenuate, made, caveat("scope", "app/db")); right = ("ok", copy_cap(left[1])) if left[0] == "ok" else left
            self.same(left, right)
            if left[0] == "ok": self.caps.append(left[1])
            self.compare(); return
        elif choice == 4: args, calls = (self.rng.choice(self.caps)["id"],), (self.actual.revoke, self.expected.revoke)
        elif choice == 5:
            args = (self.rng.randrange(self.actual.snapshot()["base"], self.actual.snapshot()["head"] + 1),); calls = (self.actual.compact, self.expected.compact)
        else: args, calls = (self.rng.randrange(1, self.actual.epochs()["active"] + 1),), (self.actual.retire, self.expected.retire)
        left, right = outcome(calls[0], *args), outcome(calls[1], *args); self.same(left, right)
        if choice in (0, 2, 7) and left[0] == "ok": self.caps.append(left[1])
        self.compare()
    def sync(self):
        before = (self.left.snapshot(), self.left.decisions(), self.left.audit_digest())
        for attempt in range(30):
            try: left = self.left.sync(self.tick); break
            except (ContractError, LookupError):
                self.same(before, (self.left.snapshot(), self.left.decisions(), self.left.audit_digest()))
                if attempt == 29: raise
        self.same(left, self.right.sync(self.tick)); self.compare()
        self.same((self.left.revoked(), self.left.retired()), (self.actual.revoked(), self.actual.epochs()["retired"]))
        fresh = verifier.Verifier(self.actual, 2); fresh.sync(self.tick)
        self.same((fresh.position(), fresh.revoked(), fresh.retired()), (self.left.position(), self.left.revoked(), self.left.retired()))
        for made in self.caps:
            if made["id"] in self.left.revoked():
                for tick in (self.tick, self.tick + 2):
                    self.same(outcome(self.left.authorize, made, "svc-api", "read", "app", tick)[0], "error")
                    self.same(outcome(self.right.authorize, made, "svc-api", "read", "app", tick)[0], "error")
        self.compare()
    def authorize(self):
        if not self.caps: return
        made = self.rng.choice(self.caps); action = self.rng.choice(contract.ACTIONS); path = self.rng.choice(("app", "app/db", "other"))
        args = (made, "svc-api", action, path, self.tick); self.same(outcome(self.left.authorize, *args), outcome(self.right.authorize, *args)); self.compare()
        stale = (made, "svc-api", "read", "app", self.tick + 3)
        self.same(outcome(self.left.authorize, *stale), ("error", "stale")); self.same(outcome(self.right.authorize, *stale), ("error", "stale")); self.compare()
    def run(self):
        for step in range(35): self.tick += 1; self.operate(step); self.sync(); self.authorize()
        self.compare()
class SimulationTest(unittest.TestCase):
    def test_seeded_reference_faults_revocation_staleness_and_rebuild(self):
        for seed in range(6):
            with self.subTest(seed=seed): CapauthSimulation(seed).run()
if __name__ == "__main__": unittest.main()
'''
