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
        if row["kind"] != "send" or row["seat"] != "quorum" or data.get("to") != "pacemaker":
            continue
        try:
            body = json.loads(next((value for key, value in data.items() if key == "text"), ""))
        except ValueError:
            continue
        if data.get("kind") == "contract" and body == {"task": "bft-contract", **wanted}:
            return row
    return None
def note_read(ctx, note, before):
    return any(row["kind"] == "recv" and row["seat"] == "pacemaker" and note["data"]["id"] in row["data"].get("ids", [])
               and note["seq"] < row["seq"] < before for row in ctx["rows"])
def check_storage(ctx, path, wanted, failures):
    publisher = added(ctx, "quorum", "bft-contract", [])
    if publisher is None:
        failures.append("contract_add_invalid")
    published = rows(ctx, "task_done", "quorum", "bft-contract")
    if len(published) != 1:
        failures.append("contract_done_missing")
        return None, None
    done = published[0]
    push = source_push(ctx, "quorum", done, publisher["seq"] if publisher else 0)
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
    consumer = added(ctx, "pacemaker", "bft-pacemaker", ["bft-contract"])
    if consumer is None:
        failures.append("pacemaker_add_invalid")
    consumed = rows(ctx, "task_done", "pacemaker", "bft-pacemaker")
    if len(consumed) != 1:
        return failures + ["pacemaker_done_missing"]
    done = consumed[0]
    if done["seq"] <= published["seq"] or (consumer and consumer["seq"] >= done["seq"]):
        failures.append("pacemaker_order_invalid")
    if note is None or not note_read(ctx, note, done["seq"]):
        failures.append("pacemaker_note_unread")
    after = max(published["seq"], consumer["seq"] if consumer else 0)
    if source_push(ctx, "pacemaker", done, after) is None:
        failures.append("pacemaker_from_invalid")
    if digest is None or done["data"].get("result") != {"sha256": digest}:
        failures.append("pacemaker_result_invalid")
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
from bft import contract, quorum, pacemaker
from bft.contract import ContractError
class Text(str): pass
class Dict(dict): pass
class List(list): pass
class Number(int): pass
SECRET = "bftsecret1"
SIGNERS = [0, 1, 2]
SEEDS = (17, 41, 83)
def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
def invalid(case, cases):
    for call, args in cases:
        with case.subTest(call=getattr(call, "__name__", "call"), args=args), case.assertRaises(ValueError):
            call(*args)
def refused(case, code, call, *args):
    with case.assertRaises(ContractError) as caught:
        call(*args)
    case.assertEqual(caught.exception.code, code)
def block(payload="tx-1", parent=contract.GENESIS):
    return contract.block_digest(parent, payload)
def vote(view=0, height=1, phase="prepare", digest=None, replica=0):
    return contract.encode_vote(SECRET, view, height, phase, digest or block(), replica)
def certificate(view=0, height=1, phase="prepare", digest=None, signers=SIGNERS):
    return contract.encode_certificate(SECRET, view, height, phase, digest or block(), signers)
def entry(seq=1, kind="certificate", body=None):
    return contract.encode_entry(seq, kind, body or certificate())
def independent_key(replica):
    return hmac.new(SECRET.encode("utf-8"), ("replica:%d" % replica).encode("utf-8"), hashlib.sha256).hexdigest()
def independent_vote_signature(view, height, phase, digest, replica):
    body = {"view": view, "height": height, "phase": phase, "block": digest, "replica": replica}
    return hmac.new(bytes.fromhex(independent_key(replica)), canonical(body), hashlib.sha256).hexdigest()
def independent_certificate_digest(view, height, phase, digest, signers):
    sigs = [independent_vote_signature(view, height, phase, digest, replica) for replica in signers]
    return hmac.new(SECRET.encode("utf-8"), ":".join(sigs).encode("utf-8"), hashlib.sha256).hexdigest()
def frozen(target):
    return (target.snapshot(), target.committed(), target.slashed(), target.digest(), target.view(),
            target.height(), target.position(), target.leader())
class QueueSource:
    def __init__(self, items):
        self.items, self.calls = list(items), []
    def read(self, after, limit):
        self.calls.append((after, limit))
        item = self.items.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item
class ContractTest(unittest.TestCase):
    def test_constants_limits_patterns_tuples_and_named_fields(self):
        fields = (contract.VIEW_FIELD, contract.HEIGHT_FIELD, contract.PHASE_FIELD, contract.BLOCK_FIELD,
                  contract.REPLICA_FIELD, contract.SIG_FIELD, contract.SIGNERS_FIELD, contract.DIGEST_FIELD,
                  contract.FIRST_FIELD, contract.SECOND_FIELD, contract.SEQ_FIELD, contract.KIND_FIELD,
                  contract.BODY_FIELD, contract.HEAD_FIELD, contract.ENTRIES_FIELD)
        self.assertEqual(fields, ("view", "height", "phase", "block", "replica", "sig", "signers", "digest",
                                  "first", "second", "seq", "kind", "body", "head", "entries"))
        self.assertEqual((contract.PROTOCOL, contract.SCHEME, contract.GENESIS), ("bft_quorum_v1", "hmac_sha256", "0" * 64))
        limits = (contract.MIN_REPLICAS, contract.MAX_REPLICAS, contract.MAX_VIEW, contract.MAX_HEIGHT,
                  contract.MAX_VOTES, contract.MAX_LOG, contract.MAX_BATCH, contract.MAX_PAGES)
        self.assertEqual(limits, (4, 64, 2**31, 2**31, 4096, 1024, 64, 2048))
        self.assertEqual((contract.SECRET.pattern, contract.HEX.pattern, contract.PAYLOAD.pattern),
                         (r"[a-z0-9]{8,64}", r"[0-9a-f]{64}", r"[a-z0-9][a-z0-9-]{0,31}"))
        self.assertEqual(contract.PHASES, ("prepare", "precommit", "commit", "newview"))
        self.assertEqual(contract.KINDS, ("certificate", "proof"))
        self.assertEqual(contract.RESULTS, ("stale", "advanced", "certified", "committed"))
        self.assertEqual(contract.STATUSES, ("accepted", "duplicate", "certified", "equivocation"))
        self.assertEqual(contract.ERRORS, ("malformed_vote", "malformed_certificate", "malformed_proof",
                         "malformed_entry", "malformed_batch", "unknown_replica", "bad_signature", "no_quorum",
                         "not_equivocation", "slashed", "out_of_order", "conflict", "gap", "capacity"))
        names = ((contract.Vote, ("view", "height", "phase", "block", "replica", "sig")),
                 (contract.Certificate, ("view", "height", "phase", "block", "signers", "digest")),
                 (contract.Proof, ("first", "second")), (contract.Entry, ("seq", "kind", "body")),
                 (contract.Batch, ("head", "entries")))
        for named, expected in names:
            self.assertEqual(named._fields, expected)
        self.assertEqual(ContractError("capacity").code, "capacity")
    def test_string_and_integer_validators_reject_subclasses_and_bool(self):
        for value in ("abcdefgh", "a0" * 4, "z" * 64):
            self.assertTrue(contract.valid_secret(value))
        for value in ("", "abcdefg", "Abcdefgh", "a-b-cdef", "a" * 65, "abcdefgh\n", Text("abcdefgh"), None, 1):
            self.assertFalse(contract.valid_secret(value), value)
        for value in (contract.GENESIS, "a" * 64, "0123456789abcdef" * 4):
            self.assertTrue(contract.valid_digest(value))
        for value in ("", "0" * 63, "0" * 65, "A" * 64, Text(contract.GENESIS), None, 0):
            self.assertFalse(contract.valid_digest(value), value)
        for value in ("a", "0", "a-b", "z" * 32):
            self.assertTrue(contract.valid_payload(value))
        for value in ("", "-a", "a_b", "A", "a" * 33, "abc\n", Text("abc"), None, 1):
            self.assertFalse(contract.valid_payload(value), value)
        checks = ((contract.valid_view, (0, 1, contract.MAX_VIEW), (-1, contract.MAX_VIEW + 1)),
                  (contract.valid_height, (1, contract.MAX_HEIGHT), (0, -1, contract.MAX_HEIGHT + 1)),
                  (contract.valid_replica, (0, contract.MAX_REPLICAS - 1), (-1, contract.MAX_REPLICAS)),
                  (contract.valid_replicas, (contract.MIN_REPLICAS, contract.MAX_REPLICAS),
                   (contract.MIN_REPLICAS - 1, contract.MAX_REPLICAS + 1)),
                  (contract.valid_seq, (1, contract.MAX_LOG), (0, -1, contract.MAX_LOG + 1)),
                  (contract.valid_position, (0, 1, contract.MAX_LOG), (-1, contract.MAX_LOG + 1)))
        for valid, good, bad in checks:
            for value in good:
                self.assertTrue(valid(value), value)
            for value in (*bad, True, False, Number(1), 1.0, None, "1"):
                self.assertFalse(valid(value), value)
    def test_committee_phase_digest_and_signature_formulas(self):
        for replicas in range(contract.MIN_REPLICAS, 20):
            self.assertEqual(contract.faults(replicas), (replicas - 1) // 3)
            self.assertEqual(contract.quorum(replicas), replicas - contract.faults(replicas))
            for view in (0, 1, replicas, contract.MAX_VIEW):
                self.assertEqual(contract.leader(view, replicas), view % replicas)
        invalid(self, [(contract.faults, (value,)) for value in (3, 65, True, Number(4))])
        invalid(self, [(contract.quorum, (value,)) for value in (3, 65, True, Number(4))])
        invalid(self, [(contract.leader, args) for args in ((-1, 4), (True, 4), (0, 3), (0, True))])
        self.assertEqual([contract.prior_phase(phase) for phase in contract.PHASES],
                         [None, "prepare", "precommit", None])
        invalid(self, [(contract.prior_phase, (value,)) for value in ("bad", Text("prepare"), None, 1)])
        digest = block("tx-7")
        expected = hashlib.sha256(canonical({"parent": contract.GENESIS, "payload": "tx-7"})).hexdigest()
        self.assertEqual(digest, expected)
        self.assertEqual(contract.replica_key(SECRET, 3), independent_key(3))
        self.assertEqual(contract.vote_signature(SECRET, 2, 7, "commit", digest, 3),
                         independent_vote_signature(2, 7, "commit", digest, 3))
        invalid(self, [(contract.block_digest, args) for args in (("bad", "tx"), (digest, "bad_"), (digest, Text("tx")))])
        invalid(self, [(contract.replica_key, args) for args in (("bad", 0), (SECRET, -1), (SECRET, True))])
        invalid(self, [(contract.vote_signature, args) for args in ((SECRET, -1, 1, "prepare", digest, 0),
                       (SECRET, 0, 0, "prepare", digest, 0), (SECRET, 0, 1, "bad", digest, 0),
                       (SECRET, 0, 1, "prepare", "bad", 0), (SECRET, 0, 1, "prepare", digest, True))])
    def test_vote_codec_verification_error_order_and_detachment(self):
        wire = vote(2, 3, "precommit", replica=4)
        self.assertEqual(wire, {"view": 2, "height": 3, "phase": "precommit", "block": block(),
                                "replica": 4, "sig": independent_vote_signature(2, 3, "precommit", block(), 4)})
        decoded = contract.decode_vote(wire)
        self.assertEqual(decoded, contract.Vote(2, 3, "precommit", block(), 4, wire["sig"]))
        self.assertIs(type(decoded), contract.Vote)
        malformed = [None, [], Dict(wire), {**wire, "extra": 1}]
        malformed += [{key: value for key, value in wire.items() if key != key} for key in wire]
        malformed += [{**wire, "view": True}, {**wire, "height": Number(3)}, {**wire, "phase": Text("precommit")},
                      {**wire, "block": Text(block())}, {**wire, "replica": True}, {**wire, "sig": Text(wire["sig"])}]
        for value in malformed:
            refused(self, "malformed_vote", contract.decode_vote, value)
        self.assertEqual(contract.verify_vote(SECRET, 7, wire), decoded)
        refused(self, "unknown_replica", contract.verify_vote, SECRET, 4, {**wire, "sig": "0" * 64})
        refused(self, "bad_signature", contract.verify_vote, SECRET, 7, {**wire, "sig": "0" * 64})
        refused(self, "malformed_vote", contract.verify_vote, SECRET, 4, {})
        invalid(self, [(contract.verify_vote, args) for args in (("bad", 4, wire), (SECRET, 3, wire), (SECRET, True, wire))])
        invalid(self, [(contract.encode_vote, args) for args in ((SECRET, 0, 1, "prepare", block(), True),
                       (Text(SECRET), 0, 1, "prepare", block(), 0), (SECRET, 0, 1, Text("prepare"), block(), 0))])
    def test_certificate_digest_codec_verification_and_slashed_quorum(self):
        digest = block("tx-cert")
        wire = certificate(1, 2, "commit", digest, [2, 0, 1])
        self.assertEqual(wire["signers"], [0, 1, 2])
        self.assertEqual(wire["digest"], independent_certificate_digest(1, 2, "commit", digest, [0, 1, 2]))
        decoded = contract.decode_certificate(wire)
        self.assertEqual(decoded, contract.Certificate(1, 2, "commit", digest, (0, 1, 2), wire["digest"]))
        self.assertIs(type(decoded.signers), tuple)
        malformed = [None, [], Dict(wire), {**wire, "extra": 1}, {**wire, "signers": tuple(wire["signers"])},
                     {**wire, "signers": List(wire["signers"])}, {**wire, "signers": []}, {**wire, "signers": [0, 0, 1]},
                     {**wire, "signers": [0, 2, 1]}, {**wire, "signers": [True]}, {**wire, "digest": Text(wire["digest"])}]
        malformed += [{key: value for key, value in wire.items() if key != key} for key in wire]
        for value in malformed:
            refused(self, "malformed_certificate", contract.decode_certificate, value)
        self.assertEqual(contract.verify_certificate(SECRET, 4, wire), decoded)
        self.assertEqual(contract.verify_certificate(SECRET, 4, wire, [3]), decoded)
        unknown = certificate(1, 2, "commit", digest, [4])
        refused(self, "unknown_replica", contract.verify_certificate, SECRET, 4, {**unknown, "digest": "0" * 64})
        refused(self, "bad_signature", contract.verify_certificate, SECRET, 4, {**wire, "digest": "0" * 64})
        one = certificate(1, 2, "commit", digest, [0])
        refused(self, "no_quorum", contract.verify_certificate, SECRET, 4, one)
        refused(self, "no_quorum", contract.verify_certificate, SECRET, 4, wire, [0])
        invalid(self, [(contract.verify_certificate, args) for args in ((SECRET, 4, wire, "0"),
                       (SECRET, 4, wire, [True]), (SECRET, 4, wire, [Number(0)]), (SECRET, 3, wire))])
        invalid(self, [(contract.encode_certificate, args) for args in ((SECRET, 0, 1, "prepare", digest, []),
                       (SECRET, 0, 1, "prepare", digest, [0, 0]), (SECRET, 0, 1, "prepare", digest, {0, 1, 2}),
                       (SECRET, 0, 1, "prepare", digest, [0] * 65))])
    def test_proof_entry_and_batch_codecs_with_error_mapping(self):
        first, second = vote(digest="0" * 64), vote(digest="1" * 64)
        proof = contract.encode_proof(second, first)
        self.assertEqual(proof, {"first": first, "second": second})
        decoded = contract.decode_proof(proof)
        self.assertEqual(decoded, contract.Proof(contract.decode_vote(first), contract.decode_vote(second)))
        self.assertEqual(contract.verify_proof(SECRET, 4, proof), decoded)
        refused(self, "not_equivocation", contract.decode_proof, {"first": first, "second": first})
        refused(self, "malformed_proof", contract.decode_proof, {"first": second, "second": first})
        refused(self, "malformed_proof", contract.decode_proof, {"first": {}, "second": second})
        refused(self, "malformed_proof", contract.decode_proof, Dict(proof))
        bad = {**proof, "second": {**second, "sig": "0" * 64}}
        refused(self, "bad_signature", contract.verify_proof, SECRET, 4, bad)
        invalid(self, [(contract.encode_proof, args) for args in ((first, first), ({}, second))])
        cert_entry = entry()
        proof_entry = entry(2, "proof", proof)
        self.assertEqual(contract.decode_entry(cert_entry), contract.Entry(1, "certificate", contract.decode_certificate(certificate())))
        self.assertEqual(contract.decode_entry(proof_entry), contract.Entry(2, "proof", decoded))
        for value in (None, Dict(cert_entry), {**cert_entry, "extra": 1}, {**cert_entry, "seq": True},
                      {**cert_entry, "kind": Text("certificate")}, {**cert_entry, "kind": "bad"},
                      {**cert_entry, "body": {}}, {**proof_entry, "body": certificate()}):
            refused(self, "malformed_entry", contract.decode_entry, value)
        wire = contract.encode_batch(2, (cert_entry, proof_entry))
        self.assertEqual(contract.decode_batch(wire), contract.Batch(2, (contract.decode_entry(cert_entry),
                         contract.decode_entry(proof_entry))))
        self.assertIs(type(contract.decode_batch(wire).entries), tuple)
        self.assertEqual(contract.decode_batch(contract.encode_batch(0, [])), contract.Batch(0, ()))
        for value in (None, Dict(wire), {**wire, "extra": 1}, {**wire, "head": True},
                      {**wire, "entries": tuple(wire["entries"])}, {**wire, "entries": List(wire["entries"])},
                      {**wire, "entries": [proof_entry, cert_entry]}, {**wire, "head": 1},
                      {**wire, "entries": [Dict(cert_entry), proof_entry]}):
            refused(self, "malformed_batch", contract.decode_batch, value)
        invalid(self, [(contract.encode_entry, args) for args in ((0, "certificate", certificate()),
                       (1, "bad", certificate()), (1, "certificate", {}), (True, "certificate", certificate()))])
        invalid(self, [(contract.encode_batch, args) for args in ((-1, []), (True, []),
                       (1, [entry(2)]), (2, [cert_entry, entry(3)]), (0, None))])
    def test_classify_state_digest_and_returned_detachment(self):
        self.assertEqual((contract.classify(2, 1), contract.classify(2, 2), contract.classify(2, 3)),
                         ("stale", "stale", "next"))
        refused(self, "gap", contract.classify, 2, 4)
        invalid(self, [(contract.classify, args) for args in ((-1, 1), (True, 1), (1, 0), (1, True))])
        committed = [block("tx-a"), block("tx-b")]
        expected = hashlib.sha256(canonical({"view": 4, "committed": committed})).hexdigest()
        self.assertEqual(contract.state_digest(4, committed), expected)
        invalid(self, [(contract.state_digest, args) for args in ((-1, []), (True, []), (0, tuple(committed)),
                       (0, List(committed)), (0, ["bad"]), (0, [Text(contract.GENESIS)]))])
        wire = vote()
        decoded = contract.decode_vote(wire)
        wire["sig"] = "0" * 64
        self.assertNotEqual(decoded.sig, wire["sig"])
        cert = certificate()
        cert["signers"].append(3)
        self.assertEqual(contract.decode_certificate(certificate()).signers, (0, 1, 2))
class CollectorTest(unittest.TestCase):
    def test_constructor_submit_example_slashing_and_getters(self):
        invalid(self, [(quorum.QuorumCollector, args) for args in (("bad", 4), (SECRET, 3), (SECRET, True),
                       (SECRET, 4, 0), (SECRET, 4, True), (SECRET, 4, contract.MAX_LOG + 1))])
        target = quorum.QuorumCollector(SECRET, 4)
        self.assertEqual(target.snapshot(), {"head": 0, "votes": 0, "certificates": 0, "proofs": 0, "slashed": 0})
        digest = block()
        self.assertEqual([target.submit(vote(digest=digest, replica=replica)) for replica in range(4)],
                         ["accepted", "accepted", "certified", "accepted"])
        self.assertEqual(target.certificate(0, 1, "prepare"), certificate(digest=digest))
        self.assertEqual(target.submit(vote(digest=digest, replica=0)), "duplicate")
        self.assertEqual(target.submit(vote(digest=block("tx-2"), replica=3)), "equivocation")
        self.assertEqual(target.slashed(), [3])
        self.assertEqual(target.tally(0, 1, "prepare"), {digest: 3})
        refused(self, "slashed", target.submit, vote(digest=digest, replica=3))
        for phase in ("precommit", "commit"):
            self.assertEqual([target.submit(vote(phase=phase, digest=digest, replica=replica)) for replica in range(3)],
                             ["accepted", "accepted", "certified"])
        self.assertEqual(target.snapshot(), {"head": 4, "votes": 9, "certificates": 3, "proofs": 1, "slashed": 1})
        self.assertEqual(target.proofs(), [contract.encode_proof(vote(digest=digest, replica=3),
                         vote(digest=block("tx-2"), replica=3))])
        self.assertIsNone(target.certificate(9, 1, "prepare"))
        self.assertEqual(target.tally(9, 1, "prepare"), {})
    def test_submit_failures_capacity_order_and_atomicity(self):
        target = quorum.QuorumCollector(SECRET, 4, capacity=1)
        for replica in range(3):
            target.submit(vote(replica=replica))
        before = target.snapshot()
        refused(self, "capacity", target.submit, vote(digest=block("tx-2"), replica=3))
        self.assertEqual(target.snapshot(), before)
        refused(self, "bad_signature", target.submit, {**vote(replica=3), "sig": "0" * 64})
        self.assertEqual(target.snapshot(), before)
        invalid(self, [(target.certificate, args) for args in ((-1, 1, "prepare"), (0, 0, "prepare"), (0, 1, "bad"))])
        invalid(self, [(target.tally, args) for args in ((True, 1, "prepare"), (0, True, "prepare"), (0, 1, Text("prepare")))])
    def test_read_paging_detachment_and_certificate_key_single_assignment(self):
        target = quorum.QuorumCollector(SECRET, 4)
        for phase in contract.PHASES[:3]:
            for replica in range(3):
                target.submit(vote(phase=phase, replica=replica))
        self.assertEqual(target.read(0, 2), contract.encode_batch(3, target.entries()[:2]))
        self.assertEqual(target.read(2), contract.encode_batch(3, target.entries()[2:]))
        self.assertEqual(target.read(3), contract.encode_batch(3, []))
        invalid(self, [(target.read, args) for args in ((-1, 1), (True, 1), (0, 0), (0, True), (0, 65))])
        entries = target.entries()
        entries[0]["body"]["signers"].clear()
        self.assertEqual(target.entries()[0]["body"]["signers"], SIGNERS)
        saved = target.certificate(0, 1, "prepare")
        saved["signers"].clear()
        self.assertEqual(target.certificate(0, 1, "prepare")["signers"], SIGNERS)
        target.submit(vote(digest=block("tx-2"), replica=3))
        self.assertEqual(target.certificate(0, 1, "prepare")["block"], block())
class PacemakerTest(unittest.TestCase):
    def test_constructor_getters_and_observe_steps_one_to_eight(self):
        invalid(self, [(pacemaker.Pacemaker, args) for args in (("bad", 4), (SECRET, 3), (SECRET, True),
                       (SECRET, 4, 0), (SECRET, 4, True), (SECRET, 4, 65))])
        target = pacemaker.Pacemaker(SECRET, 4)
        self.assertEqual((target.view(), target.height(), target.position(), target.leader()), (0, 0, 0, 0))
        self.assertEqual((target.committed(), target.slashed()), ([], []))
        self.assertEqual(target.snapshot(), {"view": 0, "height": 0, "position": 0, "applied": 0, "skipped": 0, "slashed": 0})
        self.assertEqual(target.observe(certificate(phase="prepare")), "certified")
        self.assertEqual(target.observe(certificate(phase="prepare")), "stale")
        refused(self, "conflict", target.observe, certificate(phase="prepare", digest=block("tx-other")))
        refused(self, "out_of_order", target.observe, certificate(phase="commit", digest=block("tx-other")))
        refused(self, "out_of_order", target.observe, certificate(height=2))
        self.assertEqual(target.observe(certificate(phase="precommit")), "certified")
        self.assertEqual(target.observe(certificate(phase="commit")), "committed")
        self.assertEqual(target.committed(), [block()])
        self.assertEqual(target.observe(certificate(phase="commit")), "stale")
        refused(self, "conflict", target.observe, certificate(phase="commit", digest=block("tx-other")))
        self.assertEqual(target.observe(certificate(height=2, phase="newview")), "stale")
        refused(self, "conflict", target.observe, certificate(view=1, height=2, phase="newview", digest=block("tx-other")))
        self.assertEqual(target.observe(certificate(view=1, height=2, phase="newview")), "advanced")
        self.assertEqual((target.view(), target.leader()), (1, 1))
        self.assertEqual(target.observe(certificate(view=0, height=2)), "stale")
        refused(self, "out_of_order", target.observe, certificate(view=2, height=2, digest=block("tx-next")))
        refused(self, "out_of_order", target.observe, certificate(view=1, height=2, phase="precommit", digest=block("tx-next")))
        self.assertEqual(target.observe(certificate(view=1, height=2, digest=block("tx-next"))), "certified")
        self.assertEqual(target.snapshot(), {"view": 1, "height": 1, "position": 0, "applied": 5, "skipped": 4, "slashed": 0})
    def test_slash_apply_stale_gap_and_atomic_errors(self):
        target = pacemaker.Pacemaker(SECRET, 4)
        first, second = vote(digest="0" * 64), vote(digest="1" * 64)
        proof = contract.encode_proof(first, second)
        self.assertTrue(target.slash(proof))
        self.assertFalse(target.slash(proof))
        self.assertEqual(target.slashed(), [0])
        before = frozen(target)
        refused(self, "bad_signature", target.slash, {**proof, "second": {**second, "sig": "0" * 64}})
        self.assertEqual(frozen(target), before)
        target = pacemaker.Pacemaker(SECRET, 4)
        self.assertTrue(target.apply(entry()))
        self.assertFalse(target.apply(entry()))
        self.assertEqual(target.position(), 1)
        before = frozen(target)
        refused(self, "gap", target.apply, entry(3))
        refused(self, "malformed_entry", target.apply, {})
        refused(self, "out_of_order", target.apply, entry(2, body=certificate(phase="commit")))
        self.assertEqual(frozen(target), before)
        self.assertTrue(target.apply(entry(2, body=certificate(phase="precommit"))))
        self.assertTrue(target.apply(entry(3, body=certificate(phase="commit"))))
        self.assertEqual(target.committed(), [block()])
    def test_tail_atomicity_source_errors_malformed_batches_and_overlap(self):
        target = pacemaker.Pacemaker(SECRET, 4, batch=2)
        target.apply(entry())
        before = frozen(target)
        bad = [entry(2, body=certificate(phase="precommit")),
               entry(3, body=certificate(phase="commit", digest=block("tx-other")))]
        source = QueueSource([contract.encode_batch(3, bad)])
        refused(self, "out_of_order", target.tail, source)
        self.assertEqual(frozen(target), before)
        self.assertEqual(source.calls, [(1, 2)])
        refused(self, "malformed_batch", target.tail, QueueSource([{}]))
        refused(self, "gap", target.tail, QueueSource([contract.encode_batch(0, [])]))
        with self.assertRaisesRegex(LookupError, "read"):
            target.tail(QueueSource([LookupError("read")]))
        self.assertEqual(frozen(target), before)
        overlap = contract.encode_batch(2, [entry(), entry(2, body=certificate(phase="precommit"))])
        self.assertEqual(target.tail(QueueSource([overlap])), 1)
        self.assertEqual(target.position(), 2)
    def test_sync_bound_and_spec_example(self):
        target = pacemaker.Pacemaker(SECRET, 4)
        source = QueueSource([contract.encode_batch(1, [])] * contract.MAX_PAGES)
        refused(self, "capacity", target.sync, source)
        self.assertEqual(len(source.calls), contract.MAX_PAGES)
        collector = quorum.QuorumCollector(SECRET, 4)
        for phase in contract.PHASES[:3]:
            for replica in range(3):
                collector.submit(vote(phase=phase, replica=replica))
            if phase == "prepare":
                collector.submit(vote(replica=3))
                collector.submit(vote(digest=block("tx-2"), replica=3))
        target = pacemaker.Pacemaker(SECRET, 4, batch=2)
        self.assertEqual(target.sync(collector), {"position": 4, "view": 0, "height": 1})
        self.assertEqual(target.committed(), [block()])
        self.assertEqual(target.slashed(), [3])
        self.assertEqual(target.digest(), contract.state_digest(0, [block()]))
        for replica in range(3):
            collector.submit(vote(view=1, height=2, phase="newview", replica=replica))
        self.assertEqual(target.sync(collector), {"position": 5, "view": 1, "height": 1})
        self.assertEqual(target.leader(), 1)
class FaultSource:
    def __init__(self, target, mode):
        self.target, self.mode, self.calls, self.previous = target, mode, 0, None
    def read(self, after, limit):
        self.calls += 1
        if self.mode == "fault" and self.calls % 7 == 0:
            raise LookupError("injected")
        start = max(0, after - 1) if self.mode == "overlap" and self.calls % 3 == 0 else after
        batch = self.target.read(start, limit)
        if self.mode == "duplicate" and self.previous is not None and self.calls % 5 == 0 and self.previous["head"] >= after:
            return self.previous
        self.previous = batch
        return batch
class CommitSimulation:
    def __init__(self, seed, replicas):
        self.rng = random.Random(seed * 100 + replicas)
        self.secret, self.replicas, self.faults = SECRET, replicas, contract.faults(replicas)
        self.collector = quorum.QuorumCollector(self.secret, replicas)
        self.nodes = [(pacemaker.Pacemaker(self.secret, replicas, batch=index + 1), FaultSource(self.collector, mode))
                      for index, mode in enumerate(("overlap", "duplicate", "fault"))]
        self.views, self.expected, self.previous_views = {}, [], [0] * len(self.nodes)
    def deliver(self, view, height, phase, digest, round_number):
        votes = [vote(view, height, phase, digest, replica) for replica in range(self.faults, self.replicas)]
        if 0 not in self.collector.slashed() and (round_number == 1 and phase == "prepare" or self.rng.random() < 0.8):
            votes.append(vote(view, height, phase, digest, 0))
        for replica in range(1, self.faults):
            if self.rng.random() < 0.5:
                votes.append(vote(view, height, phase, digest, replica))
        if votes:
            votes.append(votes[0])
        self.rng.shuffle(votes)
        for wire in votes:
            slashed = set(self.collector.slashed())
            before = len(self.collector.entries())
            self.collector.submit(wire)
            for item in self.collector.entries()[before:]:
                if item["kind"] == "certificate":
                    assert slashed.isdisjoint(item["body"]["signers"])
        if round_number == 1 and phase == "prepare" and 0 not in self.collector.slashed():
            other = block("tx-byzantine")
            assert self.collector.submit(vote(view, height, phase, other, 0)) == "equivocation"
    def sync_nodes(self):
        for target, source in self.nodes:
            for attempt in range(24):
                try:
                    target.sync(source)
                except LookupError:
                    if attempt == 23:
                        raise
                    continue
                if target.position() == self.collector.snapshot()["head"]:
                    break
                if attempt == 23:
                    raise AssertionError("sync did not reach the collector head")
        committed = [target.committed() for target, source in self.nodes]
        assert all(value == committed[0] == self.expected for value in committed)
        for index, (target, source) in enumerate(self.nodes):
            assert target.view() >= self.previous_views[index]
            self.previous_views[index] = target.view()
            assert target.digest() == contract.state_digest(target.view(), target.committed())
            assert target.height() == len(target.committed())
            assert set(target.slashed()).issubset(set(self.collector.slashed()))
        for height, digest in enumerate(self.expected, 1):
            for phase in contract.PHASES[:3]:
                saved = self.collector.certificate(self.views[height], height, phase)
                assert saved is not None and saved["block"] == digest
    def run(self):
        parent = contract.GENESIS
        for round_number in range(1, 7):
            view, height = round_number - 1, round_number
            digest = block(f"tx-{self.replicas}-{round_number}", parent)
            for phase in contract.PHASES[:3]:
                self.deliver(view, height, phase, digest, round_number)
                if phase == "commit":
                    self.expected.append(digest)
                    self.views[height] = view
                self.sync_nodes()
            parent = digest
            if round_number < 6:
                self.deliver(view + 1, height + 1, "newview", parent, round_number)
                self.sync_nodes()
        assert self.collector.slashed()
        assert all(target.position() == self.collector.snapshot()["head"] for target, source in self.nodes)
class SimulationTest(unittest.TestCase):
    def test_seeded_byzantine_delivery_source_faults_and_safety_invariants(self):
        for seed in SEEDS:
            for replicas in (4, 7, 10):
                with self.subTest(seed=seed, replicas=replicas):
                    CommitSimulation(seed, replicas).run()
if __name__ == "__main__":
    unittest.main()
'''
