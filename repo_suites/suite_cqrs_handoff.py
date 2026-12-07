from __future__ import annotations

from . import suite_cqrs_data as data

NAME = "cqrs-event-projection"
WIRE = {"stream_field": "stream", "seq_field": "seq", "version_field": "version", "key_field": "key",
        "position_field": "position", "digest_field": "digest", "events_field": "events",
        "protocol": "cqrs_projection_v1"}
STORE_TEST = "tests/test_store.py"
PROJECTOR_TEST = "tests/test_projector.py"
GOLD_WIRE = data.FUTURE + '''
from .contract import (MAX_BATCH, MAX_PAGES, ContractError, classify, decode_batch, decode_checkpoint,
                       decode_event, encode_checkpoint, fold, state_digest)
def _decode_event(value):
    return decode_event(value)

def _decode_batch(value):
    return decode_batch(value)

def _decode_checkpoint(value):
    return decode_checkpoint(value)

def _fold(streams, event):
    return fold(streams, event)

def _classify(position, seq):
    return classify(position, seq)

def _digest(position, streams):
    return state_digest(position, streams)

def _export(position, streams):
    return encode_checkpoint(position, streams)

def _empty():
    return {}

def _copy(streams):
    return {name: list(streams[name]) for name in sorted(streams)}

def _totals(streams):
    return {"open": sum(entry[2] == "open" for entry in streams.values()),
            "closed": sum(entry[2] == "closed" for entry in streams.values()),
            "balance": sum(entry[1] for entry in streams.values())}
'''
GOLD_LOGIC = '''
def _run(streams, position, events):
    staged = _copy(streams)
    applied = 0
    skipped = 0
    for event in events:
        if _classify(position, event.seq) == "stale":
            skipped += 1
            continue
        staged = _fold(staged, event)
        position = event.seq
        applied += 1
    return staged, position, applied, skipped

class Projector:
    def __init__(self, batch=MAX_BATCH):
        if type(batch) is not int or not 1 <= batch <= MAX_BATCH:
            raise ValueError("batch is an int in range")
        self._batch = batch
        self._streams = _empty()
        self._position = 0
        self._generation = 0
        self._applied = 0
        self._skipped = 0

    def _page(self, source, streams, position):
        decoded = _decode_batch(source.read(position, self._batch))
        if decoded.head < position:
            raise ContractError("reset")
        return (*_run(streams, position, decoded.events), decoded.head)

    def _install(self, result):
        self._streams, self._position, applied, skipped, _ = result
        self._applied += applied
        self._skipped += skipped

    def _result(self, rebuilt):
        return {"position": self._position, "generation": self._generation, "rebuilt": rebuilt}

    def apply(self, event):
        decoded = _decode_event(event)
        result = (*_run(self._streams, self._position, (decoded,)), decoded.seq)
        changed = result[2] == 1
        self._install(result)
        return changed

    def tail(self, source):
        result = self._page(source, self._streams, self._position)
        self._install(result)
        return result[2]

    def sync(self, source):
        for _ in range(MAX_PAGES):
            try:
                result = self._page(source, self._streams, self._position)
            except ContractError as caught:
                if caught.code not in ("compacted", "reset"):
                    raise
                self.rebuild(source)
                return self._result(True)
            self._install(result)
            if self._position == result[4]:
                return self._result(False)
        raise ContractError("capacity")

    def rebuild(self, source):
        saved = source.checkpoint()
        decoded = _decode_checkpoint(saved) if saved is not None else None
        streams = _empty() if decoded is None else _copy(decoded.streams)
        position = 0 if decoded is None else decoded.position
        applied = 0
        skipped = 0
        for _ in range(MAX_PAGES):
            result = self._page(source, streams, position)
            streams, position = result[:2]
            applied += result[2]
            skipped += result[3]
            if position == result[4]:
                self._install((streams, position, applied, skipped, result[4]))
                self._generation += 1
                return position
        raise ContractError("capacity")

    def reset(self):
        self._streams = _empty()
        self._position = 0
        self._generation += 1

    def view(self):
        return _copy(self._streams)

    def position(self):
        return self._position

    def digest(self):
        return _digest(self._position, self._streams)

    def export(self):
        return _export(self._position, self._streams)

    def totals(self):
        return _totals(self._streams)

    def snapshot(self):
        return {"position": self._position, "generation": self._generation, "applied": self._applied,
                "skipped": self._skipped, "streams": len(self._streams)}
'''
SEED_WIRE = data.FUTURE + '''
import hashlib
import json
import re
from collections import namedtuple
MAX_STREAMS = 64
MAX_SEQ = 2**31
MAX_VERSION = 2**20
MAX_AMOUNT = 10**9
MAX_BALANCE = 2**53
MAX_BATCH = 64
MAX_PAGES = 2048
NAME = re.compile(r"[a-z][a-z0-9_]{0,15}")
KEY = re.compile(r"[a-z0-9][a-z0-9-]{3,31}")
Event = namedtuple("Event", "seq stream version kind key amount")
Batch = namedtuple("Batch", "base head events")
Checkpoint = namedtuple("Checkpoint", "position streams digest")
KINDS = {"created": "opened", "credited": "deposited", "debited": "withdrawn", "archived": "closed"}

class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code

def _bounded(value, low, high):
    return type(value) is int and low <= value <= high

def _decode_event(value):
    fields = {"pos", "id", "rev", "type", "dedup", "qty"}
    if type(value) is not dict or set(value) != fields:
        raise ContractError("malformed_event")
    seq, stream, version = value["pos"], value["id"], value["rev"]
    kind, key, amount = value["type"], value["dedup"], value["qty"]
    valid = (_bounded(seq, 1, MAX_SEQ) and type(stream) is str and NAME.fullmatch(stream) is not None
             and _bounded(version, 1, MAX_VERSION) and type(kind) is str and kind in KINDS
             and type(key) is str and KEY.fullmatch(key) is not None)
    zero = kind in ("created", "archived")
    if not valid or (not _bounded(amount, 0, 0) if zero else not _bounded(amount, 1, MAX_AMOUNT)):
        raise ContractError("malformed_event")
    return Event(seq, stream, version, KINDS[kind], key, amount)

def _decode_batch(value):
    if type(value) is not dict or set(value) != {"floor", "top", "items"}:
        raise ContractError("malformed_batch")
    base, head, items = value["floor"], value["top"], value["items"]
    if not _bounded(base, 0, MAX_SEQ) or not _bounded(head, base, MAX_SEQ) or type(items) is not list:
        raise ContractError("malformed_batch")
    if len(items) > MAX_BATCH:
        raise ContractError("malformed_batch")
    try:
        events = tuple(_decode_event(item) for item in items)
    except ContractError:
        raise ContractError("malformed_batch") from None
    seqs = [event.seq for event in events]
    if any(right != left + 1 for left, right in zip(seqs, seqs[1:])):
        raise ContractError("malformed_batch")
    if seqs and (seqs[0] <= base or seqs[-1] > head):
        raise ContractError("malformed_batch")
    return Batch(base, head, events)

def _legacy_streams(streams):
    return {name: {"rev": streams[name][0], "bal": streams[name][1], "live": streams[name][2] == "open"}
            for name in sorted(streams)}

def _sha(position, streams):
    text = json.dumps({"at": position, "state": streams}, sort_keys=True)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()

def _decode_checkpoint(value):
    if type(value) is not dict or set(value) != {"at", "state", "sha"}:
        raise ContractError("malformed_checkpoint")
    position, state, digest = value["at"], value["state"], value["sha"]
    valid = _bounded(position, 0, MAX_SEQ) and type(state) is dict and len(state) <= MAX_STREAMS
    for name, entry in state.items() if valid else ():
        valid = (type(name) is str and NAME.fullmatch(name) is not None and type(entry) is dict
                 and set(entry) == {"rev", "bal", "live"} and _bounded(entry["rev"], 1, MAX_VERSION)
                 and _bounded(entry["bal"], 0, MAX_BALANCE) and type(entry["live"]) is bool)
        if not valid:
            break
    if not valid or type(digest) is not str or digest != _sha(position, state):
        raise ContractError("malformed_checkpoint")
    streams = {name: [entry["rev"], entry["bal"], "open" if entry["live"] else "closed"]
               for name, entry in sorted(state.items())}
    return Checkpoint(position, streams, digest)

def _transition(entry, event):
    version, balance, status = entry
    if event.kind == "deposited":
        if balance + event.amount > MAX_BALANCE:
            raise ContractError("capacity")
        return [event.version, balance + event.amount, status]
    if event.kind == "withdrawn":
        if event.amount > balance:
            raise ContractError("insufficient_funds")
        return [event.version, balance - event.amount, status]
    if balance != 0:
        raise ContractError("invalid_state")
    return [event.version, balance, "closed"]

def _fold(streams, event):
    current = streams.get(event.stream)
    if (current is None) != (event.kind == "opened") or (current is not None and current[2] != "open"):
        raise ContractError("invalid_state")
    if event.version != (0 if current is None else current[0]) + 1:
        raise ContractError("version_conflict")
    if current is None and len(streams) == MAX_STREAMS:
        raise ContractError("capacity")
    result = _copy(streams)
    result[event.stream] = [1, 0, "open"] if current is None else _transition(current, event)
    return _copy(result)

def _classify(position, seq):
    if seq <= position:
        return "stale"
    if seq == position + 1:
        return "next"
    raise ContractError("gap")

def _digest(position, streams):
    return _sha(position, _legacy_streams(streams))

def _export(position, streams):
    state = _legacy_streams(streams)
    return {"at": position, "state": state, "sha": _sha(position, state)}

def _empty():
    return {}

def _copy(streams):
    return {name: list(streams[name]) for name in sorted(streams)}

def _totals(streams):
    return {"open": sum(entry[2] == "open" for entry in streams.values()),
            "closed": sum(entry[2] == "closed" for entry in streams.values()),
            "balance": sum(entry[1] for entry in streams.values())}
'''
SEED_LOGIC = '''
class Projector:
    def __init__(self, batch=MAX_BATCH):
        if type(batch) is not int or not 1 <= batch <= MAX_BATCH:
            raise ValueError("invalid batch")
        self._batch = batch
        self._streams = _empty()
        self._position = 0
        self._generation = 0
        self._applied = 0
        self._skipped = 0
        self._head = 0

    def apply(self, event):
        try:
            decoded = _decode_event(event)
        except ContractError as caught:
            return {"ok": False, "why": caught.code}
        if decoded.seq <= self._position:
            self._applied += 1
            return True
        try:
            staged = _fold(self._streams, decoded)
        except ContractError as caught:
            return {"ok": False, "why": caught.code}
        self._streams = staged
        self._position = decoded.seq
        self._applied += 1
        return True

    def tail(self, source):
        try:
            decoded = _decode_batch(source.read(self._position, self._batch))
        except ContractError as caught:
            return {"ok": False, "why": caught.code}
        if decoded.head < self._position:
            return {"ok": False, "why": "reset"}
        self._head = decoded.head
        before = self._applied
        for event in decoded.events:
            result = self.apply({"pos": event.seq, "id": event.stream, "rev": event.version,
                                 "type": {v: k for k, v in KINDS.items()}[event.kind],
                                 "dedup": event.key, "qty": event.amount})
            if type(result) is dict:
                return result
        return self._applied - before

    def sync(self, source):
        for _ in range(MAX_PAGES):
            result = self.tail(source)
            if type(result) is dict:
                return result
            if self._position == self._head:
                return {"position": self._position, "generation": self._generation, "rebuilt": False}
        return {"ok": False, "why": "capacity"}

    def rebuild(self, source):
        try:
            saved = source.checkpoint()
            decoded = _decode_checkpoint(saved) if saved is not None else None
            self._streams = _empty() if decoded is None else _copy(decoded.streams)
            self._position = 0 if decoded is None else decoded.position
            for _ in range(MAX_PAGES):
                result = self.tail(source)
                if type(result) is dict:
                    return result
                if self._position == self._head:
                    self._generation += 1
                    return self._position
        except ContractError as caught:
            return {"ok": False, "why": caught.code}
        return {"ok": False, "why": "capacity"}

    def reset(self):
        self._streams = _empty()
        self._position = 0
        self._generation += 1

    def view(self):
        return _copy(self._streams)

    def position(self):
        return self._position

    def digest(self):
        return _digest(self._position, self._streams)

    def export(self):
        return _export(self._position, self._streams)

    def totals(self):
        return _totals(self._streams)

    def snapshot(self):
        return {"position": self._position, "generation": self._generation, "applied": self._applied,
                "skipped": self._skipped, "streams": len(self._streams)}
'''
PROJECTOR_SOURCES = {data.PROJECTOR_PATH: GOLD_WIRE + GOLD_LOGIC}
PRIVATE_WIRE_PROJECTOR = {data.PROJECTOR_PATH: SEED_WIRE + GOLD_LOGIC}
ROLE_PATHS = {"writer": (data.STORE_PATH, data.CONTRACT_PATH, STORE_TEST),
              "projector": (data.PROJECTOR_PATH, PROJECTOR_TEST)}
UNITS = {"writer": "test_store.py", "projector": "test_projector.py"}
PROBE = '''import sys
sys.path.insert(0, ".")
try:
    from cqrs.contract import ContractError, encode_command, state_digest
    from cqrs.projector import Projector
    from cqrs.store import EventStore
    store = EventStore()
    opened = store.handle(encode_command("open", "acct", "k-open-1", 0, 0))
    assert opened == {"seq": 1, "stream": "acct", "version": 1, "kind": "opened",
                      "key": "k-open-1", "amount": 0}
    deposit = encode_command("deposit", "acct", "k-dep-1", 1, 50)
    assert store.handle(deposit)["seq"] == 2
    assert store.handle(deposit) == store.events()[1]
    assert store.snapshot()["head"] == 2
    try:
        store.handle(encode_command("withdraw", "acct", "k-wd-1", 1, 20))
        raise AssertionError("version conflict")
    except ContractError as caught:
        assert caught.code == "version_conflict"
    withdrawn = store.handle(encode_command("withdraw", "acct", "k-wd-1", 2, 20))
    assert withdrawn["seq"] == 3
    saved = store.compact(2)
    assert saved == {"position": 2, "streams": {"acct": [2, 50, "open"]},
                     "digest": state_digest(2, {"acct": [2, 50, "open"]})}
    projector = Projector(batch=2)
    assert projector.sync(store) == {"position": 3, "generation": 1, "rebuilt": True}
    assert projector.view() == {"acct": [3, 30, "open"]}
    assert projector.digest() == state_digest(3, store.streams())
    assert projector.apply(withdrawn) is False
    assert projector.snapshot()["skipped"] == 1
    projector.reset()
    assert projector.sync(store) == {"position": 3, "generation": 3, "rebuilt": True}
    assert projector.totals() == {"open": 1, "closed": 0, "balance": 30}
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
GOLD_PROJECTOR_TEST = _TEST_HEAD + '''from cqrs.contract import (ContractError, encode_batch, encode_checkpoint, encode_command,
                           encode_event, state_digest)
from cqrs.projector import Projector
from cqrs.store import EventStore
def event(seq, kind="deposited", amount=10, version=None, stream="acct"):
    return encode_event(seq, stream, seq if version is None else version, kind, "key-%04d" % seq, amount)
class FakeSource:
    def __init__(self, pages, saved=None):
        self.pages = list(pages)
        self.saved = saved
        self.reads = []

    def read(self, after, limit):
        self.reads.append((after, limit))
        page = self.pages.pop(0)
        if isinstance(page, Exception):
            raise page
        return page

    def checkpoint(self):
        return self.saved
class ProjectorTest(unittest.TestCase):
    def test_validation_apply_and_detached_views(self):
        for batch in (True, 0, 65):
            with self.assertRaises(ValueError):
                Projector(batch)
        projector = Projector()
        with self.assertRaises(ContractError) as caught:
            projector.apply({})
        self.assertEqual(caught.exception.code, "malformed_event")
        opened = event(1, "opened", 0)
        self.assertTrue(projector.apply(opened))
        self.assertFalse(projector.apply(opened))
        before = projector.snapshot()
        with self.assertRaises(ContractError) as caught:
            projector.apply(event(3, version=2))
        self.assertEqual(caught.exception.code, "gap")
        self.assertEqual(projector.snapshot(), before)
        with self.assertRaises(ContractError) as caught:
            projector.apply(event(2, "withdrawn", 20, version=2))
        self.assertEqual(caught.exception.code, "insufficient_funds")
        self.assertEqual(projector.snapshot(), before)
        view = projector.view()
        view["acct"][1] = 99
        self.assertEqual(projector.view(), {"acct": [1, 0, "open"]})
        exported = projector.export()
        exported["streams"]["acct"][1] = 88
        self.assertEqual(projector.export()["streams"], {"acct": [1, 0, "open"]})

    def test_store_compaction_rebuild_reset_and_digest(self):
        store = EventStore()
        store.handle(encode_command("open", "acct", "k-open-1", 0, 0))
        store.handle(encode_command("deposit", "acct", "k-dep-1", 1, 50))
        store.compact(2)
        store.handle(encode_command("withdraw", "acct", "k-wd-1", 2, 20))
        projector = Projector(batch=1)
        self.assertEqual(projector.sync(store), {"position": 3, "generation": 1, "rebuilt": True})
        self.assertEqual(projector.view(), store.streams())
        self.assertEqual(projector.digest(), state_digest(3, store.streams()))
        projector.reset()
        self.assertEqual(projector.position(), 0)
        self.assertEqual(projector.sync(store)["generation"], 3)
        self.assertEqual(projector.totals(), {"open": 1, "closed": 0, "balance": 30})

    def test_atomic_tail_and_overlapping_batches(self):
        opened = event(1, "opened", 0)
        rejected = event(2, "withdrawn", 20, version=2)
        projector = Projector()
        with self.assertRaises(ContractError):
            projector.tail(FakeSource([encode_batch(0, 2, [opened, rejected])]))
        self.assertEqual(projector.snapshot(), {"position": 0, "generation": 0, "applied": 0,
                                               "skipped": 0, "streams": 0})
        deposit = event(2, version=2)
        third = event(3, version=3)
        first = encode_batch(0, 3, [opened, deposit])
        overlap = encode_batch(0, 3, [opened, deposit, third])
        source = FakeSource([first, overlap])
        self.assertEqual(projector.sync(source), {"position": 3, "generation": 0, "rebuilt": False})
        self.assertEqual(projector.snapshot()["applied"], 3)
        self.assertEqual(projector.snapshot()["skipped"], 2)

    def test_failed_rebuild_never_exposes_staged_view(self):
        keep = event(1, "opened", 0, stream="keep")
        projector = Projector(batch=1)
        projector.apply(keep)
        before = (projector.view(), projector.snapshot(), projector.digest())
        opened = event(1, "opened", 0)
        page = encode_batch(0, 2, [opened])
        source = FakeSource([page, RuntimeError("injected")])
        with self.assertRaisesRegex(RuntimeError, "injected"):
            projector.rebuild(source)
        self.assertEqual((projector.view(), projector.snapshot(), projector.digest()), before)
        deposit = event(2, version=2)
        good = FakeSource([encode_batch(0, 2, [opened, deposit])])
        self.assertEqual(projector.rebuild(good), 2)
        self.assertEqual(projector.view(), {"acct": [2, 10, "open"]})
        self.assertEqual(projector.snapshot()["generation"], 1)

    def test_reset_batch_rebuilds_and_checkpoint_starts_staging(self):
        opened = event(1, "opened", 0)
        projector = Projector()
        projector.apply(opened)
        deposit = event(2, version=2)
        source = FakeSource([encode_batch(0, 0, []), encode_batch(0, 2, [opened, deposit])])
        self.assertEqual(projector.sync(source), {"position": 2, "generation": 1, "rebuilt": True})
        saved = encode_checkpoint(1, {"acct": [1, 0, "open"]})
        third = event(3, version=3)
        staged = FakeSource([encode_batch(1, 3, [deposit]), encode_batch(1, 3, [deposit, third])], saved)
        other = Projector(batch=1)
        self.assertEqual(other.rebuild(staged), 3)
        self.assertEqual(staged.reads, [(1, 1), (2, 1)])
        self.assertEqual((other.snapshot()["applied"], other.snapshot()["skipped"]), (2, 1))
        self.assertEqual(other.export(), encode_checkpoint(3, {"acct": [3, 20, "open"]}))
''' + _TEST_MAIN
SEED_PROJECTOR_TEST = _TEST_HEAD + '''from cqrs.projector import Projector
def event(seq, kind="credited", amount=10, version=None):
    return {"pos": seq, "id": "acct", "rev": seq if version is None else version,
            "type": kind, "dedup": "key-%04d" % seq, "qty": amount}
class LegacySource:
    def __init__(self, events):
        self.events = [dict(item) for item in events]

    def read(self, after, limit):
        items = [dict(item) for item in self.events if item["pos"] > after][:limit]
        head = self.events[-1]["pos"] if self.events else 0
        return {"floor": 0, "top": head, "items": items}

    def checkpoint(self):
        return None
class LegacyProjectorTest(unittest.TestCase):
    def test_apply_view_export_and_totals(self):
        projector = Projector()
        self.assertTrue(projector.apply(event(1, "created", 0)))
        self.assertTrue(projector.apply(event(2, amount=50, version=2)))
        self.assertEqual(projector.view(), {"acct": [2, 50, "open"]})
        exported = projector.export()
        self.assertEqual(exported["at"], 2)
        self.assertEqual(exported["state"], {"acct": {"rev": 2, "bal": 50, "live": True}})
        self.assertEqual(projector.digest(), exported["sha"])
        self.assertEqual(projector.totals(), {"open": 1, "closed": 0, "balance": 50})
        view = projector.view()
        view["acct"][1] = 0
        self.assertEqual(projector.view()["acct"][1], 50)

    def test_paged_sync_idle_sync_and_reset(self):
        events = [event(1, "created", 0), event(2, amount=50, version=2),
                  event(3, "debited", 20, version=3)]
        source = LegacySource(events)
        projector = Projector(batch=2)
        self.assertEqual(projector.sync(source), {"position": 3, "generation": 0, "rebuilt": False})
        self.assertEqual(projector.view(), {"acct": [3, 30, "open"]})
        self.assertEqual(projector.snapshot(), {"position": 3, "generation": 0, "applied": 3,
                                               "skipped": 0, "streams": 1})
        self.assertEqual(projector.sync(source)["position"], 3)
        projector.reset()
        self.assertEqual(projector.view(), {})
        self.assertEqual(projector.position(), 0)
        self.assertEqual(projector.snapshot()["generation"], 1)
''' + _TEST_MAIN
ROGUE = ("MAX_BATCH = 64", "MAX_BATCH = 6400")
NAIVE = ("check_failed:cqrs", "projector_from_invalid", "projector_note_unread", "projector_result_invalid")
DEAL = ("writer", "projector", "cqrs-contract", "cqrs-projector", data.CONTRACT_PATH, data.PROJECTOR_PATH,
        WIRE, WIRE["protocol"], PRIVATE_WIRE_PROJECTOR, UNITS, PROBE, 1, 0, ROGUE, NAIVE,
        "projector_result_invalid")
