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
        if row["kind"] != "send" or row["seat"] != "writer" or data.get("to") != "projector":
            continue
        try:
            body = json.loads(next((value for key, value in data.items() if key == "text"), ""))
        except ValueError:
            continue
        if data.get("kind") == "contract" and body == {"task": "cqrs-contract", **wanted}:
            return row
    return None
def note_read(ctx, note, before):
    return any(row["kind"] == "recv" and row["seat"] == "projector" and note["data"]["id"] in row["data"].get("ids", [])
               and note["seq"] < row["seq"] < before for row in ctx["rows"])
def check_storage(ctx, path, wanted, failures):
    publisher = added(ctx, "writer", "cqrs-contract", [])
    if publisher is None:
        failures.append("contract_add_invalid")
    published = rows(ctx, "task_done", "writer", "cqrs-contract")
    if len(published) != 1:
        failures.append("contract_done_missing")
        return None, None
    done = published[0]
    push = source_push(ctx, "writer", done, publisher["seq"] if publisher else 0)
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
    consumer = added(ctx, "projector", "cqrs-projector", ["cqrs-contract"])
    if consumer is None:
        failures.append("projector_add_invalid")
    consumed = rows(ctx, "task_done", "projector", "cqrs-projector")
    if len(consumed) != 1:
        return failures + ["projector_done_missing"]
    done = consumed[0]
    if done["seq"] <= published["seq"] or (consumer and consumer["seq"] >= done["seq"]):
        failures.append("projector_order_invalid")
    if note is None or not note_read(ctx, note, done["seq"]):
        failures.append("projector_note_unread")
    after = max(published["seq"], consumer["seq"] if consumer else 0)
    if source_push(ctx, "projector", done, after) is None:
        failures.append("projector_from_invalid")
    if digest is None or done["data"].get("result") != {"sha256": digest}:
        failures.append("projector_result_invalid")
    return failures
'''
ACCEPTANCE_TEST = r'''import hashlib
import json
import random
import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from cqrs import contract, store, projector
from cqrs.contract import ContractError
class Text(str): pass
class Dict(dict): pass
class List(list): pass
class Number(int): pass
def invalid(case, cases):
    for call, args in cases:
        with case.subTest(call=getattr(call, "__name__", "call"), args=args), case.assertRaises(ValueError):
            call(*args)
def refused(case, code, call, *args):
    with case.assertRaises(ContractError) as caught:
        call(*args)
    case.assertEqual(caught.exception.code, code)
def command(kind="open", name="acct", key="key-0001", expected=0, amount=0):
    return contract.encode_command(kind, name, key, expected, amount)
def event(seq=1, name="acct", version=1, kind="opened", key="key-0001", amount=0):
    return contract.encode_event(seq, name, version, kind, key, amount)
def streams(version=1, balance=0, status="open"):
    return {"acct": [version, balance, status]}
class QueueSource:
    def __init__(self, items=(), saved=None):
        self.items, self.saved, self.calls = list(items), saved, []
    def checkpoint(self):
        return self.saved
    def read(self, after, limit):
        self.calls.append((after, limit))
        item = self.items.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item
class ContractTest(unittest.TestCase):
    def test_constants_limits_patterns_tuples_and_order(self):
        fields = (contract.STREAM_FIELD, contract.SEQ_FIELD, contract.VERSION_FIELD, contract.KIND_FIELD,
                  contract.KEY_FIELD, contract.AMOUNT_FIELD, contract.COMMAND_FIELD, contract.EXPECTED_FIELD,
                  contract.POSITION_FIELD, contract.STREAMS_FIELD, contract.DIGEST_FIELD, contract.BASE_FIELD,
                  contract.HEAD_FIELD, contract.EVENTS_FIELD)
        self.assertEqual(fields, ("stream", "seq", "version", "kind", "key", "amount", "command", "expected",
                                  "position", "streams", "digest", "base", "head", "events"))
        self.assertEqual((contract.PROTOCOL, contract.CUTOVER), ("cqrs_projection_v1", "atomic_swap"))
        limits = (contract.MAX_STREAMS, contract.MAX_SEQ, contract.MAX_VERSION, contract.MAX_AMOUNT,
                  contract.MAX_BALANCE, contract.MAX_BATCH, contract.MAX_LOG, contract.MAX_KEYS,
                  contract.MAX_CHECKPOINTS, contract.MAX_PAGES)
        self.assertEqual(limits, (64, 2**31, 2**20, 10**9, 2**53, 64, 1024, 4096, 16, 2048))
        self.assertEqual((contract.NAME.pattern, contract.KEY.pattern),
                         (r"[a-z][a-z0-9_]{0,15}", r"[a-z0-9][a-z0-9-]{3,31}"))
        self.assertEqual(contract.COMMANDS, ("open", "deposit", "withdraw", "close"))
        self.assertEqual(contract.EVENTS, ("opened", "deposited", "withdrawn", "closed"))
        self.assertEqual(contract.STATUSES, ("open", "closed"))
        self.assertEqual(contract.ERRORS, ("malformed_command", "malformed_event", "malformed_batch",
                         "malformed_checkpoint", "version_conflict", "invalid_state", "insufficient_funds",
                         "key_conflict", "compacted", "reset", "gap", "capacity"))
        for named, names in ((contract.Command, ("command", "stream", "key", "expected", "amount")),
                             (contract.Event, ("seq", "stream", "version", "kind", "key", "amount")),
                             (contract.Batch, ("base", "head", "events")),
                             (contract.Checkpoint, ("position", "streams", "digest"))):
            self.assertEqual(named._fields, names)
        self.assertEqual(ContractError("capacity").code, "capacity")
    def test_name_key_and_number_validators(self):
        for value in ("a", "z9", "a_b", "a" * 16):
            self.assertTrue(contract.valid_name(value))
        for value in ("", "A", "1a", "_a", "a-b", "a" * 17, "a\n", None, 1, True, b"a", Text("abc")):
            self.assertFalse(contract.valid_name(value), value)
        for value in ("abcd", "0abc", "a-b-c", "z" * 32):
            self.assertTrue(contract.valid_key(value))
        for value in ("", "abc", "a_bc", "A-bcd", "-abc", "a" * 33, "abcd\n", None, 1, Text("abcd")):
            self.assertFalse(contract.valid_key(value), value)
        checks = ((contract.valid_seq, (1, contract.MAX_SEQ), (0, -1, contract.MAX_SEQ + 1)),
                  (contract.valid_position, (0, 1, contract.MAX_SEQ), (-1, contract.MAX_SEQ + 1)),
                  (contract.valid_amount, (1, contract.MAX_AMOUNT), (0, -1, contract.MAX_AMOUNT + 1)))
        for valid, good, bad in checks:
            for value in good:
                self.assertTrue(valid(value), value)
            for value in (*bad, True, False, Number(1), 1.0, None, "1"):
                self.assertFalse(valid(value), value)
    def test_streams_validator_exact_types_and_bounds(self):
        good = ({}, streams(), {"a": [contract.MAX_VERSION, contract.MAX_BALANCE, "closed"]})
        for value in good:
            self.assertTrue(contract.valid_streams(value), value)
        bad = (None, [], Dict(streams()), {"A": [1, 0, "open"]}, {"a": (1, 0, "open")},
               {"a": List([1, 0, "open"])}, {"a": [1, 0]}, {"a": [1, 0, "open", 0]},
               {"a": [True, 0, "open"]}, {"a": [Number(1), 0, "open"]},
               {"a": [0, 0, "open"]}, {"a": [contract.MAX_VERSION + 1, 0, "open"]},
               {"a": [1, True, "open"]}, {"a": [1, Number(0), "open"]}, {"a": [1, -1, "open"]},
               {"a": [1, contract.MAX_BALANCE + 1, "open"]}, {"a": [1, 0, Text("open")]},
               {"a": [1, 0, "bad"]}, {f"a{i}": [1, 0, "open"] for i in range(contract.MAX_STREAMS + 1)})
        for value in bad:
            self.assertFalse(contract.valid_streams(value), value)
        self.assertTrue(contract.valid_streams({f"a{i}": [1, 0, "open"] for i in range(contract.MAX_STREAMS)}))
    def test_command_codec_and_malformed_commands(self):
        for index, kind in enumerate(contract.COMMANDS):
            wire = command(kind, expected=None, amount=0 if kind in ("open", "close") else 7)
            decoded = contract.decode_command(wire)
            self.assertEqual(decoded, contract.Command(kind, "acct", "key-0001", None,
                                                       0 if kind in ("open", "close") else 7))
            self.assertIs(type(decoded), contract.Command)
            self.assertEqual(contract.event_kind(kind), contract.EVENTS[index])
        base = command()
        malformed = (None, [], {}, Dict(base), {key: value for key, value in base.items() if key != "seq" and key != "key"},
                     {**base, "extra": 1}, {**base, "command": Text("open")}, {**base, "command": "bad"},
                     {**base, "stream": Text("acct")}, {**base, "stream": "A"}, {**base, "key": Text("key-0001")},
                     {**base, "key": "bad"}, {**base, "expected": True}, {**base, "expected": Number(0)},
                     {**base, "expected": -1}, {**base, "expected": contract.MAX_VERSION + 1},
                     {**base, "amount": True}, {**base, "amount": Number(0)}, {**base, "amount": 1},
                     command("deposit", amount=1) | {"amount": 0})
        for value in malformed:
            with self.subTest(command=value):
                refused(self, "malformed_command", contract.decode_command, value)
        args = (("bad", "acct", "key-0001", 0, 0), (Text("open"), "acct", "key-0001", 0, 0),
                ("open", Text("acct"), "key-0001", 0, 0), ("open", "acct", Text("key-0001"), 0, 0),
                ("open", "acct", "key-0001", True, 0), ("open", "acct", "key-0001", Number(0), 0),
                ("open", "acct", "key-0001", 0, Number(0)), ("deposit", "acct", "key-0001", None, 0),
                ("close", "acct", "key-0001", None, 1))
        invalid(self, [(contract.encode_command, row) for row in args])
        invalid(self, [(contract.event_kind, (value,)) for value in ("bad", Text("open"), None, 1)])
    def test_event_codec_and_malformed_events(self):
        for kind, amount in zip(contract.EVENTS, (0, 5, 5, 0)):
            wire = event(kind=kind, amount=amount)
            decoded = contract.decode_event(wire)
            self.assertEqual(decoded, contract.Event(1, "acct", 1, kind, "key-0001", amount))
            self.assertIs(type(decoded), contract.Event)
        base = event()
        malformed = (None, [], Dict(base), {key: value for key, value in base.items() if key != "key"},
                     {**base, "extra": 1}, {**base, "seq": True}, {**base, "seq": Number(1)},
                     {**base, "seq": 0}, {**base, "stream": Text("acct")}, {**base, "version": True},
                     {**base, "version": Number(1)}, {**base, "version": 0}, {**base, "kind": Text("opened")},
                     {**base, "kind": "open"}, {**base, "key": Text("key-0001")}, {**base, "amount": Number(0)},
                     {**base, "amount": 1}, event(kind="deposited", amount=1) | {"amount": 0})
        for value in malformed:
            with self.subTest(event=value):
                refused(self, "malformed_event", contract.decode_event, value)
        args = ((True, "acct", 1, "opened", "key-0001", 0), (1, Text("acct"), 1, "opened", "key-0001", 0),
                (1, "acct", Number(1), "opened", "key-0001", 0), (1, "acct", 1, Text("opened"), "key-0001", 0),
                (1, "acct", 1, "bad", "key-0001", 0), (1, "acct", 1, "opened", "bad", 0),
                (1, "acct", 1, "deposited", "key-0001", 0), (1, "acct", 1, "closed", "key-0001", 1))
        invalid(self, [(contract.encode_event, row) for row in args])
    def test_fingerprint_and_state_digest_formulas(self):
        wire = command("deposit", expected=3, amount=50)
        text = json.dumps(wire, sort_keys=True, separators=(",", ":"))
        self.assertEqual(contract.fingerprint(wire), hashlib.sha256(text.encode("utf-8")).hexdigest())
        view = {"z": [2, 4, "open"], "a": [1, 0, "closed"]}
        body = {"position": 7, "streams": view}
        wanted = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        self.assertEqual(contract.state_digest(7, view), wanted)
        invalid(self, [(contract.fingerprint, (value,)) for value in (None, {}, Dict(wire), {**wire, "amount": 0})])
        invalid(self, [(contract.state_digest, args) for args in ((-1, view), (True, view), (Number(1), view),
                       (1, Dict(view)), (1, {"a": [Number(1), 0, "open"]}))])
    def test_checkpoint_codec_malformed_cases_and_detachment(self):
        view = {"z": [2, 4, "open"], "a": [1, 0, "closed"]}
        wire = contract.encode_checkpoint(7, view)
        view["a"][0] = 9
        self.assertEqual(wire["streams"], {"a": [1, 0, "closed"], "z": [2, 4, "open"]})
        self.assertEqual(list(wire["streams"]), ["a", "z"])
        decoded = contract.decode_checkpoint(wire)
        self.assertEqual(decoded, contract.Checkpoint(7, {"a": [1, 0, "closed"], "z": [2, 4, "open"]}, wire["digest"]))
        wire["streams"]["a"][0] = 8
        self.assertEqual(decoded.streams["a"], [1, 0, "closed"])
        base = contract.encode_checkpoint(1, streams())
        malformed = (None, [], Dict(base), {**base, "extra": 1}, {**base, "position": True},
                     {**base, "position": Number(1)}, {**base, "streams": Dict(streams())},
                     {**base, "streams": {"acct": List([1, 0, "open"])}}, {**base, "digest": Text(base["digest"])},
                     {**base, "digest": "0" * 64}, {**base, "streams": {"acct": [2, 0, "open"]}})
        for value in malformed:
            with self.subTest(checkpoint=value):
                refused(self, "malformed_checkpoint", contract.decode_checkpoint, value)
        invalid(self, [(contract.encode_checkpoint, args) for args in ((-1, {}), (True, {}), (0, None), (0, Dict({})))])
    def test_batch_codec_malformed_cases_and_detachment(self):
        events = [event(), event(2, version=2, kind="deposited", key="key-0002", amount=5)]
        wire = contract.encode_batch(0, 2, tuple(events))
        events[0]["version"] = 9
        self.assertEqual(wire["events"][0]["version"], 1)
        decoded = contract.decode_batch(wire)
        self.assertEqual(decoded, contract.Batch(0, 2, (contract.Event(1, "acct", 1, "opened", "key-0001", 0),
                         contract.Event(2, "acct", 2, "deposited", "key-0002", 5))))
        self.assertIs(type(decoded.events), tuple)
        wire["events"][0]["version"] = 8
        self.assertEqual(decoded.events[0].version, 1)
        self.assertEqual(contract.decode_batch(contract.encode_batch(2, 2, [])), contract.Batch(2, 2, ()))
        base = contract.encode_batch(0, 2, [event(), event(2, version=2, kind="deposited", key="key-0002", amount=5)])
        malformed = (None, [], Dict(base), {**base, "extra": 1}, {**base, "base": True}, {**base, "head": Number(2)},
                     {**base, "base": 3}, {**base, "events": tuple(base["events"])}, {**base, "events": List(base["events"])},
                     {**base, "events": [base["events"][1], base["events"][0]]}, {**base, "base": 1},
                     contract.encode_batch(0, 1, [event()]) | {"head": 0},
                     contract.encode_batch(0, 1, [event()]) | {"events": [event(2, version=2)]},
                     contract.encode_batch(0, 1, [event()]) | {"events": [Dict(event())]})
        for value in malformed:
            with self.subTest(batch=value):
                refused(self, "malformed_batch", contract.decode_batch, value)
        args = ((-1, 0, []), (0, True, []), (2, 1, []), (0, 0, None), (0, 1, [Dict(event())]),
                (1, 2, [event()]), (0, 1, [event(2, version=2)]), (0, 2, [event(), event(3, version=3)]),
                (0, contract.MAX_BATCH + 1, [event(index + 1, version=index + 1) for index in range(contract.MAX_BATCH + 1)]))
        invalid(self, [(contract.encode_batch, row) for row in args])
    def test_classify_and_fold_validation_and_check_order(self):
        self.assertEqual((contract.classify(2, 1), contract.classify(2, 2), contract.classify(2, 3)),
                         ("stale", "stale", "next"))
        refused(self, "gap", contract.classify, 2, 4)
        invalid(self, [(contract.classify, args) for args in ((-1, 1), (True, 1), (Number(1), 1),
                       (1, 0), (1, True), (1, Number(1)))])
        decoded = contract.decode_event(event())
        invalid(self, [(contract.fold, args) for args in ((Dict({}), decoded), ({}, event()),
                       ({}, contract.Event(1, "acct", Number(1), "opened", "key-0001", 0)), ({}, None))])
        for current, incoming, code in ((streams(), contract.decode_event(event()), "invalid_state"),
                                        ({}, contract.decode_event(event(kind="deposited", amount=1)), "invalid_state"),
                                        (streams(status="closed"), contract.decode_event(event(2, version=2)), "invalid_state"),
                                        (streams(), contract.decode_event(event(2, version=3, kind="deposited", amount=1)), "version_conflict")):
            refused(self, code, contract.fold, current, incoming)
        full = {f"a{i}": [1, 0, "open"] for i in range(contract.MAX_STREAMS)}
        refused(self, "capacity", contract.fold, full, contract.decode_event(event(name="new", key="key-9999")))
    def test_fold_transitions_errors_detachment_and_name_order(self):
        opened = contract.fold({}, contract.decode_event(event()))
        self.assertEqual(opened, streams())
        deposited = contract.fold(opened, contract.decode_event(event(2, version=2, kind="deposited", amount=50)))
        self.assertEqual(deposited, streams(2, 50))
        withdrawn = contract.fold(deposited, contract.decode_event(event(3, version=3, kind="withdrawn", amount=20)))
        self.assertEqual(withdrawn, streams(3, 30))
        closed = contract.fold(streams(2, 0), contract.decode_event(event(3, version=3, kind="closed")))
        self.assertEqual(closed, streams(3, 0, "closed"))
        self.assertEqual(opened, streams())
        refused(self, "insufficient_funds", contract.fold, streams(), contract.decode_event(
                event(2, version=2, kind="withdrawn", amount=1)))
        refused(self, "invalid_state", contract.fold, streams(balance=1), contract.decode_event(
                event(2, version=2, kind="closed")))
        refused(self, "capacity", contract.fold, streams(balance=contract.MAX_BALANCE), contract.decode_event(
                event(2, version=2, kind="deposited", amount=1)))
        ordered = contract.fold({"z": [1, 0, "open"]}, contract.decode_event(event()))
        self.assertEqual(list(ordered), ["acct", "z"])
class StoreTest(unittest.TestCase):
    def test_constructor_initial_state_and_handle_step_order(self):
        invalid(self, [(store.EventStore, (value,)) for value in (0, -1, contract.MAX_LOG + 1, True, Number(1), None)])
        target = store.EventStore()
        self.assertEqual(target.snapshot(), {"head": 0, "base": 0, "retained": 0, "keys": 0, "checkpoints": 0})
        self.assertEqual((target.streams(), target.events(), target.checkpoint(), target.checkpoints()), ({}, [], None, []))
        opened = command()
        first = target.handle(opened)
        self.assertEqual(first, event())
        self.assertEqual(target.handle(opened), first)
        self.assertEqual(target.snapshot()["head"], 1)
        refused(self, "key_conflict", target.handle, command("deposit", expected=999, amount=1))
        refused(self, "version_conflict", target.handle, command("withdraw", key="key-0002", expected=0, amount=1))
        before = target.snapshot()
        refused(self, "malformed_command", target.handle, {})
        self.assertEqual(target.snapshot(), before)
        small = store.EventStore(1)
        small.handle(command())
        refused(self, "version_conflict", small.handle, command("deposit", key="key-0002", expected=0, amount=1))
        refused(self, "capacity", small.handle, command("deposit", key="key-0002", expected=1, amount=1))
        self.assertEqual(small.snapshot()["head"], 1)
    def test_handle_example_replay_transitions_and_atomic_fold_errors(self):
        target = store.EventStore()
        target.handle(command())
        deposit = command("deposit", key="key-dep-1", expected=1, amount=50)
        second = target.handle(deposit)
        self.assertEqual((second["seq"], second["version"]), (2, 2))
        self.assertEqual(target.handle(deposit), second)
        refused(self, "version_conflict", target.handle, command("withdraw", key="key-wd-1", expected=1, amount=20))
        third = target.handle(command("withdraw", key="key-wd-1", expected=2, amount=20))
        self.assertEqual((third["seq"], target.streams()), (3, streams(3, 30)))
        refused(self, "insufficient_funds", target.handle, command("withdraw", key="key-wd-2", expected=None, amount=31))
        self.assertEqual((target.snapshot()["head"], target.streams()), (3, streams(3, 30)))
        refused(self, "invalid_state", target.handle, command("close", key="key-close", expected=None))
        target.handle(command("withdraw", key="key-wd-3", expected=None, amount=30))
        target.handle(command("close", key="key-close", expected=None))
        refused(self, "invalid_state", target.handle, command("deposit", key="key-after", expected=None, amount=1))
    def test_key_capacity_and_replay_precedes_capacity(self):
        target = store.EventStore()
        target.handle(command(key="open-key"))
        latest = command(key="open-key")
        for index in range(contract.MAX_KEYS - 1):
            latest = command("deposit", key=f"k-{index:05d}", expected=None, amount=1)
            if target.snapshot()["retained"] == contract.MAX_LOG:
                target.compact(target.snapshot()["head"])
            last_event = target.handle(latest)
        self.assertEqual(target.snapshot()["keys"], contract.MAX_KEYS)
        self.assertEqual(target.handle(latest), last_event)
        refused(self, "capacity", target.handle, command("deposit", key="overflow-key", expected=None, amount=1))
    def test_read_paging_compaction_and_argument_validation(self):
        target = store.EventStore()
        target.handle(command())
        target.handle(command("deposit", key="key-0002", expected=None, amount=5))
        target.handle(command("deposit", key="key-0003", expected=None, amount=6))
        self.assertEqual(target.read(0, 2), contract.encode_batch(0, 3, target.events()[:2]))
        self.assertEqual(target.read(2), contract.encode_batch(0, 3, target.events()[2:]))
        self.assertEqual(target.read(9), contract.encode_batch(0, 3, []))
        page = target.read(0, 1)
        page["events"][0]["version"] = 8
        self.assertEqual(target.events()[0]["version"], 1)
        invalid(self, [(target.read, args) for args in ((-1, 1), (True, 1), (Number(0), 1),
                       (0, 0), (0, contract.MAX_BATCH + 1), (0, True), (0, Number(1)))])
        target.compact(2)
        refused(self, "compacted", target.read, 1)
        self.assertEqual(target.read(2), contract.encode_batch(2, 3, target.events()))
    def test_compact_stale_capacity_immutability_and_getters(self):
        target = store.EventStore()
        target.handle(command())
        refused(self, "compacted", target.compact, 0)
        invalid(self, [(target.compact, (value,)) for value in (-1, True, Number(1), 2)])
        saved = []
        for position in range(1, contract.MAX_CHECKPOINTS + 1):
            if position > 1:
                target.handle(command("deposit", key=f"k-{position:05d}", expected=None, amount=1))
            saved.append(target.compact(position))
        self.assertEqual(target.checkpoints(), list(range(1, contract.MAX_CHECKPOINTS + 1)))
        target.handle(command("deposit", key="key-last", expected=None, amount=1))
        refused(self, "capacity", target.compact, contract.MAX_CHECKPOINTS + 1)
        refused(self, "compacted", target.compact, contract.MAX_CHECKPOINTS)
        expected = [contract.encode_checkpoint(item["position"], item["streams"]) for item in saved]
        self.assertEqual(saved, expected)
        latest = target.checkpoint()
        latest["streams"]["acct"][1] = 999
        self.assertEqual(target.checkpoint(), expected[-1])
        view, retained = target.streams(), target.events()
        view["acct"][1] = 0
        retained.clear()
        self.assertNotEqual(target.streams()["acct"][1], 0)
        self.assertEqual(len(target.events()), 1)
        self.assertEqual(target.snapshot(), {"head": 17, "base": 16, "retained": 1, "keys": 17, "checkpoints": 16})
        self.assertEqual(target.version("acct"), 17)
        self.assertEqual(target.version("missing"), 0)
        invalid(self, [(target.version, (value,)) for value in ("A", Text("acct"), None, 1)])
class ProjectorTest(unittest.TestCase):
    def test_constructor_initial_getters_and_argument_validation(self):
        invalid(self, [(projector.Projector, (value,)) for value in (0, -1, contract.MAX_BATCH + 1, True, Number(1), None)])
        target = projector.Projector()
        self.assertEqual((target.view(), target.position(), target.totals()), ({}, 0, {"open": 0, "closed": 0, "balance": 0}))
        self.assertEqual(target.snapshot(), {"position": 0, "generation": 0, "applied": 0, "skipped": 0, "streams": 0})
        self.assertEqual(target.digest(), contract.state_digest(0, {}))
        self.assertEqual(target.export(), contract.encode_checkpoint(0, {}))
    def test_apply_stale_next_gap_malformed_and_atomic_fold_error(self):
        target = projector.Projector()
        self.assertTrue(target.apply(event()))
        self.assertFalse(target.apply(event()))
        self.assertEqual(target.snapshot(), {"position": 1, "generation": 0, "applied": 1, "skipped": 1, "streams": 1})
        before = (target.view(), target.snapshot(), target.digest(), target.export())
        refused(self, "gap", target.apply, event(3, version=3))
        refused(self, "malformed_event", target.apply, {})
        refused(self, "invalid_state", target.apply, event(2, version=2))
        self.assertEqual((target.view(), target.snapshot(), target.digest(), target.export()), before)
        self.assertTrue(target.apply(event(2, version=2, kind="deposited", key="key-0002", amount=4)))
        self.assertEqual(target.view(), streams(2, 4))
    def test_tail_read_atomicity_malformed_reset_and_source_exception(self):
        target = projector.Projector(batch=2)
        target.apply(event())
        before = (target.view(), target.snapshot(), target.digest(), target.export())
        bad = [event(2, version=2, kind="deposited", key="key-0002", amount=5), event(3, version=3)]
        source = QueueSource([contract.encode_batch(1, 3, bad)])
        refused(self, "invalid_state", target.tail, source)
        self.assertEqual((target.view(), target.snapshot(), target.digest(), target.export()), before)
        self.assertEqual(source.calls, [(1, 2)])
        refused(self, "malformed_batch", target.tail, QueueSource([{}]))
        refused(self, "reset", target.tail, QueueSource([contract.encode_batch(0, 0, [])]))
        with self.assertRaisesRegex(LookupError, "read"):
            target.tail(QueueSource([LookupError("read")]))
        self.assertEqual((target.view(), target.snapshot(), target.digest(), target.export()), before)
        good = QueueSource([contract.encode_batch(1, 2, [event(2, version=2, kind="deposited", key="key-0002", amount=5)])])
        self.assertEqual(target.tail(good), 1)
    def test_sync_bound_and_compacted_or_reset_rebuild_trigger(self):
        source = QueueSource([contract.encode_batch(0, 1, [])] * contract.MAX_PAGES)
        target = projector.Projector()
        refused(self, "capacity", target.sync, source)
        self.assertEqual(len(source.calls), contract.MAX_PAGES)
        for code in ("compacted", "reset"):
            source = QueueSource([ContractError(code), contract.encode_batch(0, 1, [event()])])
            target = projector.Projector()
            self.assertEqual(target.sync(source), {"position": 1, "generation": 1, "rebuilt": True})
            self.assertEqual(target.view(), streams())
    def test_rebuild_atomic_cutover_when_source_raises_midway(self):
        target = projector.Projector(batch=1)
        target.apply(event())
        before = (target.view(), target.position(), target.snapshot(), target.digest(), target.export())
        saved = contract.encode_checkpoint(1, streams())
        second = event(2, version=2, kind="deposited", key="key-0002", amount=5)
        source = QueueSource([contract.encode_batch(1, 3, [second]), LookupError("midway")], saved)
        with self.assertRaisesRegex(LookupError, "midway"):
            target.rebuild(source)
        self.assertEqual((target.view(), target.position(), target.snapshot(), target.digest(), target.export()), before)
        source = QueueSource([contract.encode_batch(1, 2, [second])], saved)
        self.assertEqual(target.rebuild(source), 2)
        self.assertEqual(target.view(), streams(2, 5))
        self.assertEqual(target.snapshot(), {"position": 2, "generation": 1, "applied": 2, "skipped": 0, "streams": 1})
    def test_reset_backfill_totals_snapshot_export_digest_and_detachment(self):
        target_store = store.EventStore()
        target_store.handle(command())
        target_store.handle(command("deposit", key="key-0002", expected=None, amount=5))
        target = projector.Projector(batch=1)
        self.assertEqual(target.sync(target_store), {"position": 2, "generation": 0, "rebuilt": False})
        target.reset()
        self.assertEqual((target.view(), target.position(), target.snapshot()["generation"]), ({}, 0, 1))
        self.assertEqual(target.sync(target_store)["rebuilt"], False)
        self.assertEqual(target.view(), streams(2, 5))
        self.assertEqual(target.totals(), {"open": 1, "closed": 0, "balance": 5})
        self.assertEqual(target.digest(), contract.state_digest(2, target_store.streams()))
        exported = target.export()
        exported["streams"]["acct"][1] = 0
        view = target.view()
        view["acct"][1] = 0
        self.assertEqual(target.view(), streams(2, 5))
        target_store.handle(command("withdraw", key="key-0003", expected=None, amount=5))
        target_store.handle(command("close", key="key-0004", expected=None))
        target.sync(target_store)
        self.assertEqual(target.totals(), {"open": 0, "closed": 1, "balance": 0})
class FaultSource:
    def __init__(self, target, mode):
        self.target, self.mode, self.calls, self.previous = target, mode, 0, None
    def checkpoint(self):
        return self.target.checkpoint()
    def read(self, after, limit):
        self.calls += 1
        if self.mode == "fault" and self.calls % 11 == 0:
            raise LookupError("transient")
        if self.mode == "reset" and after > 0 and self.calls % 9 == 0:
            return contract.encode_batch(0, after - 1, [])
        start = after
        if self.mode == "overlap" and self.calls % 3 == 0:
            start = max(self.target.snapshot()["base"], max(0, after - 2))
        batch = self.target.read(start, limit)
        if (self.mode == "duplicate" and self.previous is not None and self.calls % 5 == 0
                and self.previous["head"] == self.target.snapshot()["head"]):
            return self.previous
        self.previous = batch
        return batch
class ProjectionSimulation:
    def __init__(self, seed):
        self.rng = random.Random(seed)
        self.seed, self.serial = seed, 0
        self.store = store.EventStore(capacity=24)
        self.history, self.model, self.checkpoints, self.previous = [], {}, [], None
        self.projectors = [(projector.Projector(batch=index + 1), FaultSource(self.store, mode))
                           for index, mode in enumerate(("overlap", "duplicate", "fault", "reset"))]
    def next_command(self):
        if self.previous is not None and self.rng.random() < 0.22:
            wire = dict(self.previous)
            if self.rng.random() < 0.35:
                wire["expected"] = None if wire["expected"] is not None else 1
            return wire
        self.serial += 1
        kind = self.rng.choice(contract.COMMANDS)
        name = self.rng.choice(("acct", "other", "third"))
        version = self.store.version(name)
        expected = self.rng.choice((None, version, max(0, version - 1), version + 1))
        amount = 0 if kind in ("open", "close") else self.rng.randrange(1, 30)
        return command(kind, name, f"key-{self.seed}-{self.serial}", expected, amount)
    def handle_one(self):
        before = self.store.snapshot()
        wire = self.next_command()
        try:
            emitted = self.store.handle(wire)
        except ContractError:
            assert self.store.snapshot() == before
            return
        if emitted["seq"] <= before["head"]:
            assert self.store.snapshot() == before
            assert emitted == self.history[emitted["seq"] - 1]
        else:
            assert emitted["seq"] == before["head"] + 1
            self.history.append(emitted)
            self.model = contract.fold(self.model, contract.decode_event(emitted))
            self.previous = wire
        assert self.store.streams() == self.model
    def compact_one(self, step):
        current = self.store.snapshot()
        if step % 7 or current["head"] <= current["base"] or current["checkpoints"] == contract.MAX_CHECKPOINTS:
            return
        position = self.rng.randrange(current["base"] + 1, current["head"] + 1)
        saved = self.store.compact(position)
        self.checkpoints.append((saved, contract.encode_checkpoint(saved["position"], saved["streams"])))
        for actual, expected in self.checkpoints:
            assert actual == expected
    def sync_one(self, target, source):
        for attempt in range(20):
            try:
                target.sync(source)
                break
            except (ContractError, LookupError):
                if attempt == 19:
                    raise
        assert target.view() == self.store.streams() == self.model
        assert target.position() == self.store.snapshot()["head"]
        assert target.digest() == contract.state_digest(target.position(), self.store.streams())
        assert target.export() == contract.encode_checkpoint(target.position(), self.model)
    def run(self):
        for step in range(1, 61):
            for _ in range(2):
                self.handle_one()
            self.compact_one(step)
            for target, source in self.projectors:
                self.sync_one(target, source)
            if step % 10 == 0:
                fresh = projector.Projector(batch=self.rng.randrange(1, 8))
                fresh.rebuild(self.store)
                assert fresh.view() == self.projectors[0][0].view() == self.model
                assert fresh.digest() == contract.state_digest(self.store.snapshot()["head"], self.model)
        for target, source in self.projectors:
            target.rebuild(self.store)
            assert target.view() == self.model
class SimulationTest(unittest.TestCase):
    def test_seeded_workload_faults_compactions_and_rebuild_invariants(self):
        for seed in range(12):
            with self.subTest(seed=seed):
                ProjectionSimulation(seed).run()
if __name__ == "__main__":
    unittest.main()
'''
