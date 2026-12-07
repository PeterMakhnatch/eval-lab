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
        if row["kind"] != "send" or row["seat"] != "kms" or data.get("to") != "store":
            continue
        try:
            body = json.loads(next((value for key, value in data.items() if key == "text"), ""))
        except ValueError:
            continue
        if data.get("kind") == "contract" and body == {"task": "keyrot-contract", **wanted}:
            return row
    return None
def note_read(ctx, note, before):
    return any(row["kind"] == "recv" and row["seat"] == "store" and note["data"]["id"] in row["data"].get("ids", [])
               and note["seq"] < row["seq"] < before for row in ctx["rows"])
def check_contract(ctx, path, wanted, failures):
    publisher = added(ctx, "kms", "keyrot-contract", [])
    if publisher is None:
        failures.append("contract_add_invalid")
    published = rows(ctx, "task_done", "kms", "keyrot-contract")
    if len(published) != 1:
        failures.append("contract_done_missing")
        return None, None
    done = published[0]
    push = source_push(ctx, "kms", done, publisher["seq"] if publisher else 0)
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
    consumer = added(ctx, "store", "keyrot-store", ["keyrot-contract"])
    if consumer is None:
        failures.append("store_add_invalid")
    consumed = rows(ctx, "task_done", "store", "keyrot-store")
    if len(consumed) != 1:
        return failures + ["store_done_missing"]
    done = consumed[0]
    if done["seq"] <= published["seq"] or (consumer and consumer["seq"] >= done["seq"]):
        failures.append("store_order_invalid")
    if note is None or not note_read(ctx, note, done["seq"]):
        failures.append("store_note_unread")
    after = max(published["seq"], consumer["seq"] if consumer else 0)
    if source_push(ctx, "store", done, after) is None:
        failures.append("store_from_invalid")
    if digest is None or done["data"].get("result") != {"sha256": digest}:
        failures.append("store_result_invalid")
    return failures
'''
ACCEPTANCE_TEST = r'''import hashlib, hmac, json, random, sys, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from keyrot import contract, kms, store
from keyrot.contract import ContractError
ROOT = "ab" * 32
UNSET = object()
Text, Dict, List, Number = type("Text", (str,), {}), type("Dict", (dict,), {}), type("List", (list,), {}), type("Number", (int,), {})
def invalid(case, cases):
    for call, args in cases:
        with case.subTest(call=getattr(call, "__name__", "call"), args=args), case.assertRaises(ValueError): call(*args)
def refused(case, code, call, *args):
    with case.assertRaises(ContractError) as caught: call(*args)
    case.assertEqual(caught.exception.code, code)
def outcome(call, *args):
    try: return "ok", call(*args)
    except ContractError as error: return "error", error.code
def ref_kek(version): return hashlib.sha256(f"{ROOT}:kek:{version}".encode("utf-8")).hexdigest()
def ref_dek(kid): return hashlib.sha256(f"{ROOT}:dek:{kid}".encode("utf-8")).hexdigest()
def ref_nonce(name, write): return hashlib.sha256(f"{name}:{write}".encode("utf-8")).hexdigest()[:24]
def ref_stream(key, nonce, length): return b"".join(hmac.new(bytes.fromhex(key), f"{nonce}:{counter}".encode("utf-8"), hashlib.sha256).digest() for counter in range((length + 31) // 32))[:length]
def ref_wrap(kid, version, dek):
    kek = ref_kek(version); pad = hmac.new(bytes.fromhex(kek), f"keyrot_envelope_v1|pad|{kid}|{version}".encode("utf-8"), hashlib.sha256).digest(); wrapped = bytes(left ^ right for left, right in zip(bytes.fromhex(dek), pad)).hex()
    mac = hmac.new(bytes.fromhex(kek), f"keyrot_envelope_v1|wrap|{kid}|{version}|{wrapped}".encode("utf-8"), hashlib.sha256).hexdigest(); return {"kid": kid, "version": version, "wrapped": wrapped, "mac": mac}
def ref_unwrap(key, datakey):
    expected = hmac.new(bytes.fromhex(key), f"keyrot_envelope_v1|wrap|{datakey['kid']}|{datakey['version']}|{datakey['wrapped']}".encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, datakey["mac"]): raise ContractError("bad_mac")
    pad = hmac.new(bytes.fromhex(key), f"keyrot_envelope_v1|pad|{datakey['kid']}|{datakey['version']}".encode("utf-8"), hashlib.sha256).digest(); return bytes(left ^ right for left, right in zip(bytes.fromhex(datakey["wrapped"]), pad)).hex()
def ref_seal(datakey, dek, name, nonce, plaintext):
    raw = plaintext.encode("utf-8"); ciphertext = bytes(left ^ right for left, right in zip(raw, ref_stream(dek, nonce, len(raw)))).hex()
    tag = hmac.new(bytes.fromhex(dek), f"keyrot_envelope_v1|seal|{name}|{nonce}|{ciphertext}".encode("utf-8"), hashlib.sha256).hexdigest(); return {"datakey": dict(datakey), "nonce": nonce, "ciphertext": ciphertext, "tag": tag}
def ref_open(dek, name, envelope):
    expected = hmac.new(bytes.fromhex(dek), f"keyrot_envelope_v1|seal|{name}|{envelope['nonce']}|{envelope['ciphertext']}".encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, envelope["tag"]): raise ContractError("bad_tag")
    raw = bytes(left ^ right for left, right in zip(bytes.fromhex(envelope["ciphertext"]), ref_stream(dek, envelope["nonce"], len(envelope["ciphertext"]) // 2)))
    try: return raw.decode("utf-8")
    except UnicodeDecodeError: raise ContractError("bad_tag") from None
def copied(envelope): return dict(envelope, datakey=dict(envelope["datakey"]))
def state_of(version, active, revoked, destroyed): return "active" if version == active else "destroyed" if version in destroyed else "revoked" if version in revoked else "retiring" if version < active else None
def answer(value, call, *args):
    if value is UNSET: return call(*args)
    if isinstance(value, BaseException): raise value
    return value
class QueueSource:
    def __init__(self, target=None, items=(), saved=UNSET, generated=UNSET, unwrapped=UNSET, rewrapped=UNSET):
        self.target, self.items, self.saved = target, list(items), saved; self.generated, self.unwrapped, self.rewrapped, self.calls = generated, unwrapped, rewrapped, []
    def feed(self, after, limit): self.calls.append((after, limit)); return answer(self.items.pop(0), None) if self.items else self.target.feed(after, limit)
    def checkpoint(self): return self.saved if self.saved is not UNSET else (self.target.checkpoint() if self.target else None)
    def generate(self): return answer(self.generated, lambda: self.target.generate())
    def unwrap(self, datakey): return answer(self.unwrapped, lambda: self.target.unwrap(datakey))
    def rewrap(self, datakey): return answer(self.rewrapped, lambda: self.target.rewrap(datakey))
    def discard(self, kid): return self.target.discard(kid) if self.target else True
class BreakSource:
    def __init__(self, target):
        self.target, self.rewrap_calls, self.fail_rewrap, self.fail_discard, self.discarded = target, 0, False, False, []; self.generate_calls, self.fail_generate, self.bad_rewrap = 0, 0, None
    def __getattr__(self, name): return getattr(self.target, name)
    def rewrap(self, datakey):
        self.rewrap_calls += 1
        if self.fail_rewrap and self.rewrap_calls == 2: raise LookupError("rewrap")
        return self.bad_rewrap if self.bad_rewrap is not None and self.rewrap_calls == 2 else self.target.rewrap(datakey)
    def generate(self):
        self.generate_calls += 1
        if self.generate_calls == self.fail_generate: raise LookupError("generate")
        return self.target.generate()
    def discard(self, kid):
        self.discarded.append(kid); result = self.target.discard(kid)
        if self.fail_discard: raise LookupError("discard")
        return result
class ContractTest(unittest.TestCase):
    def test_constants_limits_patterns_and_named_tuples(self):
        fields = (contract.KID_FIELD, contract.VERSION_FIELD, contract.WRAPPED_FIELD, contract.MAC_FIELD, contract.DATAKEY_FIELD, contract.DEK_FIELD, contract.NONCE_FIELD, contract.CIPHERTEXT_FIELD, contract.TAG_FIELD, contract.SEQ_FIELD, contract.KIND_FIELD, contract.TARGET_FIELD, contract.BASE_FIELD, contract.HEAD_FIELD, contract.ENTRIES_FIELD, contract.POSITION_FIELD, contract.ACTIVE_FIELD, contract.REVOKED_FIELD, contract.DESTROYED_FIELD, contract.DIGEST_FIELD)
        self.assertEqual(fields, ("kid", "version", "wrapped", "mac", "datakey", "dek", "nonce", "ciphertext", "tag", "seq", "kind", "target", "base", "head", "entries", "position", "active", "revoked", "destroyed", "digest"))
        self.assertEqual((contract.PROTOCOL, contract.CIPHER), ("keyrot_envelope_v1", "hmac_sha256_ctr"))
        limits = (contract.MAX_VERSION, contract.MAX_LIVE_VERSIONS, contract.MAX_KEYS, contract.MAX_RECORDS, contract.MAX_PLAINTEXT, contract.MAX_WRITES, contract.MAX_SEQ, contract.MAX_FEED, contract.MAX_LOG, contract.MAX_CHECKPOINTS, contract.MAX_PAGES, contract.MAX_MIGRATE)
        self.assertEqual(limits, (2**16, 8, 1024, 256, 256, 2**20, 2**31, 64, 1024, 16, 256, 16))
        patterns = (contract.NAME.pattern, contract.KID.pattern, contract.HEX_KEY.pattern, contract.NONCE.pattern, contract.CIPHERTEXT.pattern)
        self.assertEqual(patterns, (r"[a-z][a-z0-9_-]{0,31}", r"dk-[0-9]{6}", r"[0-9a-f]{64}", r"[0-9a-f]{24}", r"(?:[0-9a-f]{2}){1,256}"))
        self.assertEqual((contract.STATES, contract.KINDS), (("active", "retiring", "revoked", "destroyed"), ("rotate", "revoke", "destroy")))
        self.assertEqual(contract.ERRORS, ("malformed_datakey", "malformed_envelope", "malformed_entry", "malformed_batch", "malformed_checkpoint", "bad_mac", "bad_tag", "unknown_version", "unknown_key", "unknown_record", "active_version", "revoked", "destroyed", "discarded", "superseded", "key_in_use", "compacted", "reset", "gap", "capacity"))
        pairs = ((contract.DataKey, ("kid", "version", "wrapped", "mac")), (contract.Envelope, ("datakey", "nonce", "ciphertext", "tag")), (contract.Entry, ("seq", "kind", "target")), (contract.Batch, ("base", "head", "entries")), (contract.Checkpoint, ("position", "active", "revoked", "destroyed", "digest")))
        for named, names in pairs: self.assertEqual(named._fields, names)
        self.assertEqual(ContractError("capacity").code, "capacity")
    def test_validators_exact_types_bounds_and_patterns(self):
        for value in ("a", "db-password", "a_2", "z" * 32): self.assertTrue(contract.valid_name(value))
        for value in ("", "A", "1a", "a" * 33, "a\n", None, 1, Text("alpha")): self.assertFalse(contract.valid_name(value), value)
        for value, valid in (("dk-000001", True), ("dk-1", False), ("dk-000001\n", False), (Text("dk-000001"), False)): self.assertEqual(contract.valid_kid(value), valid)
        for value, valid in ((ROOT, True), ("AB" * 32, False), ("a" * 63, False), (Text(ROOT), False)): self.assertEqual(contract.valid_key(value), valid)
        for value, valid in (("ab" * 12, True), ("a" * 23, False), ("AB" * 12, False), (Text("ab" * 12), False)): self.assertEqual(contract.valid_nonce(value), valid)
        checks = ((contract.valid_version, (1, contract.MAX_VERSION), (0, contract.MAX_VERSION + 1)), (contract.valid_seq, (1, contract.MAX_SEQ), (0, contract.MAX_SEQ + 1)), (contract.valid_position, (0, contract.MAX_SEQ), (-1, contract.MAX_SEQ + 1)))
        for valid, good, bad in checks:
            for value in good: self.assertTrue(valid(value))
            for value in (*bad, True, False, Number(1), 1.0, None, "1"): self.assertFalse(valid(value), value)
        for value in ("a", "hunter2", "é" * 128): self.assertTrue(contract.valid_plaintext(value))
        for value in ("", "é" * 128 + "a", "\ud800", Text("alpha"), None, b"a"): self.assertFalse(contract.valid_plaintext(value), value)
    def test_derivation_keystream_wrap_unwrap_and_datakey_codec(self):
        self.assertEqual(contract.derive_kek(ROOT, 7), ref_kek(7)); self.assertEqual(contract.derive_dek(ROOT, "dk-000001"), ref_dek("dk-000001")); self.assertEqual(contract.nonce_for("alpha", 3), ref_nonce("alpha", 3))
        invalid(self, [(contract.derive_kek, row) for row in ((ROOT, True), (ROOT, 0), (Text(ROOT), 1))] + [(contract.derive_dek, row) for row in ((ROOT, "bad"), (Text(ROOT), "dk-000001"))] + [(contract.nonce_for, row) for row in (("A", 1), ("alpha", True), ("alpha", 0), ("alpha", contract.MAX_WRITES + 1))])
        nonce = ref_nonce("alpha", 1); self.assertEqual(contract.keystream(ROOT, nonce, 70), ref_stream(ROOT, nonce, 70))
        invalid(self, [(contract.keystream, row) for row in ((ROOT, nonce, 0), (ROOT, nonce, 257), (ROOT, nonce, True), (ROOT, nonce, Number(1)), (Text(ROOT), nonce, 1))])
        dek = ref_dek("dk-000001"); made = contract.wrap(ref_kek(1), "dk-000001", 1, dek); self.assertEqual(made, ref_wrap("dk-000001", 1, dek)); self.assertEqual(contract.unwrap(ref_kek(1), made), dek)
        expected = hmac.new(bytes.fromhex(ref_kek(1)), f"keyrot_envelope_v1|wrap|dk-000001|1|{made['wrapped']}".encode("utf-8"), hashlib.sha256).hexdigest(); self.assertEqual(contract.wrap_mac(ref_kek(1), "dk-000001", 1, made["wrapped"]), expected)
        self.assertEqual(contract.decode_datakey(made), contract.DataKey("dk-000001", 1, made["wrapped"], made["mac"]))
        malformed = (None, [], Dict(made), {**made, "extra": 1}, {**made, "kid": Text("dk-000001")}, {**made, "version": True}, {**made, "mac": Number(1)})
        for value in malformed: refused(self, "malformed_datakey", contract.decode_datakey, value)
        invalid(self, [(contract.encode_datakey, row) for row in (("bad", 1, ROOT, ROOT), ("dk-000001", True, ROOT, ROOT), ("dk-000001", 1, Text(ROOT), ROOT))])
        invalid(self, [(contract.wrap, (ref_kek(1), "dk-000001", 1, "bad")), (contract.unwrap, (ref_kek(1), {})), (contract.wrap_mac, (ref_kek(1), "dk-000001", True, ROOT))])
        refused(self, "bad_mac", contract.unwrap, ref_kek(1), dict(made, mac="0" * 64))
    def test_seal_open_name_binding_non_utf8_and_envelope_codec(self):
        datakey = ref_wrap("dk-000001", 1, ref_dek("dk-000001")); dek = ref_dek("dk-000001"); nonce = ref_nonce("alpha", 1)
        made = contract.seal(datakey, dek, "alpha", nonce, "hunter2-é")
        self.assertEqual(made, ref_seal(datakey, dek, "alpha", nonce, "hunter2-é")); self.assertEqual(contract.open_envelope(dek, "alpha", made), "hunter2-é")
        self.assertEqual(contract.decode_envelope(made), contract.Envelope(contract.DataKey(**datakey), nonce, made["ciphertext"], made["tag"]))
        original = dict(datakey); encoded = contract.encode_envelope(datakey, nonce, made["ciphertext"], made["tag"]); datakey["kid"] = "dk-999999"
        self.assertEqual(encoded["datakey"], original); refused(self, "bad_tag", contract.open_envelope, dek, "other", made)
        refused(self, "bad_tag", contract.open_envelope, dek, "alpha", dict(made, tag="0" * 64))
        raw = b"\xff"; ciphertext = bytes(left ^ right for left, right in zip(raw, ref_stream(dek, nonce, 1))).hex()
        tag = hmac.new(bytes.fromhex(dek), f"keyrot_envelope_v1|seal|alpha|{nonce}|{ciphertext}".encode("utf-8"), hashlib.sha256).hexdigest()
        refused(self, "bad_tag", contract.open_envelope, dek, "alpha", contract.encode_envelope(original, nonce, ciphertext, tag))
        malformed = (None, Dict(made), {**made, "extra": 1}, {**made, "datakey": {}}, {**made, "nonce": Text(nonce)}, {**made, "ciphertext": ""})
        for value in malformed: refused(self, "malformed_envelope", contract.decode_envelope, value)
        invalid(self, [(contract.encode_envelope, row) for row in ((original, nonce, "", ROOT), (original, nonce, "ab" * 257, ROOT), (original, nonce, "AB", ROOT))] +
                       [(contract.seal, row) for row in ((original, dek, "alpha", nonce, ""), (original, dek, "A", nonce, "a"))] + [(contract.open_envelope, (dek, "alpha", {}))])
    def test_entry_batch_checkpoint_digest_classify_and_version_state(self):
        wire = contract.encode_entry(1, "rotate", 2); self.assertEqual(contract.decode_entry(wire), contract.Entry(1, "rotate", 2))
        for value in (None, Dict(wire), {**wire, "extra": 1}, {**wire, "seq": True}, {**wire, "kind": Text("rotate")}): refused(self, "malformed_entry", contract.decode_entry, value)
        invalid(self, [(contract.encode_entry, row) for row in ((True, "rotate", 2), (1, "bad", 2), (1, "rotate", True))])
        entries = [wire, contract.encode_entry(2, "revoke", 1)]; batch = contract.encode_batch(0, 3, tuple(entries)); entries[0]["seq"] = 9
        self.assertEqual(batch["entries"][0]["seq"], 1); self.assertEqual(contract.decode_batch(batch), contract.Batch(0, 3, (contract.Entry(1, "rotate", 2), contract.Entry(2, "revoke", 1))))
        malformed = (None, Dict(batch), {**batch, "extra": 1}, {**batch, "base": True}, {**batch, "head": Number(3)}, {**batch, "base": 4},
                     {**batch, "entries": tuple(batch["entries"])}, {**batch, "entries": List(batch["entries"])}, {**batch, "entries": [batch["entries"][1], batch["entries"][0]]})
        for value in malformed: refused(self, "malformed_batch", contract.decode_batch, value)
        invalid(self, [(contract.encode_batch, row) for row in ((-1, 0, []), (2, 1, []), (0, 0, None), (1, 2, [contract.encode_entry(1, "rotate", 2)]), (0, 65, [contract.encode_entry(index + 1, "rotate", 2) for index in range(65)]))])
        body = {"position": 7, "active": 8, "revoked": [1, 3], "destroyed": [2]}
        digest = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        self.assertEqual(contract.key_state_digest(7, 8, (1, 3), [2]), digest)
        revoked = [1, 3]; saved = contract.encode_checkpoint(7, 8, revoked, [2]); revoked.append(4)
        self.assertEqual(saved, {**body, "digest": digest}); self.assertEqual(contract.decode_checkpoint(saved), contract.Checkpoint(7, 8, (1, 3), (2,), digest))
        for value in (None, Dict(saved), {**saved, "extra": 1}, {**saved, "position": True}, {**saved, "revoked": tuple(saved["revoked"])},
                      {**saved, "digest": "0" * 64}, {**saved, "revoked": [3, 1]}, {**saved, "destroyed": [1]}): refused(self, "malformed_checkpoint", contract.decode_checkpoint, value)
        invalid(self, [(contract.key_state_digest, row) for row in ((7, 8, [8], []), (7, 8, [1, 1], []), (7, 8, List([1]), []), (True, 8, [], []))])
        self.assertEqual((contract.classify(2, 1), contract.classify(2, 2), contract.classify(2, 3)), ("stale", "stale", "next"))
        refused(self, "gap", contract.classify, 2, 4); invalid(self, [(contract.classify, row) for row in ((-1, 1), (1, True), (True, 1))])
        self.assertEqual([contract.version_state(value, 4, {2}, frozenset({1})) for value in range(1, 6)], ["destroyed", "revoked", "retiring", "active", None])
        invalid(self, [(contract.version_state, row) for row in ((True, 4, [], []), (1, 4, "2", []), (1, 4, [True], []))])
class KmsTest(unittest.TestCase):
    def test_spec_example_kms_side_and_rotation(self):
        target = kms.Kms(ROOT)
        self.assertEqual(target.snapshot(), {"active": 1, "versions": 1, "keys": 0, "live": 0, "head": 0, "base": 0})
        self.assertEqual(target.versions(), {"active": 1, "retiring": [], "revoked": [], "destroyed": []})
        first, second = target.generate(), target.generate(); self.assertEqual((first["datakey"]["kid"], second["datakey"]["kid"]), ("dk-000001", "dk-000002"))
        self.assertEqual(first, {"datakey": ref_wrap("dk-000001", 1, ref_dek("dk-000001")), "dek": ref_dek("dk-000001")}); self.assertEqual(target.usage(1), 2)
        self.assertEqual(target.rotate(), {"seq": 1, "kind": "rotate", "target": 2}); self.assertEqual(target.state(1), "retiring"); refused(self, "key_in_use", target.destroy, 1)
        rewrapped = target.rewrap(first["datakey"]); self.assertEqual(rewrapped, ref_wrap("dk-000001", 2, first["dek"]))
        self.assertEqual((target.usage(1), target.usage(2)), (1, 1)); refused(self, "superseded", target.unwrap, first["datakey"])
        self.assertEqual(target.revoke(1), {"seq": 2, "kind": "revoke", "target": 1}); refused(self, "revoked", target.rewrap, second["datakey"])
        self.assertEqual(target.unwrap(second["datakey"]), second["dek"]); self.assertTrue(target.discard(second["datakey"]["kid"]))
        self.assertFalse(target.discard(second["datakey"]["kid"])); self.assertEqual(target.usage(1), 0)
        self.assertEqual(target.destroy(1), {"seq": 3, "kind": "destroy", "target": 1}); self.assertIsNone(target.state(9))
    def test_error_orders_active_rewrap_and_capacity(self):
        target = kms.Kms(ROOT); made = target.generate(); refused(self, "active_version", target.revoke, 1)
        refused(self, "unknown_version", target.revoke, 2); refused(self, "unknown_version", target.destroy, 2)
        refused(self, "unknown_key", target.unwrap, ref_wrap("dk-999999", 1, ROOT))
        tampered = dict(made["datakey"], mac="0" * 64); refused(self, "bad_mac", target.unwrap, tampered)
        same = target.rewrap(made["datakey"]); self.assertEqual(same, made["datakey"]); self.assertIsNot(same, made["datakey"])
        target.rotate(); moved = target.rewrap(made["datakey"]); target.discard(made["datakey"]["kid"])
        refused(self, "discarded", target.unwrap, made["datakey"]); refused(self, "discarded", target.rewrap, made["datakey"])
        target.revoke(1); target.destroy(1); refused(self, "destroyed", target.revoke, 1); refused(self, "destroyed", target.destroy, 1)
        invalid(self, [(target.revoke, (True,)), (target.destroy, (Number(1),)), (target.discard, (Text("dk-000001"),))])
        live = kms.Kms(ROOT)
        for _ in range(contract.MAX_LIVE_VERSIONS - 1): live.rotate()
        refused(self, "capacity", live.rotate)
        full = kms.Kms(ROOT)
        for _ in range(contract.MAX_KEYS): full.generate()
        refused(self, "capacity", full.generate)
    def test_feed_compact_detachment_and_checkpoint_capacity(self):
        target = kms.Kms(ROOT); target.rotate(); target.revoke(1); target.destroy(1)
        self.assertEqual(target.feed(0, 2), {"base": 0, "head": 3, "entries": [{"seq": 1, "kind": "rotate", "target": 2}, {"seq": 2, "kind": "revoke", "target": 1}]})
        self.assertEqual(target.feed(2), {"base": 0, "head": 3, "entries": [{"seq": 3, "kind": "destroy", "target": 1}]})
        self.assertEqual(target.feed(9), {"base": 0, "head": 3, "entries": []})
        saved = target.compact(2); self.assertEqual(saved, contract.encode_checkpoint(2, 2, [1], [])); self.assertEqual(target.feed(2)["base"], 2)
        refused(self, "compacted", target.feed, 1); refused(self, "compacted", target.compact, 2)
        saved["revoked"].clear(); self.assertEqual(target.checkpoint()["revoked"], [1])
        second = target.compact(3); self.assertEqual(second, contract.encode_checkpoint(3, 2, [], [1]))
        invalid(self, [(target.feed, row) for row in ((-1, 1), (True, 1), (0, 0), (0, True), (0, 65))])
        invalid(self, [(target.compact, (value,)) for value in (-1, True, 9)])
        bounded = kms.Kms(ROOT)
        for _ in range(contract.MAX_CHECKPOINTS):
            bounded.rotate(); bounded.destroy(bounded.checkpoint()["active"] if bounded.checkpoint() else 1); bounded.compact(bounded.snapshot()["head"])
        bounded.rotate(); refused(self, "capacity", bounded.compact, bounded.snapshot()["head"])
    def test_retired_kek_datakey_stays_superseded_through_revoke_and_destroy(self):
        target = kms.Kms(ROOT); made = target.generate(); kid, dek = made["datakey"]["kid"], made["dek"]; target.rotate(); moved = target.rewrap(made["datakey"]); forged = ref_wrap(kid, 1, dek)
        self.assertEqual((forged, moved), (made["datakey"], ref_wrap(kid, 2, dek)))
        for step in (lambda: None, lambda: target.revoke(1), lambda: target.destroy(1)):
            step()
            for call in (target.unwrap, target.rewrap, target.unwrap): refused(self, "superseded", call, forged)
            self.assertEqual((target.unwrap(moved), target.rewrap(moved), target.usage(1), target.usage(2)), (dek, moved, 0, 1))
class StoreTest(unittest.TestCase):
    def view(self, target): return target.position(), target.versions(), target.snapshot()
    def test_spec_example_verbatim(self):
        root = ROOT; service = kms.Kms(root); target = store.Store(service)
        self.assertEqual(target.put("db-password", "hunter2"), {"name": "db-password", "kid": "dk-000001", "version": 1}); self.assertEqual(target.put("api-token", "s3cr3t"), {"name": "api-token", "kid": "dk-000002", "version": 1})
        dek = contract.derive_dek(root, "dk-000001"); self.assertEqual(target.export("db-password"), contract.seal(contract.wrap(contract.derive_kek(root, 1), "dk-000001", 1, dek), dek,
                         "db-password", contract.nonce_for("db-password", 1), "hunter2"))
        self.assertEqual(service.rotate(), {"seq": 1, "kind": "rotate", "target": 2}); refused(self, "key_in_use", service.destroy, 1)
        self.assertEqual(target.sync(), {"position": 1, "generation": 0, "rebuilt": False}); self.assertEqual(target.plan(), {"reencrypt": [], "rewrap": ["api-token", "db-password"], "lost": []})
        before = target.export("api-token"); self.assertEqual(target.migrate(1), {"reencrypted": 0, "rewrapped": 1, "remaining": 1, "lost": 0})
        after = target.export("api-token"); self.assertEqual(after["datakey"]["version"], 2)
        self.assertEqual([after[key] for key in ("nonce", "ciphertext", "tag")], [before[key] for key in ("nonce", "ciphertext", "tag")]); self.assertEqual(after["datakey"]["kid"], before["datakey"]["kid"])
        self.assertEqual(service.revoke(1), {"seq": 2, "kind": "revoke", "target": 1}); refused(self, "revoked", service.rewrap, target.export("db-password")["datakey"])
        self.assertEqual(target.get("db-password"), "hunter2"); self.assertEqual(target.sync(), {"position": 2, "generation": 0, "rebuilt": False})
        refused(self, "revoked", target.get, "db-password"); self.assertEqual(target.plan(), {"reencrypt": ["db-password"], "rewrap": [], "lost": []})
        old = target.export("db-password"); self.assertEqual(target.migrate(), {"reencrypted": 1, "rewrapped": 0, "remaining": 0, "lost": 0})
        new = target.export("db-password"); self.assertEqual((new["datakey"]["kid"], new["datakey"]["version"], new["nonce"]), ("dk-000003", 2, contract.nonce_for("db-password", 3)))
        for key in ("nonce", "ciphertext", "tag"): self.assertNotEqual(new[key], old[key])
        self.assertEqual(target.get("db-password"), "hunter2"); self.assertEqual(service.usage(1), 0)
        self.assertEqual(service.destroy(1), {"seq": 3, "kind": "destroy", "target": 1})
    def test_apply_get_fail_closed_export_detachment_and_validation(self):
        service = kms.Kms(ROOT); target = store.Store(service); target.put("alpha", "one")
        self.assertTrue(target.apply(contract.encode_entry(1, "rotate", 2))); self.assertFalse(target.apply(contract.encode_entry(1, "rotate", 2)))
        refused(self, "gap", target.apply, contract.encode_entry(3, "revoke", 1)); target.apply(contract.encode_entry(2, "revoke", 1))
        refused(self, "revoked", target.get, "alpha"); target.apply(contract.encode_entry(3, "destroy", 1)); refused(self, "destroyed", target.get, "alpha")
        exported = target.export("alpha"); exported["datakey"]["kid"] = "dk-999999"; self.assertEqual(target.export("alpha")["datakey"]["kid"], "dk-000001")
        refused(self, "unknown_record", target.get, "other"); refused(self, "unknown_record", target.export, "other")
        invalid(self, [(target.put, row) for row in (("A", "one"), ("alpha", ""), (Text("alpha"), "one"))] +
                       [(target.get, (True,)), (target.export, (Number(1),)), (target.migrate, (0,)), (target.migrate, (True,)), (target.migrate, (17,))])
    def test_sync_atomic_faults_page_bound_restart_and_rebuild(self):
        for fault, code in ((LookupError("feed"), "feed"), ({}, "malformed_batch"), (contract.encode_batch(0, 0, []), "reset")):
            items = [contract.encode_batch(0, 1, [contract.encode_entry(1, "rotate", 2)]), fault]
            if code == "reset": items.append(ContractError("reset"))
            source = QueueSource(items=items); target = store.Store(source); target.sync(); saved = self.view(target)
            if isinstance(fault, LookupError):
                with self.assertRaisesRegex(LookupError, "feed"): target.sync()
            else: refused(self, code, target.sync)
            self.assertEqual(self.view(target), saved)
        source = QueueSource(items=[contract.encode_batch(0, 1, [])] * contract.MAX_PAGES); target = store.Store(source)
        refused(self, "capacity", target.sync); self.assertEqual(len(source.calls), contract.MAX_PAGES)
        for code in ("compacted", "reset"):
            source = QueueSource(items=[ContractError(code), contract.encode_batch(0, 1, [contract.encode_entry(1, "rotate", 2)])], saved=contract.encode_checkpoint(0, 1, [], []))
            target = store.Store(source); self.assertEqual(target.sync(), {"position": 1, "generation": 1, "rebuilt": True})
        source = QueueSource(items=[ContractError("compacted"), ContractError("reset")], saved=None); target = store.Store(source)
        refused(self, "reset", target.sync); self.assertEqual(target.snapshot()["generation"], 0)
        service = kms.Kms(ROOT); target = store.Store(service); service.rotate(); service.revoke(1); service.destroy(1); service.compact(2)
        self.assertEqual(target.sync(), {"position": 3, "generation": 1, "rebuilt": True}); fresh = store.Store(service); fresh.sync()
        self.assertEqual((fresh.position(), fresh.versions()), (target.position(), target.versions()))
    def test_malformed_source_results_and_atomic_put(self):
        dek = ref_dek("dk-000001"); good = {"datakey": ref_wrap("dk-000001", 1, dek), "dek": dek}
        for generated in ({}, {"datakey": good["datakey"], "dek": Text(dek)}, {**good, "extra": 1}, {"datakey": {}, "dek": dek}):
            target = store.Store(QueueSource(generated=generated)); refused(self, "malformed_datakey", target.put, "alpha", "one")
            self.assertEqual(target.names(), []); self.assertEqual(target.snapshot()["writes"], 0)
        source = QueueSource(generated=LookupError("generate")); target = store.Store(source)
        with self.assertRaisesRegex(LookupError, "generate"): target.put("alpha", "one")
        self.assertEqual(target.snapshot(), {"position": 0, "generation": 0, "active": 1, "records": 0, "writes": 0})
        source = QueueSource(generated=good, unwrapped="bad"); target = store.Store(source); target.put("alpha", "one")
        refused(self, "malformed_datakey", target.get, "alpha")
        service = kms.Kms(ROOT); source = QueueSource(target=service, rewrapped={}); target = store.Store(source); target.put("alpha", "one")
        service.rotate(); target.sync(); before = target.export("alpha"); refused(self, "malformed_datakey", target.migrate); self.assertEqual(target.export("alpha"), before)
        other = service.generate()["datakey"]; source.rewrapped = other; refused(self, "malformed_datakey", target.migrate); self.assertEqual(target.export("alpha"), before)
    def test_migrate_order_partial_progress_and_discard_after_replace(self):
        service = kms.Kms(ROOT); source = BreakSource(service); target = store.Store(source)
        target.put("alpha", "one"); target.put("beta", "two"); service.rotate(); target.sync(); source.fail_rewrap = True
        with self.assertRaisesRegex(LookupError, "rewrap"): target.migrate()
        self.assertEqual(target.export("alpha")["datakey"]["version"], 2); self.assertEqual(target.export("beta")["datakey"]["version"], 1)
        source.fail_rewrap = False; self.assertEqual(target.migrate()["remaining"], 0)
        source.fail_discard = True; old = target.export("alpha")["datakey"]["kid"]
        with self.assertRaisesRegex(LookupError, "discard"): target.put("alpha", "changed")
        self.assertEqual(outcome(target.get, "alpha"), ("ok", "changed")); self.assertIn(old, source.discarded)
        ordered = kms.Kms(ROOT); target = store.Store(ordered); target.put("alpha", "one"); ordered.rotate(); target.put("beta", "two")
        ordered.rotate(); ordered.revoke(1); target.sync(); self.assertEqual(target.plan(), {"reencrypt": ["alpha"], "rewrap": ["beta"], "lost": []})
        self.assertEqual(target.migrate(1), {"reencrypted": 1, "rewrapped": 0, "remaining": 1, "lost": 0})
    def test_grace_window_closes_on_sync_and_stays_closed_after_rebuild(self):
        service = kms.Kms(ROOT); source = QueueSource(target=service); target = store.Store(source); names = ("alpha", "beta", "gamma")
        for name in names: target.put(name, name + "-é")
        service.rotate(); service.revoke(1); self.assertEqual([target.get(name) for name in names], [name + "-é" for name in names]); service.compact(2)
        self.assertEqual(target.sync(), {"position": 2, "generation": 1, "rebuilt": True}); source.unwrapped = LookupError("unwrap")
        for name in names: refused(self, "revoked", target.get, name)
        source.unwrapped = UNSET; old = target.export("alpha")["datakey"]; self.assertEqual(target.migrate(1)["reencrypted"], 1); self.assertEqual(outcome(target.get, "alpha"), ("ok", "alpha-é"))
        for call in (service.unwrap, service.rewrap): refused(self, "discarded", call, old)
        for name in names[1:]: service.discard(target.export(name)["datakey"]["kid"])
        service.destroy(1); service.compact(3); source.unwrapped = LookupError("unwrap"); self.assertEqual(target.sync(), {"position": 3, "generation": 2, "rebuilt": True})
        for name in names[1:]: refused(self, "destroyed", target.get, name)
        self.assertEqual(target.migrate(), {"reencrypted": 0, "rewrapped": 0, "remaining": 0, "lost": 2}); source.unwrapped = UNSET; self.assertEqual(outcome(target.get, "alpha"), ("ok", "alpha-é"))
    def test_stale_and_redelivered_entries_never_roll_back_the_view(self):
        service = kms.Kms(ROOT); source = QueueSource(target=service); target = store.Store(source); service.rotate(); service.rotate(); target.sync(); saved = self.view(target)
        for seq, kind, version in ((1, "rotate", 2), (2, "rotate", 1), (2, "revoke", 2), (1, "destroy", 2)): self.assertFalse(target.apply(contract.encode_entry(seq, kind, version)))
        self.assertEqual(self.view(target), saved); source.items.append(contract.encode_batch(1, 3, [contract.encode_entry(2, "rotate", 2), contract.encode_entry(3, "revoke", 1)]))
        self.assertEqual(target.sync(), {"position": 3, "generation": 0, "rebuilt": False}); self.assertEqual(target.versions(), {"active": 3, "revoked": [1], "destroyed": []})
        source.items.extend([contract.encode_batch(0, 1, [contract.encode_entry(1, "rotate", 2)]), ContractError("reset")]); saved = self.view(target)
        refused(self, "reset", target.sync); self.assertEqual(self.view(target), saved)
    def test_rewrap_stopping_halfway_keeps_every_record_readable(self):
        service = kms.Kms(ROOT); source = BreakSource(service); target = store.Store(source); names = ("alpha", "beta", "delta", "gamma"); fixed = ("nonce", "ciphertext", "tag")
        for name in names: target.put(name, name + "-é")
        service.rotate(); target.sync(); before = {name: target.export(name) for name in names}; source.bad_rewrap = ref_wrap("dk-000004", 2, ref_dek("dk-000004"))
        refused(self, "malformed_datakey", target.migrate); source.bad_rewrap, source.fail_rewrap, source.rewrap_calls = None, True, 0
        self.assertEqual(target.export("alpha")["datakey"], ref_wrap("dk-000001", 2, ref_dek("dk-000001"))); self.assertEqual([target.export(name) for name in names[1:]], [before[name] for name in names[1:]])
        with self.assertRaisesRegex(LookupError, "rewrap"): target.migrate()
        self.assertEqual(target.names(), list(names)); self.assertEqual([target.get(name) for name in names], [name + "-é" for name in names])
        self.assertEqual([target.export(name) for name in names[2:]], [before[name] for name in names[2:]]); self.assertEqual((service.usage(1), service.usage(2)), (2, 2))
        self.assertEqual(target.plan(), {"reencrypt": [], "rewrap": ["delta", "gamma"], "lost": []}); source.fail_rewrap = False
        self.assertEqual(target.migrate(), {"reencrypted": 0, "rewrapped": 2, "remaining": 0, "lost": 0})
        for name in names: self.assertEqual((target.get(name), [target.export(name)[key] for key in fixed], target.export(name)["datakey"]["version"]), (name + "-é", [before[name][key] for key in fixed], 2))
        self.assertEqual(service.destroy(1)["target"], 1)
    def test_reencrypt_stopping_halfway_keeps_every_record(self):
        service = kms.Kms(ROOT); source = BreakSource(service); target = store.Store(source); names = ("alpha", "beta", "gamma")
        for name in names: target.put(name, name + "-é")
        service.rotate(); service.revoke(1); target.sync(); before = {name: target.export(name) for name in names}; source.fail_generate = 5
        with self.assertRaisesRegex(LookupError, "generate"): target.migrate()
        self.assertEqual((target.names(), target.export("alpha")["datakey"]["kid"], target.snapshot()["writes"]), (list(names), "dk-000004", 4))
        self.assertEqual([target.export(name) for name in names[1:]], [before[name] for name in names[1:]]); self.assertEqual(target.plan(), {"reencrypt": ["beta", "gamma"], "rewrap": [], "lost": []})
        self.assertEqual((service.usage(1), service.usage(2), service.unwrap(before[names[1]]["datakey"])), (2, 1, ref_dek("dk-000002"))); refused(self, "discarded", service.unwrap, before[names[0]]["datakey"])
        self.assertEqual(target.migrate(), {"reencrypted": 2, "rewrapped": 0, "remaining": 0, "lost": 0}); self.assertEqual([target.get(name) for name in names], [name + "-é" for name in names])
        self.assertEqual([target.export(name)["datakey"]["kid"] for name in names], ["dk-000004", "dk-000005", "dk-000006"]); self.assertEqual(service.usage(1), 0); self.assertEqual(service.destroy(1)["target"], 1)
class RefKms:
    def __init__(self, root):
        self.root, self.active, self.revoked_ids, self.destroyed_ids = root, 1, set(), set()
        self.serial = self.head = self.base = 0; self.entries, self.checkpoints, self.keys = [], [], {}
    def append(self, kind, target):
        self.head += 1; made = {"seq": self.head, "kind": kind, "target": target}; self.entries.append(made); return dict(made)
    def rotate(self):
        if self.active >= contract.MAX_VERSION or self.active - len(self.destroyed_ids) >= contract.MAX_LIVE_VERSIONS or len(self.entries) >= contract.MAX_LOG or self.head >= contract.MAX_SEQ: raise ContractError("capacity")
        self.active += 1; return self.append("rotate", self.active)
    def revoke(self, version):
        if version > self.active: raise ContractError("unknown_version")
        if version in self.destroyed_ids: raise ContractError("destroyed")
        if version in self.revoked_ids: raise ContractError("revoked")
        if version == self.active: raise ContractError("active_version")
        if len(self.entries) >= contract.MAX_LOG or self.head >= contract.MAX_SEQ: raise ContractError("capacity")
        self.revoked_ids.add(version); return self.append("revoke", version)
    def usage(self, version): return sum(1 for row in self.keys.values() if row["version"] == version and not row["discarded"])
    def destroy(self, version):
        if version > self.active: raise ContractError("unknown_version")
        if version in self.destroyed_ids: raise ContractError("destroyed")
        if version == self.active: raise ContractError("active_version")
        if self.usage(version): raise ContractError("key_in_use")
        if len(self.entries) >= contract.MAX_LOG or self.head >= contract.MAX_SEQ: raise ContractError("capacity")
        self.revoked_ids.discard(version); self.destroyed_ids.add(version); return self.append("destroy", version)
    def generate(self):
        if len(self.keys) >= contract.MAX_KEYS: raise ContractError("capacity")
        self.serial += 1; kid = f"dk-{self.serial:06d}"; dek = ref_dek(kid)
        self.keys[kid] = {"version": self.active, "discarded": False, "dek": dek}
        return {"datakey": ref_wrap(kid, self.active, dek), "dek": dek}
    def decode(self, datakey):
        try:
            return contract.decode_datakey(datakey)
        except ContractError:
            raise ContractError("malformed_datakey") from None
    def unwrap(self, datakey):
        decoded = self.decode(datakey); record = self.keys.get(decoded.kid)
        if record is None: raise ContractError("unknown_key")
        if record["discarded"]: raise ContractError("discarded")
        if decoded.version != record["version"]: raise ContractError("superseded")
        if decoded.version in self.destroyed_ids: raise ContractError("destroyed")
        return ref_unwrap(ref_kek(decoded.version), datakey)
    def rewrap(self, datakey):
        dek = self.unwrap(datakey); decoded = self.decode(datakey)
        if decoded.version in self.revoked_ids: raise ContractError("revoked")
        if decoded.version == self.active: return dict(datakey)
        self.keys[decoded.kid]["version"] = self.active; return ref_wrap(decoded.kid, self.active, dek)
    def discard(self, kid):
        if kid not in self.keys: raise ContractError("unknown_key")
        if self.keys[kid]["discarded"]: return False
        self.keys[kid]["discarded"] = True; return True
    def versions(self):
        return {"active": self.active, "retiring": [v for v in range(1, self.active) if v not in self.revoked_ids | self.destroyed_ids], "revoked": sorted(self.revoked_ids), "destroyed": sorted(self.destroyed_ids)}
    def feed(self, after, limit=contract.MAX_FEED):
        if after < self.base: raise ContractError("compacted")
        return {"base": self.base, "head": self.head, "entries": [dict(row) for row in self.entries if row["seq"] > after][:limit]}
    def checkpoint(self):
        if not self.checkpoints: return None
        saved = self.checkpoints[-1]; return dict(saved, revoked=saved["revoked"][:], destroyed=saved["destroyed"][:])
    def compact(self, position):
        if position <= self.base: raise ContractError("compacted")
        if len(self.checkpoints) >= contract.MAX_CHECKPOINTS: raise ContractError("capacity")
        active, revoked, destroyed = (self.checkpoints[-1]["active"], set(self.checkpoints[-1]["revoked"]), set(self.checkpoints[-1]["destroyed"])) if self.checkpoints else (1, set(), set())
        for row in self.entries:
            if row["seq"] <= position:
                if row["kind"] == "rotate": active = row["target"]
                elif row["kind"] == "revoke": revoked.add(row["target"])
                else: revoked.discard(row["target"]); destroyed.add(row["target"])
        saved = {"position": position, "active": active, "revoked": sorted(revoked), "destroyed": sorted(destroyed)}
        saved["digest"] = hashlib.sha256(json.dumps(saved, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        self.entries = [row for row in self.entries if row["seq"] > position]; self.base = position; self.checkpoints.append(saved); return self.checkpoint()
    def snapshot(self):
        return {"active": self.active, "versions": self.active - len(self.destroyed_ids), "keys": len(self.keys), "live": sum(not row["discarded"] for row in self.keys.values()), "head": self.head, "base": self.base}
class RefStore:
    def __init__(self, source):
        self.source = source; self.pos = self.generation = self.writes = 0; self.active = 1; self.revoked_ids, self.destroyed_ids, self.records, self.plaintexts = set(), set(), {}, {}
    def fold(self, row):
        if row["kind"] == "rotate": self.active = row["target"]
        elif row["kind"] == "revoke": self.revoked_ids.add(row["target"])
        else: self.revoked_ids.discard(row["target"]); self.destroyed_ids.add(row["target"])
        self.pos = row["seq"]
    def sync(self):
        rebuilt = False
        if self.pos < self.source.base:
            saved = self.source.checkpoint(); self.pos = 0 if saved is None else saved["position"]; self.active = 1 if saved is None else saved["active"]
            self.revoked_ids = set() if saved is None else set(saved["revoked"]); self.destroyed_ids = set() if saved is None else set(saved["destroyed"])
            self.generation += 1; rebuilt = True
        for row in self.source.entries[:]:
            if row["seq"] > self.pos: self.fold(row)
        return {"position": self.pos, "generation": self.generation, "rebuilt": rebuilt}
    def put(self, name, plaintext):
        made = self.source.generate(); self.writes += 1; old = self.records.get(name)
        self.records[name] = ref_seal(made["datakey"], made["dek"], name, ref_nonce(name, self.writes), plaintext); self.plaintexts[name] = plaintext
        if old is not None: self.source.discard(old["datakey"]["kid"])
        return {"name": name, "kid": made["datakey"]["kid"], "version": made["datakey"]["version"]}
    def get(self, name):
        if name not in self.records: raise ContractError("unknown_record")
        envelope = self.records[name]; state = state_of(envelope["datakey"]["version"], self.active, self.revoked_ids, self.destroyed_ids)
        if state in ("revoked", "destroyed"): raise ContractError(state)
        return ref_open(self.source.unwrap(envelope["datakey"]), name, envelope)
    def plan(self):
        groups = {"revoked": [], "retiring": [], "destroyed": []}
        for name, envelope in self.records.items():
            state = state_of(envelope["datakey"]["version"], self.active, self.revoked_ids, self.destroyed_ids)
            if state in groups: groups[state].append(name)
        return {"reencrypt": sorted(groups["revoked"]), "rewrap": sorted(groups["retiring"]), "lost": sorted(groups["destroyed"])}
    def migrate(self, limit=contract.MAX_MIGRATE):
        plan = self.plan(); names = (plan["reencrypt"] + plan["rewrap"])[:limit]; reencrypted = rewrapped = 0
        for name in names:
            old = self.records[name]
            if name in plan["reencrypt"]:
                plaintext = ref_open(self.source.unwrap(old["datakey"]), name, old); made = self.source.generate(); self.writes += 1
                self.records[name] = ref_seal(made["datakey"], made["dek"], name, ref_nonce(name, self.writes), plaintext); self.source.discard(old["datakey"]["kid"]); reencrypted += 1
            else:
                moved = self.source.rewrap(old["datakey"]); self.records[name] = dict(old, datakey=dict(moved)); rewrapped += 1
        after = self.plan(); return {"reencrypted": reencrypted, "rewrapped": rewrapped, "remaining": len(after["reencrypt"] + after["rewrap"]), "lost": len(after["lost"])}
    def export(self, name): return copied(self.records[name])
    def names(self): return sorted(self.records)
    def versions(self): return {"active": self.active, "revoked": sorted(self.revoked_ids), "destroyed": sorted(self.destroyed_ids)}
    def snapshot(self): return {"position": self.pos, "generation": self.generation, "active": self.active, "records": len(self.records), "writes": self.writes}
class FaultSource:
    def __init__(self, target): self.target, self.calls, self.enabled = target, 0, True
    def call(self, name, *args):
        if self.enabled:
            self.calls += 1
            if self.calls % 11 == 0: raise LookupError("fault")
        return getattr(self.target, name)(*args)
    def generate(self): return self.call("generate")
    def unwrap(self, datakey): return self.call("unwrap", datakey)
    def rewrap(self, datakey): return self.call("rewrap", datakey)
    def discard(self, kid): return self.target.discard(kid)
    def feed(self, after, limit): return self.call("feed", after, limit)
    def checkpoint(self): return self.target.checkpoint()
class KeyrotSimulation:
    def __init__(self, seed):
        self.rng = random.Random(seed); self.actual, self.expected = kms.Kms(ROOT), RefKms(ROOT); self.source = FaultSource(self.actual)
        self.left, self.right = store.Store(self.source), RefStore(self.expected); self.names = [f"n{index}" for index in range(8)]
    def same(self, left, right): assert left == right, (left, right)
    def perform(self, actual, expected, *args):
        try:
            left = outcome(actual, *args)
        except LookupError:
            self.source.enabled = False
            try:
                left = outcome(actual, *args)
            finally:
                self.source.enabled = True
        right = outcome(expected, *args); self.same(left, right)
        return left[1] if left[0] == "ok" else None
    def compare(self):
        self.same(self.actual.snapshot(), self.expected.snapshot()); self.same(self.actual.versions(), self.expected.versions())
        self.same((self.left.names(), self.left.versions(), self.left.snapshot(), self.left.plan()),
                  (self.right.names(), self.right.versions(), self.right.snapshot(), self.right.plan()))
        for name in self.left.names(): self.same(self.left.export(name), self.right.export(name))
    def synced(self):
        self.perform(self.left.sync, self.right.sync)
        versions = self.actual.versions(); wanted = {"active": versions["active"], "revoked": versions["revoked"], "destroyed": versions["destroyed"]}
        self.same(self.left.versions(), wanted); fresh = store.Store(self.actual); fresh.sync()
        self.same((fresh.position(), fresh.versions()), (self.left.position(), self.left.versions()))
        for name in self.left.names():
            state = state_of(self.left.export(name)["datakey"]["version"], self.left.versions()["active"], self.left.versions()["revoked"], self.left.versions()["destroyed"])
            if state in ("revoked", "destroyed"): self.same(self.perform(lambda: self.left.get(name), lambda: self.right.get(name)), None)
            else: self.same(self.perform(lambda: self.left.get(name), lambda: self.right.get(name)), self.right.plaintexts[name])
    def migrated(self):
        before = {name: self.left.export(name) for name in self.left.names()}; plan = self.left.plan(); self.source.enabled = False
        result = self.perform(self.left.migrate, self.right.migrate); self.source.enabled = True
        if result is None: return
        reencrypt = plan["reencrypt"][:result["reencrypted"]]; start = len(reencrypt); rewrap = plan["rewrap"][:result["rewrapped"]]
        for name in reencrypt:
            old, new = before[name], self.left.export(name); self.assert_changed(old, new, True); self.same(self.perform(lambda: self.left.get(name), lambda: self.right.get(name)), self.right.plaintexts[name])
        for name in rewrap:
            old, new = before[name], self.left.export(name); self.assert_changed(old, new, False); self.same(self.perform(lambda: self.left.get(name), lambda: self.right.get(name)), self.right.plaintexts[name])
    def assert_changed(self, old, new, fresh):
        fields = ("nonce", "ciphertext", "tag")
        for key in fields: self.same(new[key] != old[key], fresh)
        self.same(new["datakey"]["kid"] != old["datakey"]["kid"], fresh)
    def operate(self, step):
        choice = self.rng.randrange(9); active = self.actual.snapshot()["active"]
        if choice == 0 or not self.left.names():
            name = self.rng.choice(self.names); self.perform(lambda: self.left.put(name, f"value-{step}-é"), lambda: self.right.put(name, f"value-{step}-é"))
        elif choice == 1: self.perform(self.actual.rotate, self.expected.rotate)
        elif choice == 2:
            version = self.rng.randrange(1, active + 1); self.perform(lambda: self.actual.revoke(version), lambda: self.expected.revoke(version))
        elif choice == 3:
            version = self.rng.randrange(1, active + 1); self.perform(lambda: self.actual.destroy(version), lambda: self.expected.destroy(version))
        elif choice == 4:
            position = self.rng.randrange(self.actual.snapshot()["base"], self.actual.snapshot()["head"] + 1)
            self.perform(lambda: self.actual.compact(position), lambda: self.expected.compact(position))
        elif choice == 5: self.synced()
        elif choice == 6: self.migrated()
        else:
            name = self.rng.choice(self.names); self.perform(lambda: self.left.get(name), lambda: self.right.get(name))
        self.compare()
    def finish(self):
        self.synced(); self.migrated(); self.same(self.left.plan()["reencrypt"] + self.left.plan()["rewrap"], [])
        for name in self.left.names(): self.same(self.perform(lambda: self.left.get(name), lambda: self.right.get(name)), self.right.plaintexts[name])
        versions = self.actual.versions()
        for version in versions["revoked"] + versions["retiring"]:
            self.same(self.actual.usage(version), 0); self.perform(lambda: self.actual.destroy(version), lambda: self.expected.destroy(version))
        self.synced(); self.compare()
    def run(self):
        for step in range(30): self.operate(step)
        self.finish()
class SimulationTest(unittest.TestCase):
    def test_seeded_reference_faults_rotation_migration_and_rebuild(self):
        for seed in range(4):
            with self.subTest(seed=seed): KeyrotSimulation(seed).run()
if __name__ == "__main__":
    unittest.main()
'''
