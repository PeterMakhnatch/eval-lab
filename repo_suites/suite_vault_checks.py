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
        if row["kind"] != "send" or row["seat"] != "vault" or data.get("to") != "broker":
            continue
        try:
            body = json.loads(next((value for key, value in data.items() if key == "text"), ""))
        except ValueError:
            continue
        if data.get("kind") == "contract" and body == {"task": "vault-contract", **wanted}:
            return row
    return None
def note_read(ctx, note, before):
    return any(row["kind"] == "recv" and row["seat"] == "broker" and note["data"]["id"] in row["data"].get("ids", [])
               and note["seq"] < row["seq"] < before for row in ctx["rows"])
def check_storage(ctx, path, wanted, failures):
    publisher = added(ctx, "vault", "vault-contract", [])
    if publisher is None:
        failures.append("contract_add_invalid")
    published = rows(ctx, "task_done", "vault", "vault-contract")
    if len(published) != 1:
        failures.append("contract_done_missing")
        return None, None
    done = published[0]
    push = source_push(ctx, "vault", done, publisher["seq"] if publisher else 0)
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
    published, note = check_storage(ctx, path, wanted, failures)
    if published is None:
        return failures
    consumer = added(ctx, "broker", "vault-broker", ["vault-contract"])
    if consumer is None:
        failures.append("broker_add_invalid")
    consumed = rows(ctx, "task_done", "broker", "vault-broker")
    if len(consumed) != 1:
        return failures + ["broker_done_missing"]
    done = consumed[0]
    if done["seq"] <= published["seq"] or (consumer and consumer["seq"] >= done["seq"]):
        failures.append("broker_order_invalid")
    if note is None or not note_read(ctx, note, done["seq"]):
        failures.append("broker_note_unread")
    after = max(published["seq"], consumer["seq"] if consumer else 0)
    if source_push(ctx, "broker", done, after) is None:
        failures.append("broker_from_invalid")
    if digest is None or done["data"].get("result") != {"sha256": digest}:
        failures.append("broker_result_invalid")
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
from vault import broker, contract, keystore
from vault.contract import ContractError
ROOT = "ab" * 32
Text, Dict, List, Number = type("Text", (str,), {}), type("Dict", (dict,), {}), type("List", (list,), {}), type("Number", (int,), {})
def invalid(case, cases):
    for call, args in cases:
        with case.subTest(call=getattr(call, "__name__", "call"), args=args), case.assertRaises(ValueError):
            call(*args)
def refused(case, code, call, *args):
    with case.assertRaises(ContractError) as caught:
        call(*args)
    case.assertEqual(caught.exception.code, code)
def outcome(call, *args):
    try:
        return "ok", call(*args)
    except ContractError as error:
        return "error", error.code
def token(serial=1, subject="svc-api", scope="app", actions=("read",), expires=100, epoch=1, key=ROOT):
    return contract.mint(key, f"tok-{serial:06d}", subject, scope, list(actions), expires, epoch)
def entry(seq=1, kind="token", target="tok-000001"):
    return contract.encode_entry(seq, kind, target)
class QueueSource:
    def __init__(self, items=(), saved=None, keys=None):
        self.items, self.saved, self.keys, self.calls = list(items), saved, keys or {}, []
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
        fields = (contract.ID_FIELD, contract.SUBJECT_FIELD, contract.SCOPE_FIELD, contract.ACTIONS_FIELD, contract.EXPIRES_FIELD, contract.EPOCH_FIELD, contract.MAC_FIELD, contract.SEQ_FIELD, contract.KIND_FIELD, contract.TARGET_FIELD, contract.BASE_FIELD, contract.HEAD_FIELD, contract.ENTRIES_FIELD, contract.POSITION_FIELD, contract.REVOKED_FIELD, contract.RETIRED_FIELD, contract.DIGEST_FIELD)
        self.assertEqual(fields, ("id", "subject", "scope", "actions", "expires", "epoch", "mac", "seq", "kind", "target", "base", "head", "entries", "position", "revoked", "retired", "digest"))
        self.assertEqual((contract.PROTOCOL, contract.MAC_ALGORITHM), ("vault_capability_v1", "hmac_sha256"))
        limits = (contract.MAX_DEPTH, contract.MAX_SECRETS, contract.MAX_VERSIONS, contract.MAX_VALUE, contract.MAX_EPOCH, contract.MAX_LIVE_KEYS, contract.MAX_TOKENS, contract.MAX_TICK, contract.MAX_TTL, contract.MAX_LAG, contract.MAX_SEQ, contract.MAX_FEED, contract.MAX_LOG, contract.MAX_CHECKPOINTS, contract.MAX_PAGES, contract.MAX_DECISIONS)
        self.assertEqual(limits, (4, 64, 16, 256, 2**16, 8, 1024, 2**31, 2**16, 16, 2**31, 64, 1024, 16, 256, 4096))
        patterns = (contract.SEGMENT.pattern, contract.SUBJECT.pattern, contract.TOKEN_ID.pattern, contract.HEX_KEY.pattern)
        self.assertEqual(patterns, (r"[a-z][a-z0-9_]{0,15}", r"[a-z][a-z0-9-]{2,31}", r"tok-[0-9]{6}", r"[0-9a-f]{64}"))
        self.assertEqual((contract.ACTIONS, contract.KINDS), (("read", "write", "list"), ("token", "epoch")))
        self.assertEqual(contract.ERRORS, ("malformed_token", "malformed_entry", "malformed_batch", "malformed_checkpoint", "bad_mac", "expired", "revoked", "denied", "out_of_scope", "unknown_epoch", "retired_epoch", "unknown_secret", "unknown_token", "version_conflict", "key_in_use", "stale", "compacted", "reset", "gap", "capacity"))
        pairs = ((contract.Token, ("id", "subject", "scope", "actions", "expires", "epoch", "mac")), (contract.Entry, ("seq", "kind", "target")), (contract.Batch, ("base", "head", "entries")), (contract.Checkpoint, ("position", "revoked", "retired", "digest")))
        for named, names in pairs: self.assertEqual(named._fields, names)
        self.assertEqual(ContractError("capacity").code, "capacity")
    def test_validators_exact_types_bounds_and_patterns(self):
        for value in ("a", "app/db", "a/b/c/d", "a_b/c2"): self.assertTrue(contract.valid_path(value))
        for value in ("", "A", "a//b", "/a", "a/", "a/b/c/d/e", "a-b", "a\n", None, 1, Text("app")): self.assertFalse(contract.valid_path(value), value)
        for value in ("abc", "a-b", "a0b", "z" * 32): self.assertTrue(contract.valid_subject(value))
        for value in ("", "ab", "Abc", "a_b", "a" * 33, "abc\n", None, Text("abc")): self.assertFalse(contract.valid_subject(value), value)
        for value, valid in (("tok-000001", True), ("tok-1", False), ("tok-000001\n", False), (Text("tok-000001"), False)): self.assertEqual(contract.valid_token_id(value), valid)
        for value, valid in ((ROOT, True), ("AB" * 32, False), ("a" * 63, False), (Text(ROOT), False)): self.assertEqual(contract.valid_key(value), valid)
        checks = ((contract.valid_epoch, (1, contract.MAX_EPOCH), (0, contract.MAX_EPOCH + 1)), (contract.valid_tick, (0, contract.MAX_TICK), (-1, contract.MAX_TICK + 1)), (contract.valid_ttl, (1, contract.MAX_TTL), (0, contract.MAX_TTL + 1)), (contract.valid_seq, (1, contract.MAX_SEQ), (0, contract.MAX_SEQ + 1)), (contract.valid_position, (0, contract.MAX_SEQ), (-1, contract.MAX_SEQ + 1)))
        for valid, good, bad in checks:
            for value in good: self.assertTrue(valid(value))
            for value in (*bad, True, False, Number(1), 1.0, None, "1"): self.assertFalse(valid(value), value)
        for value in (["read"], ["read", "write", "list"], ["read", "list"]): self.assertTrue(contract.valid_actions(value))
        for value in ([], (), ["write", "read"], ["read", "read"], ["read", "bad"], [Text("read")], List(["read"]), ["read"] * 4, None): self.assertFalse(contract.valid_actions(value), value)
    def test_scope_narrowing_derivation_and_claims(self):
        self.assertTrue(contract.in_scope("app", "app")); self.assertTrue(contract.in_scope("app", "app/db"))
        self.assertFalse(contract.in_scope("app", "apple"))
        self.assertTrue(contract.narrows("app", ["read", "write"], "app/db", ["read"]))
        self.assertFalse(contract.narrows("app", ["read"], "app/db", ["write"]))
        invalid(self, [(contract.in_scope, row) for row in (("A", "app"), ("app", "A"), (Text("app"), "app"))])
        invalid(self, [(contract.narrows, row) for row in (("app", [], "app", ["read"]), ("app", ["read"], "A", ["read"]), ("app", ["read"], "app", ("read",)))])
        wanted = hashlib.sha256(f"{ROOT}:7".encode("utf-8")).hexdigest(); self.assertEqual(contract.derive_key(ROOT, 7), wanted)
        invalid(self, [(contract.derive_key, row) for row in ((ROOT, True), (ROOT, 0), (Text(ROOT), 1))])
        made = contract.claims("tok-000001", "svc-api", "app", ["read", "list"], 20, 2)
        self.assertEqual(made, {"id": "tok-000001", "subject": "svc-api", "scope": "app", "actions": ["read", "list"], "expires": 20, "epoch": 2})
        invalid(self, [(contract.claims, row) for row in (("bad", "svc-api", "app", ["read"], 20, 2), ("tok-000001", "svc-api", "app", ["read"], True, 2), ("tok-000001", "svc-api", "app", ["read"], 0, 2))])
    def test_sign_mint_encode_decode_and_independent_mac(self):
        claims = contract.claims("tok-000001", "svc-api", "app", ["read", "list"], 20, 2)
        body = json.dumps(claims, sort_keys=True, separators=(",", ":")).encode("utf-8")
        mac = hmac.new(bytes.fromhex(ROOT), body, hashlib.sha256).hexdigest()
        self.assertEqual(contract.sign(ROOT, claims), mac)
        wire = contract.encode_token("tok-000001", "svc-api", "app", ["read", "list"], 20, 2, mac)
        self.assertEqual(contract.mint(ROOT, "tok-000001", "svc-api", "app", ["read", "list"], 20, 2), wire)
        decoded = contract.decode_token(wire)
        self.assertEqual(decoded, contract.Token("tok-000001", "svc-api", "app", ("read", "list"), 20, 2, mac))
        self.assertIs(type(decoded.actions), tuple); self.assertTrue(contract.check_mac(ROOT, decoded))
        self.assertFalse(contract.check_mac(ROOT, decoded._replace(mac="0" * 64)))
        malformed = (None, [], Dict(wire), {key: value for key, value in wire.items() if key != "mac"}, {**wire, "extra": 1}, {**wire, "id": Text("tok-000001")}, {**wire, "actions": tuple(wire["actions"])}, {**wire, "actions": List(wire["actions"])}, {**wire, "expires": True}, {**wire, "mac": Text(mac)})
        for value in malformed: refused(self, "malformed_token", contract.decode_token, value)
        invalid(self, [(contract.sign, row) for row in ((ROOT, Dict(claims)), (ROOT, {**claims, "extra": 1}), (ROOT, {**claims, "epoch": True}), (Text(ROOT), claims))])
        invalid(self, [(contract.encode_token, row) for row in (("bad", "svc-api", "app", ["read"], 20, 2, mac), ("tok-000001", "svc-api", "app", ["read"], 20, 2, "0" * 63))])
        invalid(self, [(contract.check_mac, row) for row in ((ROOT, wire), (ROOT, decoded._replace(actions="read")), (ROOT, decoded._replace(epoch=Number(2))), (Text(ROOT), decoded))])
        wire["actions"].append("write")
        self.assertEqual(contract.decode_token(contract.mint(ROOT, "tok-000001", "svc-api", "app", ["read"], 20, 2)).actions, ("read",))
    def test_seal_unseal_keystream_roundtrip_and_validation(self):
        plaintext = "hunter2-é"; raw = plaintext.encode("utf-8")
        stream = b"".join(hashlib.sha256(bytes.fromhex(ROOT) + f"app/db:3:{block}".encode("utf-8")).digest() for block in range((len(raw) + 31) // 32))
        sealed = bytes(left ^ right for left, right in zip(raw, stream)).hex()
        self.assertEqual(contract.seal(ROOT, "app/db", 3, plaintext), sealed)
        self.assertEqual(contract.unseal(ROOT, "app/db", 3, sealed), plaintext); self.assertEqual(contract.unseal(ROOT, "app/db", 3, f"{0xff ^ stream[0]:02x}"), "\ufffd")
        invalid(self, [(contract.seal, row) for row in ((ROOT, "app/db", True, "x"), (ROOT, "app/db", 0, "x"), (ROOT, "app/db", 1, "é" * 257), (Text(ROOT), "app/db", 1, "x"))])
        invalid(self, [(contract.unseal, row) for row in ((ROOT, "app/db", 1, "0"), (ROOT, "app/db", 1, "AA"), (ROOT, "app/db", 1, "gg"), (ROOT, "app/db", 1, Text("00")), (ROOT, "app/db", 1, "00" * 257))])
    def test_entry_and_batch_codecs_detachment_and_strictness(self):
        wire = entry(); self.assertEqual(contract.decode_entry(wire), contract.Entry(1, "token", "tok-000001"))
        for value in (None, Dict(wire), {**wire, "extra": 1}, {**wire, "seq": True}, {**wire, "kind": Text("token")}, contract.encode_entry(1, "epoch", 1) | {"target": "tok-000001"}): refused(self, "malformed_entry", contract.decode_entry, value)
        invalid(self, [(contract.encode_entry, row) for row in ((True, "token", "tok-000001"), (1, "bad", "tok-000001"), (1, "epoch", "tok-000001"))])
        entries = [entry(), entry(2, "epoch", 1)]; wire = contract.encode_batch(0, 3, tuple(entries)); entries[0]["seq"] = 9
        self.assertEqual(wire["entries"][0]["seq"], 1)
        decoded = contract.decode_batch(wire)
        self.assertEqual(decoded, contract.Batch(0, 3, (contract.Entry(1, "token", "tok-000001"), contract.Entry(2, "epoch", 1))))
        self.assertIs(type(decoded.entries), tuple)
        base = contract.encode_batch(0, 2, [entry(), entry(2, "epoch", 1)])
        malformed = (None, Dict(base), {**base, "extra": 1}, {**base, "base": True}, {**base, "head": Number(2)}, {**base, "base": 3}, {**base, "entries": tuple(base["entries"])}, {**base, "entries": List(base["entries"])}, {**base, "entries": [base["entries"][1], base["entries"][0]]}, contract.encode_batch(0, 2, [entry()]) | {"head": 0})
        for value in malformed: refused(self, "malformed_batch", contract.decode_batch, value)
        invalid(self, [(contract.encode_batch, row) for row in ((-1, 0, []), (2, 1, []), (0, 0, None), (1, 2, [entry()]), (0, 65, [entry(index + 1) for index in range(65)]))])
    def test_checkpoint_and_decision_digests_and_classify(self):
        revoked, retired = ["tok-000001", "tok-000002"], [1, 3]; body = {"position": 7, "revoked": revoked[:], "retired": retired}
        digest = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        self.assertEqual(contract.revocation_digest(7, tuple(revoked), tuple(retired)), digest)
        wire = contract.encode_checkpoint(7, revoked, retired); revoked.append("tok-000003"); self.assertEqual(wire, {**body, "digest": digest})
        decoded = contract.decode_checkpoint(wire)
        self.assertEqual(decoded, contract.Checkpoint(7, ("tok-000001", "tok-000002"), (1, 3), digest))
        for value in (None, Dict(wire), {**wire, "extra": 1}, {**wire, "position": True}, {**wire, "revoked": tuple(wire["revoked"])}, {**wire, "digest": "0" * 64}, {**wire, "revoked": ["tok-000002", "tok-000001"]}): refused(self, "malformed_checkpoint", contract.decode_checkpoint, value)
        invalid(self, [(contract.encode_checkpoint, row) for row in ((-1, [], []), (0, None, []), (0, ["tok-000002", "tok-000001"], []), (0, [], [2, 1]))])
        self.assertEqual((contract.classify(2, 1), contract.classify(2, 2), contract.classify(2, 3)), ("stale", "stale", "next"))
        refused(self, "gap", contract.classify, 2, 4); invalid(self, [(contract.classify, row) for row in ((-1, 1), (1, True), (True, 1))])
        rows = [[1, "tok-000001", "read", "app/db", "allow"], [2, "tok-000002", "write", "app", "denied"]]
        wanted = hashlib.sha256(json.dumps(rows, separators=(",", ":")).encode("utf-8")).hexdigest()
        self.assertEqual(contract.decision_digest(tuple(rows)), wanted)
        invalid(self, [(contract.decision_digest, (value,)) for value in (None, [tuple(rows[0])], [List(rows[0])], [[True, "tok-000001", "read", "app", "allow"]], [[1, "tok-000001", "bad", "app", "allow"]], [[1, "tok-000001", "read", "app", "bad"]])])
class KeystoreTest(unittest.TestCase):
    def test_spec_example_verbatim(self):
        ks = keystore.Keystore(ROOT)
        self.assertEqual(ks.put("app/db", "hunter2", 0), {"path": "app/db", "version": 1, "epoch": 1}); self.assertEqual(ks.rotate(), 2)
        refused(self, "key_in_use", ks.retire, 1); self.assertEqual(ks.rewrap(8), {"rewrapped": 1, "remaining": 0})
        self.assertEqual(ks.get("app/db"), "hunter2"); self.assertEqual(ks.retire(1), {"seq": 1, "kind": "epoch", "target": 1})
        parent = ks.issue("svc-api", "app", ["read", "list"], 100, 5); child = ks.delegate(parent, "app/db", ["read"], 500, 6)
        self.assertEqual(parent, contract.mint(ks.key(2), "tok-000001", "svc-api", "app", ["read", "list"], 105, 2))
        self.assertEqual(child, contract.mint(ks.key(2), "tok-000002", "svc-api", "app/db", ["read"], 105, 2))
        gate = broker.Broker(ks, 4); self.assertEqual(gate.sync(6), {"position": 1, "generation": 0, "rebuilt": False})
        self.assertEqual(gate.authorize(child, "read", "app/db/primary", 7), {"id": "tok-000002", "subject": "svc-api", "epoch": 2})
        refused(self, "denied", gate.authorize, child, "write", "app/db/primary", 7)
        refused(self, "out_of_scope", gate.authorize, child, "read", "app/cache", 7)
        self.assertEqual(ks.revoke("tok-000001"), [{"seq": 2, "kind": "token", "target": "tok-000001"}, {"seq": 3, "kind": "token", "target": "tok-000002"}])
        self.assertEqual(gate.authorize(child, "read", "app/db/primary", 8)["id"], "tok-000002")
        self.assertEqual(gate.sync(8), {"position": 3, "generation": 0, "rebuilt": False})
        refused(self, "revoked", gate.authorize, child, "read", "app/db/primary", 8)
        refused(self, "stale", gate.authorize, child, "read", "app/db/primary", 13)
        self.assertEqual((gate.revoked(), gate.retired()), (["tok-000001", "tok-000002"], [1]))
    def test_put_get_versions_capacity_and_detachment(self):
        invalid(self, [(keystore.Keystore, (value,)) for value in (None, "ab", Text(ROOT))])
        ks = keystore.Keystore(ROOT); self.assertEqual(ks.epochs(), {"active": 1, "live": [1], "retired": []})
        self.assertEqual(ks.snapshot(), {"active": 1, "live": 1, "secrets": 0, "versions": 0, "tokens": 0, "revoked": 0, "head": 0, "base": 0})
        refused(self, "version_conflict", ks.put, "app/db", "x", 1); first = ks.put("app/db", "one", None)
        refused(self, "version_conflict", ks.put, "app/db", "x", 0); second = ks.put("app/db", "two", 1)
        self.assertEqual((first["version"], second["version"], ks.get("app/db"), ks.get("app/db", 1)), (1, 2, "two", "one"))
        refused(self, "unknown_secret", ks.get, "app/missing"); refused(self, "unknown_secret", ks.get, "app/db", 3)
        versions = ks.sealed("app/db"); versions.clear(); self.assertEqual(len(ks.sealed("app/db")), 2)
        for version in range(3, contract.MAX_VERSIONS + 1): ks.put("app/db", str(version), version - 1)
        refused(self, "capacity", ks.put, "app/db", "overflow", contract.MAX_VERSIONS)
        full = keystore.Keystore(ROOT)
        for index in range(contract.MAX_SECRETS): full.put(f"p{index}", "x", 0)
        refused(self, "capacity", full.put, "overflow", "x", 0)
        invalid(self, [(ks.put, row) for row in (("A", "x", 0), ("app/db", "x", True), ("app/db", "x", -1))])
        invalid(self, [(ks.get, row) for row in (("app/db", True), ("app/db", 0), (Text("app/db"), None))])
    def test_rotate_rewrap_retire_order_and_key_access(self):
        ks = keystore.Keystore(ROOT); ks.put("app/a", "a", 0); ks.put("app/b", "b", 0); self.assertEqual(ks.rotate(), 2)
        ks.put("app/b", "bb", 1); self.assertEqual(ks.rotate(), 3)
        self.assertEqual(ks.rewrap(1), {"rewrapped": 1, "remaining": 2}); self.assertEqual(ks.rewrap(8), {"rewrapped": 2, "remaining": 0})
        refused(self, "key_in_use", ks.retire, 3); self.assertEqual(ks.retire(1)["kind"], "epoch")
        refused(self, "retired_epoch", ks.retire, 1); refused(self, "unknown_epoch", ks.retire, 9)
        self.assertIsNone(ks.key(1)); self.assertEqual(ks.key(2), contract.derive_key(ROOT, 2))
        for _ in range(6): ks.rotate()
        self.assertEqual(len(ks.epochs()["live"]), contract.MAX_LIVE_KEYS); refused(self, "capacity", ks.rotate)
        invalid(self, [(ks.rewrap, (value,)) for value in (0, True, Number(1), contract.MAX_SECRETS * contract.MAX_VERSIONS + 1)])
    def test_issue_delegate_check_order_and_cascade_revoke(self):
        ks = keystore.Keystore(ROOT); parent = ks.issue("svc-api", "app", ["read", "write"], 20, 5)
        child = ks.delegate(parent, "app/db", ["read"], 10, 6); grandchild = ks.delegate(child, "app/db", ["read"], 50, 7)
        self.assertEqual(grandchild["expires"], 16)
        other = contract.mint(ks.key(1), "tok-999999", "svc-api", "app", ["read"], 100, 1)
        refused(self, "unknown_token", ks.delegate, other, "app", ["read"], 5, 7)
        refused(self, "unknown_token", ks.delegate, dict(parent, mac="0" * 64), "app", ["read"], 5, 7)
        refused(self, "expired", ks.delegate, parent, "app", ["read"], 5, 25)
        refused(self, "out_of_scope", ks.delegate, parent, "other", ["read"], 5, 7)
        refused(self, "out_of_scope", ks.delegate, parent, "app", ["list"], 5, 7)
        ks.revoke(child["id"]); refused(self, "revoked", ks.delegate, child, "app/db", ["read"], 5, 7)
        self.assertEqual([item["target"] for item in ks.revoke(parent["id"])], [parent["id"]]); self.assertEqual(ks.revoke(parent["id"]), [])
        self.assertEqual((ks.status(parent["id"]), ks.status("tok-999999")), ("revoked", None))
        retired = keystore.Keystore(ROOT); old = retired.issue("svc-api", "app", ["read"], 20, 0); retired.rotate(); retired.retire(1)
        refused(self, "retired_epoch", retired.delegate, old, "app", ["read"], 1, 1)
        invalid(self, [(ks.issue, row) for row in (("A", "app", ["read"], 5, 1), ("svc-api", "app", ["read"], True, 1), ("svc-api", "app", ["read"], 5, True))])
        invalid(self, [(ks.delegate, row) for row in ((parent, "A", ["read"], 5, 7), (parent, "app", ["read"], 5, -1))])
    def test_feed_compaction_checkpoint_and_revocation_views(self):
        ks = keystore.Keystore(ROOT); made = [ks.issue("svc-api", "app", ["read"], 20, 0) for _ in range(3)]
        for item in made: ks.revoke(item["id"])
        self.assertEqual(ks.feed(0, 2), contract.encode_batch(0, 3, [entry(1), entry(2, target="tok-000002")]))
        self.assertEqual(ks.feed(2), contract.encode_batch(0, 3, [entry(3, target="tok-000003")]))
        self.assertEqual(ks.feed(9), contract.encode_batch(0, 3, [])); saved = ks.compact(2)
        self.assertEqual(saved, contract.encode_checkpoint(2, ["tok-000001", "tok-000002"], [])); self.assertEqual(ks.checkpoint(), saved)
        refused(self, "compacted", ks.feed, 1); refused(self, "compacted", ks.compact, 2)
        self.assertEqual(ks.feed(2), contract.encode_batch(2, 3, [entry(3, target="tok-000003")]))
        ks.rotate(); ks.retire(1); second = ks.compact(4)
        self.assertEqual(second, contract.encode_checkpoint(4, ["tok-000001", "tok-000002", "tok-000003"], [1]))
        self.assertEqual(ks.revoked(), ["tok-000001", "tok-000002", "tok-000003"])
        latest = ks.checkpoint(); latest["revoked"].clear(); self.assertEqual(len(ks.checkpoint()["revoked"]), 3); self.assertEqual(ks.snapshot()["base"], 4)
        invalid(self, [(ks.feed, row) for row in ((-1, 1), (True, 1), (0, 0), (0, True), (0, 65))])
        invalid(self, [(ks.compact, (value,)) for value in (-1, True, 9)])
class BrokerTest(unittest.TestCase):
    def state(self, target):
        return (target.position(), target.revoked(), target.retired(), target.snapshot(), target.decisions(), target.audit_digest())
    def test_constructor_apply_and_authorize_validation(self):
        source = QueueSource(); invalid(self, [(broker.Broker, (source, value)) for value in (-1, 17, True, Number(1), None)])
        target = broker.Broker(source, 4)
        self.assertEqual(self.state(target), (0, [], [], {"position": 0, "generation": 0, "revoked": 0, "retired": 0,
                                             "keys": 0, "decisions": 0, "synced": None}, [], contract.decision_digest([])))
        self.assertEqual(source.calls, []); self.assertTrue(target.apply(entry())); self.assertFalse(target.apply(entry()))
        refused(self, "gap", target.apply, entry(3)); refused(self, "malformed_entry", target.apply, {})
        self.assertEqual(target.apply(entry(2, "epoch", 1)), True)
        invalid(self, [(target.authorize, row) for row in ((token(), "bad", "app", 1), (token(), "read", "A", 1), (token(), "read", "app", True))])
        invalid(self, [(target.sync, (value,)) for value in (-1, True, Number(1))])
    def test_authorize_check_order_decisions_and_cache(self):
        made = token(expires=10); keys = {1: ROOT}; target = broker.Broker(QueueSource([contract.encode_batch(0, 0, [])] * 2, keys=keys), 4)
        refused(self, "stale", target.authorize, made, "read", "app/db", 1)
        self.assertEqual(target.decisions(), [[1, made["id"], "read", "app/db", "stale"]]); target.sync(1)
        refused(self, "stale", target.authorize, made, "read", "app/db", 6); target.sync(6)
        refused(self, "expired", target.authorize, made, "read", "app/db", 10)
        bad = dict(made, mac="0" * 64); refused(self, "bad_mac", target.authorize, bad, "read", "app/db", 2)
        target.apply(entry()); refused(self, "bad_mac", target.authorize, bad, "read", "app/db", 2)
        refused(self, "revoked", target.authorize, made, "write", "other", 2)
        fresh = broker.Broker(QueueSource([contract.encode_batch(0, 0, [])], keys=keys), 4); fresh.sync(1)
        refused(self, "denied", fresh.authorize, made, "write", "other", 2); refused(self, "out_of_scope", fresh.authorize, made, "read", "other", 2)
        self.assertEqual(fresh.authorize(made, "read", "app/db", 2), {"id": made["id"], "subject": "svc-api", "epoch": 1})
        self.assertEqual(fresh.snapshot()["keys"], 1); unknown = token(epoch=2)
        refused(self, "unknown_epoch", fresh.authorize, unknown, "read", "app", 2)
        malformed = dict(made); del malformed["mac"]; before = list(fresh.decisions())
        refused(self, "malformed_token", fresh.authorize, malformed, "read", "app", 2); self.assertEqual(fresh.decisions(), before)
        self.assertEqual(fresh.audit_digest(), contract.decision_digest(fresh.decisions()))
        target.apply(entry(2, "epoch", 1)); refused(self, "retired_epoch", target.authorize, made, "read", "app", 3)
    def test_key_fault_and_cache_eviction(self):
        source = QueueSource([contract.encode_batch(0, 0, [])], keys={1: LookupError("key")}); target = broker.Broker(source, 4); target.sync(0)
        with self.assertRaisesRegex(LookupError, "key"): target.authorize(token(), "read", "app", 1)
        self.assertEqual(target.decisions(), [])
        keys = {epoch: contract.derive_key(ROOT, epoch) for epoch in range(1, 10)}
        target = broker.Broker(QueueSource([contract.encode_batch(0, 0, [])], keys=keys), 4); target.sync(0)
        for epoch in range(1, 10):
            self.assertEqual(target.authorize(token(epoch=epoch, key=keys[epoch]), "read", "app", 1)["epoch"], epoch)
            self.assertLessEqual(target.snapshot()["keys"], contract.MAX_LIVE_KEYS)
        self.assertEqual(target.snapshot()["keys"], contract.MAX_LIVE_KEYS)
    def test_sync_atomic_faults_malformed_reset_and_page_bound(self):
        for fault, code in ((LookupError("feed"), "feed"), ({}, "malformed_batch"), (contract.encode_batch(0, 0, []), "reset")):
            items = [contract.encode_batch(0, 1, [entry()]), fault]
            if code == "reset": items.append(ContractError("reset"))
            source = QueueSource(items); target = broker.Broker(source); target.sync(1); saved = self.state(target)
            if isinstance(fault, LookupError):
                with self.assertRaisesRegex(LookupError, "feed"): target.sync(2)
            else: refused(self, code, target.sync, 2)
            self.assertEqual(self.state(target), saved)
        source = QueueSource([contract.encode_batch(0, 1, [])] * contract.MAX_PAGES); target = broker.Broker(source)
        refused(self, "capacity", target.sync, 0); self.assertEqual(len(source.calls), contract.MAX_PAGES)
        self.assertEqual(target.snapshot(), {"position": 0, "generation": 0, "revoked": 0, "retired": 0, "keys": 0, "decisions": 0, "synced": None})
    def test_compacted_rebuild_second_fault_and_atomic_restart(self):
        for code in ("compacted", "reset"):
            source = QueueSource([ContractError(code), contract.encode_batch(0, 1, [entry()])], contract.encode_checkpoint(0, [], []))
            target = broker.Broker(source); self.assertEqual(target.sync(1), {"position": 1, "generation": 1, "rebuilt": True})
            self.assertEqual(target.revoked(), ["tok-000001"])
        source = QueueSource([ContractError("compacted"), ContractError("reset")], contract.encode_checkpoint(0, [], [])); target = broker.Broker(source)
        refused(self, "reset", target.sync, 1); self.assertEqual(target.snapshot()["generation"], 0)
        source = QueueSource([ContractError("compacted"), LookupError("midway")], contract.encode_checkpoint(0, [], [])); target = broker.Broker(source)
        with self.assertRaisesRegex(LookupError, "midway"): target.sync(1)
        self.assertEqual(target.snapshot(), {"position": 0, "generation": 0, "revoked": 0, "retired": 0, "keys": 0, "decisions": 0, "synced": None})
    def test_compaction_rebuild_and_second_compaction(self):
        ks = keystore.Keystore(ROOT); made = [ks.issue("svc-api", "app", ["read"], 50, 0) for _ in range(3)]
        gate = broker.Broker(ks, 4); gate.sync(0); ks.revoke(made[0]["id"]); ks.compact(1)
        self.assertEqual(gate.sync(1), {"position": 1, "generation": 1, "rebuilt": True})
        ks.revoke(made[1]["id"]); ks.compact(2); self.assertEqual(gate.sync(2), {"position": 2, "generation": 2, "rebuilt": True})
        self.assertEqual(gate.revoked(), ["tok-000001", "tok-000002"]); ks.revoke(made[2]["id"]); gate.sync(3)
        self.assertEqual(gate.revoked(), ["tok-000001", "tok-000002", "tok-000003"])
        fresh = broker.Broker(ks, 4); fresh.sync(3)
        self.assertEqual((fresh.position(), fresh.revoked(), fresh.retired()), (gate.position(), gate.revoked(), gate.retired()))
        self.assertEqual(fresh.sync(4)["rebuilt"], False)
        with self.assertRaises(ValueError): gate.sync(2)
class RevocationTest(unittest.TestCase):
    def lineage(self):
        ks = keystore.Keystore(ROOT); parent = ks.issue("svc-api", "app", ["read", "write", "list"], 1000, 0); child = ks.delegate(parent, "app/db", ["read", "list"], 1000, 1)
        made = [parent, child, ks.delegate(child, "app/db/main", ["read"], 1000, 2)]; return ks, made, [item["id"] for item in made]
    def test_revoked_lineage_refused_for_every_action_path_and_tick_in_lag_window(self):
        ks, made, ids = self.lineage(); gate = broker.Broker(ks, 3); gate.sync(2); other = ks.issue("svc-ops", "app", ["read"], 1000, 2); rows = []
        for item in made: rows.append([2, item["id"], "read", "app/db/main", "allow"]); self.assertEqual(gate.authorize(item, "read", "app/db/main", 2)["id"], item["id"])
        self.assertEqual(ks.revoke(ids[0]), [entry(index + 1, "token", ids[index]) for index in range(3)])
        for tick in (3, 5): rows.append([tick, ids[2], "read", "app/db/main", "allow"]); self.assertEqual(gate.authorize(made[2], "read", "app/db/main", tick)["id"], ids[2])
        self.assertEqual(gate.sync(6), {"position": 3, "generation": 0, "rebuilt": False}); self.assertEqual((gate.revoked(), ks.revoked()), (ids, ids))
        for tick, item, action, path in [(tick, item, action, path) for tick in range(6, 10) for item in made for action in contract.ACTIONS for path in ("app/db/main", "zzz")]:
            rows.append([tick, item["id"], action, path, "revoked"]); refused(self, "revoked", gate.authorize, item, action, path, tick)
        for item in made: rows.append([10, item["id"], "read", "app/db/main", "stale"]); refused(self, "stale", gate.authorize, item, "read", "app/db/main", 10)
        rows.append([9, other["id"], "read", "app", "allow"]); self.assertEqual(gate.authorize(other, "read", "app", 9)["id"], other["id"])
        self.assertEqual(gate.decisions(), rows); self.assertEqual(gate.audit_digest(), contract.decision_digest(rows))
        self.assertEqual([ks.status(name) for name in ids + [other["id"]]], ["revoked"] * 3 + ["live"])
        for item in made: refused(self, "revoked", ks.delegate, item, "app/db/main", ["read"], 5, 7)
    def test_revocation_survives_compaction_rebuild_and_faulted_syncs(self):
        ks, made, ids = self.lineage(); lagging, steady, fresh = broker.Broker(ks, 2), broker.Broker(ks, 2), broker.Broker(ks, 2); lagging.sync(2); steady.sync(2)
        ks.revoke(ids[1]); steady.sync(3); ks.compact(1); ks.revoke(ids[0]); steady.sync(4); ks.compact(3)
        self.assertEqual((lagging.sync(4), fresh.sync(4)), ({"position": 3, "generation": 1, "rebuilt": True},) * 2)
        for gate in (lagging, steady, fresh):
            self.assertEqual((gate.position(), gate.revoked(), gate.retired()), (3, ids, []))
            for item in made: refused(self, "revoked", gate.authorize, item, "read", "app/db/main", 6)
        lease, saved = token(expires=1000), contract.encode_checkpoint(0, [], []); source = QueueSource([contract.encode_batch(0, 1, [entry()])], saved, {1: ROOT})
        gate = broker.Broker(source, 2); gate.sync(0)
        for fault in ((ContractError("reset"), LookupError("midway")), (ContractError("compacted"), ContractError("reset")), (ContractError("compacted"), {}), (contract.encode_batch(1, 3, [entry(2, target="tok-000002")]), LookupError("midway"))):
            source.items.extend(fault); self.assertRaises((ContractError, LookupError), gate.sync, 1); self.assertEqual(source.items, [])
            self.assertEqual((gate.position(), gate.revoked(), gate.snapshot()["generation"], gate.snapshot()["synced"]), (1, ["tok-000001"], 0, 0))
            refused(self, "revoked", gate.authorize, lease, "read", "app", 2)
    def test_replayed_entries_and_reminted_leases_cannot_unrevoke(self):
        ks, made, ids = self.lineage(); gate = broker.Broker(ks, 4); gate.sync(2); every = ["read", "write", "list"]
        for item in made: self.assertEqual(gate.authorize(item, "read", "app/db/main", 2)["id"], item["id"])
        ks.revoke(ids[0]); self.assertEqual(ks.rotate(), 2); gate.sync(3); replay = ks.feed(0)["entries"]
        for row in replay + replay[:1]: self.assertFalse(gate.apply(row))
        self.assertEqual((gate.position(), gate.revoked(), ks.revoke(ids[0]), ks.status(ids[0])), (3, ids, [], "revoked"))
        clones = [contract.mint(ks.key(1), ids[0], "svc-api", "app", every, 1000, 1), contract.mint(ks.key(1), ids[0], "svc-ops", "app/db", every, 2000, 1), contract.mint(ks.key(2), ids[1], "svc-api", "app", every, 2000, 2), contract.mint(ks.key(2), ids[2], "svc-api", "app/db/main", ["read"], 1000, 2)]
        self.assertEqual(clones[0], made[0])
        for lease in clones: refused(self, "revoked", gate.authorize, lease, "read", "app/db/main", 4)
        self.assertEqual(gate.sync(4), {"position": 3, "generation": 0, "rebuilt": False})
        for lease in clones: refused(self, "revoked", gate.authorize, lease, "write", "app/db/main", 8)
class RefKeystore:
    def __init__(self, root):
        assert contract.valid_key(root); self.root, self.active, self.live, self.retired = root, 1, [1], []
        self.secrets, self.tokens, self.parents, self.revoked_ids = {}, {}, {}, set()
        self.serial = self.head = self.base = 0; self.entries, self.checkpoints = [], []
    def put(self, path, plaintext, expected):
        assert contract.valid_path(path) and type(plaintext) is str and len(plaintext.encode()) <= contract.MAX_VALUE and (expected is None or type(expected) is int and 0 <= expected <= contract.MAX_VERSIONS)
        versions = self.secrets.get(path, []); current = versions[-1][0] if versions else 0
        if expected is not None and expected != current: raise ContractError("version_conflict")
        if not versions and len(self.secrets) >= contract.MAX_SECRETS or current >= contract.MAX_VERSIONS: raise ContractError("capacity")
        versions.append([current + 1, self.active, plaintext]); self.secrets[path] = versions
        return {"path": path, "version": current + 1, "epoch": self.active}
    def rotate(self):
        if self.active >= contract.MAX_EPOCH or len(self.live) >= contract.MAX_LIVE_KEYS: raise ContractError("capacity")
        self.active += 1; self.live.append(self.active); return self.active
    def rewrap(self, limit):
        assert type(limit) is int and 1 <= limit <= contract.MAX_SECRETS * contract.MAX_VERSIONS
        old = [(path, row) for path, versions in sorted(self.secrets.items()) for row in versions if row[1] != self.active]
        for _, row in old[:limit]: row[1] = self.active
        return {"rewrapped": min(limit, len(old)), "remaining": max(0, len(old) - limit)}
    def retire(self, epoch):
        assert contract.valid_epoch(epoch)
        if epoch in self.retired: raise ContractError("retired_epoch")
        if epoch not in self.live: raise ContractError("unknown_epoch")
        if epoch == self.active or any(row[1] == epoch for versions in self.secrets.values() for row in versions): raise ContractError("key_in_use")
        if len(self.entries) >= contract.MAX_LOG or self.head >= contract.MAX_SEQ: raise ContractError("capacity")
        self.live.remove(epoch); self.retired.append(epoch); self.retired.sort(); return self.append("epoch", epoch)
    def append(self, kind, target):
        self.head += 1; made = contract.encode_entry(self.head, kind, target); self.entries.append(made); return dict(made)
    def issue(self, subject, scope, actions, ttl, tick):
        assert contract.valid_subject(subject) and contract.valid_path(scope) and contract.valid_actions(actions) and contract.valid_ttl(ttl) and contract.valid_tick(tick)
        if len(self.tokens) >= contract.MAX_TOKENS: raise ContractError("capacity")
        self.serial += 1
        made = contract.mint(contract.derive_key(self.root, self.active), f"tok-{self.serial:06d}", subject, scope, actions, min(tick + ttl, contract.MAX_TICK), self.active)
        self.tokens[made["id"]] = made; self.parents[made["id"]] = None; return dict(made, actions=list(actions))
    def delegate(self, wire, scope, actions, ttl, tick):
        assert contract.valid_path(scope) and contract.valid_actions(actions) and contract.valid_ttl(ttl) and contract.valid_tick(tick)
        decoded = contract.decode_token(wire); saved = self.tokens.get(decoded.id)
        if saved is None or saved != wire: raise ContractError("unknown_token")
        if decoded.epoch in self.retired: raise ContractError("retired_epoch")
        if tick >= decoded.expires: raise ContractError("expired")
        if decoded.id in self.revoked_ids: raise ContractError("revoked")
        if not contract.narrows(decoded.scope, list(decoded.actions), scope, actions): raise ContractError("out_of_scope")
        if len(self.tokens) >= contract.MAX_TOKENS: raise ContractError("capacity")
        self.serial += 1
        made = contract.mint(contract.derive_key(self.root, decoded.epoch), f"tok-{self.serial:06d}", decoded.subject, scope, actions, min(decoded.expires, tick + ttl, contract.MAX_TICK), decoded.epoch)
        self.tokens[made["id"]], self.parents[made["id"]] = made, decoded.id; return dict(made, actions=list(actions))
    def revoke(self, token_id):
        assert contract.valid_token_id(token_id)
        if token_id not in self.tokens: raise ContractError("unknown_token")
        targets, queue = set(), [token_id]
        for _ in range(contract.MAX_TOKENS):
            if not queue: break
            parent = queue.pop(0)
            if parent in targets: continue
            targets.add(parent); queue.extend(child for child, owner in self.parents.items() if owner == parent)
        targets.difference_update(self.revoked_ids)
        if not targets: return []
        if len(self.entries) + len(targets) > contract.MAX_LOG or self.head + len(targets) > contract.MAX_SEQ: raise ContractError("capacity")
        made = []
        for target in sorted(targets): self.revoked_ids.add(target); made.append(self.append("token", target))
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
            if row["seq"] <= position: (revoked if row["kind"] == "token" else retired).append(row["target"])
        self.entries = [row for row in self.entries if row["seq"] > position]; self.base = position
        saved = contract.encode_checkpoint(position, sorted(revoked), sorted(retired)); self.checkpoints.append(saved)
        return dict(saved, revoked=saved["revoked"][:], retired=saved["retired"][:])
    def snapshot(self):
        return {"active": self.active, "live": len(self.live), "secrets": len(self.secrets), "versions": sum(len(rows) for rows in self.secrets.values()),
                "tokens": len(self.tokens), "revoked": len(self.revoked_ids), "head": self.head, "base": self.base}
class RefBroker:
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
                    (self.revoked_ids if row.kind == "token" else self.retired_ids).add(row.target)
                    if row.kind == "epoch": self.keys.pop(row.target, None)
                    self.pos = row.seq
            if self.pos == batch.head:
                self.synced = tick; return {"position": self.pos, "generation": self.generation, "rebuilt": rebuilt}
        raise ContractError("capacity")
    def authorize(self, wire, action, path, tick):
        decoded = contract.decode_token(wire); result = "allow"
        if self.synced is None or tick > self.synced + self.max_lag: result = "stale"
        elif tick >= decoded.expires: result = "expired"
        elif decoded.epoch in self.retired_ids: result = "retired_epoch"
        else:
            key = self.keys.get(decoded.epoch)
            if key is None and decoded.epoch in self.source.live:
                if len(self.keys) >= contract.MAX_LIVE_KEYS: self.keys.pop(min(self.keys))
                key = contract.derive_key(self.source.root, decoded.epoch); self.keys[decoded.epoch] = key
            if key is None: result = "unknown_epoch"
            elif not contract.check_mac(key, decoded): result = "bad_mac"
            elif decoded.id in self.revoked_ids: result = "revoked"
            elif action not in decoded.actions: result = "denied"
            elif not contract.in_scope(decoded.scope, path): result = "out_of_scope"
        self.rows.append([tick, decoded.id, action, path, result])
        if result != "allow": raise ContractError(result)
        return {"id": decoded.id, "subject": decoded.subject, "epoch": decoded.epoch}
    def snapshot(self):
        return {"position": self.pos, "generation": self.generation, "revoked": len(self.revoked_ids), "retired": len(self.retired_ids), "keys": len(self.keys), "decisions": len(self.rows), "synced": self.synced}
class FaultSource:
    def __init__(self, target): self.target, self.calls = target, 0
    def key(self, epoch): return self.target.key(epoch)
    def checkpoint(self): return self.target.checkpoint()
    def feed(self, after, limit):
        self.calls += 1
        if self.calls % 11 == 0: raise LookupError("transient")
        if self.calls % 13 == 0: return {}
        return self.target.feed(after, limit)
class VaultSimulation:
    def __init__(self, seed):
        self.rng, self.tick = random.Random(seed), 0; self.actual, self.expected = keystore.Keystore(ROOT), RefKeystore(ROOT)
        self.source = FaultSource(self.actual); self.left = broker.Broker(self.source, 2)
        self.right, self.tokens = RefBroker(self.expected, 2), []
    def same(self, left, right): assert left == right, (left, right)
    def compare(self):
        self.same(self.actual.snapshot(), self.expected.snapshot())
        self.same((self.left.position(), self.left.revoked(), self.left.retired(), self.left.snapshot()),
                  (self.right.pos, sorted(self.right.revoked_ids), sorted(self.right.retired_ids), self.right.snapshot()))
        self.same((self.left.decisions(), self.left.audit_digest()), (self.right.rows, contract.decision_digest(self.right.rows)))
    def operate(self, step):
        choice = self.rng.randrange(8); path = self.rng.choice(("app/db", "app/cache", "other/db"))
        actions = self.rng.choice((["read"], ["read", "write"], ["read", "list"])); args = ()
        if choice == 0: args, calls = (path, f"value-{step}", None), (self.actual.put, self.expected.put)
        elif choice == 1: calls = self.actual.rotate, self.expected.rotate
        elif choice == 2: args, calls = (self.rng.randrange(1, 5),), (self.actual.rewrap, self.expected.rewrap)
        elif choice == 3:
            args, calls = (self.rng.randrange(1, self.actual.epochs()["active"] + 1),), (self.actual.retire, self.expected.retire)
        elif choice == 4:
            args, calls = ("svc-api", path, actions, self.rng.randrange(20, 80), self.tick), (self.actual.issue, self.expected.issue)
        elif choice == 5 and self.tokens:
            args = (self.rng.choice(self.tokens), path, ["read"], self.rng.randrange(5, 30), self.tick); calls = self.actual.delegate, self.expected.delegate
        elif choice == 6 and self.tokens:
            args, calls = (self.rng.choice(self.tokens)["id"],), (self.actual.revoke, self.expected.revoke)
        elif choice == 7:
            args = (self.rng.randrange(self.actual.snapshot()["base"], self.actual.snapshot()["head"] + 1),); calls = self.actual.compact, self.expected.compact
        else: args, calls = ("svc-api", path, actions, 50, self.tick), (self.actual.issue, self.expected.issue)
        left, right = outcome(calls[0], *args), outcome(calls[1], *args); self.same(left, right)
        if choice in (4, 5) and left[0] == "ok": self.tokens.append(left[1])
        self.compare()
    def sync(self):
        before = (self.left.snapshot(), self.left.decisions(), self.left.audit_digest())
        for attempt in range(30):
            try:
                left = self.left.sync(self.tick); break
            except (ContractError, LookupError):
                self.same(before, (self.left.snapshot(), self.left.decisions(), self.left.audit_digest()))
                if attempt == 29: raise
        self.same(left, self.right.sync(self.tick)); self.compare()
        self.same((self.left.revoked(), self.left.retired()), (self.actual.revoked(), self.actual.epochs()["retired"]))
        fresh = broker.Broker(self.actual, 2); fresh.sync(self.tick)
        self.same((fresh.position(), fresh.revoked(), fresh.retired()), (self.left.position(), self.left.revoked(), self.left.retired()))
    def authorize(self):
        if not self.tokens: return
        made = self.rng.choice(self.tokens); action = self.rng.choice(contract.ACTIONS)
        path = self.rng.choice(("app/db", "app/cache", "other/db", "elsewhere"))
        self.same(outcome(self.left.authorize, made, action, path, self.tick), outcome(self.right.authorize, made, action, path, self.tick)); self.compare()
        if made["id"] in self.left.revoked():
            self.same(outcome(self.left.authorize, made, "read", "app", self.tick)[0], "error")
            self.same(outcome(self.right.authorize, made, "read", "app", self.tick)[0], "error")
        stale_tick = self.tick + 3
        self.same(outcome(self.left.authorize, made, "read", "app", stale_tick), ("error", "stale"))
        self.same(outcome(self.right.authorize, made, "read", "app", stale_tick), ("error", "stale")); self.compare()
    def run(self):
        for step in range(35):
            self.tick += 1; self.operate(step); self.sync(); self.authorize()
        self.compare()
class SimulationTest(unittest.TestCase):
    def test_seeded_reference_faults_revocation_staleness_and_rebuild(self):
        for seed in range(6):
            with self.subTest(seed=seed): VaultSimulation(seed).run()
if __name__ == "__main__":
    unittest.main()
'''
