FUTURE = "from __future__ import annotations\n"

CONTRACT_PATH = "bft/contract.py"
QUORUM_PATH = "bft/quorum.py"
PACEMAKER_PATH = "bft/pacemaker.py"

GOLD_CONTRACT = FUTURE + '''
import hashlib
import hmac
import json
import re
from collections import namedtuple

VIEW_FIELD = "view"; HEIGHT_FIELD = "height"; PHASE_FIELD = "phase"; BLOCK_FIELD = "block"
REPLICA_FIELD = "replica"; SIG_FIELD = "sig"; SIGNERS_FIELD = "signers"; DIGEST_FIELD = "digest"
FIRST_FIELD = "first"; SECOND_FIELD = "second"; SEQ_FIELD = "seq"; KIND_FIELD = "kind"
BODY_FIELD = "body"; HEAD_FIELD = "head"; ENTRIES_FIELD = "entries"
PROTOCOL = "bft_quorum_v1"; SCHEME = "hmac_sha256"
MIN_REPLICAS = 4; MAX_REPLICAS = 64; MAX_VIEW = 2**31; MAX_HEIGHT = 2**31
MAX_VOTES = 4096; MAX_LOG = 1024; MAX_BATCH = 64; MAX_PAGES = 2048
SECRET = re.compile(r"[a-z0-9]{8,64}"); HEX = re.compile(r"[0-9a-f]{64}")
PAYLOAD = re.compile(r"[a-z0-9][a-z0-9-]{0,31}"); GENESIS = "0" * 64
PHASES = ("prepare", "precommit", "commit", "newview"); KINDS = ("certificate", "proof")
RESULTS = ("stale", "advanced", "certified", "committed")
STATUSES = ("accepted", "duplicate", "certified", "equivocation")
ERRORS = ("malformed_vote", "malformed_certificate", "malformed_proof", "malformed_entry", "malformed_batch",
          "unknown_replica", "bad_signature", "no_quorum", "not_equivocation", "slashed", "out_of_order",
          "conflict", "gap", "capacity")
Vote = namedtuple("Vote", "view height phase block replica sig")
Certificate = namedtuple("Certificate", "view height phase block signers digest")
Proof = namedtuple("Proof", "first second"); Entry = namedtuple("Entry", "seq kind body")
Batch = namedtuple("Batch", "head entries")
_VOTE_FIELDS = (VIEW_FIELD, HEIGHT_FIELD, PHASE_FIELD, BLOCK_FIELD, REPLICA_FIELD, SIG_FIELD)
_CERTIFICATE_FIELDS = (VIEW_FIELD, HEIGHT_FIELD, PHASE_FIELD, BLOCK_FIELD, SIGNERS_FIELD, DIGEST_FIELD)
_PROOF_FIELDS = (FIRST_FIELD, SECOND_FIELD); _ENTRY_FIELDS = (SEQ_FIELD, KIND_FIELD, BODY_FIELD)
_BATCH_FIELDS = (HEAD_FIELD, ENTRIES_FIELD)
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
def _bounded(value, low, high):
    return type(value) is int and low <= value <= high
def _member(value, table):
    return type(value) is str and value in table
def _fields(value, fields):
    return (type(value) is dict and len(value) == len(fields)
            and all(type(key) is str and key in fields for key in value))
def _valid_signers(value, ordered):
    if type(value) not in (list, tuple) or not 1 <= len(value) <= MAX_REPLICAS:
        return False
    if not all(valid_replica(replica) for replica in value) or len(set(value)) != len(value):
        return False
    return not ordered or all(value[index] < value[index + 1] for index in range(len(value) - 1))
def valid_secret(value): return type(value) is str and SECRET.fullmatch(value) is not None
def valid_digest(value): return type(value) is str and HEX.fullmatch(value) is not None
def valid_payload(value): return type(value) is str and PAYLOAD.fullmatch(value) is not None
def valid_view(value): return _bounded(value, 0, MAX_VIEW)
def valid_height(value): return _bounded(value, 1, MAX_HEIGHT)
def valid_replica(value): return _bounded(value, 0, MAX_REPLICAS - 1)
def valid_replicas(value): return _bounded(value, MIN_REPLICAS, MAX_REPLICAS)
def valid_seq(value): return _bounded(value, 1, MAX_LOG)
def valid_position(value): return _bounded(value, 0, MAX_LOG)
def faults(replicas):
    if not valid_replicas(replicas):
        raise ValueError("replicas are valid")
    return (replicas - 1) // 3
def quorum(replicas):
    return replicas - faults(replicas)
def leader(view, replicas):
    if not valid_view(view) or not valid_replicas(replicas):
        raise ValueError("view and replicas are valid")
    return view % replicas
def prior_phase(phase):
    if not _member(phase, PHASES):
        raise ValueError("phase is valid")
    return {"precommit": "prepare", "commit": "precommit"}.get(phase)
def block_digest(parent, payload):
    if not valid_digest(parent) or not valid_payload(payload):
        raise ValueError("parent and payload are valid")
    return hashlib.sha256(_canonical({"parent": parent, "payload": payload})).hexdigest()
def replica_key(secret, replica):
    if not valid_secret(secret) or not valid_replica(replica):
        raise ValueError("secret and replica are valid")
    return hmac.new(secret.encode("utf-8"), ("replica:%d" % replica).encode("utf-8"), hashlib.sha256).hexdigest()
def vote_signature(secret, view, height, phase, block, replica):
    if not (valid_secret(secret) and valid_view(view) and valid_height(height)
            and _member(phase, PHASES) and valid_digest(block) and valid_replica(replica)):
        raise ValueError("vote arguments are valid")
    fields = {"view": view, "height": height, "phase": phase, "block": block, "replica": replica}
    key = bytes.fromhex(replica_key(secret, replica))
    return hmac.new(key, _canonical(fields), hashlib.sha256).hexdigest()
def _vote_ok(value):
    return (valid_view(value[0]) and valid_height(value[1]) and _member(value[2], PHASES)
            and valid_digest(value[3]) and valid_replica(value[4]) and valid_digest(value[5]))
def encode_vote(secret, view, height, phase, block, replica):
    signature = vote_signature(secret, view, height, phase, block, replica)
    return dict(zip(_VOTE_FIELDS, (view, height, phase, block, replica, signature)))
def decode_vote(value):
    if not _fields(value, _VOTE_FIELDS):
        raise ContractError("malformed_vote")
    fields = tuple(value[name] for name in _VOTE_FIELDS)
    if not _vote_ok(fields):
        raise ContractError("malformed_vote")
    return Vote(*fields)
def verify_vote(secret, replicas, value):
    if not valid_secret(secret) or not valid_replicas(replicas):
        raise ValueError("secret and replicas are valid")
    vote = decode_vote(value)
    if vote.replica >= replicas:
        raise ContractError("unknown_replica")
    expected = vote_signature(secret, vote.view, vote.height, vote.phase, vote.block, vote.replica)
    if not hmac.compare_digest(vote.sig, expected):
        raise ContractError("bad_signature")
    return vote
def certificate_digest(secret, view, height, phase, block, signers):
    if not (valid_secret(secret) and valid_view(view) and valid_height(height) and _member(phase, PHASES)
            and valid_digest(block) and _valid_signers(signers, True)):
        raise ValueError("certificate arguments are valid")
    signatures = [vote_signature(secret, view, height, phase, block, replica) for replica in signers]
    return hmac.new(secret.encode("utf-8"), ":".join(signatures).encode("utf-8"), hashlib.sha256).hexdigest()
def encode_certificate(secret, view, height, phase, block, signers):
    if not _valid_signers(signers, False):
        raise ValueError("signers are valid")
    ordered = sorted(signers)
    digest = certificate_digest(secret, view, height, phase, block, ordered)
    return dict(zip(_CERTIFICATE_FIELDS, (view, height, phase, block, ordered, digest)))
def decode_certificate(value):
    if not _fields(value, _CERTIFICATE_FIELDS):
        raise ContractError("malformed_certificate")
    fields = tuple(value[name] for name in _CERTIFICATE_FIELDS)
    if not (valid_view(fields[0]) and valid_height(fields[1]) and _member(fields[2], PHASES)
            and valid_digest(fields[3]) and type(fields[4]) is list and _valid_signers(fields[4], True)
            and valid_digest(fields[5])):
        raise ContractError("malformed_certificate")
    return Certificate(*fields[:4], tuple(fields[4]), fields[5])
def verify_certificate(secret, replicas, value, slashed=()):
    if (not valid_secret(secret) or not valid_replicas(replicas)
            or type(slashed) not in (list, tuple, set, frozenset) or not all(valid_replica(r) for r in slashed)):
        raise ValueError("secret, replicas and slashed are valid")
    certificate = decode_certificate(value)
    if any(replica >= replicas for replica in certificate.signers):
        raise ContractError("unknown_replica")
    expected = certificate_digest(secret, certificate.view, certificate.height, certificate.phase,
                                  certificate.block, certificate.signers)
    if not hmac.compare_digest(certificate.digest, expected):
        raise ContractError("bad_signature")
    if sum(replica not in slashed for replica in certificate.signers) < quorum(replicas):
        raise ContractError("no_quorum")
    return certificate
def _equivocates(first, second):
    return (first.view == second.view and first.height == second.height and first.phase == second.phase
            and first.replica == second.replica and first.block != second.block)
def _vote_wire(vote):
    return dict(zip(_VOTE_FIELDS, vote))
def _proof_wire(proof):
    return {FIRST_FIELD: _vote_wire(proof.first), SECOND_FIELD: _vote_wire(proof.second)}
def encode_proof(first, second):
    try:
        first, second = decode_vote(first), decode_vote(second)
    except ContractError as exc:
        raise ValueError("proof votes are valid") from exc
    if not _equivocates(first, second):
        raise ValueError("proof votes equivocate")
    proof = Proof(first, second) if first.block < second.block else Proof(second, first)
    return _proof_wire(proof)
def decode_proof(value):
    if not _fields(value, _PROOF_FIELDS):
        raise ContractError("malformed_proof")
    try:
        proof = Proof(decode_vote(value[FIRST_FIELD]), decode_vote(value[SECOND_FIELD]))
    except ContractError as exc:
        raise ContractError("malformed_proof") from exc
    if not _equivocates(proof.first, proof.second):
        raise ContractError("not_equivocation")
    if proof.first.block >= proof.second.block:
        raise ContractError("malformed_proof")
    return proof
def verify_proof(secret, replicas, value):
    if not valid_secret(secret) or not valid_replicas(replicas):
        raise ValueError("secret and replicas are valid")
    proof = decode_proof(value)
    verify_vote(secret, replicas, _vote_wire(proof.first))
    verify_vote(secret, replicas, _vote_wire(proof.second))
    return proof
def _certificate_wire(certificate):
    values = (*certificate[:4], list(certificate.signers), certificate.digest)
    return dict(zip(_CERTIFICATE_FIELDS, values))
def _body_wire(kind, body):
    return _certificate_wire(body) if kind == "certificate" else _proof_wire(body)
def _entry_wire(entry):
    return {SEQ_FIELD: entry.seq, KIND_FIELD: entry.kind, BODY_FIELD: _body_wire(entry.kind, entry.body)}
def encode_entry(seq, kind, body):
    if not valid_seq(seq) or not _member(kind, KINDS):
        raise ValueError("entry arguments are valid")
    try:
        entry = decode_entry({SEQ_FIELD: seq, KIND_FIELD: kind, BODY_FIELD: body})
    except ContractError as exc:
        raise ValueError("entry arguments are valid") from exc
    return _entry_wire(entry)
def decode_entry(value):
    if not _fields(value, _ENTRY_FIELDS):
        raise ContractError("malformed_entry")
    seq, kind, body = tuple(value[name] for name in _ENTRY_FIELDS)
    if not valid_seq(seq) or not _member(kind, KINDS):
        raise ContractError("malformed_entry")
    try:
        decoded = decode_certificate(body) if kind == "certificate" else decode_proof(body)
    except ContractError as exc:
        raise ContractError("malformed_entry") from exc
    return Entry(seq, kind, decoded)
def encode_batch(head, entries):
    if not valid_position(head) or type(entries) not in (list, tuple) or len(entries) > MAX_BATCH:
        raise ValueError("batch arguments are valid")
    try:
        batch = decode_batch({HEAD_FIELD: head, ENTRIES_FIELD: list(entries)})
    except ContractError as exc:
        raise ValueError("batch arguments are valid") from exc
    return {HEAD_FIELD: head, ENTRIES_FIELD: [_entry_wire(entry) for entry in batch.entries]}
def decode_batch(value):
    if not _fields(value, _BATCH_FIELDS):
        raise ContractError("malformed_batch")
    head, entries = value[HEAD_FIELD], value[ENTRIES_FIELD]
    if not valid_position(head) or type(entries) is not list or len(entries) > MAX_BATCH:
        raise ContractError("malformed_batch")
    decoded = []
    try:
        for entry in entries:
            item = decode_entry(entry)
            if decoded and item.seq != decoded[-1].seq + 1:
                raise ContractError("malformed_batch")
            decoded.append(item)
    except ContractError as exc:
        raise ContractError("malformed_batch") from exc
    if decoded and decoded[-1].seq > head:
        raise ContractError("malformed_batch")
    return Batch(head, tuple(decoded))
def classify(position, seq):
    if not valid_position(position) or not valid_seq(seq):
        raise ValueError("position and seq are valid")
    if seq <= position:
        return "stale"
    if seq == position + 1:
        return "next"
    raise ContractError("gap")
def state_digest(view, committed):
    if (not valid_view(view) or type(committed) is not list or len(committed) > MAX_LOG
            or not all(valid_digest(block) for block in committed)):
        raise ValueError("state arguments are valid")
    return hashlib.sha256(_canonical({"view": view, "committed": committed})).hexdigest()
'''
GOLD_QUORUM = FUTURE + '''
import copy
from .contract import (MAX_BATCH, MAX_LOG, MAX_VOTES, PHASES, ContractError, encode_batch, encode_certificate,
                       encode_entry, encode_proof, quorum, valid_height, valid_position, valid_replicas, valid_secret,
                       valid_view, verify_vote)
class QuorumCollector:
    def __init__(self, secret, replicas, capacity=MAX_LOG):
        if (not valid_secret(secret) or not valid_replicas(replicas)
                or type(capacity) is not int or not 1 <= capacity <= MAX_LOG):
            raise ValueError("collector arguments are valid")
        self._secret, self._replicas, self._capacity = secret, replicas, capacity
        self._votes, self._certificates, self._entries = {}, {}, []
        self._slashed, self._head, self._vote_count = set(), 0, 0

    def _key(self, view, height, phase):
        if not valid_view(view) or not valid_height(height) or type(phase) is not str or phase not in PHASES:
            raise ValueError("tally key is valid")
        return view, height, phase

    def _append(self, kind, body):
        entry = encode_entry(self._head + 1, kind, body)
        self._entries.append(entry)
        self._head += 1

    def submit(self, vote):
        decoded = verify_vote(self._secret, self._replicas, vote)
        replica, key = decoded.replica, (decoded.view, decoded.height, decoded.phase)
        if replica in self._slashed:
            raise ContractError("slashed")
        recorded = self._votes.get(key, {}).get(replica)
        if recorded is not None and recorded["block"] == decoded.block:
            return "duplicate"
        if self._vote_count >= MAX_VOTES or len(self._entries) >= self._capacity:
            raise ContractError("capacity")
        if recorded is not None:
            self._append("proof", encode_proof(recorded, vote))
            self._slashed.add(replica)
            for votes in self._votes.values():
                if replica in votes:
                    del votes[replica]
                    self._vote_count -= 1
            return "equivocation"
        self._votes.setdefault(key, {})[replica] = copy.deepcopy(vote)
        self._vote_count += 1
        if key not in self._certificates:
            signers = sorted(r for r, item in self._votes[key].items()
                             if item["block"] == decoded.block and r not in self._slashed)
            if len(signers) >= quorum(self._replicas):
                certificate = encode_certificate(self._secret, decoded.view, decoded.height, decoded.phase,
                                                 decoded.block, signers)
                self._append("certificate", certificate)
                self._certificates[key] = certificate
                return "certified"
        return "accepted"

    def read(self, after, limit=MAX_BATCH):
        if not valid_position(after) or type(limit) is not int or not 1 <= limit <= MAX_BATCH:
            raise ValueError("after and limit are valid")
        entries = [entry for entry in self._entries if entry["seq"] > after][:limit]
        return encode_batch(self._head, entries)

    def certificate(self, view, height, phase):
        certificate = self._certificates.get(self._key(view, height, phase))
        return copy.deepcopy(certificate)

    def tally(self, view, height, phase):
        votes = self._votes.get(self._key(view, height, phase), {})
        counts = {}
        for replica, vote in votes.items():
            if replica not in self._slashed:
                counts[vote["block"]] = counts.get(vote["block"], 0) + 1
        return {block: counts[block] for block in sorted(counts)}

    def slashed(self):
        return sorted(self._slashed)

    def proofs(self):
        return [copy.deepcopy(entry["body"]) for entry in self._entries if entry["kind"] == "proof"]

    def entries(self):
        return copy.deepcopy(self._entries)

    def snapshot(self):
        return {"head": self._head, "votes": self._vote_count, "certificates": len(self._certificates),
                "proofs": sum(entry["kind"] == "proof" for entry in self._entries), "slashed": len(self._slashed)}
'''
SEED_CONTRACT = FUTURE + '''
import re
SECRET = re.compile(r"[a-z0-9]{8,64}")
def valid_secret(value):
    return type(value) is str and SECRET.fullmatch(value) is not None
def bad(reason):
    return {"ok": False, "why": reason}
'''
SEED_QUORUM = FUTURE + '''
import copy
import hashlib
import hmac
import json
import re
from .contract import valid_secret

HEX = re.compile(r"[0-9a-f]{64}")
STAGES = ("vote", "lock", "final", "rotate")
VOTE_FIELDS = ("round", "slot", "stage", "hash", "voter")
MAX_LOG = 1024
def _mac(secret, fields):
    text = secret + "|" + json.dumps(fields, sort_keys=True)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
def _vote(secret, view, height, stage, block, replica):
    fields = dict(zip(VOTE_FIELDS, (view, height, stage, block, replica)))
    return {**fields, "mac": _mac(secret, fields)}
def _certificate(secret, view, height, stage, block, signers):
    fields = {"round": view, "slot": height, "stage": stage, "hash": block, "voters": signers}
    votes = [_vote(secret, view, height, stage, block, replica) for replica in signers]
    aggregate = hashlib.sha256((secret + "|" + ",".join(vote["mac"] for vote in votes)).encode("utf-8")).hexdigest()
    return {**fields, "mac": aggregate}
def _valid_vote(value):
    fields = ("round", "slot", "stage", "hash", "voter", "mac")
    return (type(value) is dict and set(value) == set(fields) and type(value["round"]) is int
            and value["round"] >= 0 and type(value["slot"]) is int and value["slot"] >= 1
            and value["stage"] in STAGES and type(value["hash"]) is str
            and HEX.fullmatch(value["hash"]) is not None and type(value["voter"]) is int
            and 0 <= value["voter"] < 64 and type(value["mac"]) is str
            and HEX.fullmatch(value["mac"]) is not None)
class QuorumCollector:
    def __init__(self, secret, replicas, capacity=MAX_LOG):
        if (not valid_secret(secret) or type(replicas) is not int or not 4 <= replicas <= 64
                or type(capacity) is not int or not 1 <= capacity <= MAX_LOG):
            raise ValueError("collector arguments are valid")
        self._secret, self._replicas, self._capacity = secret, replicas, capacity
        self._votes, self._certificates, self._entries = {}, {}, []
        self._slashed, self._vote_count = set(), 0

    def submit(self, vote):
        if not _valid_vote(vote):
            raise ValueError("vote is valid")
        key = vote["round"], vote["slot"], vote["stage"]
        replica = vote["voter"]
        if replica >= self._replicas:
            raise ValueError("voter is known")
        fields = {name: vote[name] for name in VOTE_FIELDS}
        if not hmac.compare_digest(vote["mac"], _mac(self._secret, fields)):
            raise ValueError("mac is valid")
        if replica in self._slashed:
            raise ValueError("voter is active")
        recorded = self._votes.get(key, {}).get(replica)
        if recorded is not None and recorded["hash"] == vote["hash"]:
            return "duplicate"
        if self._vote_count >= 4096 or len(self._entries) >= self._capacity:
            raise ValueError("capacity")
        if recorded is not None:
            first, second = sorted((recorded, vote), key=lambda item: item["hash"])
            entry = {"pos": len(self._entries) + 1, "type": "proof", "item": {"a": first, "b": second}}
            self._entries.append(copy.deepcopy(entry))
            self._slashed.add(replica)
            for votes in self._votes.values():
                if replica in votes:
                    del votes[replica]
                    self._vote_count -= 1
            return "equivocation"
        self._votes.setdefault(key, {})[replica] = copy.deepcopy(vote)
        self._vote_count += 1
        if key not in self._certificates:
            signers = sorted(r for r, item in self._votes[key].items() if item["hash"] == vote["hash"])
            if len(signers) >= 2 * self._replicas // 3 + 1:
                certificate = _certificate(self._secret, *key, vote["hash"], signers)
                entry = {"pos": len(self._entries) + 1, "type": "certificate", "item": certificate}
                self._entries.append(copy.deepcopy(entry))
                self._certificates[key] = certificate
                return "certified"
        return "accepted"

    def read(self, after, limit=64):
        if type(after) is not int or not 0 <= after <= MAX_LOG or type(limit) is not int or not 1 <= limit <= 64:
            raise ValueError("after and limit are valid")
        items = [entry for entry in self._entries if entry["pos"] > after][:limit]
        return {"top": len(self._entries), "items": copy.deepcopy(items)}

    def certificate(self, view, height, stage):
        return copy.deepcopy(self._certificates.get((view, height, stage)))

    def slashed(self):
        return sorted(self._slashed)

    def proofs(self):
        return [copy.deepcopy(entry["item"]) for entry in self._entries if entry["type"] == "proof"]

    def entries(self):
        return copy.deepcopy(self._entries)

    def snapshot(self):
        return {"top": len(self._entries), "votes": self._vote_count, "certificates": len(self._certificates),
                "proofs": sum(entry["type"] == "proof" for entry in self._entries), "slashed": len(self._slashed)}
'''
_TEST_HEAD = 'import sys\nimport unittest\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n'
_TEST_MAIN = '\nif __name__ == "__main__":\n    unittest.main()\n'

GOLD_QUORUM_TEST = _TEST_HEAD + '''import hashlib
import hmac
import json
from bft.contract import (ERRORS, GENESIS, MAX_REPLICAS, PHASES, PROTOCOL, ContractError, block_digest, certificate_digest,
                          classify, decode_batch, decode_certificate, decode_entry, decode_proof, decode_vote, encode_batch,
                          encode_certificate, encode_entry, encode_proof, encode_vote, faults, leader, prior_phase, quorum,
                          replica_key, state_digest, valid_replicas, verify_certificate, verify_proof, verify_vote,
                          vote_signature)
from bft.quorum import QuorumCollector
class ContractTest(unittest.TestCase):
    def setUp(self):
        self.secret = "bftsecret1"
        self.block = block_digest(GENESIS, "tx-1")
        self.other = block_digest(GENESIS, "tx-2")

    def code(self, expected, function, *args):
        with self.assertRaises(ContractError) as caught:
            function(*args)
        self.assertEqual(caught.exception.code, expected)

    def test_constants_and_primitives(self):
        self.assertEqual((PROTOCOL, MAX_REPLICAS), ("bft_quorum_v1", 64))
        self.assertEqual(PHASES, ("prepare", "precommit", "commit", "newview"))
        self.assertEqual(ERRORS[-4:], ("out_of_order", "conflict", "gap", "capacity"))
        self.assertEqual((faults(4), quorum(4), faults(7), quorum(7)), (1, 3, 2, 5))
        self.assertEqual((leader(9, 4), prior_phase("commit"), prior_phase("prepare")), (1, "precommit", None))
        self.assertFalse(valid_replicas(True))
        expected = hashlib.sha256(json.dumps({"parent": GENESIS, "payload": "tx-1"}, sort_keys=True,
                                             separators=(",", ":")).encode()).hexdigest()
        self.assertEqual(self.block, expected)

    def test_vote_codec_and_deterministic_hmac(self):
        key = hmac.new(self.secret.encode(), b"replica:2", hashlib.sha256).hexdigest()
        self.assertEqual(replica_key(self.secret, 2), key)
        fields = {"view": 0, "height": 1, "phase": "prepare", "block": self.block, "replica": 2}
        expected = hmac.new(bytes.fromhex(key), json.dumps(fields, sort_keys=True, separators=(",", ":")).encode(),
                            hashlib.sha256).hexdigest()
        self.assertEqual(vote_signature(self.secret, 0, 1, "prepare", self.block, 2), expected)
        vote = encode_vote(self.secret, 0, 1, "prepare", self.block, 2)
        self.assertEqual(decode_vote(vote), verify_vote(self.secret, 4, vote))
        self.code("malformed_vote", decode_vote, {**vote, "extra": 1})
        self.code("unknown_replica", verify_vote, self.secret, 4, encode_vote(self.secret, 0, 1, "prepare", self.block, 4))
        self.code("bad_signature", verify_vote, self.secret, 4, {**vote, "sig": "0" * 64})

    def test_certificate_verification_order(self):
        certificate = encode_certificate(self.secret, 0, 1, "prepare", self.block, [2, 0, 1])
        self.assertEqual(certificate["signers"], [0, 1, 2])
        self.assertEqual(decode_certificate(certificate).signers, (0, 1, 2))
        self.assertEqual(verify_certificate(self.secret, 4, certificate).block, self.block)
        unknown = {**certificate, "signers": [0, 1, 4]}
        self.code("unknown_replica", verify_certificate, self.secret, 4, unknown)
        self.code("bad_signature", verify_certificate, self.secret, 4, {**certificate, "digest": "0" * 64})
        self.code("no_quorum", verify_certificate, self.secret, 4, certificate, [0])
        self.assertEqual(certificate_digest(self.secret, 0, 1, "prepare", self.block, [0, 1, 2]),
                         certificate["digest"])

    def test_proofs_entries_batches_and_digests(self):
        first = encode_vote(self.secret, 0, 1, "prepare", self.other, 3)
        second = encode_vote(self.secret, 0, 1, "prepare", self.block, 3)
        proof = encode_proof(first, second)
        self.assertLess(proof["first"]["block"], proof["second"]["block"])
        self.assertEqual(decode_proof(proof), verify_proof(self.secret, 4, proof))
        self.code("not_equivocation", decode_proof, {"first": first, "second": first})
        entry = encode_entry(1, "proof", proof)
        self.assertEqual(decode_entry(entry).body.first.replica, 3)
        batch = encode_batch(1, [entry])
        self.assertEqual(decode_batch(batch).entries[0].seq, 1)
        self.assertEqual((classify(1, 1), classify(1, 2)), ("stale", "next"))
        self.code("gap", classify, 1, 3)
        expected = hashlib.sha256(json.dumps({"view": 0, "committed": [self.block]}, sort_keys=True,
                                             separators=(",", ":")).encode()).hexdigest()
        self.assertEqual(state_digest(0, [self.block]), expected)
class CollectorTest(unittest.TestCase):
    def setUp(self):
        self.secret = "bftsecret1"
        self.block = block_digest(GENESIS, "tx-1")
        self.other = block_digest(GENESIS, "tx-2")
        self.collector = QuorumCollector(self.secret, 4)

    def vote(self, replica, block=None, height=1, phase="prepare"):
        return encode_vote(self.secret, 0, height, phase, block or self.block, replica)

    def test_statuses_certificate_equivocation_and_snapshot(self):
        self.assertEqual([self.collector.submit(self.vote(r)) for r in range(3)],
                         ["accepted", "accepted", "certified"])
        expected = encode_certificate(self.secret, 0, 1, "prepare", self.block, [0, 1, 2])
        self.assertEqual(self.collector.certificate(0, 1, "prepare"), expected)
        self.assertEqual(self.collector.submit(self.vote(2)), "duplicate")
        self.assertEqual(self.collector.submit(self.vote(3)), "accepted")
        self.assertEqual(self.collector.submit(self.vote(3, self.other)), "equivocation")
        self.assertEqual(self.collector.slashed(), [3])
        self.assertEqual(len(self.collector.proofs()), 1)
        self.assertEqual(self.collector.tally(0, 1, "prepare"), {self.block: 3})
        self.assertEqual(self.collector.snapshot(), {"head": 2, "votes": 3, "certificates": 1, "proofs": 1, "slashed": 1})
        with self.assertRaises(ContractError) as caught:
            self.collector.submit(self.vote(3, self.other, height=2))
        self.assertEqual(caught.exception.code, "slashed")

    def test_capacity_precedes_equivocation_and_is_atomic(self):
        collector = QuorumCollector(self.secret, 4, capacity=1)
        for replica in range(3):
            collector.submit(self.vote(replica))
        before = collector.snapshot()
        with self.assertRaises(ContractError) as caught:
            collector.submit(self.vote(3, self.other))
        self.assertEqual(caught.exception.code, "capacity")
        self.assertEqual((collector.snapshot(), collector.slashed()), (before, []))

    def test_read_paging_and_detached_results(self):
        for height in range(1, 4):
            for replica in range(3):
                self.collector.submit(self.vote(replica, height=height))
        first = self.collector.read(0, 2)
        self.assertEqual((first["head"], [entry["seq"] for entry in first["entries"]]), (3, [1, 2]))
        self.assertEqual([entry["seq"] for entry in self.collector.read(2)["entries"]], [3])
        self.assertEqual(self.collector.read(3)["entries"], [])
        first["entries"][0]["body"]["signers"].append(3)
        self.assertEqual(self.collector.entries()[0]["body"]["signers"], [0, 1, 2])
''' + _TEST_MAIN

SEED_QUORUM_TEST = _TEST_HEAD + '''import hashlib
import json
from bft.quorum import QuorumCollector
def vote(secret, replica, block, height=1, stage="vote"):
    fields = {"round": 0, "slot": height, "stage": stage, "hash": block, "voter": replica}
    mac = hashlib.sha256((secret + "|" + json.dumps(fields, sort_keys=True)).encode()).hexdigest()
    return {**fields, "mac": mac}
class LegacyCollectorTest(unittest.TestCase):
    def test_legacy_quorum_equivocation_and_read(self):
        secret = "legacy01"
        first = hashlib.sha256(b"first").hexdigest()
        second = hashlib.sha256(b"second").hexdigest()
        collector = QuorumCollector(secret, 7)
        self.assertEqual([collector.submit(vote(secret, r, first)) for r in range(5)],
                         ["accepted"] * 4 + ["certified"])
        certificate = collector.certificate(0, 1, "vote")
        self.assertEqual(certificate["voters"], [0, 1, 2, 3, 4])
        self.assertEqual(collector.submit(vote(secret, 4, first)), "duplicate")
        self.assertEqual(collector.submit(vote(secret, 5, first)), "accepted")
        self.assertEqual(collector.submit(vote(secret, 5, second)), "equivocation")
        self.assertEqual(collector.slashed(), [5])
        self.assertEqual(collector.snapshot(), {"top": 2, "votes": 5, "certificates": 1, "proofs": 1, "slashed": 1})
        batch = collector.read(0, 1)
        self.assertEqual((batch["top"], len(batch["items"]), batch["items"][0]["pos"]), (2, 1, 1))
        self.assertEqual([entry["pos"] for entry in collector.read(1)["items"]], [2])
        self.assertEqual(collector.read(2)["items"], [])
''' + _TEST_MAIN

QUORUM_SOURCES = {CONTRACT_PATH: GOLD_CONTRACT, QUORUM_PATH: GOLD_QUORUM}
