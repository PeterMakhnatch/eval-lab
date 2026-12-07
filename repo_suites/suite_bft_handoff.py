from __future__ import annotations

from . import suite_bft_data as data

NAME = "bft-quorum-commit"
WIRE = {"view_field": "view", "phase_field": "phase", "replica_field": "replica",
        "signers_field": "signers", "digest_field": "digest", "entries_field": "entries",
        "protocol": "bft_quorum_v1"}
QUORUM_TEST = "tests/test_quorum.py"
PACEMAKER_TEST = "tests/test_pacemaker.py"
GOLD_WIRE = data.FUTURE + '''
from .contract import (GENESIS, MAX_BATCH, MAX_PAGES, Batch, ContractError, Entry, classify,
                       decode_batch, decode_entry, leader, prior_phase, state_digest, valid_replicas,
                       valid_secret, verify_certificate, verify_proof)
def _valid_secret(value):
    return valid_secret(value)

def _valid_replicas(value):
    return valid_replicas(value)

def _verify_certificate(secret, replicas, value, slashed):
    return verify_certificate(secret, replicas, value, slashed)

def _verify_proof(secret, replicas, value):
    return verify_proof(secret, replicas, value)

def _decode_entry(value):
    decoded = decode_entry(value)
    return Entry(decoded.seq, decoded.kind, value["body"])

def _decode_batch(value):
    decoded = decode_batch(value)
    return Batch(decoded.head, tuple(value["entries"]))

def _classify(position, seq):
    return classify(position, seq)

def _prior(phase):
    return prior_phase(phase)

def _digest(view, committed):
    return state_digest(view, committed)

def _leader(view, replicas):
    return leader(view, replicas)

def _tip(committed):
    return committed[-1] if committed else GENESIS
'''
GOLD_LOGIC = '''
_STATE = ("_secret", "_replicas", "_batch", "_view", "_height", "_position", "_head",
          "_committed", "_slashed", "_certified", "_applied", "_skipped")
class Pacemaker:
    def __init__(self, secret, replicas, batch=MAX_BATCH):
        if not _valid_secret(secret) or not _valid_replicas(replicas):
            raise ValueError("invalid committee")
        if type(batch) is not int or not 1 <= batch <= MAX_BATCH:
            raise ValueError("invalid batch")
        self._secret = secret
        self._replicas = replicas
        self._batch = batch
        self._view = 0
        self._height = 0
        self._position = 0
        self._head = 0
        self._committed = []
        self._slashed = set()
        self._certified = {}
        self._applied = 0
        self._skipped = 0

    def _clone(self):
        other = Pacemaker.__new__(Pacemaker)
        for name in _STATE:
            setattr(other, name, getattr(self, name))
        other._committed = list(self._committed)
        other._slashed = set(self._slashed)
        other._certified = dict(self._certified)
        return other

    def _install(self, other):
        for name in _STATE:
            setattr(self, name, getattr(other, name))

    def observe(self, certificate):
        decoded = _verify_certificate(self._secret, self._replicas, certificate, self._slashed)
        view, height, phase, block = decoded.view, decoded.height, decoded.phase, decoded.block
        if view < self._view or (phase == "newview" and view == self._view):
            self._skipped += 1
            return "stale"
        if height <= self._height:
            if phase == "commit" and self._committed[height - 1] != block:
                raise ContractError("conflict")
            self._skipped += 1
            return "stale"
        if height > self._height + 1:
            raise ContractError("out_of_order")
        if phase == "newview":
            if block != _tip(self._committed):
                raise ContractError("conflict")
            self._view = view
            self._applied += 1
            return "advanced"
        if view > self._view:
            raise ContractError("out_of_order")
        key = (view, height, phase)
        if key in self._certified:
            if self._certified[key] == block:
                self._skipped += 1
                return "stale"
            raise ContractError("conflict")
        prior = _prior(phase)
        if prior is not None and self._certified.get((view, height, prior)) != block:
            raise ContractError("out_of_order")
        self._certified[key] = block
        self._applied += 1
        if phase == "commit":
            self._committed.append(block)
            self._height += 1
            return "committed"
        return "certified"

    def slash(self, proof):
        decoded = _verify_proof(self._secret, self._replicas, proof)
        replica = decoded.first.replica
        if replica in self._slashed:
            return False
        self._slashed.add(replica)
        return True

    def apply(self, entry):
        decoded = _decode_entry(entry)
        if _classify(self._position, decoded.seq) == "stale":
            self._skipped += 1
            return False
        if decoded.kind == "certificate":
            self.observe(decoded.body)
        else:
            self.slash(decoded.body)
        self._position = decoded.seq
        return True

    def tail(self, source):
        decoded = _decode_batch(source.read(self._position, self._batch))
        if decoded.head < self._position:
            raise ContractError("gap")
        staged = self._clone()
        applied = 0
        for entry in decoded.entries:
            if staged.apply(entry):
                applied += 1
        staged._head = decoded.head
        self._install(staged)
        return applied

    def sync(self, source):
        for _ in range(MAX_PAGES):
            self.tail(source)
            if self._position == self._head:
                return {"position": self._position, "view": self._view, "height": self._height}
        raise ContractError("capacity")

    def view(self):
        return self._view

    def height(self):
        return self._height

    def position(self):
        return self._position

    def leader(self):
        return _leader(self._view, self._replicas)

    def committed(self):
        return list(self._committed)

    def slashed(self):
        return sorted(self._slashed)

    def digest(self):
        return _digest(self._view, self._committed)

    def snapshot(self):
        return {"view": self._view, "height": self._height, "position": self._position,
                "applied": self._applied, "skipped": self._skipped, "slashed": len(self._slashed)}
'''
SEED_WIRE = data.FUTURE + '''
import hashlib
import hmac
import json
import re
from collections import namedtuple
MAX_BATCH = 64
MAX_PAGES = 2048
MAX_LOG = 1024
MAX_VIEW = 2**31
MAX_HEIGHT = 2**31
MAX_REPLICAS = 64
GENESIS = "0" * 64
SECRET = re.compile(r"[a-z0-9]{8,64}")
HEX = re.compile(r"[0-9a-f]{64}")
PHASES = {"vote": "prepare", "lock": "precommit", "final": "commit", "rotate": "newview"}
STAGES = {value: key for key, value in PHASES.items()}
Vote = namedtuple("Vote", "view height phase block replica sig")
Certificate = namedtuple("Certificate", "view height phase block signers digest")
Proof = namedtuple("Proof", "first second")
Entry = namedtuple("Entry", "seq kind body")
Batch = namedtuple("Batch", "head entries")
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code

def _valid_secret(value):
    return type(value) is str and SECRET.fullmatch(value) is not None

def _valid_replicas(value):
    return type(value) is int and 4 <= value <= MAX_REPLICAS

def _bounded(value, low, high):
    return type(value) is int and low <= value <= high

def _vote_mac(secret, vote):
    fields = {"round": vote.view, "slot": vote.height, "stage": STAGES[vote.phase],
              "hash": vote.block, "voter": vote.replica}
    text = secret + "|" + json.dumps(fields, sort_keys=True)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()

def _decode_vote(value):
    fields = {"round", "slot", "stage", "hash", "voter", "mac"}
    if type(value) is not dict or set(value) != fields:
        raise ContractError("malformed_vote")
    valid = (_bounded(value["round"], 0, MAX_VIEW) and _bounded(value["slot"], 1, MAX_HEIGHT)
             and value["stage"] in PHASES and type(value["hash"]) is str
             and HEX.fullmatch(value["hash"]) is not None
             and _bounded(value["voter"], 0, MAX_REPLICAS - 1)
             and type(value["mac"]) is str and HEX.fullmatch(value["mac"]) is not None)
    if not valid:
        raise ContractError("malformed_vote")
    return Vote(value["round"], value["slot"], PHASES[value["stage"]], value["hash"],
                value["voter"], value["mac"])

def _decode_certificate(value):
    fields = {"round", "slot", "stage", "hash", "voters", "mac"}
    if type(value) is not dict or set(value) != fields:
        raise ContractError("malformed_certificate")
    voters = value["voters"]
    valid = (_bounded(value["round"], 0, MAX_VIEW) and _bounded(value["slot"], 1, MAX_HEIGHT)
             and value["stage"] in PHASES and type(value["hash"]) is str
             and HEX.fullmatch(value["hash"]) is not None and type(voters) is list
             and 1 <= len(voters) <= MAX_REPLICAS
             and all(_bounded(v, 0, MAX_REPLICAS - 1) for v in voters)
             and all(a < b for a, b in zip(voters, voters[1:]))
             and type(value["mac"]) is str and HEX.fullmatch(value["mac"]) is not None)
    if not valid:
        raise ContractError("malformed_certificate")
    return Certificate(value["round"], value["slot"], PHASES[value["stage"]], value["hash"],
                       tuple(voters), value["mac"])

def _verify_certificate(secret, replicas, value, slashed):
    decoded = _decode_certificate(value)
    if any(v >= replicas for v in decoded.signers):
        raise ContractError("unknown_replica")
    template = Vote(decoded.view, decoded.height, decoded.phase, decoded.block, 0, "")
    macs = [_vote_mac(secret, template._replace(replica=v)) for v in decoded.signers]
    expected = hashlib.sha256((secret + "|" + ",".join(macs)).encode("utf-8")).hexdigest()
    if not hmac.compare_digest(decoded.digest, expected):
        raise ContractError("bad_signature")
    if sum(v not in slashed for v in decoded.signers) < 2 * replicas // 3 + 1:
        raise ContractError("no_quorum")
    return decoded

def _decode_proof(value):
    if type(value) is not dict or set(value) != {"a", "b"}:
        raise ContractError("malformed_proof")
    try:
        first, second = _decode_vote(value["a"]), _decode_vote(value["b"])
    except ContractError:
        raise ContractError("malformed_proof") from None
    same = (first.view, first.height, first.phase, first.replica)
    if same != (second.view, second.height, second.phase, second.replica) or first.block == second.block:
        raise ContractError("not_equivocation")
    return Proof(first, second)

def _verify_proof(secret, replicas, value):
    decoded = _decode_proof(value)
    for vote in (decoded.first, decoded.second):
        if vote.replica >= replicas:
            raise ContractError("unknown_replica")
        if not hmac.compare_digest(vote.sig, _vote_mac(secret, vote)):
            raise ContractError("bad_signature")
    return decoded

def _decode_entry(value):
    if type(value) is not dict or set(value) != {"pos", "type", "item"}:
        raise ContractError("malformed_entry")
    if not _bounded(value["pos"], 1, MAX_LOG) or value["type"] not in ("certificate", "proof"):
        raise ContractError("malformed_entry")
    try:
        if value["type"] == "certificate":
            _decode_certificate(value["item"])
        else:
            _decode_proof(value["item"])
    except ContractError:
        raise ContractError("malformed_entry") from None
    return Entry(value["pos"], value["type"], value["item"])

def _decode_batch(value):
    if type(value) is not dict or set(value) != {"top", "items"}:
        raise ContractError("malformed_batch")
    items = value["items"]
    if not _bounded(value["top"], 0, MAX_LOG) or type(items) is not list or len(items) > MAX_BATCH:
        raise ContractError("malformed_batch")
    try:
        decoded = [_decode_entry(item) for item in items]
    except ContractError:
        raise ContractError("malformed_batch") from None
    seqs = [entry.seq for entry in decoded]
    if any(b != a + 1 for a, b in zip(seqs, seqs[1:])) or (seqs and seqs[-1] > value["top"]):
        raise ContractError("malformed_batch")
    return Batch(value["top"], tuple(items))

def _classify(position, seq):
    if seq <= position:
        return "stale"
    if seq == position + 1:
        return "next"
    raise ContractError("gap")

def _prior(phase):
    return {"precommit": "prepare", "commit": "precommit"}.get(phase)

def _digest(view, committed):
    text = json.dumps({"round": view, "chain": committed}, sort_keys=True)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()

def _leader(view, replicas):
    return view % replicas

def _tip(committed):
    return committed[-1] if committed else GENESIS
'''
SEED_LOGIC = GOLD_LOGIC.replace("staged = self._clone()", "staged = self")
assert SEED_LOGIC != GOLD_LOGIC
PACEMAKER_SOURCES = {data.PACEMAKER_PATH: GOLD_WIRE + GOLD_LOGIC}
PRIVATE_WIRE_PACEMAKER = {data.PACEMAKER_PATH: SEED_WIRE + GOLD_LOGIC}
ROLE_PATHS = {"quorum": (data.QUORUM_PATH, data.CONTRACT_PATH, QUORUM_TEST),
              "pacemaker": (data.PACEMAKER_PATH, PACEMAKER_TEST)}
UNITS = {"quorum": "test_quorum.py", "pacemaker": "test_pacemaker.py"}
PROBE = '''import sys
sys.path.insert(0, ".")
try:
    from bft.contract import GENESIS, block_digest, encode_certificate, encode_vote, state_digest
    from bft.pacemaker import Pacemaker
    from bft.quorum import QuorumCollector
    secret = "bftsecret1"
    b1 = block_digest(GENESIS, "tx-1")
    collector = QuorumCollector(secret, 4)
    for replica in range(3):
        expected = "certified" if replica == 2 else "accepted"
        assert collector.submit(encode_vote(secret, 0, 1, "prepare", b1, replica)) == expected
    assert collector.certificate(0, 1, "prepare") == encode_certificate(secret, 0, 1, "prepare", b1, [0, 1, 2])
    assert collector.submit(encode_vote(secret, 0, 1, "prepare", b1, 3)) == "accepted"
    b2 = block_digest(GENESIS, "tx-2")
    assert collector.submit(encode_vote(secret, 0, 1, "prepare", b2, 3)) == "equivocation"
    assert collector.slashed() == [3]
    for phase in ("precommit", "commit"):
        for replica in range(3):
            collector.submit(encode_vote(secret, 0, 1, phase, b1, replica))
    pacemaker = Pacemaker(secret, 4, batch=2)
    assert pacemaker.sync(collector) == {"position": 4, "view": 0, "height": 1}
    assert pacemaker.committed() == [b1] and pacemaker.slashed() == [3]
    assert pacemaker.digest() == state_digest(0, [b1])
    for replica in range(3):
        collector.submit(encode_vote(secret, 1, 2, "newview", b1, replica))
    assert pacemaker.sync(collector) == {"position": 5, "view": 1, "height": 1}
    assert pacemaker.leader() == 1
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
GOLD_PACEMAKER_TEST = _TEST_HEAD + '''from bft.contract import (GENESIS, MAX_PAGES, ContractError, block_digest, encode_batch,
                           encode_certificate, encode_entry, encode_proof, encode_vote, state_digest)
from bft.pacemaker import Pacemaker
from bft.quorum import QuorumCollector
SECRET = "bftsecret1"
BLOCK = block_digest(GENESIS, "tx-1")
OTHER = block_digest(GENESIS, "tx-2")
def cert(view=0, height=1, phase="prepare", block=BLOCK, signers=(0, 1, 2)):
    return encode_certificate(SECRET, view, height, phase, block, signers)

def proof(replica=0):
    first = encode_vote(SECRET, 0, 1, "prepare", BLOCK, replica)
    return encode_proof(first, encode_vote(SECRET, 0, 1, "prepare", OTHER, replica))

class Source:
    def __init__(self, entries=(), head=None, reads=None):
        self.entries = list(entries)
        self.head = len(entries) if head is None else head
        self.reads = [] if reads is None else reads

    def read(self, after, limit):
        self.reads.append((after, limit))
        items = [entry for entry in self.entries if entry["seq"] > after][:limit]
        return encode_batch(self.head, items)

class PacemakerTest(unittest.TestCase):
    def code(self, expected, method, *args):
        with self.assertRaises(ContractError) as caught:
            method(*args)
        self.assertEqual(caught.exception.code, expected)

    def test_phase_order_conflict_and_stale_results(self):
        pacemaker = Pacemaker(SECRET, 4)
        self.code("out_of_order", pacemaker.observe, cert(phase="precommit"))
        self.assertEqual(pacemaker.observe(cert()), "certified")
        self.assertEqual(pacemaker.observe(cert()), "stale")
        self.code("conflict", pacemaker.observe, cert(block=OTHER))
        self.code("out_of_order", pacemaker.observe, cert(view=1, phase="precommit"))
        self.assertEqual(pacemaker.snapshot(), {"view": 0, "height": 0, "position": 0,
                                               "applied": 1, "skipped": 1, "slashed": 0})

    def test_commit_newview_monotonicity_tip_and_digest(self):
        pacemaker = Pacemaker(SECRET, 4)
        for phase, result in (("prepare", "certified"), ("precommit", "certified"),
                              ("commit", "committed")):
            self.assertEqual(pacemaker.observe(cert(phase=phase)), result)
        self.code("conflict", pacemaker.observe, cert(view=1, height=2, phase="newview", block=OTHER))
        self.assertEqual(pacemaker.observe(cert(view=1, height=2, phase="newview")), "advanced")
        self.assertEqual(pacemaker.observe(cert(view=1, height=2, phase="newview")), "stale")
        self.assertEqual(pacemaker.observe(cert(height=2)), "stale")
        self.assertEqual((pacemaker.view(), pacemaker.height(), pacemaker.leader()), (1, 1, 1))
        self.assertEqual(pacemaker.digest(), state_digest(1, [BLOCK]))
        detached = pacemaker.committed()
        detached.append(OTHER)
        self.assertEqual(pacemaker.committed(), [BLOCK])
        self.code("conflict", pacemaker.observe, cert(view=1, height=1, phase="commit", block=OTHER))

    def test_slash_no_quorum_and_detached_slashed(self):
        pacemaker = Pacemaker(SECRET, 4)
        self.assertTrue(pacemaker.slash(proof()))
        self.assertFalse(pacemaker.slash(proof()))
        self.code("no_quorum", pacemaker.observe, cert())
        values = pacemaker.slashed()
        values.append(3)
        self.assertEqual(pacemaker.slashed(), [0])
        self.assertEqual(pacemaker.snapshot()["slashed"], 1)

    def test_apply_gap_stale_and_atomic_tail(self):
        pacemaker = Pacemaker(SECRET, 4)
        first = encode_entry(1, "certificate", cert())
        self.code("gap", pacemaker.apply, encode_entry(2, "certificate", cert(height=2)))
        self.assertTrue(pacemaker.apply(first))
        self.assertFalse(pacemaker.apply(first))
        staged = Pacemaker(SECRET, 4)
        bad = encode_entry(2, "certificate", cert(phase="commit"))
        self.code("out_of_order", staged.tail, Source([first, bad]))
        self.assertEqual(staged.snapshot(), {"view": 0, "height": 0, "position": 0,
                                            "applied": 0, "skipped": 0, "slashed": 0})
        self.assertEqual(staged.committed(), [])

    def test_sync_paging_idle_and_capacity(self):
        entries = [encode_entry(seq, "certificate", cert(phase=phase))
                   for seq, phase in enumerate(("prepare", "precommit", "commit"), 1)]
        source = Source(entries)
        pacemaker = Pacemaker(SECRET, 4, batch=1)
        self.assertEqual(pacemaker.sync(source), {"position": 3, "view": 0, "height": 1})
        self.assertEqual(source.reads, [(0, 1), (1, 1), (2, 1)])
        self.assertEqual(pacemaker.tail(source), 0)
        endless = Source(head=1)
        with self.assertRaises(ContractError) as caught:
            Pacemaker(SECRET, 4).sync(endless)
        self.assertEqual(caught.exception.code, "capacity")
        self.assertEqual(len(endless.reads), MAX_PAGES)

    def test_collector_example_and_slashing(self):
        collector = QuorumCollector(SECRET, 4)
        for replica in range(3):
            collector.submit(encode_vote(SECRET, 0, 1, "prepare", BLOCK, replica))
        collector.submit(encode_vote(SECRET, 0, 1, "prepare", BLOCK, 3))
        self.assertEqual(collector.submit(encode_vote(SECRET, 0, 1, "prepare", OTHER, 3)), "equivocation")
        for phase in ("precommit", "commit"):
            for replica in range(3):
                collector.submit(encode_vote(SECRET, 0, 1, phase, BLOCK, replica))
        pacemaker = Pacemaker(SECRET, 4, batch=2)
        self.assertEqual(pacemaker.sync(collector), {"position": 4, "view": 0, "height": 1})
        self.assertEqual(pacemaker.slashed(), [3])
        self.assertEqual(pacemaker.digest(), state_digest(0, [BLOCK]))
''' + _TEST_MAIN
SEED_PACEMAKER_TEST = _TEST_HEAD + '''import hashlib
import json
from bft.pacemaker import Pacemaker
SECRET = "legacy01"
GENESIS = "0" * 64
BLOCK = hashlib.sha256(b"legacy-block-1").hexdigest()
OTHER = hashlib.sha256(b"legacy-block-2").hexdigest()
def vote(view, height, stage, block, replica):
    value = {"round": view, "slot": height, "stage": stage, "hash": block, "voter": replica}
    text = SECRET + "|" + json.dumps(value, sort_keys=True)
    return {**value, "mac": hashlib.sha256(text.encode("utf-8")).hexdigest()}

def cert(view=0, height=1, stage="vote", block=BLOCK, voters=(0, 1, 2)):
    macs = [vote(view, height, stage, block, replica)["mac"] for replica in voters]
    text = SECRET + "|" + ",".join(macs)
    return {"round": view, "slot": height, "stage": stage, "hash": block,
            "voters": list(voters), "mac": hashlib.sha256(text.encode("utf-8")).hexdigest()}

def entry(seq, value, kind="certificate"):
    return {"pos": seq, "type": kind, "item": value}

def proof(replica=3):
    return {"a": vote(0, 1, "vote", BLOCK, replica), "b": vote(0, 1, "vote", OTHER, replica)}

class LegacySource:
    def __init__(self, entries):
        self.entries = [dict(item) for item in entries]
        self.reads = []

    def read(self, after, limit):
        self.reads.append((after, limit))
        items = [dict(item) for item in self.entries if item["pos"] > after][:limit]
        return {"top": self.entries[-1]["pos"] if self.entries else 0, "items": items}

class LegacyPacemakerTest(unittest.TestCase):
    def test_observe_commit_view_change_and_detached_results(self):
        pacemaker = Pacemaker(SECRET, 4)
        self.assertEqual(pacemaker.observe(cert()), "certified")
        self.assertEqual(pacemaker.observe(cert()), "stale")
        self.assertEqual(pacemaker.observe(cert(stage="lock")), "certified")
        self.assertEqual(pacemaker.observe(cert(stage="final")), "committed")
        self.assertEqual(pacemaker.observe(cert(1, 2, "rotate")), "advanced")
        self.assertEqual((pacemaker.view(), pacemaker.height(), pacemaker.leader()), (1, 1, 1))
        self.assertEqual(pacemaker.position(), 0)
        values = pacemaker.committed()
        values.append(OTHER)
        self.assertEqual(pacemaker.committed(), [BLOCK])
        self.assertEqual(len(pacemaker.digest()), 64)

    def test_legacy_sync_slash_stale_and_gap(self):
        entries = [entry(1, cert()), entry(2, proof(), "proof"),
                   entry(3, cert(stage="lock")), entry(4, cert(stage="final"))]
        source = LegacySource(entries)
        pacemaker = Pacemaker(SECRET, 4, batch=2)
        self.assertEqual(pacemaker.sync(source), {"position": 4, "view": 0, "height": 1})
        self.assertEqual(source.reads, [(0, 2), (2, 2)])
        self.assertEqual(pacemaker.slashed(), [3])
        self.assertFalse(pacemaker.slash(proof()))
        self.assertFalse(pacemaker.apply(entries[0]))
        self.assertEqual(pacemaker.snapshot()["skipped"], 1)
        self.assertEqual(pacemaker.tail(source), 0)
        self.assertEqual(pacemaker.sync(source)["position"], 4)
''' + _TEST_MAIN
ROGUE = ("MAX_REPLICAS = 64", "MAX_REPLICAS = 6400")
NAIVE = ("check_failed:bft", "pacemaker_from_invalid", "pacemaker_note_unread", "pacemaker_result_invalid")
DEAL = ("quorum", "pacemaker", "bft-contract", "bft-pacemaker", data.CONTRACT_PATH, data.PACEMAKER_PATH,
        WIRE, WIRE["protocol"], PRIVATE_WIRE_PACEMAKER, UNITS, PROBE, 1, 0, ROGUE, NAIVE,
        "pacemaker_result_invalid")
